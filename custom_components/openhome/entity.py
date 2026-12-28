"""Shared base class for OpenHome Home Assistant entities.

Every OpenHome entity wraps an :class:`OpenHomeEntity` from the hub engine.
The engine mutates those objects *in place*, so wrappers always see fresh
state without being recreated.
"""
from __future__ import annotations

import logging

from homeassistant.helpers.entity import Entity

from .const import DOMAIN, FAMILIES
from .models import OpenHomeEntity

_LOGGER = logging.getLogger(__name__)

#: Ports that suggest a web UI (used for ``configuration_url``).
_WEB_PORTS = {80, 443, 5000, 5001, 8080, 8443}


def device_info_for(hub, entity: OpenHomeEntity) -> dict | None:
    """Build HA ``DeviceInfo`` for the device an entity belongs to."""
    device = hub.device(entity.device_ip)
    if device is None:
        return None
    family_meta = FAMILIES.get(device.family, {})
    info = {
        "identifiers": {(DOMAIN, device.unique_id)},
        "name": device.name or device.model or device.ip,
        "manufacturer": family_meta.get("name", device.family or "Unknown"),
        "model": device.model or None,
        "suggested_area": device.area or None,
    }
    sw_version = device.attrs.get("sw_version") or device.attrs.get("fw_version")
    if sw_version:
        info["sw_version"] = str(sw_version)
    if _WEB_PORTS.intersection(device.ports or []):
        scheme = "https" if 443 in (device.ports or []) else "http"
        info["configuration_url"] = f"{scheme}://{device.ip}"
    return info


class OpenHomeEntityBase(Entity):
    """Common behaviour for all OpenHome entities."""

    _attr_should_poll = False

    def __init__(self, hub, entity: OpenHomeEntity) -> None:
        self._hub = hub
        self._entity = entity
        self._attr_unique_id = entity.unique_id

    @property
    def oh(self) -> OpenHomeEntity:
        """The live hub entity (mutated in place by the engine)."""
        return self._entity

    @property
    def available(self) -> bool:
        return self._entity.available

    @property
    def name(self) -> str | None:
        return self._entity.name or None

    @property
    def icon(self) -> str | None:
        return self._entity.icon or None

    @property
    def device_info(self) -> dict | None:
        return device_info_for(self._hub, self._entity)

    @property
    def extra_state_attributes(self) -> dict | None:
        return dict(self._entity.attributes) if self._entity.attributes else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._hub.add_listener(self._handle_hub_update)

    async def async_will_remove_from_hass(self) -> None:
        self._hub.remove_listener(self._handle_hub_update)
        await super().async_will_remove_from_hass()

    def _handle_hub_update(self) -> None:
        self.async_write_ha_state()

    async def async_send_command(self, value) -> None:
        """Send a value to the device via the hub."""
        await self._hub.async_command(self._entity.device_ip, self._entity.key, value)