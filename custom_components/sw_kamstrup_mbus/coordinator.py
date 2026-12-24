"""Run one serialised poll queue per wired M-Bus master."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    DEFAULT_MULTIPLIER,
    DEFAULT_MULTIPLIER_TARGET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MODELS,
    SUBENTRY_METER,
    TRANSPORT_ETC_II,
)
from .decoder import DecodeError, MeterReading, decode_meter
from .etc_ii import EtcIIAddressError, async_read_etc_ii, get_etc_ii_unit
from .mbus import MBusConnection, MBusError

if TYPE_CHECKING:
    from modbus_connection import ModbusUnit


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MeterSample:
    """One successfully decoded set of current measurements."""

    reading: MeterReading
    captured_at: datetime


class MeterCoordinator(DataUpdateCoordinator[MeterSample]):
    """Publish data for one configured primary address."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        subentry: ConfigSubentry,
        connection: MBusConnection | None,
        gateway_id: str,
        wake,
        *,
        etc_ii_unit: ModbusUnit | None = None,
    ) -> None:
        super().__init__(
            hass, _LOGGER, name=f"{entry.title} / {subentry.title}",
            config_entry=entry, always_update=False,
        )
        self.subentry = subentry
        self.connection = connection
        self.etc_ii_unit = etc_ii_unit
        self.gateway_settings = entry.data
        self.gateway_id = gateway_id
        self._wake_gateway = wake
        self.address = subentry.data["address"]
        self.model = subentry.data["model"]
        self.multiplier = subentry.data.get("multiplier", DEFAULT_MULTIPLIER)
        self.multiplier_target = subentry.data.get("multiplier_target", DEFAULT_MULTIPLIER_TARGET)
        self.expected_id = subentry.data.get("mbus_id")
        self.last_sample: MeterSample | None = None
        self.poll_status = "waiting"
        self.etc_ii_address_error: EtcIIAddressError | None = None
        self.next_due = 0.0
        self.failures = 0

    async def async_request_refresh(self) -> None:
        """Queue an explicitly requested refresh on the same master."""
        self.next_due = min(self.next_due, self.hass.loop.time())
        self._wake_gateway()

    async def async_poll(self, interval: int) -> None:
        """Read one address and update the meter independently of others."""
        status = "ok"
        error = None
        try:
            if self.connection is None:
                reading = await async_read_etc_ii(
                    self.hass, self.gateway_settings, address=self.address,
                    expected_model=self.model, expected_mbus_id=self.expected_id,
                    unit=self.etc_ii_unit,
                )
            else:
                frames = await self.connection.read_meter(self.address)
                reading = decode_meter(
                    frames, expected_model=self.model, expected_mbus_id=self.expected_id
                )
            reading = reading.with_multiplier(
                self.multiplier,
                self.multiplier_target,
                cooling_register=self.gateway_settings.get("cooling_register"),
            )
        except MBusError as err:
            status, error = "communication_error", err
        except DecodeError as err:
            status, error = "telegram_error", err
        except Exception as err:
            # An unexpected failure on one address must not end the poll queue.
            status, error = "telegram_error", err
            _LOGGER.exception("Unexpected error polling M-Bus address %s", self.address)

        now = self.hass.loop.time()
        self.etc_ii_address_error = error if isinstance(error, EtcIIAddressError) else None
        if error is not None:
            self.failures += 1
            self.next_due = now + min(interval * 2 ** min(self.failures - 1, 3), 3600)
            if status != self.poll_status:
                _LOGGER.warning("M-Bus meter %s: %s", self.name, error)
            self.poll_status = status
            self.last_update_success = False
            self.async_update_listeners()
            return

        self.failures = 0
        self.next_due = now + interval
        self.expected_id = reading.mbus_id
        self.poll_status = status
        self.last_sample = MeterSample(reading, datetime.now(UTC))
        self.async_set_updated_data(self.last_sample)


class GatewayRuntime:
    """Own the master link, a single polling task and the configured meters."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        data = entry.data
        self.interval = data.get("scan_interval", DEFAULT_SCAN_INTERVAL)
        is_etc_ii = data["transport"] == TRANSPORT_ETC_II
        etc_ii_unit = None
        self.connection = None
        if is_etc_ii:
            etc_ii_unit = get_etc_ii_unit(hass, entry)
        else:
            self.connection = MBusConnection(
                transport=data["transport"], host=data.get("host"), port=data.get("port"),
                serial_path=data.get("serial_path"), baudrate=data.get("baudrate", 2400),
            )
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        gateway = dr.async_get(hass).async_get_or_create_from_info(
            config_entry_id=entry.entry_id,
            device_info=dr.DeviceInfo(
                identifiers={(DOMAIN, f"gateway:{entry.entry_id}")},
                name=entry.title,
                model="SATEC ETC II" if is_etc_ii else "Wired M-Bus master",
            ),
        )
        self.meters = [
            MeterCoordinator(
                hass, entry, subentry, self.connection, gateway.id, self._wake.set,
                etc_ii_unit=etc_ii_unit,
            )
            for subentry in entry.get_subentries_of_type(SUBENTRY_METER)
            if subentry.data.get("model") in MODELS
        ]

    @callback
    def start(self) -> None:
        """Start one task after sensor registration."""
        if not self.meters or self._task is not None:
            return
        now = self.hass.loop.time()
        for index, meter in enumerate(self.meters):
            meter.next_due = now + index * 0.25
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_poll(), "Kamstrup M-Bus polling"
        )

    async def stop(self) -> None:
        """Cancel the queue before closing its only transport."""
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self.connection is not None:
            await self.connection.close()

    async def _async_poll(self) -> None:
        """Run due meters in sequence; start the next interval at completion."""
        while True:
            meter = min(self.meters, key=lambda item: item.next_due)
            if meter.next_due <= self.hass.loop.time():
                await meter.async_poll(self.interval)
                if self.entry.pref_disable_polling:
                    meter.next_due = float("inf")
                continue
            self._wake.clear()
            with suppress(TimeoutError):
                async with asyncio.timeout_at(
                    meter.next_due if meter.next_due != float("inf") else None
                ):
                    await self._wake.wait()
