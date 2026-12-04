"""Shared entity helpers for AirTouch 3."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import AirTouch3Coordinator
from .models import AcState, SystemState, ZoneState


def present_ac_numbers(state: SystemState) -> list[int]:
    """AC units that actually exist: AC 2 only on dual-ducted systems."""
    return [0, 1] if state.is_dual_ducted else [0]


def zone_temperature(state: SystemState, zone_number: int) -> tuple[int | None, str | None, bool]:
    """Return (temperature, source, low_battery) for a zone.

    Same priority as the AirTouch app: touchpad, then wireless sensor 1, then 2.
    """
    for touchpad in state.touchpads:
        if touchpad.assigned_zone == zone_number and touchpad.temperature:
            return touchpad.temperature, f"touchpad{touchpad.touchpad_number}", False

    if not state.zones[zone_number].has_sensor:
        return None, None, False

    for slot in (zone_number * 2, zone_number * 2 + 1):
        if slot < len(state.sensors) and state.sensors[slot].temperature > 0:
            sensor = state.sensors[slot]
            return sensor.temperature, f"wireless_{slot + 1}", sensor.low_battery

    return None, None, False


class AirTouch3Entity(CoordinatorEntity[AirTouch3Coordinator]):
    """Base entity."""

    _attr_has_entity_name = True

    @property
    def state_data(self) -> SystemState:
        return self.coordinator.data

    def main_device_info(self) -> DeviceInfo:
        data = self.coordinator.data
        return DeviceInfo(
            identifiers={(DOMAIN, data.device_id)},
            name=f"AirTouch 3 {data.system_name}".strip(),
            manufacturer="Polyaire",
            model="AirTouch 3",
        )


class AirTouch3AcEntity(AirTouch3Entity):
    """Entity belonging to an AC unit (lives on the main device)."""

    def __init__(self, coordinator: AirTouch3Coordinator, ac_number: int, key: str) -> None:
        super().__init__(coordinator)
        self.ac_number = ac_number
        self._attr_unique_id = f"{coordinator.data.device_id}_ac_{ac_number}_{key}"
        self._attr_device_info = self.main_device_info()

    @property
    def ac(self) -> AcState:
        return self.coordinator.data.ac_units[self.ac_number]


class AirTouch3ZoneEntity(AirTouch3Entity):
    """Entity belonging to a zone (one sub-device per zone)."""

    def __init__(self, coordinator: AirTouch3Coordinator, zone_number: int, key: str) -> None:
        super().__init__(coordinator)
        self.zone_number = zone_number
        data = coordinator.data
        self._attr_unique_id = f"{data.device_id}_zone_{zone_number}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{data.device_id}_zone_{zone_number}")},
            name=data.zones[zone_number].name.title(),
            manufacturer="Polyaire",
            model="AirTouch 3 Zone",
            via_device=(DOMAIN, data.device_id),
        )

    @property
    def zone(self) -> ZoneState:
        return self.coordinator.data.zones[self.zone_number]

    @property
    def available(self) -> bool:
        return super().available and self.zone_number < len(self.coordinator.data.zones)
