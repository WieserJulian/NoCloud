"""The OpenHome (Local) integration.

Hub-style integration that discovers and manages *locally controllable* IoT
devices on the LAN. Cloud-only devices are listed in the inventory but never
controlled (see ``docs/EXCLUSIONS.md``).

Architecture::

    inventory.yaml -> DeviceRegistry -> HubEngine (discovery + drivers)
                                          |
                    +---------------------+---------------------+
                    v                     v                     v
              sensor/switch/...    services (scan_now,      event bus
                                   adopt_device,
                                   reject_device)

Note: this module intentionally avoids *top-level* ``homeassistant`` imports
(the Home Assistant ``vol`` helper is imported lazily inside the setup
function) so the pure-logic core (registry/discovery/coordinator/api) stays
unit testable without Home Assistant installed — importing any submodule of
this package must not require Home Assistant.
"""
from __future__ import annotations

import logging

from .adoption import adopt_ip, apply_adoptions, reject_ip, unknown_candidates_delta
from .api import OpenHomeHub
from .const import (
    CONF_ADOPTED_DEVICES,
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_REJECTED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
    DOMAIN,
    EVENT_OPENHOME_UPDATED,
    EVENT_OPENHOME_UNKNOWN,
    FAMILIES,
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
    CONF_ADOPTED_DEVICES,
    CONF_REJECTED_IPS,
)

#: Family ids that may be adopted (FAMILIES keys with ``local`` true).
LOCAL_FAMILY_IDS: tuple[str, ...] = tuple(
    family_id for family_id, meta in FAMILIES.items() if meta.get("local")
)


def get_hub(hass):
    """Return the :class:`OpenHomeHub` instance for this HA instance."""
    return hass.data[DOMAIN]["hub"]


async def async_setup_entry(hass, entry):
    """Set up OpenHome from a config entry."""
    # lazy import: keeps this module importable without Home Assistant
    from homeassistant.helpers import volume as vol

    data = {key: entry.data.get(key) for key in CONFIG_SCHEMA_KEYS}
    # options take precedence over initial data
    for key in CONFIG_SCHEMA_KEYS:
        if key in entry.options:
            data[key] = entry.options[key]

    hub = OpenHomeHub.from_config(data)
    hass.data.setdefault(DOMAIN, {})["hub"] = hub

    await hub.async_start()

    #: IPs already announced via openhome_unknown_devices (event delta diff)
    announced_unknown: set[str] = set()

    async def _notify(_event=None):
        """Fire openhome_updated after changed scan cycles.

        When discovery fingerprinted NEW unknown hosts, additionally fire
        ``openhome_unknown_devices`` with the candidate IPs and their hints.
        """
        hass.bus.async_fire(EVENT_OPENHOME_UPDATED)
        new = unknown_candidates_delta(hub.pending_adoptions, announced_unknown)
        announced_unknown.update(hub.pending_adoptions)
        if new:
            hints = {
                ip: hub.pending_adoptions[ip].get("family_hint") for ip in new
            }
            hass.bus.async_fire(EVENT_OPENHOME_UNKNOWN, {"ips": new, "hints": hints})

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

    async def _async_handle_adopt_device(call):
        """Adopt an unknown discovered host (``openhome.adopt_device``)."""
        ip = str(call.data["ip"]).strip()
        family = call.data["family"]
        pending = hub.pending_adoptions.get(ip)
        device, updated = adopt_ip(
            ip,
            family,
            adopted_devices=entry.data.get(CONF_ADOPTED_DEVICES),
            name=call.data.get("name"),
            attrs=call.data.get("attrs"),
            pending=pending,
            known_families=LOCAL_FAMILY_IDS,
        )
        apply_adoptions(hub.registry, [device])
        hub.clear_pending(ip)
        await hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_ADOPTED_DEVICES: updated}
        )
        # refresh entities immediately (e.g. the pending-adoptions sensor)
        hub.engine.notify_listeners()
        # log IP/family only - attrs values may contain credentials
        _LOGGER.info("Adopted %s as %s", ip, family)

    async def _async_handle_reject_device(call):
        """Reject an unknown discovered host (``openhome.reject_device``)."""
        ip = str(call.data["ip"]).strip()
        updated = reject_ip(ip, entry.data.get(CONF_REJECTED_IPS))
        # runtime exclusion so the IP is not fingerprinted again this session
        hub.engine.reject_ip(ip)
        await hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REJECTED_IPS: updated}
        )
        hub.engine.notify_listeners()
        _LOGGER.info("Rejected %s from discovery candidates", ip)

    adopt_schema = vol.Schema(
        {
            vol.Required("ip"): str,
            vol.Required("family"): vol.In(LOCAL_FAMILY_IDS),
            vol.Optional("name"): str,
            vol.Optional("attrs"): dict,
        }
    )
    reject_schema = vol.Schema(
        {
            vol.Required("ip"): str,
        }
    )

    if not hass.services.has_service(DOMAIN, "adopt_device"):
        hass.services.async_register(
            DOMAIN,
            "adopt_device",
            _async_handle_adopt_device,
            schema=adopt_schema,
        )
    if not hass.services.has_service(DOMAIN, "reject_device"):
        hass.services.async_register(
            DOMAIN,
            "reject_device",
            _async_handle_reject_device,
            schema=reject_schema,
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