"""Select platform for OpenHome."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

PLATFORM = Platform.SELECT


class OpenHomeSelect(OpenHomeEntityBase, SelectEntity):
    """A writable option-list point reported by a family driver."""

    @property
    def options(self) -> list[str]:
        raw = self._entity.attributes.get("options") or []
        return [str(option) for option in raw]

    @property
    def current_option(self) -> str | None:
        if self._entity.state is None:
            return None
        return str(self._entity.state)

    async def async_select_option(self, option: str) -> None:
        await self.async_send_command(option)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeSelect(hub, entity)
            for entity in hub.entities(EntityType.SELECT)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))