"""The OpenHome (Local) integration.

Hub-style integration that discovers and manages *locally controllable* IoT
devices on the LAN. Cloud-only devices are listed in the inventory but never
controlled (see ``docs/EXCLUSIONS.md``).

Architecture::

    inventory.yaml -> DeviceRegistry -> HubEngine (discovery + drivers)
                                          |
                    +---------------------+---------------------+
                    v                     v                     v
              sensor/switch/...    services (scan_now)    event bus

Note: this module intentionally avoids top-level ``homeassistant`` imports
so the pure-logic core (registry/discovery/coordinator/api) stays unit
testable without Home Assistant installed.
"""
from __future__ import annotations

import logging

from .api import OpenHomeHub
from .const import (
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
    DOMAIN,
    EVENT_OPENHOME_UPDATED,
)

_LOGGER = logging.getLogger(__name__)

#: Entity platforms rendered by the hub.
PLATFORMS = [
    "sensor",
    "switch",
    "binary_sensor",
    "climate",
    "camera",
    "number",
    "select",
    "button",
]

CONFIG_SCHEMA_KEYS = (
    CONF_SUBNET,
    CONF_SCAN_INTERVAL,
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
)


def get_hub(hass):
    """Return the :class:`OpenHomeHub` instance for this HA instance."""
    return hass.data[DOMAIN]["hub"]


async def async_setup_entry(hass, entry):
    """Set up OpenHome from a config entry."""
    data = {key: entry.data.get(key) for key in CONFIG_SCHEMA_KEYS}
    # options take precedence over initial data
    for key in CONFIG_SCHEMA_KEYS:
        if key in entry.options:
            data[key] = entry.options[key]

    hub = OpenHomeHub.from_config(data)
    hass.data.setdefault(DOMAIN, {})["hub"] = hub

    await hub.async_start()

    async def _notify(_event=None):
        """Fire the openhome_updated event after changed scan cycles."""
        hass.bus.async_fire(EVENT_OPENHOME_UPDATED)

    hub.add_listener(_notify)

    async def _async_handle_scan_now(call):
        changed = await hub.async_refresh()
        _LOGGER.info("Manual scan finished (changed=%s)", changed)

    if not hass.services.has_service(DOMAIN, "scan_now"):
        hass.services.async_register(
            DOMAIN,
            "scan_now",
            _async_handle_scan_now,
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _LOGGER.info(
        "OpenHome started: %d devices in inventory, families=%s",
        len(hub.registry),
        ", ".join(hub.families) or "(none)",
    )
    return True


async def async_unload_entry(hass, entry):
    """Unload OpenHome and stop the hub."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hub = hass.data.get(DOMAIN, {}).get("hub")
        if hub is not None:
            await hub.async_stop()
            hass.data[DOMAIN].pop("hub", None)
        if not hass.data.get(DOMAIN):
            hass.data.pop(DOMAIN, None)
    return unload_ok