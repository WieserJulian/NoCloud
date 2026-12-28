"""Tests for the pure adoption/rejection helpers (no Home Assistant)."""
from __future__ import annotations

import json

import pytest

from custom_components.openhome.adoption import (
    adopt_ip,
    apply_adoptions,
    build_adopted_device,
    merge_rejected,
    reject_ip,
    unknown_candidates_delta,
)
from custom_components.openhome.registry import DeviceRegistry

KNOWN = {"shelly", "tuya", "camera", "meross", "energy", "climate", "infra"}

PENDING = {
    "ip": "192.168.1.77",
    "ports": [80, 6668],
    "family_hint": "tuya",
    "confidence": "high",
    "evidence": ["port-only hint: high -> tuya"],
}


# ---------------------------------------------------------------------------
# build_adopted_device
# ---------------------------------------------------------------------------


def test_build_defaults():
    device = build_adopted_device("192.168.1.77", "shelly", known_families=KNOWN)
    assert device["ip"] == "192.168.1.77"
    assert device["family"] == "shelly"
    assert device["name"] == "OpenHome shelly 77"
    assert device["local"] is True
    assert device["ports"] == []
    assert device["attrs"] == {}
    assert device["discovered"] is True
    assert device["online"] is False


def test_build_custom_name_and_attrs():
    device = build_adopted_device(
        "10.1.2.3",
        "camera",
        name="Eingang",
        attrs={"foo": "bar"},
        ports=[554],
        known_families=KNOWN,
    )
    assert device["name"] == "Eingang"
    assert device["ports"] == [554]
    assert device["attrs"]["foo"] == "bar"


def test_build_unknown_family_raises():
    with pytest.raises(ValueError):
        build_adopted_device("10.0.0.1", "smarttv", known_families=KNOWN)


def test_build_without_known_families_skips_validation():
    device = build_adopted_device("10.0.0.1", "whatever")
    assert device["family"] == "whatever"


def test_build_empty_ip_raises():
    with pytest.raises(ValueError):
        build_adopted_device("  ", "shelly", known_families=KNOWN)


def test_build_is_json_serializable():
    device = build_adopted_device("192.168.1.77", "tuya", known_families=KNOWN)
    json.dumps(device)  # must not raise


def test_build_merges_hint():
    device = build_adopted_device(
        "192.168.1.77", "tuya", hint=PENDING, known_families=KNOWN
    )
    # ports fall back to the fingerprint's open ports
    assert device["ports"] == [80, 6668]
    discovery = device["attrs"]["discovery"]
    assert discovery["family_hint"] == "tuya"
    assert discovery["confidence"] == "high"
    assert discovery["evidence"] == ["port-only hint: high -> tuya"]
    json.dumps(device)


def test_build_explicit_ports_win_over_hint():
    device = build_adopted_device(
        "192.168.1.77", "tuya", ports=[8080], hint=PENDING, known_families=KNOWN
    )
    assert device["ports"] == [8080]


def test_build_hint_without_data_keeps_attrs_clean():
    device = build_adopted_device(
        "10.0.0.9", "shelly", hint={"ip": "10.0.0.9"}, known_families=KNOWN
    )
    assert device["attrs"] == {}


# ---------------------------------------------------------------------------
# apply_adoptions
# ---------------------------------------------------------------------------


def test_apply_adoptions_into_registry():
    registry = DeviceRegistry()
    added = apply_adoptions(
        registry,
        [build_adopted_device("192.168.1.77", "shelly", known_families=KNOWN)],
    )
    assert len(added) == 1
    device = registry.get("192.168.1.77")
    assert device is not None
    assert device.family == "shelly"
    assert device.name == "OpenHome shelly 77"
    assert device.local is True
    assert len(registry) == 1


def test_apply_adoptions_skips_invalid_entries():
    registry = DeviceRegistry()
    added = apply_adoptions(
        registry,
        [
            {"family": "shelly"},  # no ip -> parse_device rejects
            "not-a-dict",
            build_adopted_device("10.0.0.2", "tuya", known_families=KNOWN),
        ],
    )
    assert len(added) == 1
    assert registry.get("10.0.0.2") is not None


