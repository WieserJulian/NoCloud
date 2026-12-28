"""Base driver class for OpenHome family drivers.

A *driver* handles one device family (Shelly, Meross, Tuya, ...). The hub
creates one driver instance per enabled family and calls its methods per
device. Drivers must be safe to call concurrently for different devices.

Contract
--------
- ``probe(hass, device)``  -> bool: is this device really this family & reachable?
  Called once during discovery to confirm/enrich the inventory match.
- ``async_update(device)`` -> list[OpenHomeEntity]: poll the device and return
  its current points (state + descriptions). Called on every scan interval.
- ``async_command(device, key, value)``: write a command. Optional (read-only
  drivers may leave it and let the base raise NotImplementedError).
- ``async_close(device)``: optional cleanup of per-device resources.

Third-party packages
--------------------
Do NOT import a pip package that is not part of Home Assistant core at module
top-level — that would break integration loading. Use a lazy import inside the
method and raise a clear error if it is missing; list the package in your
family doc so the maintainer can add it to ``manifest.json`` ``requirements``.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from ..models import OpenHomeDevice, OpenHomeEntity

_LOGGER = logging.getLogger(__name__)


class BaseDriver(ABC):
    """Base class for all OpenHome family drivers."""

    #: family id (must match a key in const.FAMILIES); set by subclass
    family: ClassVar[str] = ""
    #: human readable name
    friendly_name: ClassVar[str] = ""
    #: False => family cannot be fully controlled locally (hub will skip it)
    local_capable: ClassVar[bool] = True

    @abstractmethod
    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """Return True if *device* is handled by this driver and reachable.

        Implementations may enrich ``device`` (model, name, attrs) in place.
        Must not raise for unreachable devices — return False instead.
        """

    @abstractmethod
    async def async_update(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        """Poll *device* and return its current entities.

        Return an empty list if the device is currently unavailable. The hub
        marks entities unavailable automatically when a device stops responding.
        """

    async def async_command(
        self, device: OpenHomeDevice, key: str, value: Any
    ) -> None:
        """Send a command (e.g. switch on/off, set temperature).

        Raise ``NotImplementedError`` for read-only drivers.
        """
        raise NotImplementedError(
            f"{self.family or type(self).__name__} is read-only"
        )

    async def async_close(self, device: OpenHomeDevice) -> None:
        """Optional: release per-device connections/resources."""
        return None

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} family={self.family!r}>"