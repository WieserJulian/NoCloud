"""Tests for discovery -> unknown-host fingerprinting -> pending adoptions.

Uses a fake ``scan_subnet`` and a fake ``fingerprint_host`` (no network,
no Home Assistant). Also covers the hub-level wiring of adopted/rejected
config keys.
"""
from __future__ import annotations

import asyncio
import json
import textwrap

import pytest

from custom_components.openhome_local import coordinator
from custom_components.openhome_local.api import OpenHomeHub
from custom_components.openhome_local.const import (
    CONF_ADOPTED_DEVICES,
    CONF_AUTO_ADOPT,
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_REJECTED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
)
from custom_components.openhome_local.coordinator import HubEngine
from custom_components.openhome_local.fingerprint import FingerprintResult
from custom_components.openhome_local.models import OpenHomeDevice
from custom_components.openhome_local.registry import DeviceRegistry

UNKNOWN_IP = "192.168.1.177"
REJECTED_IP = "192.168.1.178"
KNOWN_IP = "192.168.1.180"


def make_engine(*, found=None, fingerprint=None):
    """Fake scan_subnet/fingerprint_host pair + call records."""
    state = {"scan_calls": 0, "fp_calls": [], "exclude_seen": None}

    async def fake_scan(subnet, ports=(), timeout=1.0, concurrency=64, exclude=()):
        state["scan_calls"] += 1
        state["exclude_seen"] = list(exclude)
        return dict(found or {})

    async def fake_fingerprint(ip, ports, timeout=2.0):
        state["fp_calls"].append(ip)
        if fingerprint is not None:
            return await fingerprint(ip, ports)
        return FingerprintResult("tuya", "high", ["port-only hint: high -> tuya"])

    return state, fake_scan, fake_fingerprint


def build(monkeypatch, registry, found=None, fingerprint=None, **engine_kwargs):
    state, fake_scan, fake_fingerprint = make_engine(
        found=found, fingerprint=fingerprint
    )
    monkeypatch.setattr(coordinator, "scan_subnet", fake_scan)
    monkeypatch.setattr(coordinator, "fingerprint_host", fake_fingerprint)
    engine = HubEngine(
        registry,
        families=[],
        subnet="192.168.1.0/24",
        discovery_enabled=True,
        **engine_kwargs,
    )
    return state, engine


# ---------------------------------------------------------------------------
# unknown hosts become pending adoptions
# ---------------------------------------------------------------------------


async def test_unknown_host_is_fingerprinted_and_pending(monkeypatch):
    registry = DeviceRegistry([OpenHomeDevice(ip=KNOWN_IP, family="shelly")])
    state, engine = build(
        monkeypatch,
        registry,
        found={UNKNOWN_IP: [80, 6668], KNOWN_IP: [80]},
    )

    changed = await engine.async_scan_once()

    assert changed is True
    assert state["fp_calls"] == [UNKNOWN_IP]  # known host not fingerprinted
    pending = engine.pending_adoptions[UNKNOWN_IP]
    assert pending == {
        "ip": UNKNOWN_IP,
        "ports": [80, 6668],
        "family_hint": "tuya",
        "confidence": "high",
        "evidence": ["port-only hint: high -> tuya"],
    }
    json.dumps(engine.pending_adoptions)  # JSON-serializable for logs/events


async def test_second_cycle_does_not_refingerprint(monkeypatch):
    registry = DeviceRegistry()
    state, engine = build(monkeypatch, registry, found={UNKNOWN_IP: [6668]})

    assert await engine.async_scan_once() is True  # candidate appears
    changed = await engine.async_scan_once()  # same host again
    assert changed is False
    assert state["fp_calls"] == [UNKNOWN_IP]  # fingerprinted exactly once
    assert engine.pending_adoptions.keys() == {UNKNOWN_IP}


async def test_fingerprint_failure_is_isolated(monkeypatch):
    registry = DeviceRegistry()

    async def broken(ip, ports):
        raise RuntimeError("boom")

    _state, engine = build(monkeypatch, registry, found={UNKNOWN_IP: [80]}, fingerprint=broken)

    changed = await engine.async_scan_once()

    assert changed is True
    # fallback entry stored (low confidence), discovery keeps working
    pending = engine.pending_adoptions[UNKNOWN_IP]
    assert pending["family_hint"] is None
    assert pending["confidence"] == "low"


