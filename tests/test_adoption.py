"""Tests for the pure adoption/rejection helpers (no Home Assistant)."""
from __future__ import annotations

import json

import pytest

from custom_components.openhome_local.adoption import (
    adopt_guard,
    adopt_ip,
    apply_adoptions,
    auto_adoptable,
    build_adopted_device,
    merge_adopted_devices,
    merge_rejected,
    reject_ip,
    unknown_candidates_delta,
)
from custom_components.openhome_local.const import (
    AUTO_ADOPT_FAMILIES,
    CLOUD_ONLY_FAMILIES,
    FAMILIES,
)
from custom_components.openhome_local.registry import DeviceRegistry

KNOWN = {"shelly", "tuya", "camera", "meross", "energy", "climate", "infra"}

PENDING = {
    "ip": "192.168.1.177",
    "ports": [80, 6668],
    "family_hint": "tuya",
    "confidence": "high",
    "evidence": ["port-only hint: high -> tuya"],
}


# ---------------------------------------------------------------------------
# build_adopted_device
# ---------------------------------------------------------------------------


def test_build_defaults():
    device = build_adopted_device("192.168.1.177", "shelly", known_families=KNOWN)
    assert device["ip"] == "192.168.1.177"
    assert device["family"] == "shelly"
    assert device["name"] == "OpenHome shelly 177"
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
    device = build_adopted_device("192.168.1.177", "tuya", known_families=KNOWN)
    json.dumps(device)  # must not raise


def test_build_merges_hint():
    device = build_adopted_device(
        "192.168.1.177", "tuya", hint=PENDING, known_families=KNOWN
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
        "192.168.1.177", "tuya", ports=[8080], hint=PENDING, known_families=KNOWN
    )
    assert device["ports"] == [8080]


def test_build_hint_without_data_keeps_attrs_clean():
    device = build_adopted_device(
        "10.0.0.9", "shelly", hint={"ip": "10.0.0.9"}, known_families=KNOWN
    )
    assert device["attrs"] == {}


# ---------------------------------------------------------------------------
# B4: strict IP validation / B5: attrs JSON-safety (leak-free errors)
# ---------------------------------------------------------------------------

SECRET = "hunter2-token-abc123"


class _Opaque:
    """Non-JSON object whose repr deliberately looks secret-bearing."""

    def __repr__(self) -> str:
        return f"<_Opaque secret={SECRET}>"


@pytest.mark.parametrize("bad", ["not-an-ip", "999.1.1.1", "1.2.3", "", "   "])
def test_build_rejects_garbage_ips(bad):
    with pytest.raises(ValueError) as exc_info:
        build_adopted_device(bad, "shelly", known_families=KNOWN)
    assert "Invalid IP address" in str(exc_info.value)


def test_build_invalid_ip_message_contains_only_the_ip():
    with pytest.raises(ValueError) as exc_info:
        build_adopted_device("not-an-ip", "shelly", known_families=KNOWN)
    message = str(exc_info.value)
    assert "not-an-ip" in message
    # IP validation runs BEFORE any attrs merge — no attrs content can leak
    assert SECRET not in message


def test_build_accepts_valid_ipv4_and_ipv6():
    device = build_adopted_device("192.168.1.178", "shelly", known_families=KNOWN)
    assert device["ip"] == "192.168.1.178"
    device6 = build_adopted_device("fe80::1", "shelly", known_families=KNOWN)
    assert device6["ip"] == "fe80::1"  # IPv6 is NOT rejected
    json.dumps(device6)


def test_build_strips_whitespace_around_ip():
    device = build_adopted_device(
        "  192.168.1.178  ", "shelly", known_families=KNOWN
    )
    assert device["ip"] == "192.168.1.178"


def test_build_attrs_set_raises_without_leaking_value():
    with pytest.raises(ValueError) as exc_info:
        build_adopted_device(
            "10.0.0.1", "shelly", attrs={"tokens": {SECRET}}, known_families=KNOWN
        )
    message = str(exc_info.value)
    assert "set" in message  # the TYPE NAME is reported ...
    assert SECRET not in message  # ... the VALUE never is


def test_build_attrs_object_raises_without_leaking_value():
    with pytest.raises(ValueError) as exc_info:
        build_adopted_device(
            "10.0.0.1", "shelly", attrs={"cfg": _Opaque()}, known_families=KNOWN
        )
    message = str(exc_info.value)
    assert "_Opaque" in message  # type name only ...
    assert SECRET not in message  # ... not even via repr()


