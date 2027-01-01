"""The spa itself, as a thermostat."""

from __future__ import annotations

from typing import Any, ClassVar

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SpaConfigEntry
from .balboa import HeatMode, TemperatureRange, TemperatureUnit
from .entity import BalboaEntity

#: The controller accepts these ranges; taken from the long-standing Ruby
#: implementation rather than guessed, and independent of the selected range.
LIMITS: dict[TemperatureUnit, tuple[float, float]] = {
    TemperatureUnit.CELSIUS: (10.0, 40.0),
    TemperatureUnit.FAHRENHEIT: (50.0, 106.0),
}

#: Rest is the spa's way of being off: it only heats during a filter cycle.
#: Ready-in-rest is a state the controller enters by itself and cannot be
#: selected, so it is reported but never offered.
HEAT_MODE_TO_HVAC: dict[HeatMode, HVACMode] = {
    HeatMode.READY: HVACMode.HEAT,
    HeatMode.REST: HVACMode.OFF,
    HeatMode.READY_IN_REST: HVACMode.AUTO,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SpaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([BalboaClimate(entry)])


class BalboaClimate(BalboaEntity, ClimateEntity):
    """Water temperature, heating mode and temperature range in one card."""

    _attr_name = None  # the device name alone reads better here
    _attr_hvac_modes: ClassVar[list[HVACMode]] = [HVACMode.HEAT, HVACMode.OFF]
    _attr_preset_modes: ClassVar[list[str]] = [
        item.name.lower() for item in TemperatureRange
    ]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, entry: SpaConfigEntry) -> None:
        super().__init__(entry, "spa")
        # This entity stands for the spa itself, so it carries the device name
        # rather than one of its own. That means no translation key at all --
        # a key with a null name is rejected by hassfest.
        self._attr_translation_key = None

    @property
    def native_temperature_unit(self) -> str:
        """Follow the controller, which can be switched between °C and °F."""
        if self._client.temperature_unit is TemperatureUnit.FAHRENHEIT:
            return UnitOfTemperature.FAHRENHEIT
        return UnitOfTemperature.CELSIUS

    @property
    def target_temperature_step(self) -> float:
        return self._client.temperature_step

    @property
    def min_temp(self) -> float:
        return LIMITS[self._client.temperature_unit][0]

    @property
    def max_temp(self) -> float:
        return LIMITS[self._client.temperature_unit][1]

    @property
    def native_current_temperature(self) -> float | None:
        """The same value as the water temperature sensor.

        Includes a recent reading kept while the controller reports none; the
        sensor's attributes say whether that is the case.
        """
        water = self.spa.water_temperature
        return water.value if water else None

    @property
    def native_target_temperature(self) -> float | None:
        """The confirmed value, or a still-in-flight write's requested value.

        Without this, the card would flash to the requested value on click
        (Home Assistant's own optimism) and then visibly fall back to the
        last confirmed value for up to `TOGGLE_CONFIRM_TIMEOUT` while the
        write is still working its way through -- see
        `SpaClient.pending_target_temperature`.
        """
        if (pending := self._client.pending_target_temperature) is not None:
            return pending
        return self.spa.status.target_temperature if self.spa.status else None

    temperature_unit = native_temperature_unit
    current_temperature = native_current_temperature
    target_temperature = native_target_temperature

    @property
    def hvac_mode(self) -> HVACMode | None:
        if self.spa.status is None:
            return None
        return HEAT_MODE_TO_HVAC.get(self.spa.status.heat_mode)

    @property
    def hvac_action(self) -> HVACAction | None:
        if self.spa.status is None:
            return None
        return HVACAction.HEATING if self.spa.status.heating else HVACAction.IDLE

    @property
    def preset_mode(self) -> str | None:
        if self.spa.status is None:
            return None
        return self.spa.status.temperature_range.name.lower()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self._client.set_target_temperature(float(temperature))

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        mode = HeatMode.READY if hvac_mode is HVACMode.HEAT else HeatMode.REST
        await self._client.set_heat_mode(mode)

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self._client.set_temperature_range(TemperatureRange[preset_mode.upper()])
