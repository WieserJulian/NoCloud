"""Tests for the hub facade (no Home Assistant required)."""
from __future__ import annotations

import textwrap

import pytest

from custom_components.openhome_local.api import OpenHomeHub
from custom_components.openhome_local.const import (
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
)
from custom_components.openhome_local.drivers.base import BaseDriver
from custom_components.openhome_local.models import EntityType, OpenHomeEntity

SAMPLE_YAML = textwrap.dedent(
    """
    - ip: 192.168.1.184
      family: fakefam
      model: "Fake Plug"
      name: "Test Steckdose"
      ports: [80]
      local: true
    - ip: 192.168.1.179
      family: fakefam
      model: "Cloud Only"
      local: false
      cloud_only_reason: "nur Cloud"
    """
)


class FakeDriver(BaseDriver):
    family = "fakefam"
    friendly_name = "Fake"

    def __init__(self):
        self.commands: list[tuple[str, str, object]] = []
        self.entities = [
            OpenHomeEntity(
                key="switch:0",
                entity_type=EntityType.SWITCH,
                name="Relais",
                device_ip="192.168.1.184",
                family="fakefam",
                state=False,
                writable=True,
            ),
            OpenHomeEntity(
                key="power",
                entity_type=EntityType.SENSOR,
                name="Leistung",
                device_ip="192.168.1.184",
                family="fakefam",
                state=12.5,
                unit="W",
            ),
        ]

    async def probe(self, hass, device):
        return True

    async def async_update(self, device):
        if device.local:
            return list(self.entities)
        return []

    async def async_command(self, device, key, value):
        self.commands.append((device.ip, key, value))


@pytest.fixture()
def hub(tmp_path):
    path = tmp_path / "inventory.yaml"
    path.write_text(SAMPLE_YAML, encoding="utf-8")
    driver = FakeDriver()
    instance = OpenHomeHub(
        subnet="192.168.1.0/24",
        scan_interval=60,
        enabled_families=["fakefam"],
        ignored_ips=[],
        inventory_path=path,
        drivers={"fakefam": driver},
        discovery_enabled=False,
    )
    instance._fake_driver = driver
    return instance


async def test_hub_loads_inventory(hub):
    assert len(hub.devices) == 2
    assert hub.device("192.168.1.184").name == "Test Steckdose"
    assert hub.device("192.168.1.999") is None


async def test_refresh_populates_entities(hub):
    changed = await hub.async_refresh()
    assert changed is True
    sensors = hub.entities(EntityType.SENSOR)
    switches = hub.entities(EntityType.SWITCH)
    assert len(sensors) == 1 and len(switches) == 1
    assert sensors[0].unit == "W"


async def test_command_dispatch(hub):
    await hub.async_refresh()
    await hub.async_command("192.168.1.184", "switch:0", True)
    assert hub._fake_driver.commands == [("192.168.1.184", "switch:0", True)]


async def test_command_unknown_device_raises(hub):
    with pytest.raises(KeyError):
        await hub.async_command("192.168.1.185", "switch:0", True)


async def test_command_missing_driver_raises(tmp_path):
    path = tmp_path / "inventory.yaml"
    path.write_text(SAMPLE_YAML, encoding="utf-8")
    hub = OpenHomeHub(
        enabled_families=["fakefam"],
        ignored_ips=[],
        inventory_path=path,
        drivers={},  # no driver for fakefam
        discovery_enabled=False,
    )
    with pytest.raises(NotImplementedError):
        await hub.async_command("192.168.1.184", "switch:0", True)


async def test_listener_fires_on_change(hub):
    notifications = []
    hub.add_listener(lambda: notifications.append(1))

    await hub.async_refresh()  # entities appear -> changed
    assert notifications == [1]
    await hub.async_refresh()  # identical -> no change
    assert notifications == [1]

    hub.remove_listener(notifications.append)  # unknown callable is a no-op


async def test_from_config_defaults():
    hub = OpenHomeHub.from_config(
        {
            CONF_SUBNET: "10.1.1.0/24",
            CONF_SCAN_INTERVAL: 120,
            CONF_ENABLED_FAMILIES: ["fakefam"],
            CONF_IGNORED_IPS: ["10.1.1.51"],
        },
        inventory_path=None,
        drivers={"fakefam": FakeDriver()},
        discovery_enabled=False,
    )
    assert hub.engine.subnet == "10.1.1.0/24"
    assert hub.engine.scan_interval == 120
    assert hub.families == ["fakefam"]