def test_build_attrs_bytes_raises_without_leaking_value():
    with pytest.raises(ValueError) as exc_info:
        build_adopted_device(
            "10.0.0.1",
            "shelly",
            attrs={"raw": SECRET.encode()},
            known_families=KNOWN,
        )
    message = str(exc_info.value)
    assert "bytes" in message
    assert SECRET not in message


def test_build_attrs_unsafe_value_in_nested_dict_raises():
    with pytest.raises(ValueError) as exc_info:
        build_adopted_device(
            "10.0.0.1",
            "shelly",
            attrs={"config": {"password": SECRET, "tags": {SECRET}}},
            known_families=KNOWN,
        )
    message = str(exc_info.value)
    assert "config.tags" in message  # key path is included ...
    assert SECRET not in message  # ... value content is not


def test_build_attrs_valid_json_types_pass():
    device = build_adopted_device(
        "10.0.0.1",
        "shelly",
        attrs={
            "s": "text",
            "i": 42,
            "f": 1.5,
            "b": True,
            "n": None,
            "list": [1, "two", None, {"deep": [False]}],
        },
        known_families=KNOWN,
    )
    assert device["attrs"]["list"][3]["deep"] == [False]
    json.dumps(device)


def test_build_discovery_merge_stays_json_safe():
    device = build_adopted_device(
        "192.168.1.177", "tuya", hint=PENDING, known_families=KNOWN
    )
    json.dumps(device)
    assert device["attrs"]["discovery"]["evidence"] == [
        "port-only hint: high -> tuya"
    ]


def test_build_unsafe_hint_evidence_raises_after_merge():
    """Defense in depth: even hint-sourced evidence is JSON-checked post-merge."""
    unsafe_hint = {**PENDING, "evidence": [SECRET, {SECRET}]}
    with pytest.raises(ValueError) as exc_info:
        build_adopted_device(
            "192.168.1.177", "tuya", hint=unsafe_hint, known_families=KNOWN
        )
    assert SECRET not in str(exc_info.value)


# ---------------------------------------------------------------------------
# apply_adoptions
# ---------------------------------------------------------------------------


def test_apply_adoptions_into_registry():
    registry = DeviceRegistry()
    added = apply_adoptions(
        registry,
        [build_adopted_device("192.168.1.177", "shelly", known_families=KNOWN)],
    )
    assert len(added) == 1
    device = registry.get("192.168.1.177")
    assert device is not None
    assert device.family == "shelly"
    assert device.name == "OpenHome shelly 177"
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
        "192.168.1.177",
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
        "192.168.1.177", "tuya", pending=PENDING, known_families=KNOWN
    )
    assert device["ports"] == [80, 6668]
    assert device["attrs"]["discovery"]["family_hint"] == "tuya"


def test_adopt_ip_replaces_same_ip_entry():
    existing = [
        {"ip": "192.168.1.177", "family": "shelly", "name": "Old"},
        {"ip": "10.0.0.1", "family": "camera"},
    ]
    device, updated = adopt_ip(
        "192.168.1.177", "tuya", adopted_devices=existing, known_families=KNOWN
    )
    assert len(updated) == 2  # no duplicate for the same IP
    by_ip = {entry["ip"]: entry for entry in updated}
    assert by_ip["192.168.1.177"] is device
    assert device["family"] == "tuya"
    assert by_ip["10.0.0.1"]["family"] == "camera"  # untouched
    assert existing[0]["name"] == "Old"  # input list untouched


def test_adopt_ip_unknown_family_raises():
    with pytest.raises(ValueError):
        adopt_ip("10.0.0.1", "smarttv", known_families=KNOWN)


def test_adopt_ip_invalid_ip_raises():
    with pytest.raises(ValueError) as exc_info:
        adopt_ip("not-an-ip", "shelly", known_families=KNOWN)
    assert "Invalid IP address" in str(exc_info.value)


def test_adopt_ip_unsafe_attrs_raises_without_leaking():
    with pytest.raises(ValueError) as exc_info:
        adopt_ip("10.0.0.1", "shelly", attrs={"t": {SECRET}}, known_families=KNOWN)
    assert "set" in str(exc_info.value)
    assert SECRET not in str(exc_info.value)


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


