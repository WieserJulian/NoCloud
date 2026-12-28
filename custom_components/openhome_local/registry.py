"""Device registry for OpenHome.

Loads the bundled YAML inventory (built by ``scripts/build_inventory.py``
from the network audit) and keeps track of live state (online/discovered)
as discovery and drivers report it.

Deliberately free of Home Assistant imports so it can be unit-tested with
plain pytest (see ``tests/test_registry.py``).
"""
from __future__ import annotations

import ipaddress
import logging
from pathlib import Path
from typing import Iterable

import yaml

from .const import INVENTORY_RELPATH
from .models import OpenHomeDevice

_LOGGER = logging.getLogger(__name__)

_PKG_DIR = Path(__file__).resolve().parent


def inventory_candidates(config_dir: str | Path | None = None) -> list[Path]:
    """Candidate locations for ``inventory.yaml`` (first existing wins).

    Precedence (deterministic, documented):

    1. ``config_dir`` when given — HA passes ``hass.config.path("openhome_local")``
       here, so users can drop a personalized ``inventory.yaml`` into the
       config directory (takes precedence over the bundled file),
    2. installed layout: ``custom_components/openhome_local/devices/inventory.yaml``,
    3. development layout: ``<repo>/openhome_local/devices/inventory.yaml``.
    """
    candidates: list[Path] = []
    if config_dir:
        candidates.append(Path(config_dir) / Path(INVENTORY_RELPATH).name)
    candidates.extend(
        [
            # installed layout: custom_components/openhome_local/devices/inventory.yaml
            _PKG_DIR / INVENTORY_RELPATH,
            # development layout: <repo>/openhome_local/devices/inventory.yaml
            _PKG_DIR.parent.parent / INVENTORY_RELPATH,
        ]
    )
    return candidates


def resolve_inventory_path(config_dir: str | Path | None = None) -> Path | None:
    """Return the first existing inventory path, or ``None``."""
    for candidate in inventory_candidates(config_dir):
        if candidate.is_file():
            return candidate
    return None


_DEVICE_FIELDS = set(OpenHomeDevice.__dataclass_fields__)


def parse_device(raw: dict) -> OpenHomeDevice | None:
    """Build an :class:`OpenHomeDevice` from a raw mapping, tolerating extras.

    Garbage entries (non-dict, missing or invalid IP, wrong field types) are
    skipped with a warning and return ``None`` — this NEVER raises. The
    :mod:`ipaddress` check keeps typo'd IPs out of the registry (and out of
    discovery/polling) instead of registering nonsense.
    """
    if not isinstance(raw, dict) or not raw.get("ip"):
        return None
    ip = str(raw["ip"]).strip()
    try:
        ipaddress.ip_address(ip)
    except ValueError as err:
        # warning carries the IP and the reason only (never other fields)
        _LOGGER.warning("Skipping inventory entry: invalid IP %r (%s)", ip, err)
        return None
    data = {key: value for key, value in raw.items() if key in _DEVICE_FIELDS}
    data["ip"] = ip  # normalized (stripped) registry key
    data.setdefault("ports", [])
    data.setdefault("attrs", {})
    try:
        return OpenHomeDevice(**data)
    except TypeError as err:  # pragma: no cover - defensive
        _LOGGER.warning("Skipping inventory entry %r: %s", ip, err)
        return None


def load_inventory(path: str | Path) -> list[OpenHomeDevice]:
    """Load and parse an inventory YAML file."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError) as err:
        _LOGGER.error("Could not read inventory %s: %s", path, err)
        return []
    if isinstance(raw, dict):
        # wrapper format: {meta: {...}, devices: [...]}
        raw = raw.get("devices") or []
    if not isinstance(raw, list):
        _LOGGER.error("Inventory %s is not a list of devices", path)
        return []
    devices = [device for device in (parse_device(item) for item in raw) if device]
    _LOGGER.debug("Loaded %d devices from %s", len(devices), path)
    return devices


def _ip_sort_key(device: OpenHomeDevice) -> tuple:
    try:
        return tuple(int(part) for part in device.ip.split("."))
    except ValueError:  # pragma: no cover - defensive
        return (999, 999, 999, 999)


class DeviceRegistry:
    """In-memory registry of known LAN devices, keyed by IP address."""

    def __init__(
        self,
        devices: Iterable[OpenHomeDevice] = (),
        ignored_ips: Iterable[str] = (),
    ) -> None:
        self._ignored = {ip.strip() for ip in ignored_ips if ip and ip.strip()}
        self._devices: dict[str, OpenHomeDevice] = {}
        for device in devices:
            self.add(device)

    @property
    def devices(self) -> list[OpenHomeDevice]:
        """All registered devices, sorted by IP."""
        return sorted(self._devices.values(), key=_ip_sort_key)

    def get(self, ip: str) -> OpenHomeDevice | None:
        return self._devices.get(ip)

    def add(self, device: OpenHomeDevice) -> None:
        """Add (or refresh) a device; ignored IPs are dropped."""
        if device.ip in self._ignored:
            _LOGGER.debug("Ignoring %s (configured ignore list)", device.ip)
            return
        existing = self._devices.get(device.ip)
        if existing is not None:
            # keep live state, refresh static info and merge attrs
            device.online = existing.online
            device.discovered = existing.discovered
            device.attrs = {**existing.attrs, **device.attrs}
        self._devices[device.ip] = device

    def merge_probe(
        self,
        ip: str,
        *,
        online: bool | None = None,
        discovered: bool | None = None,
        attrs: dict | None = None,
    ) -> OpenHomeDevice | None:
        """Update live state of a known device from a discovery probe."""
        device = self._devices.get(ip)
        if device is None:
            return None
        if online is not None:
            device.online = online
        if discovered is not None:
            device.discovered = discovered
        if attrs:
            device.attrs.update(attrs)
        return device

    def enabled(
        self,
        families: Iterable[str] | None = None,
        *,
        local_only: bool = True,
    ) -> list[OpenHomeDevice]:
        """Devices that should be polled: optionally filtered by family/local."""
        wanted = set(families) if families is not None else None
        result = []
        for device in self._devices.values():
            if local_only and not device.local:
                continue
            if wanted is not None and device.family not in wanted:
                continue
            result.append(device)
        return sorted(result, key=_ip_sort_key)

    def summary(self) -> dict:
        """Counts per family plus local/cloud-only totals (for docs/diagnostics)."""
        per_family: dict[str, int] = {}
        local = cloud_only = 0
        for device in self._devices.values():
            key = device.family or "(unassigned)"
            per_family[key] = per_family.get(key, 0) + 1
            if device.local:
                local += 1
            else:
                cloud_only += 1
        return {
            "total": len(self._devices),
            "local": local,
            "cloud_only": cloud_only,
            "per_family": dict(sorted(per_family.items())),
        }

    def __len__(self) -> int:
        return len(self._devices)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<DeviceRegistry devices={len(self._devices)} ignored={len(self._ignored)}>"