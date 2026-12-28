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


class PendingAdoptionsSensor(SensorEntity):
    """Diagnostic: unknown hosts fingerprinted, awaiting adopt/reject.

    One instance per config entry; state is the number of pending
    candidates, attributes list them (ip, family_hint, ports, evidence).
    """

    _attr_should_poll = False
    # translated name: entity.sensor.pending_adoptions.name ("Ausstehende Geräte")
    _attr_translation_key = "pending_adoptions"
    _attr_icon = "mdi:magnify-scan"

    def __init__(self, hub, entry_id: str) -> None:
        self._hub = hub
        self._attr_unique_id = f"{DOMAIN}-{entry_id}-pending-adoptions"

    @property
    def native_value(self) -> int:
        return len(self._hub.pending_adoptions)

    @property
    def extra_state_attributes(self) -> dict | None:
        candidates = [
            {
                "ip": entry.get("ip"),
                "family_hint": entry.get("family_hint"),
                "ports": entry.get("ports"),
                "evidence": entry.get("evidence"),
            }
            for entry in self._hub.pending_adoptions.values()
        ]
        return {"candidates": candidates} if candidates else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._hub.add_listener(self._handle_hub_update)

    async def async_will_remove_from_hass(self) -> None:
        self._hub.remove_listener(self._handle_hub_update)
        await super().async_will_remove_from_hass()

    def _handle_hub_update(self) -> None:
        self.async_write_ha_state()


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

    # one diagnostic entity per config entry (independent of driver entities)
    async_add_entities([PendingAdoptionsSensor(hub, entry.entry_id)], True)