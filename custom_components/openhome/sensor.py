"""Sensor platform for OpenHome."""
from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

PLATFORM = Platform.SENSOR


def _to_number(value):
    """Best-effort numeric conversion for sensor states."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


def _enum_member(enum_cls, name: str):
    if not name:
        return None
    return getattr(enum_cls, str(name).upper(), None)


class OpenHomeSensor(OpenHomeEntityBase, SensorEntity):
    """A read-only measurement point reported by a family driver."""

    @property
    def native_value(self):
        return _to_number(self._entity.state)

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self._entity.unit or None

    @property
    def device_class(self):
        return _enum_member(SensorDeviceClass, self._entity.device_class)

    @property
    def state_class(self):
        return _enum_member(SensorStateClass, self._entity.state_class)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeSensor(hub, entity)
            for entity in hub.entities(EntityType.SENSOR)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))