async def test_summary(hub):
    await hub.async_refresh()
    summary = hub.summary()
    assert summary["total"] == 2
    assert summary["local"] == 1
    assert summary["cloud_only"] == 1
    assert summary["entities"] == 2
    assert summary["families_enabled"] == ["fakefam"]


# ---------------------------------------------------------------------------
# auto_adopt config option + inventory precedence
# ---------------------------------------------------------------------------


def _base_config(**extra):
    config = {
        CONF_SUBNET: "192.168.1.0/24",
        CONF_SCAN_INTERVAL: 60,
        CONF_ENABLED_FAMILIES: [],
        CONF_IGNORED_IPS: [],
    }
    config.update(extra)
    return config


def test_from_config_auto_adopt_defaults_true():
    hub = OpenHomeHub.from_config(
        _base_config(), discovery_enabled=False, drivers={}
    )
    assert hub.engine.auto_adopt is True


def test_from_config_auto_adopt_none_uses_default():
    hub = OpenHomeHub.from_config(
        _base_config(**{"auto_adopt": None}), discovery_enabled=False, drivers={}
    )
    assert hub.engine.auto_adopt is True


def test_from_config_auto_adopt_explicit_values():
    hub_off = OpenHomeHub.from_config(
        _base_config(auto_adopt=False), discovery_enabled=False, drivers={}
    )
    hub_on = OpenHomeHub.from_config(
        _base_config(auto_adopt=True), discovery_enabled=False, drivers={}
    )
    assert hub_off.engine.auto_adopt is False
    assert hub_on.engine.auto_adopt is True


def test_inventory_ips_cover_inventory_not_adopted(tmp_path):
    path = tmp_path / "inventory.yaml"
    path.write_text(SAMPLE_YAML, encoding="utf-8")
    hub = OpenHomeHub(
        inventory_path=path,
        adopted_devices=[{"ip": "192.168.1.185", "family": "shelly"}],
        discovery_enabled=False,
        drivers={},
    )
    # inventory-managed IPs are blocked from manual adoption ...
    assert hub.inventory_ips == frozenset({"192.168.1.184", "192.168.1.179"})
    # ... but user-adopted IPs may be re-adopted (same-IP replace)
    assert "192.168.1.185" not in hub.inventory_ips


def test_config_dir_inventory_takes_precedence(tmp_path):
    cfg_dir = tmp_path / "ha-config" / "openhome_local"
    cfg_dir.mkdir(parents=True)
    # a unique IP proves the config-dir file wins over any bundled inventory
    custom = textwrap.dedent(
        """
        - ip: 10.99.0.1
          family: shelly
          name: "Config Dir Plug"
          local: true
        """
    )
    (cfg_dir / "inventory.yaml").write_text(custom, encoding="utf-8")

    hub = OpenHomeHub(config_dir=str(cfg_dir), discovery_enabled=False, drivers={})

    assert hub.device("10.99.0.1") is not None
    assert hub.device("10.99.0.1").name == "Config Dir Plug"
    assert hub.inventory_ips == frozenset({"10.99.0.1"})


def test_config_dir_without_inventory_falls_back(tmp_path):
    # empty config dir -> bundled/dev layout inventory is used instead
    cfg_dir = tmp_path / "ha-config" / "openhome_local"
    cfg_dir.mkdir(parents=True)

    hub = OpenHomeHub(config_dir=str(cfg_dir), discovery_enabled=False, drivers={})

    # resolution never raises; it either finds a file or warns + empties
    assert isinstance(hub.inventory_ips, frozenset)


def test_take_auto_adoptions_delegates_to_engine(tmp_path):
    path = tmp_path / "inventory.yaml"
    path.write_text(SAMPLE_YAML, encoding="utf-8")
    hub = OpenHomeHub(inventory_path=path, discovery_enabled=False, drivers={})
    hub.engine.auto_adopted.append({"ip": "192.168.1.180", "family": "tuya"})
    assert hub.take_auto_adoptions() == [{"ip": "192.168.1.180", "family": "tuya"}]
    assert hub.take_auto_adoptions() == []