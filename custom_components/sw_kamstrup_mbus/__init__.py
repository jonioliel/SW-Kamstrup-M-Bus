"""SW Kamstrup M-Bus integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Register the gateway and load its configured meter entities."""
    from homeassistant.const import Platform
    from homeassistant.core import callback
    from homeassistant.helpers.event import async_call_later

    from .coordinator import GatewayRuntime

    runtime = entry.runtime_data = GatewayRuntime(hass, entry)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    except Exception:
        await runtime.stop()
        raise

    cancel_reload = None

    @callback
    def reload_entry(_now) -> None:
        nonlocal cancel_reload
        cancel_reload = None
        hass.config_entries.async_schedule_reload(entry.entry_id)

    async def entry_updated(_hass: HomeAssistant, _entry: ConfigEntry) -> None:
        nonlocal cancel_reload
        if cancel_reload is None:
            cancel_reload = async_call_later(hass, 0, reload_entry)

    @callback
    def cancel_reload_on_unload() -> None:
        if cancel_reload is not None:
            cancel_reload()

    entry.async_on_unload(entry.add_update_listener(entry_updated))
    entry.async_on_unload(cancel_reload_on_unload)
    runtime.start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the meter entities and close the master link."""
    from homeassistant.const import Platform

    if not await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR]):
        return False
    await entry.runtime_data.stop()
    return True
