"""Data update coordinator for AirTouch 3."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AirTouch3Client, AirTouch3Error
from .const import DEFAULT_SCAN_INTERVAL
from .models import SystemState

LOGGER = logging.getLogger(__name__)


class AirTouch3Coordinator(DataUpdateCoordinator[SystemState]):
    """Polls the unit and runs commands against it."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AirTouch3Client,
        name: str,
        update_interval: timedelta | None = None,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            name=name,
            config_entry=config_entry,
            update_interval=update_interval or timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client

    async def _async_update_data(self) -> SystemState:
        """Fetch latest state from device."""
        try:
            return await self.client.refresh_state()
        except AirTouch3Error as err:
            raise UpdateFailed(str(err)) from err

    async def async_command(self, func: Callable[[], Awaitable[SystemState]]) -> None:
        """Run a client command and publish the verified state it returns."""
        try:
            state = await func()
        except AirTouch3Error as err:
            # Re-read so entities don't show a state we failed to reach.
            await self.async_request_refresh()
            raise HomeAssistantError(str(err)) from err
        self.async_set_updated_data(state)

    async def async_shutdown(self) -> None:
        """Close TCP connection on unload."""
        await super().async_shutdown()
        await self.client.disconnect()