def test_apply_adoptions_drops_ignored_ips():
    registry = DeviceRegistry(ignored_ips=["10.0.0.3"])
    added = apply_adoptions(
        registry,
        [build_adopted_device("10.0.0.3", "shelly", known_families=KNOWN)],
    )
    assert added == []  # registry.add drops ignored IPs
    assert registry.get("10.0.0.3") is None


def test_apply_adoptions_empty():
    registry = DeviceRegistry()
    assert apply_adoptions(registry, None) == []
    assert apply_adoptions(registry, []) == []


# ---------------------------------------------------------------------------
# merge_rejected / reject_ip
# ---------------------------------------------------------------------------


def test_merge_rejected_dedupes_and_strips():
    assert merge_rejected([" 10.0.0.1 ", "10.0.0.2"], ["10.0.0.2", "10.0.0.3"]) == [
        "10.0.0.1",
        "10.0.0.2",
        "10.0.0.3",
    ]


def test_merge_rejected_none_safe():
    assert merge_rejected(None, None) == []
    assert merge_rejected(["10.0.0.1"], None) == ["10.0.0.1"]


def test_reject_ip_appends_unique():
    assert reject_ip("10.0.0.5") == ["10.0.0.5"]
    assert reject_ip("10.0.0.5", ["10.0.0.4"]) == ["10.0.0.4", "10.0.0.5"]
    assert reject_ip("10.0.0.4", ["10.0.0.4"]) == ["10.0.0.4"]  # dedup


# ---------------------------------------------------------------------------
# adopt_ip (service-handler helper, pure)
# ---------------------------------------------------------------------------


def test_adopt_ip_extends_list():
    device, updated = adopt_ip(
        "192.168.1.77",
        "tuya",
        adopted_devices=[],
        known_families=KNOWN,
    )
    assert device["family"] == "tuya"
    assert updated == [device]
    json.dumps(updated)


def test_adopt_ip_keeps_existing_entries():
    existing = [{"ip": "10.0.0.1", "family": "shelly"}]
    _device, updated = adopt_ip("10.0.0.2", "camera", adopted_devices=existing)
    assert len(updated) == 2
    assert updated[0] == existing[0]
    assert existing == [{"ip": "10.0.0.1", "family": "shelly"}]  # input untouched


def test_adopt_ip_uses_pending_hint():
    device, _updated = adopt_ip(
        "192.168.1.77", "tuya", pending=PENDING, known_families=KNOWN
    )
    assert device["ports"] == [80, 6668]
    assert device["attrs"]["discovery"]["family_hint"] == "tuya"


def test_adopt_ip_replaces_same_ip_entry():
    existing = [
        {"ip": "192.168.1.77", "family": "shelly", "name": "Old"},
        {"ip": "10.0.0.1", "family": "camera"},
    ]
    device, updated = adopt_ip(
        "192.168.1.77", "tuya", adopted_devices=existing, known_families=KNOWN
    )
    assert len(updated) == 2  # no duplicate for the same IP
    by_ip = {entry["ip"]: entry for entry in updated}
    assert by_ip["192.168.1.77"] is device
    assert device["family"] == "tuya"
    assert by_ip["10.0.0.1"]["family"] == "camera"  # untouched
    assert existing[0]["name"] == "Old"  # input list untouched


def test_adopt_ip_unknown_family_raises():
    with pytest.raises(ValueError):
        adopt_ip("10.0.0.1", "smarttv", known_families=KNOWN)


# ---------------------------------------------------------------------------
# unknown_candidates_delta (event wiring, pure)
# ---------------------------------------------------------------------------


def test_unknown_candidates_delta():
    pending = {"10.0.0.2": {}, "10.0.0.1": {}}
    assert unknown_candidates_delta(pending, None) == ["10.0.0.1", "10.0.0.2"]
    assert unknown_candidates_delta(pending, {"10.0.0.1"}) == ["10.0.0.2"]
    assert unknown_candidates_delta(pending, {"10.0.0.1", "10.0.0.2"}) == []
    # stale IPs (adopted/rejected meanwhile) are not re-announced
    assert unknown_candidates_delta({}, {"10.0.0.1"}) == []