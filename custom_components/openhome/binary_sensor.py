"""Binary sensor platform for OpenHome."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

PLATFORM = Platform.BINARY_SENSOR


def _device_class(name: str):
    from homeassistant.components.binary_sensor import BinarySensorDeviceClass

    if not name:
        return None
    return getattr(BinarySensorDeviceClass, str(name).upper(), None)


class OpenHomeBinarySensor(OpenHomeEntityBase, BinarySensorEntity):
    """An on/off state point reported by a family driver."""

    @property
    def is_on(self) -> bool:
        return bool(self._entity.state)

    @property
    def device_class(self):
        return _device_class(self._entity.device_class)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeBinarySensor(hub, entity)
            for entity in hub.entities(EntityType.BINARY_SENSOR)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))