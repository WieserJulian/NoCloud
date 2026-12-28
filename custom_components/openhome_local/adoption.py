"""Pure adoption/rejection helpers for hosts discovered outside the inventory.

Discovery fingerprints unknown LAN hosts (see :mod:`fingerprint`); the user
then either **adopts** one (it becomes a managed ``OpenHomeDevice``) or
**rejects** it (its IP is never fingerprinted again). All logic here is pure
(no Home Assistant imports, JSON-serializable dicts only) so the service
handlers in ``__init__.py`` stay thin and the behavior is unit-testable
offline (see ``tests/test_adoption.py``).
"""
from __future__ import annotations

import ipaddress
import logging
from typing import Iterable

from .const import AUTO_ADOPT_FAMILIES, CLOUD_ONLY_FAMILIES
from .models import OpenHomeDevice
from .registry import parse_device

_LOGGER = logging.getLogger(__name__)


def auto_adoptable(
    family_hint: str | None,
    confidence: str,
    allowed_families: Iterable[str] | None = None,
) -> bool:
    """Pure auto-adoption policy (evaluated by the engine after fingerprinting).

    Only ``high``-confidence results whose family hint is a locally
    controllable family may be adopted automatically. Cloud-only families
    and unknown/missing hints never qualify — they stay pending candidates
    for the user to decide.
    """
    if confidence != "high" or not family_hint:
        return False
    if family_hint in CLOUD_ONLY_FAMILIES:  # defensive: never auto-adopt cloud
        return False
    allowed = (
        AUTO_ADOPT_FAMILIES
        if allowed_families is None
        else set(allowed_families)
    )
    return family_hint in allowed


def merge_adopted_devices(
    existing: Iterable[dict] | None, new: Iterable[dict]
) -> list[dict]:
    """Merge auto-adoptions into the persisted device list (pure, idempotent).

    An entry for an already-present IP is REPLACED in place (position kept —
    same-IP semantics as :func:`adopt_ip`); brand-new IPs are appended.
    Merging the same batch twice yields an equal list, so the config-entry
    persistence in ``__init__.py`` is safe across retries and restarts.
    Entries without a usable ``ip`` are skipped; inputs are never mutated.
    """
    merged: list[dict] = [
        dict(entry) for entry in (existing or []) if isinstance(entry, dict)
    ]
    for raw in new:
        if not isinstance(raw, dict):
            continue
        ip = str(raw.get("ip") or "").strip()
        if not ip:
            continue
        device = {**raw, "ip": ip}
        for idx, entry in enumerate(merged):
            if str(entry.get("ip") or "").strip() == ip:
                merged[idx] = device  # same-IP replace, keep position
                break
        else:
            merged.append(device)
    return merged


def adopt_guard(
    ip: str,
    *,
    ignored: Iterable[str] | None = None,
    rejected: Iterable[str] | None = None,
    known: Iterable[str] | None = None,
) -> str | None:
    """Pure guard for ``openhome_local.adopt_device``: block reason or ``None``.

    Blocks IPs on the ignore list (``ignored``), previously rejected IPs
    (``rejected``) and IPs already managed from the (bundled) inventory
    (``known``). User-adopted devices are NOT part of ``known`` —
    re-adopting one replaces its entry (same-IP semantics of :func:`adopt_ip`).
    """
    ip = str(ip).strip()
    if ip in {str(item).strip() for item in ignored or ()}:
        return "on the ignore list"
    if ip in {str(item).strip() for item in rejected or ()}:
        return "previously rejected"
    if ip in {str(item).strip() for item in known or ()}:
        return "already managed from the inventory"
    return None


def _assert_json_safe(value, path: str = "attrs") -> None:
    """Recursively verify *value* is JSON-serializable (pure, never raises others).

    Config entries are persisted as JSON; only ``dict``/``list``/``str``/
    ``int``/``float``/``bool``/``None`` may be stored. Anything else (set,
    bytes, custom objects, ...) would break ``async_update_entry``
    persistence. Raises ``ValueError`` naming the key path and the
    offending TYPE NAME only — never the value itself (attrs may contain
    credentials).
    """
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_json_safe(item, f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _assert_json_safe(item, f"{path}[{index}]")
        return
    if value is None or isinstance(value, (str, int, float, bool)):
        return
    raise ValueError(f"{path} has unsupported type {type(value).__name__}")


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

    The dict matches :class:`~custom_components.openhome_local.models.OpenHomeDevice`
    fields so ``registry.parse_device`` accepts it. *hint* is the fingerprint
    entry from ``HubEngine.pending_adoptions`` (may be ``None``); its ports are
    used as a fallback and its discovery evidence is merged into ``attrs``.

    Raises ``ValueError`` if *family* is not in *known_families* (when given),
    if *ip* is not a valid IPv4/IPv6 address, or if the merged attrs contain
    non-JSON-serializable values. Error messages contain ONLY the IP string /
    key path / type name — never attrs values (they may be credentials).
    """
    if known_families is not None and family not in set(known_families):
        raise ValueError(f"Unknown family: {family!r}")
    ip_text = str(ip).strip()
    try:
        ipaddress.ip_address(ip_text)
    except ValueError:
        # message contains ONLY the invalid IP string (never secrets)
        raise ValueError(f"Invalid IP address: {ip_text!r}") from None

    hint = hint or {}
    merged_attrs = dict(attrs or {})
    discovery = {
        "family_hint": hint.get("family_hint"),
        "confidence": hint.get("confidence"),
        "evidence": list(hint.get("evidence") or []),
    }
    if any(discovery.values()):
        merged_attrs.setdefault("discovery", {}).update(discovery)
    # the WHOLE persisted dict (incl. discovery evidence) must be JSON-safe
    _assert_json_safe(merged_attrs)

    if ports is None:
        ports = list(hint.get("ports") or [])

    last_octet = ip_text.rsplit(".", 1)[-1]
    return {
        "ip": ip_text,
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
    """Service-handler helper for ``openhome_local.adopt_device`` (pure).

    Builds the device dict (ports/hint taken from *pending* when present) and
    appends it to the existing *adopted_devices* list (an existing entry for
    the same IP is replaced, so re-adopting never duplicates). Returns
    ``(device_dict, updated_adopted_devices)``. Raises ``ValueError`` for an
    unknown family, an invalid IP or non-JSON-safe attrs (messages contain
    IPs / key paths / type names only). The result never contains more than
    the caller passed in (no secrets are synthesized here).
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
    """Service-handler helper for ``openhome_local.reject_device`` (pure).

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