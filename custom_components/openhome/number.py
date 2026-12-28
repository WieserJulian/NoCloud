"""Number platform for OpenHome."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

PLATFORM = Platform.NUMBER


class OpenHomeNumber(OpenHomeEntityBase, NumberEntity):
    """A writable numeric point reported by a family driver."""

    _attr_mode = NumberMode.BOX

    @property
    def native_value(self):
        try:
            return float(self._entity.state)
        except (TypeError, ValueError):
            return None

    @property
    def native_min_value(self):
        return self._entity.attributes.get("min")

    @property
    def native_max_value(self):
        return self._entity.attributes.get("max")

    @property
    def native_step(self):
        return self._entity.attributes.get("step")

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self._entity.unit or None

    async def async_set_native_value(self, value: float) -> None:
        await self.async_send_command(value)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeNumber(hub, entity)
            for entity in hub.entities(EntityType.NUMBER)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))