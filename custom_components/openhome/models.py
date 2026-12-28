"""Data models for OpenHome devices and entities."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EntityType(str, Enum):
    """HA entity domains OpenHome can render."""

    SENSOR = "sensor"
    SWITCH = "switch"
    BINARY_SENSOR = "binary_sensor"
    CLIMATE = "climate"
    CAMERA = "camera"
    NUMBER = "number"
    SELECT = "select"
    BUTTON = "button"


@dataclass
class OpenHomeDevice:
    """A single LAN device known to OpenHome (from inventory + discovery)."""

    ip: str
    mac: str = ""
    family: str = ""                 # family id (see const.FAMILIES)
    model: str = ""
    name: str = ""
    area: str = ""                   # suggested HA area
    ports: list[int] = field(default_factory=list)
    local: bool = True               # truly locally controllable?
    cloud_only_reason: str = ""      # why not (if local is False)
    notes: str = ""
    # runtime state (filled by discovery/driver, not persisted)
    online: bool = False
    discovered: bool = False         # seen by discovery this run
    attrs: dict[str, Any] = field(default_factory=dict)

    @property
    def slug(self) -> str:
        """Unique, filename/unique-id-safe slug for this device."""
        base = self.name or self.model or self.family or "device"
        safe = "".join(c if c.isalnum() else "-" for c in base.lower()).strip("-")
        return f"{safe}-{self.ip.rsplit('.', 1)[-1]}"

    @property
    def unique_id(self) -> str:
        return f"{self.family}_{self.slug}"


@dataclass
class OpenHomeEntity:
    """A single controllable/readable point of a device.

    Drivers return a list of these from ``async_update``; the hub renders them
    as Home Assistant entities. ``key`` must be stable across updates for the
    same logical point (used to match state between polls).
    """

    key: str                         # stable id within the device, e.g. "switch:0"
    entity_type: EntityType
    name: str
    device_ip: str
    family: str
    state: Any = None                # current state (bool/str/number/None)
    unit: str = ""                   # e.g. "W", "°C", "%"
    icon: str = ""
    device_class: str = ""           # HA device_class hint
    state_class: str = ""            # HA state_class hint (measurement/...)
    writable: bool = False
    attributes: dict[str, Any] = field(default_factory=dict)
    available: bool = True

    @property
    def unique_id(self) -> str:
        return f"{self.family}-{self.device_ip.rsplit('.', 1)[-1]}-{self.key}"