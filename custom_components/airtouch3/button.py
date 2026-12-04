"""Button entities for AirTouch 3: sync the unit's clock."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .client import AirTouch3Error
from .const import DOMAIN
from .coordinator import AirTouch3Coordinator
from .entity import AirTouch3Entity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up buttons."""
    coordinator: AirTouch3Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([AirTouch3SyncTimeButton(coordinator)])


class AirTouch3SyncTimeButton(AirTouch3Entity, ButtonEntity):
    """Push Home Assistant's local time to the AirTouch 3 (its programs use it)."""

    _attr_name = "Sync time"
    _attr_icon = "mdi:clock-check-outline"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: AirTouch3Coordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.device_id}_sync_time"
        self._attr_device_info = self.main_device_info()

    async def async_press(self) -> None:
        try:
            await self.coordinator.client.sync_time(dt_util.now())
        except AirTouch3Error as err:
            raise HomeAssistantError(str(err)) from err