# ---------------------------------------------------------------------------
# rejection / exclusion
# ---------------------------------------------------------------------------


async def test_rejected_ip_is_never_fingerprinted(monkeypatch):
    registry = DeviceRegistry()
    state, engine = build(
        monkeypatch,
        registry,
        found={UNKNOWN_IP: [80], REJECTED_IP: [80]},
        rejected_ips=[REJECTED_IP],
    )

    await engine.async_scan_once()

    assert state["fp_calls"] == [UNKNOWN_IP]
    assert REJECTED_IP not in engine.pending_adoptions
    assert REJECTED_IP in engine.rejected_ips
    # rejected IPs are merged into the effective exclusion list (scan + fp)
    assert REJECTED_IP in engine.excluded_ips
    assert REJECTED_IP in state["exclude_seen"]


async def test_ignored_ip_is_never_fingerprinted(monkeypatch):
    registry = DeviceRegistry()
    state, engine = build(
        monkeypatch,
        registry,
        found={UNKNOWN_IP: [80], "192.168.1.187": [80]},
        excluded_ips=["192.168.1.187"],
    )

    await engine.async_scan_once()

    assert state["fp_calls"] == [UNKNOWN_IP]
    assert "192.168.1.187" not in engine.pending_adoptions


async def test_runtime_reject_stops_fingerprinting(monkeypatch):
    registry = DeviceRegistry()
    state, engine = build(monkeypatch, registry, found={UNKNOWN_IP: [80]})

    await engine.async_scan_once()
    assert UNKNOWN_IP in engine.pending_adoptions

    engine.reject_ip(UNKNOWN_IP)
    assert engine.pending_adoptions == {}  # pending cleared
    assert UNKNOWN_IP in engine.rejected_ips
    assert UNKNOWN_IP in engine.excluded_ips

    changed = await engine.async_scan_once()
    assert state["fp_calls"] == [UNKNOWN_IP]  # not fingerprinted again
    assert changed is False
    assert engine.pending_adoptions == {}


async def test_clear_pending_returns_entry(monkeypatch):
    registry = DeviceRegistry()
    _state, engine = build(monkeypatch, registry, found={UNKNOWN_IP: [80]})

    await engine.async_scan_once()
    entry = engine.clear_pending(UNKNOWN_IP)
    assert entry["ip"] == UNKNOWN_IP
    assert engine.pending_adoptions == {}
    assert engine.clear_pending(UNKNOWN_IP) is None  # idempotent


async def test_discovery_error_does_not_break_cycle(monkeypatch):
    registry = DeviceRegistry()

    async def broken_scan(*args, **kwargs):
        raise OSError("subnet unreachable")

    monkeypatch.setattr(coordinator, "scan_subnet", broken_scan)
    engine = HubEngine(
        registry, families=[], subnet="192.168.1.0/24", discovery_enabled=True
    )

    assert await engine.async_scan_once() is False  # never raises


# ---------------------------------------------------------------------------
# concurrency bound
# ---------------------------------------------------------------------------


async def test_fingerprint_concurrency_is_bounded(monkeypatch):
    registry = DeviceRegistry()
    found = {f"192.168.1.{i}": [80] for i in range(100, 140)}  # 40 hosts

    active = 0
    max_active = 0

    async def counting_fingerprint(ip, ports, timeout=2.0):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.001)
            return FingerprintResult()
        finally:
            active -= 1

    _state, engine = build(
        monkeypatch, registry, found=found, fingerprint=counting_fingerprint
    )

    await engine.async_scan_once()

    assert len(engine.pending_adoptions) == 40
    assert max_active > 0  # fingerprinting actually ran concurrently
    assert max_active <= coordinator.FINGERPRINT_CONCURRENCY


# ---------------------------------------------------------------------------
# hub wiring
# ---------------------------------------------------------------------------

SAMPLE_YAML = textwrap.dedent(
    """
    - ip: 192.168.1.184
      family: shelly
      model: "Plug S"
      name: "Test Steckdose"
      ports: [80]
      local: true
    """
)


