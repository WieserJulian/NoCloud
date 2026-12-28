"""Polling engine for OpenHome: discovery + family drivers + entity store.

The engine runs one cycle every ``scan_interval`` seconds:

1. **Discovery** (optional): TCP-probe the configured subnet, update the
   ``online``/``discovered`` flags of every registered device, and
   fingerprint *unknown* hosts with open ports (read-only banner grab).
   High-confidence results for locally controllable families are adopted
   automatically when ``auto_adopt`` is on (collected in ``auto_adopted``
   for batched persistence by the hub); everything else becomes a pending
   candidate (``pending_adoptions``) the user can adopt or reject.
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

from .adoption import apply_adoptions, auto_adoptable, build_adopted_device, merge_rejected
from .const import AUTO_ADOPT_FAMILIES
from .discovery import ports_for_families, scan_subnet
from .drivers import get_driver
from .fingerprint import DEFAULT_TIMEOUT as FINGERPRINT_TIMEOUT
from .fingerprint import FingerprintResult, fingerprint_host
from .models import OpenHomeDevice, OpenHomeEntity

_LOGGER = logging.getLogger(__name__)

Listener = Callable[[], None]

#: Hard lower bound for the scan interval (protects the LAN).
MIN_SCAN_INTERVAL = 10

#: Max hosts fingerprinted concurrently per discovery cycle.
FINGERPRINT_CONCURRENCY = 16

#: Max candidate IPs listed in the discovery INFO log (count stays exact).
MAX_LOGGED_CANDIDATES = 20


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
        rejected_ips: list[str] | None = None,
        scan_timeout: float = 1.0,
        drivers: dict | None = None,
        auto_adopt: bool = False,
        on_update: Listener | None = None,
    ) -> None:
        self.registry = registry
        self.families = list(families or [])
        self.scan_interval = max(MIN_SCAN_INTERVAL, int(scan_interval))
        self.subnet = subnet
        self.discovery_enabled = discovery_enabled
        self.scan_timeout = scan_timeout
        #: adopt high-confidence fingerprints of local families automatically
        self.auto_adopt = bool(auto_adopt)
        self._injected_drivers = drivers or {}
        self._resolved_drivers: dict[str, object] = {}
        self._on_update = on_update

        #: unique_id -> entity (mutated in place by the engine)
        self.entities: dict[str, OpenHomeEntity] = {}
        self._listeners: list[Listener] = []
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

        #: user-rejected IPs (persisted): never scanned, never fingerprinted
        self.rejected_ips: list[str] = merge_rejected([], rejected_ips)
        #: effective probe/exclusion list = ignored + rejected
        self.excluded_ips: list[str] = merge_rejected(excluded_ips, self.rejected_ips)
        #: ip -> JSON-serializable fingerprint of an unknown host awaiting
        #: adoption/rejection (persists in memory; each ip is fingerprinted
        #: at most once per session)
        self.pending_adoptions: dict[str, dict] = {}
        #: device dicts auto-adopted since the last ``take_auto_adoptions()``
        #: (drained + persisted by the hub in one batch per cycle)
        self.auto_adopted: list[dict] = []
        #: IPs currently being fingerprinted (never probed twice concurrently)
        self._fingerprinting: set[str] = set()

        self.last_changed: bool = False
        self.last_scan: float = 0.0
        self.cycles: int = 0

    # -- lifecycle ----------------------------------------------------------

    async def async_start(self) -> None:
        """Start the background polling loop (first scan runs immediately)."""
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="openhome_local-engine")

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
        """TCP-probe the subnet, update flags, fingerprint unknown hosts."""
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

        # hosts with open ports that are NOT in the registry -> adoption
        # candidates (skipped: already pending, ignored or rejected)
        unknown = {
            ip: open_ports
            for ip, open_ports in found.items()
            if self.registry.get(ip) is None and ip not in self.excluded_ips
        }
        changed |= await self._fingerprint_unknown(unknown)
        return changed

    async def _fingerprint_unknown(self, unknown: dict[str, list[int]]) -> bool:
        """Banner-fingerprint unknown hosts concurrently; store candidates.

        Each IP is fingerprinted at most once per session (the pending set
        persists in memory; in-flight IPs are tracked so overlapping cycles
        never probe the same host twice). High-confidence results are adopted
        automatically when ``auto_adopt`` is on. Never raises. Returns
        ``True`` when the registry or candidate list changed.
        """
        targets = [
            ip
            for ip in unknown
            if ip not in self.pending_adoptions and ip not in self._fingerprinting
        ]
        if not targets:
            return False

        sem = asyncio.Semaphore(FINGERPRINT_CONCURRENCY)

        async def work(ip: str) -> tuple[str, FingerprintResult]:
            async with sem:
                try:
                    result = await fingerprint_host(
                        ip, unknown[ip], timeout=FINGERPRINT_TIMEOUT
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - must not break discovery
                    _LOGGER.warning("Fingerprinting %s failed: %s", ip, err)
                    result = FingerprintResult()
                return ip, result

        # mark in-flight BEFORE gathering so a concurrent cycle skips them
        self._fingerprinting.update(targets)
        try:
            results = await asyncio.gather(*(work(ip) for ip in targets))
        finally:
            self._fingerprinting.difference_update(targets)

        auto_adopted = 0
        for ip, result in results:
            if self._auto_adopt_host(ip, result, unknown[ip]):
                auto_adopted += 1
            else:
                self.pending_adoptions[ip] = result.to_dict(ip, unknown[ip])

        # keep the log line bounded on large subnets (count stays exact);
        # auto-adopted IPs are no longer pending, so only list pending ones
        candidate_ips = [ip for ip in targets if ip in self.pending_adoptions]
        shown = sorted(candidate_ips)[:MAX_LOGGED_CANDIDATES]
        candidates = ", ".join(
            f"{ip} ({self.pending_adoptions[ip]['family_hint'] or 'no hint'})"
            for ip in shown
        )
        if len(candidate_ips) > len(shown):
            candidates += f", ... (+{len(candidate_ips) - len(shown)} more)"
        _LOGGER.info(
            "Discovery: %d unknown host(s) with open ports "
            "(%d auto-adopted), candidates: %s",
            len(targets),
            auto_adopted,
            candidates or "(none)",
        )
        return True

    def _auto_adopt_host(
        self, ip: str, result: FingerprintResult, open_ports: list[int]
    ) -> bool:
        """Apply the auto-adoption policy; return ``True`` when adopted.

        Only ``high``-confidence hints for locally controllable families are
        adopted (see :func:`adoption.auto_adoptable`); ignored/rejected IPs
        and already-registered hosts are never touched. Adopted devices are
        collected in :attr:`auto_adopted` for batched persistence.
        """
        if not self.auto_adopt:
            return False
        if not auto_adoptable(result.family_hint, result.confidence):
            return False
        if self.registry.get(ip) is not None or ip in self.excluded_ips:
            return False
        device = build_adopted_device(
            ip,
            result.family_hint,
            ports=list(open_ports),
            hint=result.to_dict(ip, open_ports),
            known_families=AUTO_ADOPT_FAMILIES,
        )
        if not apply_adoptions(self.registry, [device]):
            return False  # registry rejected it (defensive: ignored IP slipped through)
        self.auto_adopted.append(device)
        # log IP/family only - evidence/attrs may contain device details
        _LOGGER.info(
            "%s as %s (auto-adopted, high confidence)", ip, result.family_hint
        )
        return True

    # -- adoption ------------------------------------------------------------

    def take_auto_adoptions(self) -> list[dict]:
        """Drain and return the auto-adopted device dicts (persistence batch).

        The hub calls this after every changed cycle and persists the batch
        in ONE ``async_update_entry`` per discovery cycle.
        """
        batch = self.auto_adopted
        self.auto_adopted = []
        return batch

    def clear_pending(self, ip: str) -> dict | None:
        """Remove *ip* from the pending-adoption list (adoption service)."""
        return self.pending_adoptions.pop(ip, None)

    def reject_ip(self, ip: str) -> None:
        """Runtime rejection: never fingerprint or propose *ip* again."""
        ip = str(ip).strip()
        if not ip:
            return
        if ip not in self.rejected_ips:
            self.rejected_ips.append(ip)
        if ip not in self.excluded_ips:
            self.excluded_ips.append(ip)
        self.pending_adoptions.pop(ip, None)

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