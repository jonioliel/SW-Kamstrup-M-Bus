"""Exercise the M-Bus master against scripted local transports."""

import asyncio
from contextlib import asynccontextmanager
import sys
from threading import get_ident
from types import SimpleNamespace

import pytest

from custom_components.sw_kamstrup_mbus.mbus import (
    MBusConnection,
    MBusError,
)


_RESET = bytes.fromhex("10 40 07 47 16")
_FIRST = bytes.fromhex("10 7b 07 82 16")
_NEXT = bytes.fromhex("10 5b 07 62 16")
_ACK = b"\xe5"
_APPLICATION_HEADER = bytes.fromhex("78 56 34 12 2d 2c 04 04 01 00 00 00")


def _response(records, *, address=7, control=0x08):
    body = bytes((control, address, 0x72)) + _APPLICATION_HEADER + records
    return (
        bytes((0x68, len(body), len(body), 0x68))
        + body
        + bytes((sum(body) & 0xFF, 0x16))
    )


@asynccontextmanager
async def _gateway(exchange):
    tasks = []

    async def handle(reader, writer):
        try:
            await exchange(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    def connected(reader, writer):
        tasks.append(asyncio.create_task(handle(reader, writer)))

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    try:
        async with server:
            yield server.sockets[0].getsockname()[1]
    finally:
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)


async def _fragmented_reply(reader, writer, request, response):
    assert await reader.readexactly(len(request)) == request
    for start in range(0, len(response), 3):
        writer.write(response[start : start + 3])
        await writer.drain()
        await asyncio.sleep(0)


def test_tcp_reads_fragmented_pages_and_toggles_fcb_after_acknowledgment():
    pages = (
        _response(b"\x01\x00\x15\x1f", control=0x28),
        _response(b"\x01\x00\x16\x1f"),
        _response(b"\x2f" * 237 + b"\x01\x00\x1f"),
    )

    async def exchange(reader, writer):
        await _fragmented_reply(reader, writer, _RESET, _RESET + _ACK)
        await _fragmented_reply(reader, writer, _FIRST, pages[0])
        await _fragmented_reply(reader, writer, _NEXT, _NEXT + pages[1])
        await _fragmented_reply(reader, writer, _FIRST, pages[2])
        assert await reader.read() == b""

    async def run():
        async with _gateway(exchange) as port:
            connection = MBusConnection("tcp", host="127.0.0.1", port=port)
            assert await connection.read_meter(7) == pages
            await connection.close()

    asyncio.run(run())


_VALID_RESPONSE = _response(b"\x01\x00\x11")


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (_ACK, "Expected a long"),
        (b"\x68\x05\x06\x68", "frame header"),
        (_VALID_RESPONSE[:-2] + b"\x00\x16", "checksum"),
        (_VALID_RESPONSE[:-1] + b"\x00", "stop byte"),
        (_response(b"", control=0x53), "control field"),
        (_response(b"", address=50), "address 50"),
        (_VALID_RESPONSE[:-1], "closed before the reply was complete"),
    ],
)
def test_tcp_rejects_invalid_frames_and_reconnects_on_the_next_read(reply, message):
    attempts = 0

    async def exchange(reader, writer):
        nonlocal attempts
        attempts += 1
        await _fragmented_reply(reader, writer, _RESET, _ACK)
        response = reply if attempts == 1 else _VALID_RESPONSE
        await _fragmented_reply(reader, writer, _FIRST, response)

    async def run():
        async with _gateway(exchange) as port:
            connection = MBusConnection("tcp", "127.0.0.1", port)
            with pytest.raises(MBusError, match=message):
                await connection.read_meter(7)
            assert await connection.read_meter(7) == (_VALID_RESPONSE,)
            assert attempts == 2

    asyncio.run(run())


def test_tcp_times_out_when_an_acknowledgment_never_arrives():
    async def exchange(reader, writer):
        assert await reader.readexactly(len(_RESET)) == _RESET
        assert await reader.read() == b""

    async def run():
        async with _gateway(exchange) as port:
            connection = MBusConnection("tcp", "127.0.0.1", port, timeout=0.1)
            with pytest.raises(MBusError, match="Timed out.*SND_NKE acknowledgment"):
                await connection.read_meter(7)

    asyncio.run(run())