# ---------------------------------------------------------------------------
# auto_adoptable (pure auto-adoption policy)
# ---------------------------------------------------------------------------


def test_auto_adoptable_high_confidence_local_family():
    assert auto_adoptable("shelly", "high") is True
    assert auto_adoptable("tuya", "high") is True


def test_auto_adoptable_needs_high_confidence():
    assert auto_adoptable("shelly", "medium") is False
    assert auto_adoptable("shelly", "low") is False


def test_auto_adoptable_needs_family_hint():
    assert auto_adoptable(None, "high") is False
    assert auto_adoptable("", "high") is False


def test_auto_adoptable_never_cloud_only():
    for family in CLOUD_ONLY_FAMILIES:
        assert auto_adoptable(family, "high") is False, family


def test_auto_adoptable_respects_allowed_subset():
    assert auto_adoptable("shelly", "high", allowed_families={"tuya"}) is False
    assert auto_adoptable("tuya", "high", allowed_families={"tuya"}) is True


def test_auto_adopt_families_are_local_and_not_cloud_only():
    local = {fid for fid, meta in FAMILIES.items() if meta.get("local")}
    assert AUTO_ADOPT_FAMILIES == local - set(CLOUD_ONLY_FAMILIES)
    assert "shelly" in AUTO_ADOPT_FAMILIES
    assert not AUTO_ADOPT_FAMILIES & set(CLOUD_ONLY_FAMILIES)


# ---------------------------------------------------------------------------
# merge_adopted_devices (persistence merge, pure)
# ---------------------------------------------------------------------------


def test_merge_adopted_devices_appends_new_ips():
    existing = [{"ip": "192.168.1.179", "family": "shelly"}]
    new = [{"ip": "192.168.1.177", "family": "tuya"}]
    merged = merge_adopted_devices(existing, new)
    assert [entry["ip"] for entry in merged] == ["192.168.1.179", "192.168.1.177"]


def test_merge_adopted_devices_same_ip_replaces_in_place():
    existing = [
        {"ip": "192.168.1.179", "family": "shelly", "name": "Old"},
        {"ip": "192.168.1.180", "family": "tuya"},
    ]
    new = [{"ip": "192.168.1.179", "family": "shelly", "name": "New"}]
    merged = merge_adopted_devices(existing, new)
    assert len(merged) == 2  # no duplicate
    assert merged[0]["name"] == "New"  # replaced, position kept
    assert merged[1]["ip"] == "192.168.1.180"


def test_merge_adopted_devices_idempotent():
    new = [{"ip": "192.168.1.177", "family": "tuya"}]
    once = merge_adopted_devices([], new)
    twice = merge_adopted_devices(once, new)
    assert once == twice


def test_merge_adopted_devices_skips_invalid_and_does_not_mutate():
    existing = [{"ip": "192.168.1.179", "family": "shelly"}]
    snapshot = [dict(entry) for entry in existing]
    merged = merge_adopted_devices(
        existing,
        [{"family": "shelly"}, {"ip": "  "}, "junk", None],
    )
    assert merged == snapshot  # nothing added, input untouched
    assert existing == snapshot


def test_merge_adopted_devices_none_existing():
    merged = merge_adopted_devices(None, [{"ip": "10.0.0.9", "family": "camera"}])
    assert merged == [{"ip": "10.0.0.9", "family": "camera"}]


# ---------------------------------------------------------------------------
# adopt_guard (service-level IP guard, pure)
# ---------------------------------------------------------------------------


def test_adopt_guard_blocks_ignored():
    assert adopt_guard("192.168.1.181", ignored=["192.168.1.181"]) is not None


def test_adopt_guard_blocks_rejected():
    assert adopt_guard("192.168.1.178", rejected=["192.168.1.178"]) is not None


def test_adopt_guard_blocks_inventory_known():
    assert adopt_guard("192.168.1.182", known=["192.168.1.182"]) is not None


def test_adopt_guard_allows_free_ip():
    assert (
        adopt_guard(
            "192.168.1.177",
            ignored=["192.168.1.181"],
            rejected=["192.168.1.178"],
            known=["192.168.1.182"],
        )
        is None
    )


def test_adopt_guard_strips_whitespace():
    assert adopt_guard(" 192.168.1.181 ", ignored=["192.168.1.181"]) is not None
    assert adopt_guard("192.168.1.177", known=[" 192.168.1.177 "]) is not None