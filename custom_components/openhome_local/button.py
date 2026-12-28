"""Button platform for OpenHome."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

PLATFORM = Platform.BUTTON


class OpenHomeButton(OpenHomeEntityBase, ButtonEntity):
    """A momentary action point reported by a family driver."""

    async def async_press(self) -> None:
        await self.async_send_command(True)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeButton(hub, entity)
            for entity in hub.entities(EntityType.BUTTON)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))