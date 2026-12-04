"""Climate entities for AirTouch 3: one for the AC, one per zone."""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TEMPERATURE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MAX_TEMP, MIN_TEMP, TEMP_STEP
from .coordinator import AirTouch3Coordinator
from .entity import AirTouch3AcEntity, AirTouch3ZoneEntity, present_ac_numbers, zone_temperature
from .models import AcMode, FanSpeed

AC_TO_HA = {
    AcMode.AUTO: HVACMode.HEAT_COOL,
    AcMode.HEAT: HVACMode.HEAT,
    AcMode.COOL: HVACMode.COOL,
    AcMode.DRY: HVACMode.DRY,
    AcMode.FAN: HVACMode.FAN_ONLY,
}
HA_TO_AC = {v: k for k, v in AC_TO_HA.items()}

ACTION_FOR_MODE = {
    AcMode.AUTO: HVACAction.IDLE,
    AcMode.HEAT: HVACAction.HEATING,
    AcMode.COOL: HVACAction.COOLING,
    AcMode.DRY: HVACAction.DRYING,
    AcMode.FAN: HVACAction.FAN,
}

FAN_TO_HA = {
    FanSpeed.AUTO: "auto",
    FanSpeed.QUIET: "quiet",
    FanSpeed.LOW: "low",
    FanSpeed.MEDIUM: "medium",
    FanSpeed.HIGH: "high",
    FanSpeed.POWERFUL: "powerful",
}
HA_TO_FAN = {v: k for k, v in FAN_TO_HA.items()}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up climate entities."""
    coordinator: AirTouch3Coordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data
    entities: list[ClimateEntity] = [
        AirTouch3AcClimate(coordinator, n) for n in present_ac_numbers(data)
    ]
    entities += [AirTouch3ZoneClimate(coordinator, z.zone_number) for z in data.zones]
    async_add_entities(entities)


class AirTouch3AcClimate(AirTouch3AcEntity, ClimateEntity):
    """The ducted AC unit: power, mode, fan speed and setpoint."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = TEMP_STEP
    _attr_min_temp = MIN_TEMP
    _attr_max_temp = MAX_TEMP
    _attr_hvac_modes = [HVACMode.OFF, *AC_TO_HA.values()]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: AirTouch3Coordinator, ac_number: int) -> None:
        super().__init__(coordinator, ac_number, "climate")
        name = coordinator.data.ac_units[ac_number].name
        # Use the unit's own name if it has one, otherwise "Air conditioner"/"AC 2".
        if name and not name.startswith("AC "):
            self._attr_name = name.title()
        elif ac_number:
            self._attr_name = f"AC {ac_number + 1}"
        else:
            self._attr_name = "Air conditioner"

    @property
    def hvac_mode(self) -> HVACMode:
        if not self.ac.power_on:
            return HVACMode.OFF
        return AC_TO_HA.get(self.ac.mode, HVACMode.HEAT_COOL)

    @property
    def hvac_action(self) -> HVACAction:
        if not self.ac.power_on:
            return HVACAction.OFF
        return ACTION_FOR_MODE.get(self.ac.mode, HVACAction.IDLE)

    @property
    def native_current_temperature(self) -> float | None:
        return float(self.ac.room_temp)

    @property
    def native_target_temperature(self) -> float | None:
        return float(self.ac.setpoint) if self.ac.setpoint else None

    @property
    def fan_modes(self) -> list[str]:
        return [FAN_TO_HA[s] for s in self.ac.supported_fan_speeds]

    @property
    def fan_mode(self) -> str | None:
        return FAN_TO_HA.get(self.ac.fan_speed)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"error": self.ac.has_error, "error_code": self.ac.error_code}

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        client = self.coordinator.client
        if hvac_mode == HVACMode.OFF:
            await self.coordinator.async_command(lambda: client.set_ac_power(self.ac_number, False))
            return
        mode = HA_TO_AC[hvac_mode]
        await self.coordinator.async_command(lambda: client.set_ac_mode(self.ac_number, mode))
        await self.coordinator.async_command(lambda: client.set_ac_power(self.ac_number, True))

    async def async_turn_on(self) -> None:
        await self.coordinator.async_command(
            lambda: self.coordinator.client.set_ac_power(self.ac_number, True)
        )

    async def async_turn_off(self) -> None:
        await self.coordinator.async_command(
            lambda: self.coordinator.client.set_ac_power(self.ac_number, False)
        )

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        speed = HA_TO_FAN[fan_mode]
        await self.coordinator.async_command(
            lambda: self.coordinator.client.set_ac_fan_speed(self.ac_number, speed)
        )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            await self.async_set_hvac_mode(mode)
        if (temp := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self.coordinator.async_command(
                lambda: self.coordinator.client.set_ac_setpoint(self.ac_number, round(temp))
            )


class AirTouch3ZoneClimate(AirTouch3ZoneEntity, ClimateEntity):
    """A zone: on/off, current temperature and target temperature.

    The zone's mode follows the AC (zones can't have their own heat/cool mode),
    so when the zone is on it shows the AC's current mode.
    """

    _attr_name = None  # entity takes the zone (device) name, e.g. climate.family
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = TEMP_STEP
    _attr_min_temp = MIN_TEMP
    _attr_max_temp = MAX_TEMP

    def __init__(self, coordinator: AirTouch3Coordinator, zone_number: int) -> None:
        super().__init__(coordinator, zone_number, "climate")

    @property
    def _ac_mode(self) -> HVACMode:
        ac = self.coordinator.data.ac_units[0]
        return AC_TO_HA.get(ac.mode, HVACMode.HEAT_COOL)

    @property
    def hvac_modes(self) -> list[HVACMode]:
        return [HVACMode.OFF, self._ac_mode]

    @property
    def hvac_mode(self) -> HVACMode:
        return self._ac_mode if self.zone.is_on else HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction:
        ac = self.coordinator.data.ac_units[0]
        if not self.zone.is_on or not ac.power_on:
            return HVACAction.OFF
        if self.zone.damper_percent == 0:
            return HVACAction.IDLE
        return ACTION_FOR_MODE.get(ac.mode, HVACAction.FAN)

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        if self.zone.has_sensor:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def native_current_temperature(self) -> float | None:
        temp, _, _ = zone_temperature(self.coordinator.data, self.zone_number)
        return float(temp) if temp is not None else None

    @property
    def native_target_temperature(self) -> float | None:
        zone = self.zone
        if zone.has_sensor and zone.temperature_control and zone.setpoint is not None:
            return float(zone.setpoint)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        zone = self.zone
        _, source, low_battery = zone_temperature(self.coordinator.data, self.zone_number)
        return {
            "control_mode": "temperature" if zone.temperature_control else "percentage",
            "damper_percent": zone.damper_percent,
            "spill": zone.is_spill,
            "temperature_source": source,
            "sensor_low_battery": low_battery,
        }

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        on = hvac_mode != HVACMode.OFF
        await self.coordinator.async_command(
            lambda: self.coordinator.client.set_zone_power(self.zone_number, on)
        )

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(self._ac_mode)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            await self.async_set_hvac_mode(mode)
        if (temp := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self.coordinator.async_command(
                lambda: self.coordinator.client.set_zone_setpoint(self.zone_number, round(temp))
            )
