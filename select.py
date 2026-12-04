"""Select entities for AirTouch 3: zone control mode."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import AirTouch3Coordinator
from .entity import AirTouch3ZoneEntity

TEMPERATURE = "Temperature"
PERCENTAGE = "Percentage"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up selects for zones that have a temperature sensor."""
    coordinator: AirTouch3Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        AirTouch3ZoneControlSelect(coordinator, z.zone_number) for z in coordinator.data.zones
    )


class AirTouch3ZoneControlSelect(AirTouch3ZoneEntity, SelectEntity):
    """Whether a zone aims for a temperature or holds a fixed damper %."""

    _attr_name = "Control mode"
    _attr_options = [TEMPERATURE, PERCENTAGE]
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AirTouch3Coordinator, zone_number: int) -> None:
        super().__init__(coordinator, zone_number, "control_mode")
        if not coordinator.data.zones[zone_number].has_sensor:
            self._attr_entity_registry_enabled_default = False

    @property
    def available(self) -> bool:
        return super().available and self.zone.has_sensor

    @property
    def current_option(self) -> str:
        return TEMPERATURE if self.zone.temperature_control else PERCENTAGE

    @property
    def icon(self) -> str:
        return "mdi:thermometer" if self.zone.temperature_control else "mdi:fan"

    async def async_select_option(self, option: str) -> None:
        enabled = option == TEMPERATURE
        await self.coordinator.async_command(
            lambda: self.coordinator.client.set_zone_temperature_control(self.zone_number, enabled)
        )
