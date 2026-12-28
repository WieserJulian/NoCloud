"""Pure adoption/rejection helpers for hosts discovered outside the inventory.

Discovery fingerprints unknown LAN hosts (see :mod:`fingerprint`); the user
then either **adopts** one (it becomes a managed ``OpenHomeDevice``) or
**rejects** it (its IP is never fingerprinted again). All logic here is pure
(no Home Assistant imports, JSON-serializable dicts only) so the service
handlers in ``__init__.py`` stay thin and the behavior is unit-testable
offline (see ``tests/test_adoption.py``).
"""
from __future__ import annotations

import logging
from typing import Iterable

from .models import OpenHomeDevice
from .registry import parse_device

_LOGGER = logging.getLogger(__name__)


def build_adopted_device(
    ip: str,
    family: str,
    name: str | None = None,
    attrs: dict | None = None,
    ports: list[int] | None = None,
    hint: dict | None = None,
    known_families: Iterable[str] | None = None,
) -> dict:
    """Build a JSON-serializable device dict for an adopted host.

    The dict matches :class:`~custom_components.openhome.models.OpenHomeDevice`
    fields so ``registry.parse_device`` accepts it. *hint* is the fingerprint
    entry from ``HubEngine.pending_adoptions`` (may be ``None``); its ports are
    used as a fallback and its discovery evidence is merged into ``attrs``.

    Raises ``ValueError`` if *family* is not in *known_families* (when given).
    """
    if known_families is not None and family not in set(known_families):
        raise ValueError(f"Unknown family: {family!r}")
    if not ip or not str(ip).strip():
        raise ValueError("Adopted device requires an IP address")

    hint = hint or {}
    merged_attrs = dict(attrs or {})
    discovery = {
        "family_hint": hint.get("family_hint"),
        "confidence": hint.get("confidence"),
        "evidence": list(hint.get("evidence") or []),
    }
    if any(discovery.values()):
        merged_attrs.setdefault("discovery", {}).update(discovery)

    if ports is None:
        ports = list(hint.get("ports") or [])

    last_octet = str(ip).rsplit(".", 1)[-1]
    return {
        "ip": str(ip).strip(),
        "family": family,
        "name": name or f"OpenHome {family} {last_octet}",
        "local": True,
        "ports": [int(p) for p in ports],
        "attrs": merged_attrs,
        "online": False,
        "discovered": True,
    }


def apply_adoptions(registry, adopted_dicts: Iterable[dict] | None) -> list[OpenHomeDevice]:
    """Parse *adopted_dicts* via ``registry.parse_device`` and add them.

    Returns the list of devices that were actually added (invalid entries and
    ignored IPs are skipped, never raise).
    """
    added: list[OpenHomeDevice] = []
    for raw in adopted_dicts or []:
        device = parse_device(raw)
        if device is None:
            _LOGGER.warning(
                "Skipping invalid adopted device entry: %s",
                raw.get("ip") if isinstance(raw, dict) else repr(raw),
            )
            continue
        registry.add(device)
        # registry.add drops ignored/rejected IPs -> only count real additions
        if registry.get(device.ip) is device:
            added.append(device)
    return added


def merge_rejected(
    ignored: Iterable[str] | None, rejected: Iterable[str] | None
) -> list[str]:
    """Merge ignored and rejected IP lists: stripped, deduplicated, order kept."""
    merged: list[str] = []
    seen: set[str] = set()
    for source in (ignored, rejected):
        for ip in source or []:
            ip = str(ip).strip()
            if ip and ip not in seen:
                seen.add(ip)
                merged.append(ip)
    return merged


def adopt_ip(
    ip: str,
    family: str,
    adopted_devices: list[dict] | None = None,
    name: str | None = None,
    attrs: dict | None = None,
    pending: dict | None = None,
    known_families: Iterable[str] | None = None,
) -> tuple[dict, list[dict]]:
    """Service-handler helper for ``openhome.adopt_device`` (pure).

    Builds the device dict (ports/hint taken from *pending* when present) and
    appends it to the existing *adopted_devices* list (an existing entry for
    the same IP is replaced, so re-adopting never duplicates). Returns
    ``(device_dict, updated_adopted_devices)``. Raises ``ValueError`` for an
    unknown family. The result never contains more than the caller passed in
    (no secrets are synthesized here).
    """
    pending = pending or None
    device = build_adopted_device(
        ip,
        family,
        name=name,
        attrs=attrs,
        ports=(pending or {}).get("ports"),
        hint=pending,
        known_families=known_families,
    )
    updated = [
        entry
        for entry in (adopted_devices or [])
        if not (isinstance(entry, dict) and entry.get("ip") == device["ip"])
    ]
    updated.append(device)
    return device, updated


def reject_ip(ip: str, rejected_ips: list[str] | None = None) -> list[str]:
    """Service-handler helper for ``openhome.reject_device`` (pure).

    Returns the updated rejected-IP list with *ip* appended (deduplicated).
    """
    return merge_rejected(rejected_ips, [ip])


def unknown_candidates_delta(
    pending: dict, previous: Iterable[str] | None
) -> list[str]:
    """Pure diff of the pending-adoption map (used to fire the unknown event).

    Returns the IPs present in *pending* that were not in *previous*, sorted
    for deterministic event payloads.
    """
    previous_set = set(previous or ())
    return sorted(ip for ip in pending if ip not in previous_set)