def make_hub(tmp_path, config=None, **overrides):
    path = tmp_path / "inventory.yaml"
    path.write_text(SAMPLE_YAML, encoding="utf-8")
    data = {
        CONF_SUBNET: "192.168.1.0/24",
        CONF_SCAN_INTERVAL: 60,
        CONF_ENABLED_FAMILIES: ["shelly"],
        CONF_IGNORED_IPS: [],
    }
    data.update(config or {})
    overrides.setdefault("inventory_path", path)
    overrides.setdefault("drivers", {})
    overrides.setdefault("discovery_enabled", False)
    return OpenHomeHub.from_config(data, **overrides)


def test_hub_applies_adopted_devices_at_startup(tmp_path):
    adopted = [
        {
            "ip": "192.168.1.177",
            "family": "tuya",
            "name": "Steckdose Bad",
            "local": True,
            "ports": [6668],
            "attrs": {},
        }
    ]
    hub = make_hub(tmp_path, config={CONF_ADOPTED_DEVICES: adopted})
    device = hub.device("192.168.1.177")
    assert device is not None
    assert device.family == "tuya"
    assert device.name == "Steckdose Bad"
    assert hub.adopted_devices[0] is device


def test_hub_passes_rejected_ips_to_engine(tmp_path):
    hub = make_hub(tmp_path, config={CONF_REJECTED_IPS: [REJECTED_IP]})
    assert hub.engine.rejected_ips == [REJECTED_IP]
    assert REJECTED_IP in hub.engine.excluded_ips


def test_hub_pending_adoptions_delegates_to_engine(tmp_path):
    hub = make_hub(tmp_path)
    hub.engine.pending_adoptions[UNKNOWN_IP] = {"ip": UNKNOWN_IP}
    assert hub.pending_adoptions == {UNKNOWN_IP: {"ip": UNKNOWN_IP}}
    assert hub.clear_pending(UNKNOWN_IP)["ip"] == UNKNOWN_IP
    assert hub.pending_adoptions == {}


def test_from_config_defaults_have_no_adoptions(tmp_path):
    hub = make_hub(tmp_path)
    assert hub.adopted_devices == []
    assert hub.rejected_ips == []


# ---------------------------------------------------------------------------
# auto-adoption (high-confidence hosts adopted without user action)
# ---------------------------------------------------------------------------


async def test_auto_adopt_high_confidence_local_family(monkeypatch):
    registry = DeviceRegistry()
    # default fake fingerprint: tuya / high -> eligible for auto-adoption
    _state, engine = build(
        monkeypatch, registry, found={UNKNOWN_IP: [80, 6668]}, auto_adopt=True
    )

    changed = await engine.async_scan_once()

    assert changed is True
    assert engine.pending_adoptions == {}  # adopted, not pending
    assert len(engine.auto_adopted) == 1
    adopted = engine.auto_adopted[0]
    assert adopted["ip"] == UNKNOWN_IP
    assert adopted["family"] == "tuya"
    json.dumps(engine.auto_adopted)  # persistence-ready
    device = registry.get(UNKNOWN_IP)
    assert device is not None
    assert device.family == "tuya"


async def test_auto_adopt_disabled_leaves_pending(monkeypatch):
    registry = DeviceRegistry()
    _state, engine = build(monkeypatch, registry, found={UNKNOWN_IP: [80]})
    # engine default: auto_adopt False

    await engine.async_scan_once()

    assert UNKNOWN_IP in engine.pending_adoptions
    assert engine.auto_adopted == []
    assert registry.get(UNKNOWN_IP) is None


async def test_auto_adopt_low_confidence_stays_pending(monkeypatch):
    registry = DeviceRegistry()

    async def weak(ip, ports):
        return FingerprintResult("shelly", "medium", ["maybe"])

    _state, engine = build(
        monkeypatch,
        registry,
        found={UNKNOWN_IP: [80]},
        fingerprint=weak,
        auto_adopt=True,
    )

    await engine.async_scan_once()

    assert UNKNOWN_IP in engine.pending_adoptions
    assert engine.auto_adopted == []


