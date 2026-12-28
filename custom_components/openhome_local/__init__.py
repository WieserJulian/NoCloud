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

Note: this module intentionally avoids *top-level* ``homeassistant`` AND
``voluptuous`` imports — ``vol`` is imported lazily inside the setup function
(it is a Home Assistant dependency, but importing any submodule of this
package must work in a plain Python env so the pure-logic core
(registry/discovery/coordinator/api) stays unit testable offline).
"""
from __future__ import annotations

import asyncio
import logging

from .adoption import (
    adopt_guard,
    adopt_ip,
    apply_adoptions,
    merge_adopted_devices,
    reject_ip,
    unknown_candidates_delta,
)
from .api import OpenHomeHub
from .const import (
    CONF_ADOPTED_DEVICES,
    CONF_AUTO_ADOPT,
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
    CONF_AUTO_ADOPT,
)

#: Family ids that may be adopted (FAMILIES keys with ``local`` true).
LOCAL_FAMILY_IDS: tuple[str, ...] = tuple(
    family_id for family_id, meta in FAMILIES.items() if meta.get("local")
)

#: Services registered by the integration (unregistered on unload so a
#: reload never leaves handlers bound to a stale hub/entry).
SERVICE_NAMES = ("scan_now", "adopt_device", "reject_device")


def get_hub(hass):
    """Return the :class:`OpenHomeHub` instance for this HA instance."""
    return hass.data[DOMAIN]["hub"]


def merged_entry_config(entry) -> dict:
    """Entry data with the options overlay applied (single source of truth).

    Setup AND every service handler use this so runtime behavior and
    persistence always see the same effective configuration — handlers must
    never read raw ``entry.data`` while setup honored ``entry.options``.
    """
    data = dict(entry.data or {})
    options = entry.options or {}
    for key in CONFIG_SCHEMA_KEYS:
        if key in options:
            data[key] = options[key]
    return data


def _require_hub(hass):
    """Return the live hub, or ``None`` if the integration is not loaded.

    Service handlers resolve the hub dynamically instead of capturing it in
    a closure: after a reload the old hub is gone and stale handlers must
    not touch it.
    """
    return hass.data.get(DOMAIN, {}).get("hub")


def _get_entry(hass):
    """Return the currently loaded config entry (or ``None``)."""
    return hass.data.get(DOMAIN, {}).get("entry")


async def _unregister_services(hass) -> None:
    """Remove all integration services (called on unload, H1)."""
    for name in SERVICE_NAMES:
        if hass.services.has_service(DOMAIN, name):
            await hass.services.async_remove(DOMAIN, name)


async def async_setup_entry(hass, entry):
    """Set up OpenHome from a config entry."""
    # lazy import: voluptuous ships with Home Assistant, but this package
    # must stay importable without it (see module docstring)
    import voluptuous as vol

    cfg = merged_entry_config(entry)

    # inventory precedence: HA config dir (openhome_local/inventory.yaml) >
    # bundled package file > dev layout (see registry.resolve_inventory_path)
    hub = OpenHomeHub.from_config(cfg, config_dir=hass.config.path("openhome_local"))

    container = hass.data.setdefault(DOMAIN, {})
    container["hub"] = hub
    container["entry"] = entry

    # The engine runs its first scan cycle immediately in the background
    # task (the "setup sweep"): discovery + fingerprinting + auto-adoption
    # therefore never block Home Assistant setup, and every setup/restart
    # re-sweeps the LAN.
    await hub.async_start()

    #: IPs already announced via openhome_local_unknown_devices (event delta diff)
    announced_unknown: set[str] = set()
    #: auto-adoptions waiting to be persisted (drained in ONE update per batch)
    auto_adopt_queue: list[dict] = []
    persist_task: asyncio.Task | None = None

    def _schedule_persist() -> None:
        nonlocal persist_task
        if persist_task is not None and not persist_task.done():
            return  # a persist loop is running; it picks up the backlog
        persist_task = hass.async_create_task(_persist_auto_adoptions())

    async def _persist_auto_adoptions() -> None:
        """Persist queued auto-adoptions batch-by-batch (serialized)."""
        while auto_adopt_queue:
            batch = auto_adopt_queue[:]
            del auto_adopt_queue[:]
            current = _get_entry(hass)
            if current is None:
                _LOGGER.warning(
                    "Dropping %d auto-adopted device(s): integration unloaded",
                    len(batch),
                )
                continue
            cfg_now = merged_entry_config(current)
            updated = merge_adopted_devices(
                cfg_now.get(CONF_ADOPTED_DEVICES), batch
            )
            try:
                await hass.config_entries.async_update_entry(
                    current,
                    data={**current.data, CONF_ADOPTED_DEVICES: updated},
                )
            except Exception:  # noqa: BLE001 - persistence must not kill the loop
                _LOGGER.exception(
                    "Could not persist %d auto-adopted device(s)", len(batch)
                )

    def _notify(_event=None):
        """Fire openhome_local_updated after changed scan cycles (SYNC).

        Called synchronously by the engine, so this must not be a coroutine.
        When discovery fingerprinted NEW unknown hosts, additionally fire
        ``openhome_local_unknown_devices`` with the candidate IPs and their hints.
        Auto-adopted devices are queued for batched persistence.
        """
        hass.bus.async_fire(EVENT_OPENHOME_UPDATED)
        new = unknown_candidates_delta(hub.pending_adoptions, announced_unknown)
        announced_unknown.update(hub.pending_adoptions)
        if new:
            hints = {
                ip: hub.pending_adoptions[ip].get("family_hint") for ip in new
            }
            hass.bus.async_fire(EVENT_OPENHOME_UNKNOWN, {"ips": new, "hints": hints})
        batch = hub.take_auto_adoptions()
        if batch:
            auto_adopt_queue.extend(batch)
            _schedule_persist()

    hub.add_listener(_notify)

    async def _async_handle_scan_now(call):
        """Trigger an immediate scan cycle (``openhome_local.scan_now``)."""
        hub = _require_hub(hass)
        if hub is None:
            _LOGGER.warning("openhome_local.scan_now ignored: integration not loaded")
            return
        changed = await hub.async_refresh()
        _LOGGER.info("Manual scan finished (changed=%s)", changed)

    async def _async_handle_adopt_device(call):
        """Adopt an unknown discovered host (``openhome_local.adopt_device``)."""
        hub = _require_hub(hass)
        entry = _get_entry(hass)
        if hub is None or entry is None:
            _LOGGER.warning("openhome_local.adopt_device ignored: integration not loaded")
            return
        ip = str(call.data["ip"]).strip()
        family = call.data["family"]
        cfg = merged_entry_config(entry)
        # guard: ignored / rejected / inventory-managed IPs are never adopted
        # (user-adopted IPs may be re-adopted — same-IP replace semantics)
        reason = adopt_guard(
            ip,
            ignored=cfg.get(CONF_IGNORED_IPS),
            rejected=cfg.get(CONF_REJECTED_IPS),
            known=hub.inventory_ips,
        )
        if reason is not None:
            _LOGGER.info("Not adopting %s: %s", ip, reason)
            return
        pending = hub.pending_adoptions.get(ip)
        try:
            device, updated = adopt_ip(
                ip,
                family,
                adopted_devices=cfg.get(CONF_ADOPTED_DEVICES),
                name=call.data.get("name"),
                attrs=call.data.get("attrs"),
                pending=pending,
                known_families=LOCAL_FAMILY_IDS,
            )
        except ValueError as err:
            # validators embed ONLY IP strings / key paths / type names —
            # attrs values (which may be credentials) never reach the log
            _LOGGER.warning("openhome_local.adopt_device rejected: %s", err)
            return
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
        """Reject an unknown discovered host (``openhome_local.reject_device``)."""
        hub = _require_hub(hass)
        entry = _get_entry(hass)
        if hub is None or entry is None:
            _LOGGER.warning("openhome_local.reject_device ignored: integration not loaded")
            return
        ip = str(call.data["ip"]).strip()
        cfg = merged_entry_config(entry)
        updated = reject_ip(ip, cfg.get(CONF_REJECTED_IPS))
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

    if not hass.services.has_service(DOMAIN, "scan_now"):
        hass.services.async_register(
            DOMAIN,
            "scan_now",
            _async_handle_scan_now,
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
    """Unload OpenHome, stop the hub and unregister the services."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # services first: no new calls may reach a stopping hub (H1)
        await _unregister_services(hass)
        hub = hass.data.get(DOMAIN, {}).get("hub")
        if hub is not None:
            await hub.async_stop()
            hass.data[DOMAIN].pop("hub", None)
        hass.data.get(DOMAIN, {}).pop("entry", None)
        if not hass.data.get(DOMAIN):
            hass.data.pop(DOMAIN, None)
    return unload_ok