"""Sensor entities for AirTouch 3 (kept for history graphs and automations)."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_INCLUDE_SENSORS, DEFAULT_INCLUDE_SENSORS, DOMAIN
from .coordinator import AirTouch3Coordinator
from .entity import AirTouch3AcEntity, AirTouch3ZoneEntity, present_ac_numbers, zone_temperature


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up sensors."""
    if not entry.options.get(CONF_INCLUDE_SENSORS, DEFAULT_INCLUDE_SENSORS):
        return
    coordinator: AirTouch3Coordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data
    entities: list[SensorEntity] = [
        AirTouch3AcTemperatureSensor(coordinator, n) for n in present_ac_numbers(data)
    ]
    for zone in data.zones:
        entities.append(AirTouch3ZoneTemperatureSensor(coordinator, zone.zone_number))
        entities.append(AirTouch3DamperSensor(coordinator, zone.zone_number))
    async_add_entities(entities)


class AirTouch3AcTemperatureSensor(AirTouch3AcEntity, SensorEntity):
    """Return-air temperature reported by the AC."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AirTouch3Coordinator, ac_number: int) -> None:
        super().__init__(coordinator, ac_number, "temperature")
        self._attr_name = "AC temperature" if ac_number == 0 else f"AC {ac_number + 1} temperature"

    @property
    def native_value(self) -> float | None:
        return float(self.ac.room_temp)


class AirTouch3ZoneTemperatureSensor(AirTouch3ZoneEntity, SensorEntity):
    """Zone temperature (touchpad or wireless sensor)."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_name = "Temperature"

    def __init__(self, coordinator: AirTouch3Coordinator, zone_number: int) -> None:
        super().__init__(coordinator, zone_number, "temperature")

    @property
    def native_value(self) -> float | None:
        temp, _, _ = zone_temperature(self.coordinator.data, self.zone_number)
        return float(temp) if temp is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        _, source, low_battery = zone_temperature(self.coordinator.data, self.zone_number)
        return {"source": source, "low_battery": low_battery}


class AirTouch3DamperSensor(AirTouch3ZoneEntity, SensorEntity):
    """Current damper opening."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_name = "Damper"
    _attr_icon = "mdi:valve"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AirTouch3Coordinator, zone_number: int) -> None:
        super().__init__(coordinator, zone_number, "damper")

    @property
    def native_value(self) -> float | None:
        return float(self.zone.damper_percent)
