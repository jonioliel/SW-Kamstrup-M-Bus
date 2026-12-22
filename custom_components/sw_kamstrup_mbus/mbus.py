"""Read wired M-Bus class 2 data through a transparent master."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from importlib import import_module
from math import isfinite
from os.path import normcase
from time import monotonic
from typing import TYPE_CHECKING, TypeVar
from weakref import WeakValueDictionary

from .decoder import DecodeError, has_more_records

if TYPE_CHECKING:
    from serial import Serial


_ACK = b"\xe5"
_LONG_START = b"\x68"
_SHORT_START = b"\x10"
_STOP = 0x16
_SND_NKE = 0x40
_REQ_UD2_FCB_SET = 0x7B
_FRAME_COUNT_BIT = 0x20
_MAX_FRAME_SIZE = 255 + 6
_MAX_TELEGRAMS = 64
_SERIAL_BITS_PER_BYTE = 11
_MIN_WIRED_BAUDRATE = 300

_Endpoint = tuple[str, str, int | None]
_ENDPOINT_LOCKS: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, _Endpoint], asyncio.Lock
] = WeakValueDictionary()
_T = TypeVar("_T")


class MBusError(Exception):
    """A complete and valid M-Bus response could not be read."""


def _short_frame(control: int, address: int) -> bytes:
    return bytes((_SHORT_START[0], control, address, (control + address) & 0xFF, _STOP))


async def _serial_io(operation: Callable[..., _T], *args: object) -> _T:
    """Wait for an in-flight serial operation before closing or reusing the port."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(ImportError, OSError, ValueError):
            await task
        raise


