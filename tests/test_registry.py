"""Tests for the device registry (no Home Assistant required)."""
from __future__ import annotations

import textwrap

import pytest

from custom_components.openhome_local.models import OpenHomeDevice
from custom_components.openhome_local.registry import (
    DeviceRegistry,
    load_inventory,
    parse_device,
)

SAMPLE_YAML = textwrap.dedent(
    """
    - ip: 192.168.1.184
      mac: "AA:BB:CC:DD:EE:01"
      family: shelly
      model: "Shelly Plus 1PM"
      name: "Badezimmer Steckdose"
      area: ""
      ports: [80]
      local: true
      cloud_only_reason: ""
      notes: "Testgeraet"
      unknown_extra_key: should-be-ignored
    - ip: 192.168.1.179
      family: tuya
      model: "Tuya Plug"
      local: false
      cloud_only_reason: "kein lokaler Port 6668"
    - ip: 192.168.1.186
      family: infra
      model: "FRITZ!Box"
      local: true
    """
)


@pytest.fixture()
def inventory_file(tmp_path):
    path = tmp_path / "inventory.yaml"
    path.write_text(SAMPLE_YAML, encoding="utf-8")
    return path


def test_load_inventory(inventory_file):
    devices = load_inventory(inventory_file)
    assert len(devices) == 3
    assert devices[0].ip == "192.168.1.184"
    assert devices[0].name == "Badezimmer Steckdose"
    assert devices[0].local is True
    # extra keys are tolerated and dropped
    assert not hasattr(devices[0], "unknown_extra_key")


def test_load_inventory_missing_file(tmp_path):
    assert load_inventory(tmp_path / "nope.yaml") == []


def test_load_inventory_not_a_list(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("ip: 1.2.3.4\n", encoding="utf-8")
    assert load_inventory(path) == []


def test_parse_device_tolerates_garbage():
    assert parse_device({}) is None
    assert parse_device(None) is None  # type: ignore[arg-type]
    assert parse_device({"ip": "192.168.1.181"}) is not None


@pytest.mark.parametrize("bad", ["not-an-ip", "999.1.1.1", "1.2.3", "192.168.1"])
def test_parse_device_rejects_garbage_ip(bad, caplog):
    assert parse_device({"ip": bad}) is None
    # tolerant + never raises: a warning (IP + reason only) is logged
    messages = [rec.getMessage() for rec in caplog.records]
    assert any(bad in msg for msg in messages)


def test_parse_device_rejects_non_string_ip():
    # YAML can hand us other scalars (e.g. `ip: 1.2` parses as a float) —
    # they must never be registered as devices
    assert parse_device({"ip": 1.2}) is None
    assert parse_device({"ip": ["192.168.1.181"]}) is None


def test_parse_device_valid_ip_is_normalized():
    device = parse_device({"ip": " 192.168.1.180 ", "family": "shelly"})
    assert device is not None
    assert device.ip == "192.168.1.180"  # stripped registry key


def test_parse_device_accepts_ipv6():
    device = parse_device({"ip": "fe80::1"})
    assert device is not None
    assert device.ip == "fe80::1"


def test_load_inventory_skips_bad_entries(tmp_path, caplog):
    path = tmp_path / "bad_ips.yaml"
    path.write_text(
        textwrap.dedent(
            """
            - ip: 192.168.1.184
              family: shelly
              name: Good
              local: true
            - ip: not-an-ip
              family: shelly
              name: Typo
              local: true
            - ip: 999.1.1.1
              family: tuya
              local: true
            """
        ),
        encoding="utf-8",
    )
    devices = load_inventory(path)
    # only the valid entry survives; garbage entries are skipped with warnings
    assert [device.ip for device in devices] == ["192.168.1.184"]
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("not-an-ip" in msg for msg in messages)
    assert any("999.1.1.1" in msg for msg in messages)


def test_registry_sorting_and_filtering(inventory_file):
    registry = DeviceRegistry(load_inventory(inventory_file))
    ips = [device.ip for device in registry.devices]
    assert ips == ["192.168.1.179", "192.168.1.184", "192.168.1.186"]

    local = registry.enabled()
    assert [device.ip for device in local] == ["192.168.1.184", "192.168.1.186"]

    shelly_only = registry.enabled(["shelly"])
    assert [device.ip for device in shelly_only] == ["192.168.1.184"]

    everything = registry.enabled(local_only=False)
    assert len(everything) == 3


def test_registry_ignored_ips():
    devices = [OpenHomeDevice(ip="192.168.1.187"), OpenHomeDevice(ip="192.168.1.183")]
    registry = DeviceRegistry(devices, ignored_ips=["192.168.1.187"])
    assert [device.ip for device in registry.devices] == ["192.168.1.183"]
    assert registry.get("192.168.1.187") is None


def test_merge_probe_updates_live_state():
    registry = DeviceRegistry([OpenHomeDevice(ip="192.168.1.184", family="shelly")])
    result = registry.merge_probe("192.168.1.184", online=True, discovered=True,
                                  attrs={"open_ports": [80]})
    assert result is not None
    assert result.online is True
    assert result.discovered is True
    assert result.attrs["open_ports"] == [80]
    assert registry.merge_probe("192.168.1.999") is None


def test_add_preserves_live_state():
    registry = DeviceRegistry([OpenHomeDevice(ip="192.168.1.184", family="shelly")])
    registry.merge_probe("192.168.1.184", online=True, discovered=True)
    registry.add(OpenHomeDevice(ip="192.168.1.184", family="shelly", model="v2"))
    device = registry.get("192.168.1.184")
    assert device.online is True
    assert device.discovered is True
    assert device.model == "v2"


def test_summary():
    registry = DeviceRegistry(load_inventory_from_fixture())
    summary = registry.summary()
    assert summary["total"] == 3
    assert summary["local"] == 2
    assert summary["cloud_only"] == 1
    assert summary["per_family"]["shelly"] == 1


def load_inventory_from_fixture():
    # small helper so test_summary stays independent of the fixture order
    import tempfile, pathlib

    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "inv.yaml"
        path.write_text(SAMPLE_YAML, encoding="utf-8")
        return load_inventory(path)