"""Kamstrup sensors created from the current telegram records."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MODELS
from .coordinator import MeterCoordinator


def _description(
    key: str,
    unit: str | None,
    device_class: SensorDeviceClass | None = None,
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT,
    category: EntityCategory | None = None,
) -> SensorEntityDescription:
    return SensorEntityDescription(
        key=key, translation_key=key, native_unit_of_measurement=unit,
        device_class=device_class, state_class=state_class, entity_category=category,
    )


_SENSORS = {
    item.key: item
    for item in (
        _description("cooling_energy", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING),
        _description("heating_energy", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING),
        _description("etc_energy_1", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING),
        _description("etc_energy_2", "kWh", SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING),
        _description("thermal_power", "kW", SensorDeviceClass.POWER),
        _description("volume", "m³", SensorDeviceClass.VOLUME, SensorStateClass.TOTAL_INCREASING),
        _description("volume_flow", "m³/h", SensorDeviceClass.VOLUME_FLOW_RATE),
        _description("flow_temperature", "°C", SensorDeviceClass.TEMPERATURE),
        _description("return_temperature", "°C", SensorDeviceClass.TEMPERATURE),
        _description("temperature_difference", "K", SensorDeviceClass.TEMPERATURE_DELTA),
        _description("operating_hours", "h", SensorDeviceClass.DURATION, SensorStateClass.TOTAL_INCREASING, EntityCategory.DIAGNOSTIC),
        _description("error_hours", "h", SensorDeviceClass.DURATION, SensorStateClass.TOTAL_INCREASING, EntityCategory.DIAGNOSTIC),
        _description("info_code", None, state_class=None, category=EntityCategory.DIAGNOSTIC),
        _description("pressure_1", "bar", SensorDeviceClass.PRESSURE),
        _description("pressure_2", "bar", SensorDeviceClass.PRESSURE),
        _description("volume_2", "m³", SensorDeviceClass.VOLUME, SensorStateClass.TOTAL_INCREASING),
        _description("volume_flow_2", "m³/h", SensorDeviceClass.VOLUME_FLOW_RATE),
        _description("temperature_3", "°C", SensorDeviceClass.TEMPERATURE),
        _description("temperature_4", "°C", SensorDeviceClass.TEMPERATURE),
    )
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Create one device per meter and add supported quantities as they appear."""
    for meter in entry.runtime_data.meters:
        _async_add_meter(hass, entry, meter, async_add_entities)


@callback
def _async_add_meter(
    hass: HomeAssistant,
    entry: ConfigEntry,
    meter: MeterCoordinator,
    add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    subentry_id = meter.subentry.subentry_id
    identifier = (DOMAIN, f"meter:{subentry_id}")
    info = dr.DeviceInfo(
        identifiers={identifier},
        manufacturer="Kamstrup",
        model=MODELS[meter.model],
        name=meter.subentry.title,
        via_device_id=meter.gateway_id,
    )
    registry = dr.async_get(hass)
    device = registry.async_get_or_create_from_info(
        config_entry_id=entry.entry_id, config_subentry_id=subentry_id, device_info=info
    )
    known = {"cooling_energy"}
    registered_serial = device.serial_number
    add_entities(
        [MeterDiagnostic(meter, info), MeterSensor(meter, info, _SENSORS["cooling_energy"])],
        config_subentry_id=subentry_id,
    )

    @callback
    def discover() -> None:
        nonlocal registered_serial
        sample = meter.data
        if sample is None or not meter.last_update_success:
            return
        serial = sample.reading.serial_number
        if serial is not None and serial != registered_serial:
            registry.async_update_device(device.id, serial_number=serial)
            registered_serial = serial
        new_keys = (_SENSORS.keys() & sample.reading.values.keys()) - known
        if new_keys:
            known.update(new_keys)
            add_entities(
                [MeterSensor(meter, info, _SENSORS[key]) for key in sorted(new_keys)],
                config_subentry_id=subentry_id,
            )

    entry.async_on_unload(meter.async_add_listener(discover))
    discover()


class MeterSensor(CoordinatorEntity[MeterCoordinator], SensorEntity):
    """Expose a single measured quantity with a stable registry identifier."""

    _attr_has_entity_name = True

    def __init__(
        self, meter: MeterCoordinator, info: dr.DeviceInfo, description: SensorEntityDescription
    ) -> None:
        super().__init__(meter)
        self.entity_description = description
        self._attr_device_info = info
        self._attr_unique_id = f"{meter.subentry.subentry_id}:{description.key}"
        self._last_state = self.available, self.native_value

    @property
    def native_value(self) -> float | int | None:
        sample = self.coordinator.data
        if sample is not None and self.coordinator.last_update_success:
            return sample.reading.values.get(self.entity_description.key)
        return None

    @property
    def available(self) -> bool:
        return self.native_value is not None

    @callback
    def _handle_coordinator_update(self) -> None:
        latest = self.available, self.native_value
        if latest != self._last_state:
            self._last_state = latest
            self.async_write_ha_state()


class MeterDiagnostic(CoordinatorEntity[MeterCoordinator], SensorEntity):
    """Report the outcome and freshness of a meter poll."""

    _attr_has_entity_name = True
    _attr_translation_key = "poll_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, meter: MeterCoordinator, info: dr.DeviceInfo) -> None:
        super().__init__(meter)
        self._attr_device_info = info
        self._attr_unique_id = f"{meter.subentry.subentry_id}:poll_status"

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> str:
        return self.coordinator.poll_status

    @property
    def extra_state_attributes(self) -> dict:
        meter = self.coordinator
        last = meter.last_sample
        attributes = {
            "primary_address": meter.address,
            "multiplier": meter.multiplier,
            "multiplier_target": meter.multiplier_target,
            "meter_online": meter.poll_status == "ok",
            "last_successful_read": last.captured_at.isoformat() if last else None,
            "mbus_id": last.reading.mbus_id if last else meter.expected_id,
            "mbus_medium": last.reading.medium if last else None,
            "mbus_status": last.reading.status if last else None,
            "serial_number": last.reading.serial_number if last else None,
            "cooling_reported": (
                "cooling_energy" in last.reading.values
                if last and meter.poll_status == "ok"
                else None
            ),
        }
        if last and last.reading.register_format is not None:
            attributes["etc_ii_register_format"] = last.reading.register_format
        if error := meter.etc_ii_address_error:
            attributes["etc_ii_error"] = error.error_code
            attributes["etc_ii_address_words"] = error.address_words
        return attributes
