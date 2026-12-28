"""Polling engine for OpenHome: discovery + family drivers + entity store.

The engine runs one cycle every ``scan_interval`` seconds:

1. **Discovery** (optional): TCP-probe the configured subnet and update the
   ``online``/``discovered`` flags of every registered device.
2. **Polling**: for every enabled family, call ``driver.async_update(device)``
   and merge the returned entities into the store. Entities are mutated
   *in place* so Home Assistant entity wrappers keep valid references.
   Entities of a device that stopped reporting are marked unavailable
   instead of being removed (stable entity ids across restarts of the device).
3. **Notify**: listeners are called when anything changed.

Deliberately free of Home Assistant imports so it can be unit-tested with
plain pytest (see ``tests/test_coordinator.py``).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from .discovery import ports_for_families, scan_subnet
from .drivers import get_driver
from .models import OpenHomeDevice, OpenHomeEntity

_LOGGER = logging.getLogger(__name__)

Listener = Callable[[], None]

#: Hard lower bound for the scan interval (protects the LAN).
MIN_SCAN_INTERVAL = 10


class HubEngine:
    """Drives discovery and driver polling, maintains the entity store."""

    def __init__(
        self,
        registry,
        *,
        families: list[str] | None = None,
        scan_interval: int = 60,
        subnet: str = "",
        discovery_enabled: bool = True,
        excluded_ips: list[str] | None = None,
        scan_timeout: float = 1.0,
        drivers: dict | None = None,
        on_update: Listener | None = None,
    ) -> None:
        self.registry = registry
        self.families = list(families or [])
        self.scan_interval = max(MIN_SCAN_INTERVAL, int(scan_interval))
        self.subnet = subnet
        self.discovery_enabled = discovery_enabled
        self.excluded_ips = list(excluded_ips or [])
        self.scan_timeout = scan_timeout
        self._injected_drivers = drivers or {}
        self._resolved_drivers: dict[str, object] = {}
        self._on_update = on_update

        #: unique_id -> entity (mutated in place by the engine)
        self.entities: dict[str, OpenHomeEntity] = {}
        self._listeners: list[Listener] = []
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

        self.last_changed: bool = False
        self.last_scan: float = 0.0
        self.cycles: int = 0

    # -- lifecycle ----------------------------------------------------------

    async def async_start(self) -> None:
        """Start the background polling loop (first scan runs immediately)."""
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="openhome-engine")

    async def async_stop(self) -> None:
        """Stop the background polling loop."""
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.async_scan_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must survive errors
                _LOGGER.exception("OpenHome scan cycle failed")
            try:
                await asyncio.wait_for(self._stop.wait(), self.scan_interval)
            except asyncio.TimeoutError:
                pass  # interval elapsed -> next cycle

    # -- one cycle ----------------------------------------------------------

    async def async_scan_once(self) -> bool:
        """Run a single discovery + polling cycle. Returns ``True`` if changed."""
        changed = False
        self.cycles += 1

        if self.discovery_enabled and self.subnet:
            changed |= await self._run_discovery()

        for family in self.families:
            driver = self.driver_for(family)
            if driver is None:
                continue
            for device in self.registry.enabled([family]):
                if not device.local:
                    continue
                changed |= await self._poll_device(driver, device)

        self.last_changed = changed
        self.last_scan = time.monotonic()
        if changed and self._on_update is not None:
            try:
                self._on_update()
            except Exception:  # noqa: BLE001 - a broken listener must not kill the cycle
                _LOGGER.exception("OpenHome update listener failed")
        return changed

    async def _run_discovery(self) -> bool:
        """TCP-probe the subnet and update online/discovered flags."""
        ports = ports_for_families(self.families)
        try:
            found = await scan_subnet(
                self.subnet,
                ports=ports,
                timeout=self.scan_timeout,
                exclude=self.excluded_ips,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Subnet discovery failed")
            return False

        changed = False
        for device in self.registry.devices:
            open_ports = found.get(device.ip, [])
            online = bool(open_ports)
            if device.online != online or not device.discovered:
                changed = True
            self.registry.merge_probe(
                device.ip,
                online=online,
                discovered=True,
                attrs={"open_ports": open_ports},
            )
        return changed

    async def _poll_device(self, driver, device: OpenHomeDevice) -> bool:
        """Poll one device via its family driver and merge the result."""
        try:
            entities = await driver.async_update(device) or []
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - per-device error isolation
            _LOGGER.warning("Update failed for %s (%s): %s", device.ip, device.family, err)
            entities = []

        changed = self._store(device, entities)

        if not self.discovery_enabled:
            # without discovery the driver result is the availability signal
            online = bool(entities)
            if device.online != online:
                changed = True
                device.online = online
        return changed

    def _store(self, device: OpenHomeDevice, entities: list[OpenHomeEntity]) -> bool:
        """Merge driver output into the entity store; return ``True`` if changed."""
        changed = False
        seen_keys: set[str] = set()

        for entity in entities:
            seen_keys.add(entity.key)
            existing = self.entities.get(entity.unique_id)
            if existing is None:
                self.entities[entity.unique_id] = entity
                _LOGGER.debug("New entity %s (%s)", entity.unique_id, device.ip)
                changed = True
                continue
            if self._mutate(existing, entity):
                changed = True

        # entities of this device that did not report anymore -> unavailable
        last_octet = device.ip.rsplit(".", 1)[-1]
        prefix = f"{device.family}-{last_octet}-"
        for uid, entity in self.entities.items():
            if not uid.startswith(prefix) or entity.key in seen_keys:
                continue
            if entity.available:
                entity.available = False
                _LOGGER.debug("Entity %s stopped reporting", uid)
                changed = True
        return changed

    @staticmethod
    def _mutate(target: OpenHomeEntity, source: OpenHomeEntity) -> bool:
        """Update *target* in place from *source*; return ``True`` if changed."""
        changed = False
        for field in (
            "state",
            "name",
            "unit",
            "icon",
            "device_class",
            "state_class",
            "writable",
            "available",
        ):
            if getattr(target, field) != getattr(source, field):
                setattr(target, field, getattr(source, field))
                changed = True
        if target.attributes != source.attributes:
            target.attributes = dict(source.attributes)
            changed = True
        return changed

    # -- drivers -------------------------------------------------------------

    def driver_for(self, family: str):
        """Return the driver instance for *family* (injected or resolved)."""
        if family in self._injected_drivers:
            return self._injected_drivers[family]
        if family not in self._resolved_drivers:
            try:
                self._resolved_drivers[family] = get_driver(family)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Could not load driver for family %r", family)
                self._resolved_drivers[family] = None
        return self._resolved_drivers[family]

    # -- listeners -----------------------------------------------------------

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def remove_listener(self, listener: Listener) -> None:
        try:
            self._listeners.remove(listener)
        except ValueError:
            pass

    def notify_listeners(self) -> None:
        """Manually fan out to all listeners (used by the hub facade)."""
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("OpenHome listener failed")