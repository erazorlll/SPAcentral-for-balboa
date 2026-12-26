"""One-time actions: sync the clock, clear a reminder."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SpaConfigEntry, sync_clock
from .const import DOMAIN
from .entity import BalboaEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SpaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([BalboaSyncClockButton(entry), BalboaClearReminderButton(entry)])


class BalboaSyncClockButton(BalboaEntity, ButtonEntity):
    """Push Home Assistant's current time to the spa right now.

    Independent of the `sync_time` option, which only controls the hourly
    background sync -- this is a distinct, user-initiated action.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: SpaConfigEntry) -> None:
        super().__init__(entry, "sync_clock")

    async def async_press(self) -> None:
        await sync_clock(self._client)


class BalboaClearReminderButton(BalboaEntity, ButtonEntity):
    """Acknowledge the maintenance reminder the spa is showing.

    Stays available without a reminder, where pressing it does nothing: an
    automation should not have to check first.
    """

    def __init__(self, entry: SpaConfigEntry) -> None:
        super().__init__(entry, "clear_reminder")

    async def async_press(self) -> None:
        try:
            await self._client.clear_notification()
        except ValueError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unknown_reminder"
            ) from err
        except TimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="reminder_not_cleared"
            ) from err
