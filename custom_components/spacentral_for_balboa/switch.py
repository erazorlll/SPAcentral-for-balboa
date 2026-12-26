"""Auxiliary outputs, the mister, HOLD and the second filter cycle.

Pumps and the blower are fans, not switches -- see fan.py.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SpaConfigEntry
from .balboa import MAX_AUX, ToggleItem
from .const import DOMAIN
from .entity import BalboaEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SpaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    state = entry.runtime_data.state
    entities: list[BalboaEntity] = [
        BalboaAux(entry, index) for index in range(MAX_AUX) if state.has_aux(index)
    ]
    if state.has_mister:
        entities.append(BalboaMister(entry))
    # Always added: see the note in time.py -- the filter cycle frame can be
    # lost, and platform setup does not run again.
    entities.append(BalboaFilterCycle2(entry))
    entities.append(BalboaHold(entry))
    async_add_entities(entities)


class BalboaAux(BalboaEntity, SwitchEntity):
    """An auxiliary output."""

    def __init__(self, entry: SpaConfigEntry, index: int) -> None:
        super().__init__(entry, f"aux_{index + 1}")
        self._index = index

    @property
    def is_on(self) -> bool:
        """The requested state while a switch is in flight; see `BalboaLight.is_on`."""
        pending = self._client.pending_on(ToggleItem.aux(self._index))
        if pending is not None:
            return pending
        return self.spa.is_aux_on(self._index)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._client.set_aux(self._index, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._client.set_aux(self._index, False)


class BalboaMister(BalboaEntity, SwitchEntity):
    """The mister."""

    def __init__(self, entry: SpaConfigEntry) -> None:
        super().__init__(entry, "mister")

    @property
    def is_on(self) -> bool:
        """The requested state while a switch is in flight; see `BalboaLight.is_on`."""
        pending = self._client.pending_on(ToggleItem.MISTER)
        if pending is not None:
            return pending
        return bool(self.spa.status and self.spa.status.mister)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._client.set_mister(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._client.set_mister(False)


class BalboaHold(BalboaEntity, SwitchEntity):
    """HOLD: stops the pumps for maintenance, such as changing the filter."""

    def __init__(self, entry: SpaConfigEntry) -> None:
        super().__init__(entry, "hold_mode")

    @property
    def available(self) -> bool:
        status = self.spa.status
        return super().available and status is not None and status.hold_switchable

    @property
    def is_on(self) -> bool:
        """The requested state while a switch is in flight; see `BalboaLight.is_on`."""
        pending = self._client.pending_on(ToggleItem.HOLD)
        if pending is not None:
            return pending
        return bool(self.spa.status and self.spa.status.hold)

    async def _set(self, on: bool) -> None:
        try:
            await self._client.set_hold(on)
        except ValueError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="hold_not_switchable"
            ) from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class BalboaFilterCycle2(BalboaEntity, SwitchEntity):
    """Whether the second filter cycle runs at all.

    Stored in the high bit of that cycle's start hour, so switching it means
    writing the whole filter cycle block back.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: SpaConfigEntry) -> None:
        super().__init__(entry, "filter_cycle_2_enabled")

    @property
    def is_on(self) -> bool:
        cycles = self.spa.filter_cycles
        return bool(cycles and cycles.cycle_2_enabled)

    async def _set(self, enabled: bool) -> None:
        cycles = self.spa.filter_cycles
        if cycles is None or cycles.cycle_2_enabled == enabled:
            return
        await self._client.set_filter_cycles(replace(cycles, cycle_2_enabled=enabled))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
