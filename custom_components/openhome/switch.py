"""Switch platform for OpenHome."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

PLATFORM = Platform.SWITCH


class OpenHomeSwitch(OpenHomeEntityBase, SwitchEntity):
    """A writable on/off point reported by a family driver."""

    @property
    def is_on(self) -> bool:
        return bool(self._entity.state)

    async def async_turn_on(self, **kwargs) -> None:
        await self.async_send_command(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.async_send_command(False)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeSwitch(hub, entity)
            for entity in hub.entities(EntityType.SWITCH)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))