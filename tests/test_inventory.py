"""Validate devices/inventory.example.yaml against the OpenHomeDevice schema.

Run with:  cd <repo-root> && python3 -m pytest tests/test_inventory.py -q

The repository ships a fictional EXAMPLE inventory (no real devices, IPs or
MACs); the integration itself does not require an inventory file — it
discovers devices by scanning the subnet at setup. These tests guard the
example's structure, subnet, family ids and the rule that every non-local
device carries a cloud_only_reason.
"""
from __future__ import annotations

import ipaddress
import pathlib
import sys

import pytest

# Same sys.path setup as tests/conftest.py so the test also works standalone.
ROOT = pathlib.Path(__file__).resolve().parents[1]  # .../openhome
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

yaml = pytest.importorskip("yaml")  # skip (not fail) when PyYAML is missing

from custom_components.openhome_local import const  # noqa: E402
from custom_components.openhome_local.models import OpenHomeDevice  # noqa: E402

INVENTORY_PATH = ROOT / "devices" / "inventory.example.yaml"
SUBNET = ipaddress.ip_network(const.DEFAULT_SUBNET)

# Every valid family id: local-capable families, cloud-only families,
# and "" for unassigned / externally-owned devices.
VALID_FAMILIES = set(const.FAMILIES) | set(const.CLOUD_ONLY_FAMILIES) | {""}

# Fields persisted per device (runtime fields of OpenHomeDevice excluded).
PERSISTED_FIELDS = {
    "ip": str,
    "mac": str,
    "family": str,
    "model": str,
    "name": str,
    "area": str,
    "ports": list,
    "local": bool,
    "cloud_only_reason": str,
    "notes": str,
}


@pytest.fixture(scope="module")
def inventory() -> list[dict]:
    """Load the device list from devices/inventory.yaml."""
    assert INVENTORY_PATH.is_file(), (
        f"{INVENTORY_PATH} missing — it ships with the repository"
    )
    data = yaml.safe_load(INVENTORY_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "inventory.yaml must be a mapping"
    devices = data.get("devices")
    assert isinstance(devices, list) and devices, "no devices in inventory"
    return devices


def test_inventory_file_exists() -> None:
    assert INVENTORY_PATH.is_file()


def test_entries_match_openhome_device_schema(inventory: list[dict]) -> None:
    """Every entry has the persisted OpenHomeDevice fields with right types."""
    for dev in inventory:
        ip = dev.get("ip", "<missing>")
        for key, typ in PERSISTED_FIELDS.items():
            assert key in dev, f"{ip}: missing field {key!r}"
            assert isinstance(dev[key], typ), (
                f"{ip}: field {key!r} must be {typ.__name__}, "
                f"got {type(dev[key]).__name__}"
            )
        assert all(isinstance(p, int) for p in dev["ports"]), (
            f"{ip}: ports must be ints"
        )
        # Schema compatibility: the dataclass must accept the persisted fields.
        OpenHomeDevice(**{k: dev[k] for k in PERSISTED_FIELDS})


def test_all_ips_in_target_subnet(inventory: list[dict]) -> None:
    for dev in inventory:
        addr = ipaddress.ip_address(dev["ip"])
        assert addr in SUBNET, f"{dev['ip']} not in {SUBNET}"


def test_family_values_are_known(inventory: list[dict]) -> None:
    for dev in inventory:
        assert dev["family"] in VALID_FAMILIES, (
            f"{dev['ip']}: unknown family {dev['family']!r}"
        )


def test_local_false_has_cloud_only_reason(inventory: list[dict]) -> None:
    for dev in inventory:
        if not dev["local"]:
            assert dev["cloud_only_reason"].strip(), (
                f"{dev['ip']}: local=False requires a cloud_only_reason"
            )


def test_family_local_flags_consistent(inventory: list[dict]) -> None:
    """Local-capable families must be local; cloud-only families must not.

    Tuya is the exception: devices without port 6668 stay family "tuya"
    but are flagged local=False.
    """
    for dev in inventory:
        fam = dev["family"]
        if fam in const.FAMILIES and fam != "tuya":
            assert const.FAMILIES[fam]["local"], f"{fam} must be local family"
            assert dev["local"], f"{dev['ip']}: family {fam} must be local"
        elif fam in const.CLOUD_ONLY_FAMILIES:
            assert not dev["local"], (
                f"{dev['ip']}: family {fam} is cloud-only, local must be False"
            )


def test_unique_ips(inventory: list[dict]) -> None:
    ips = [dev["ip"] for dev in inventory]
    assert len(ips) == len(set(ips)), "duplicate IPs in inventory"


def test_no_secrets_in_inventory(inventory: list[dict]) -> None:
    """Inventory must never contain credentials or keys."""
    forbidden = ("password", "passwd", "local_key", "localkey", "secret",
                 "token", "api_key")
    for dev in inventory:
        blob = " ".join(str(v) for v in dev.values()).lower()
        for word in forbidden:
            assert word not in blob, f"{dev['ip']}: contains {word!r}"