class MBusConnection:
    """Use one TCP or serial session for a complete read of a primary address."""

    def __init__(
        self,
        transport: str,
        host: str | None = None,
        port: int | None = None,
        serial_path: str | None = None,
        baudrate: int = 2400,
        timeout: float = 4.0,
    ) -> None:
        if transport == "tcp":
            if not host or type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("TCP requires a host and a port between 1 and 65535")
            self._endpoint = (transport, host.lower(), port)
        elif transport == "serial":
            if not serial_path or type(baudrate) is not int or baudrate <= 0:
                raise ValueError("Serial requires a device path and a positive baud rate")
            self._endpoint = (transport, normcase(serial_path), None)
        else:
            raise ValueError(f"Unsupported M-Bus transport {transport!r}")
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("The M-Bus timeout must be positive and finite")

        self._transport = transport
        self._host = host
        self._port = port
        self._serial_path = serial_path
        self._baudrate = baudrate
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._serial: Serial | None = None

    async def read_meter(self, address: int) -> tuple[bytes, ...]:
        """Initialize the addressed link and return all class 2 response frames."""
        if type(address) is not int or not 0 <= address <= 250:
            raise ValueError("M-Bus primary address must be between 0 and 250")

        endpoint_key = (asyncio.get_running_loop(), self._endpoint)
        # Config entries for different primary addresses may use the same master.
        endpoint_lock = _ENDPOINT_LOCKS.get(endpoint_key)
        if endpoint_lock is None:
            endpoint_lock = asyncio.Lock()
            _ENDPOINT_LOCKS[endpoint_key] = endpoint_lock

        async with self._lock, endpoint_lock:
            try:
                await self._open()
                return await self._read_frames(address)
            except TimeoutError as err:
                raise MBusError("Timed out opening the M-Bus connection") from err
            except asyncio.IncompleteReadError as err:
                raise MBusError("M-Bus gateway closed before the reply was complete") from err
            except OSError as err:
                raise MBusError(f"M-Bus connection failed ({err})") from err
            finally:
                await self._disconnect()

    async def close(self) -> None:
        """Wait for any active read and release its connection."""
        async with self._lock:
            await self._disconnect()

    async def _open(self) -> None:
        if self._transport == "tcp":
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port, limit=2 * _MAX_FRAME_SIZE),
                timeout=self._timeout,
            )
            return

        try:
            serial = await _serial_io(import_module, "serial")
        except ImportError as err:
            raise MBusError("pySerial is required for a local M-Bus master") from err

        self._serial = serial.Serial(
            baudrate=self._baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_EVEN,
            stopbits=serial.STOPBITS_ONE,
            timeout=self._timeout,
            write_timeout=self._timeout,
        )
        self._serial.port = self._serial_path
        try:
            await _serial_io(self._serial.open)
            await _serial_io(self._serial.reset_input_buffer)
        except ValueError as err:
            raise MBusError(f"Invalid M-Bus serial settings ({err})") from err

    async def _disconnect(self) -> None:
        writer, self._writer = self._writer, None
        serial_port, self._serial = self._serial, None
        self._reader = None
        if writer is not None:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=self._timeout)
        if serial_port is not None:
            with suppress(OSError):
                await _serial_io(serial_port.close)

    async def _read_frames(self, address: int) -> tuple[bytes, ...]:
        await self._exchange(_short_frame(_SND_NKE, address), expect_ack=True)

        frames = []
        control = _REQ_UD2_FCB_SET
        for _ in range(_MAX_TELEGRAMS):
            frame = await self._exchange(_short_frame(control, address), expect_ack=False)
            frames.append(frame)
            try:
                if not has_more_records(frame):
                    return tuple(frames)
            except DecodeError as err:
                raise MBusError(f"Invalid M-Bus response ({err})") from err
            control ^= _FRAME_COUNT_BIT

        raise MBusError(f"M-Bus response exceeded {_MAX_TELEGRAMS} telegrams")

    async def _exchange(self, request: bytes, *, expect_ack: bool) -> bytes:
        try:
            if self._writer is not None:
                self._writer.write(request)
                await asyncio.wait_for(self._writer.drain(), timeout=self._timeout)
            else:
                assert self._serial is not None
                if await _serial_io(self._serial.write, request) != len(request):
                    raise MBusError("Could not send the complete M-Bus request")

            deadline = monotonic() + self._timeout
            start = await self._read_exactly(1, deadline)
            if start == _SHORT_START:
                # Some transparent masters echo the outgoing short frame.
                echo = start + await self._read_exactly(len(request) - 1, deadline)
                if echo != request:
                    raise MBusError("Unexpected short frame from the M-Bus master")
                start = await self._read_exactly(1, deadline)

            if expect_ack:
                if start != _ACK:
                    raise MBusError("Expected an M-Bus SND_NKE acknowledgment")
                return start
            if start != _LONG_START:
                raise MBusError("Expected a long M-Bus RSP_UD frame")

            header = await self._read_exactly(3, deadline)
            length, repeated_length, second_start = header
            if length < 3 or length != repeated_length or second_start != _LONG_START[0]:
                raise MBusError("Invalid M-Bus long frame header")

            # A long answer can still be on the wire after its header arrives.
            baudrate = self._baudrate if self._serial is not None else _MIN_WIRED_BAUDRATE
            deadline += (length + 2) * _SERIAL_BITS_PER_BYTE / baudrate
            body = await self._read_exactly(length + 2, deadline)
        except TimeoutError as err:
            reply = "SND_NKE acknowledgment" if expect_ack else "REQ_UD2 response"
            raise MBusError(f"Timed out waiting for the M-Bus {reply}") from err

        if body[-1] != _STOP or body[-2] != (sum(body[:-2]) & 0xFF):
            raise MBusError("Invalid M-Bus checksum or stop byte")
        if (body[0] & 0xCF) != 0x08:
            raise MBusError("Invalid control field in M-Bus RSP_UD frame")
        if body[1] != request[2]:
            raise MBusError(f"M-Bus response address {body[1]} differs from request {request[2]}")
        return start + header + body

    async def _read_exactly(self, size: int, deadline: float) -> bytes:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        if self._reader is not None:
            return await asyncio.wait_for(self._reader.readexactly(size), timeout=remaining)

        assert self._serial is not None
        serial_port = self._serial

        def read_serial() -> bytes:
            serial_port.timeout = remaining
            return serial_port.read(size)

        data = await _serial_io(read_serial)
        if len(data) != size:
            raise TimeoutError
        return data