def test_tcp_bounds_incomplete_multi_telegram_read():
    response = _response(b"\x1f")

    async def exchange(reader, writer):
        await _fragmented_reply(reader, writer, _RESET, _ACK)
        for page in range(64):
            request = _NEXT if page % 2 else _FIRST
            await _fragmented_reply(reader, writer, request, response)
        assert await reader.read() == b""

    async def run():
        async with _gateway(exchange) as port:
            connection = MBusConnection("tcp", "127.0.0.1", port)
            with pytest.raises(MBusError, match="exceeded 64 telegrams"):
                await connection.read_meter(7)

    asyncio.run(run())


def test_tcp_serializes_reads_to_the_same_gateway_across_connections():
    async def run():
        first_started = asyncio.Event()
        allow_first_reply = asyncio.Event()
        second_started = asyncio.Event()
        second_response = _response(b"\x01\x00\x17", address=0)

        async def exchange(reader, writer):
            reset = await reader.readexactly(5)
            if reset == _RESET:
                first_started.set()
                await allow_first_reply.wait()
                request = _FIRST
                response = _VALID_RESPONSE
            else:
                assert reset == bytes.fromhex("10 40 00 40 16")
                second_started.set()
                request = bytes.fromhex("10 7b 00 7b 16")
                response = second_response
            writer.write(_ACK)
            await writer.drain()
            await _fragmented_reply(reader, writer, request, response)

        async with _gateway(exchange) as port:
            first = MBusConnection("tcp", "127.0.0.1", port)
            second = MBusConnection("tcp", "127.0.0.1", port)
            async with asyncio.TaskGroup() as tasks:
                first_read = tasks.create_task(first.read_meter(7))
                await asyncio.wait_for(first_started.wait(), timeout=1)
                second_read = tasks.create_task(second.read_meter(0))
                try:
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(second_started.wait(), timeout=0.05)
                finally:
                    allow_first_reply.set()
            assert first_read.result() == (_VALID_RESPONSE,)
            assert second_read.result() == (second_response,)

    asyncio.run(run())


def test_serial_uses_8e1_and_closes_the_local_master(monkeypatch):
    main_thread = get_ident()
    instances = []

    class ScriptedSerial:
        def __init__(self, **settings):
            self.settings = settings
            self.requests = []
            self.input = bytearray()
            self.closed = False
            instances.append(self)

        def open(self):
            assert get_ident() != main_thread
            assert self.port == "COM7"
            self.input += b"\x00"

        def reset_input_buffer(self):
            assert get_ident() != main_thread
            self.input.clear()

        def write(self, request):
            assert get_ident() != main_thread
            self.requests.append(request)
            if request == bytes.fromhex("10 40 fa 3a 16"):
                self.input += _ACK
            elif request == bytes.fromhex("10 7b fa 75 16"):
                self.input += _response(b"\x01\x00\x12", address=250)
            return len(request)

        def read(self, size):
            assert get_ident() != main_thread
            data = bytes(self.input[:size])
            del self.input[:size]
            return data

        def close(self):
            assert get_ident() != main_thread
            self.closed = True

    monkeypatch.setitem(
        sys.modules,
        "serial",
        SimpleNamespace(
            Serial=ScriptedSerial, EIGHTBITS=8, PARITY_EVEN="E", STOPBITS_ONE=1,
        ),
    )

    async def run():
        connection = MBusConnection("serial", serial_path="COM7", baudrate=300)
        with pytest.raises(ValueError, match="between 0 and 250"):
            await connection.read_meter(254)
        assert not instances
        response = _response(b"\x01\x00\x12", address=250)
        assert await connection.read_meter(250) == (response,)
        assert instances[0].settings == {
            "baudrate": 300,
            "bytesize": 8,
            "parity": "E",
            "stopbits": 1,
            "timeout": 4.0,
            "write_timeout": 4.0,
        }
        assert instances[0].requests == [
            bytes.fromhex("10 40 fa 3a 16"),
            bytes.fromhex("10 7b fa 75 16"),
        ]
        assert instances[0].closed
        await connection.close()

    asyncio.run(run())