@pytest.mark.parametrize(
    "hint",
    ["echo", "smarttv", "dreame", None],  # cloud-only families + no hint
)
async def test_auto_adopt_never_cloud_only_or_hintless(monkeypatch, hint):
    registry = DeviceRegistry()

    async def cloud(ip, ports):
        return FingerprintResult(hint, "high", ["signature"])

    _state, engine = build(
        monkeypatch,
        registry,
        found={UNKNOWN_IP: [80]},
        fingerprint=cloud,
        auto_adopt=True,
    )

    await engine.async_scan_once()

    assert UNKNOWN_IP in engine.pending_adoptions
    assert engine.auto_adopted == []


async def test_auto_adopt_never_touches_registered_ip(monkeypatch):
    registry = DeviceRegistry([OpenHomeDevice(ip=KNOWN_IP, family="shelly")])

    async def high_shelly(ip, ports):
        return FingerprintResult("shelly", "high", ["banner"])

    _state, engine = build(
        monkeypatch,
        registry,
        found={KNOWN_IP: [80]},  # registered -> filtered out of `unknown`
        fingerprint=high_shelly,
        auto_adopt=True,
    )

    await engine.async_scan_once()

    assert engine.auto_adopted == []
    assert engine.pending_adoptions == {}


async def test_take_auto_adoptions_drains_batch(monkeypatch):
    registry = DeviceRegistry()
    _state, engine = build(
        monkeypatch, registry, found={UNKNOWN_IP: [80]}, auto_adopt=True
    )

    await engine.async_scan_once()
    batch = engine.take_auto_adoptions()
    assert [entry["ip"] for entry in batch] == [UNKNOWN_IP]
    assert engine.take_auto_adoptions() == []  # drained


# ---------------------------------------------------------------------------
# in-flight tracking (m1: no host fingerprinted twice concurrently)
# ---------------------------------------------------------------------------


async def test_inflight_ip_is_not_fingerprinted_twice(monkeypatch):
    registry = DeviceRegistry()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def slow_fingerprint(ip, ports, timeout=2.0):
        calls.append(ip)
        started.set()
        await release.wait()
        return FingerprintResult()

    _state, engine = build(
        monkeypatch,
        registry,
        found={UNKNOWN_IP: [80]},
        fingerprint=slow_fingerprint,
    )

    task = asyncio.create_task(engine._fingerprint_unknown({UNKNOWN_IP: [80]}))
    await asyncio.wait_for(started.wait(), 1)
    assert engine._fingerprinting == {UNKNOWN_IP}  # marked BEFORE gathering

    # a concurrent cycle must skip the in-flight host entirely
    assert await engine._fingerprint_unknown({UNKNOWN_IP: [80]}) is False

    release.set()
    await task
    assert calls == [UNKNOWN_IP]
    assert engine._fingerprinting == set()  # cleaned up after completion
    assert UNKNOWN_IP in engine.pending_adoptions


async def test_inflight_cleanup_on_cancel(monkeypatch):
    registry = DeviceRegistry()
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fingerprint(ip, ports, timeout=2.0):
        started.set()
        await release.wait()
        return FingerprintResult()

    _state, engine = build(
        monkeypatch,
        registry,
        found={UNKNOWN_IP: [80]},
        fingerprint=slow_fingerprint,
    )

    task = asyncio.create_task(engine._fingerprint_unknown({UNKNOWN_IP: [80]}))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine._fingerprinting == set()  # finally-cleanup survived


# ---------------------------------------------------------------------------
# hub wiring: auto_adopt config option
# ---------------------------------------------------------------------------


def test_hub_auto_adopt_defaults_on(tmp_path):
    hub = make_hub(tmp_path)  # no CONF_AUTO_ADOPT in config
    assert hub.engine.auto_adopt is True


def test_hub_auto_adopt_explicit_off(tmp_path):
    hub = make_hub(tmp_path, config={CONF_AUTO_ADOPT: False})
    assert hub.engine.auto_adopt is False


def test_hub_take_auto_adoptions_delegates_to_engine(tmp_path):
    hub = make_hub(tmp_path)
    hub.engine.auto_adopted.append({"ip": UNKNOWN_IP, "family": "tuya"})
    assert hub.take_auto_adoptions() == [{"ip": UNKNOWN_IP, "family": "tuya"}]
    assert hub.take_auto_adoptions() == []