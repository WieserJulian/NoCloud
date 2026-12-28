"""Driver registry for OpenHome family drivers.

Each family driver lives in its own module and exposes a module-level ``DRIVER``
class (a ``BaseDriver`` subclass). Imports are lazy + defensive so the core
integration still loads even if a driver module is missing or has an error.
"""
from __future__ import annotations

import importlib
import logging

from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

#: family id -> driver module name (within this package)
_DRIVER_MODULES: dict[str, str] = {
    "shelly": "shelly",
    "meross": "meross",
    "tuya": "tuya",
    "camera": "camera_rtsp",
    "energy": "energy",
    "climate": "climate",
    "infra": "infra",
}

_CACHE: dict[str, BaseDriver | None] = {}


def get_driver(family: str) -> BaseDriver | None:
    """Return a singleton driver instance for *family*, or None if unavailable."""
    if family in _CACHE:
        return _CACHE[family]

    mod_name = _DRIVER_MODULES.get(family)
    if not mod_name:
        _CACHE[family] = None
        return None

    try:
        mod = importlib.import_module(f".{mod_name}", __name__)
    except ImportError as err:  # pragma: no cover - depends on optional modules
        _LOGGER.warning("OpenHome driver %r not available: %s", family, err)
        _CACHE[family] = None
        return None

    cls = getattr(mod, "DRIVER", None)
    if cls is None:
        _LOGGER.error("Driver module %r has no DRIVER class", mod_name)
        _CACHE[family] = None
        return None

    try:
        inst: BaseDriver = cls()
    except Exception as err:  # pragma: no cover
        _LOGGER.error("Could not instantiate driver %r: %s", family, err)
        inst = None
    _CACHE[family] = inst
    return inst


def available_families() -> list[str]:
    """Return family ids that have a loadable driver."""
    out = []
    for fam in _DRIVER_MODULES:
        if get_driver(fam) is not None:
            out.append(fam)
    return out