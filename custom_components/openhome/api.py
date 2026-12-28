"""OpenHome hub facade: registry + engine + command dispatch + listeners.

This is the object Home Assistant platforms and services talk to. It is
deliberately free of top-level Home Assistant imports so the core logic can
be unit-tested with plain pytest (see ``tests/test_api.py``).
"""
from __future__ import annotations

import logging
from typing import Callable, Iterable

from .adoption import apply_adoptions
from .const import (
    CONF_ADOPTED_DEVICES,
    CONF_AUTO_ADOPT,
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_REJECTED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
    DEFAULT_AUTO_ADOPT,
    DEFAULT_IGNORED_IPS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SUBNET,
)
from .coordinator import HubEngine
from .models import EntityType, OpenHomeDevice, OpenHomeEntity
from .registry import DeviceRegistry, load_inventory, resolve_inventory_path

_LOGGER = logging.getLogger(__name__)

Listener = Callable[[], None]


class OpenHomeHub:
    """Central hub object stored in ``hass.data[DOMAIN]["hub"]``."""

    def __init__(
        self,
        *,
        subnet: str = DEFAULT_SUBNET,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        enabled_families: Iterable[str] | None = None,
        ignored_ips: Iterable[str] | None = None,
        adopted_devices: list[dict] | None = None,
        rejected_ips: list[str] | None = None,
        auto_adopt: bool = False,
        inventory_path=None,
        config_dir=None,
        drivers: dict | None = None,
        discovery_enabled: bool = True,
    ) -> None:
        path = inventory_path or resolve_inventory_path(config_dir)
        if path is None:
            _LOGGER.info(
                "No inventory.yaml found - discovery/adoption is the "
                "source of devices (an inventory file is optional)"
            )
            devices = []
        else:
            _LOGGER.debug("Using inventory %s", path)
            devices = load_inventory(path)

        # IPs managed from the inventory (NOT user-adopted ones: those may be
        # re-adopted to replace their entry). Used by the adopt guard (M1).
        self.inventory_ips: frozenset = frozenset(device.ip for device in devices)

        ignored = list(ignored_ips) if ignored_ips is not None else list(DEFAULT_IGNORED_IPS)
        self.registry = DeviceRegistry(devices, ignored_ips=ignored)
        families = list(enabled_families) if enabled_families is not None else []

        # user-adopted devices (persisted in the config entry) join the registry
        self.adopted_devices = apply_adoptions(self.registry, adopted_devices)
        self.rejected_ips = list(rejected_ips or [])

        self.engine = HubEngine(
            self.registry,
            families=families,
            scan_interval=scan_interval,
            subnet=subnet,
            discovery_enabled=discovery_enabled,
            excluded_ips=ignored,
            rejected_ips=self.rejected_ips,
            drivers=drivers,
            auto_adopt=auto_adopt,
            on_update=self._fanout,
        )
        self._listeners: list[Listener] = []
        self.families = families

    @classmethod
    def from_config(cls, config: dict, **overrides) -> "OpenHomeHub":
        """Build a hub from a config-entry data dict (with defaults)."""
        auto_adopt = config.get(CONF_AUTO_ADOPT)
        params = {
            "subnet": config.get(CONF_SUBNET, DEFAULT_SUBNET),
            "scan_interval": int(config.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
            "enabled_families": config.get(CONF_ENABLED_FAMILIES) or [],
            "ignored_ips": config.get(CONF_IGNORED_IPS) or list(DEFAULT_IGNORED_IPS),
            "adopted_devices": config.get(CONF_ADOPTED_DEVICES) or [],
            "rejected_ips": config.get(CONF_REJECTED_IPS) or [],
            # missing/None means "use the default" (auto-adopt ON); only an
            # explicit False turns the feature off
            "auto_adopt": DEFAULT_AUTO_ADOPT if auto_adopt is None else bool(auto_adopt),
        }
        params.update(overrides)
        return cls(**params)

    # -- lifecycle -----------------------------------------------------------

    async def async_start(self) -> None:
        await self.engine.async_start()

    async def async_stop(self) -> None:
        await self.engine.async_stop()

    async def async_refresh(self) -> bool:
        """Trigger an immediate scan cycle (service ``scan_now``)."""
        return await self.engine.async_scan_once()

    # -- queries -------------------------------------------------------------

    @property
    def devices(self) -> list[OpenHomeDevice]:
        return self.registry.devices

    def device(self, ip: str) -> OpenHomeDevice | None:
        return self.registry.get(ip)

    @property
    def pending_adoptions(self) -> dict:
        """Unknown hosts fingerprinted and awaiting adopt/reject (ip -> dict)."""
        return self.engine.pending_adoptions

    def clear_pending(self, ip: str) -> dict | None:
        """Drop *ip* from the pending-adoption list (used by services)."""
        return self.engine.clear_pending(ip)

    def take_auto_adoptions(self) -> list[dict]:
        """Drain the engine's auto-adopted devices (persistence batch)."""
        return self.engine.take_auto_adoptions()

    def entities(self, entity_type: EntityType | None = None) -> list[OpenHomeEntity]:
        """All known entities, optionally filtered by HA entity domain."""
        values = list(self.engine.entities.values())
        if entity_type is not None:
            values = [entity for entity in values if entity.entity_type == entity_type]
        return values

    def entity(self, unique_id: str) -> OpenHomeEntity | None:
        return self.engine.entities.get(unique_id)

    def summary(self) -> dict:
        """Diagnostics: registry summary + engine state."""
        data = self.registry.summary()
        data["entities"] = len(self.engine.entities)
        data["families_enabled"] = list(self.engine.families)
        data["cycles"] = self.engine.cycles
        return data

    # -- commands ------------------------------------------------------------

    async def async_command(self, ip: str, key: str, value) -> None:
        """Dispatch a write command to the device's family driver."""
        device = self.registry.get(ip)
        if device is None:
            raise KeyError(f"Unknown OpenHome device: {ip}")
        driver = self.engine.driver_for(device.family)
        if driver is None:
            raise NotImplementedError(
                f"No driver available for family {device.family!r}"
            )
        await driver.async_command(device, key, value)
        _LOGGER.debug("Command %s=%r sent to %s (%s)", key, value, ip, device.family)

    # -- listeners -----------------------------------------------------------

    def add_listener(self, listener: Listener) -> None:
        """Register a callback invoked after every *changed* scan cycle."""
        self._listeners.append(listener)
        self.engine.add_listener(listener)

    def remove_listener(self, listener: Listener) -> None:
        try:
            self._listeners.remove(listener)
        except ValueError:
            pass
        self.engine.remove_listener(listener)

    def _fanout(self) -> None:
        """Engine callback: notify hub listeners (platforms re-diff here)."""
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - one bad listener must not break others
                _LOGGER.exception("OpenHome hub listener failed")