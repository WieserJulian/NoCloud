"""Tests for the polling engine (no Home Assistant required)."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.openhome_local.coordinator import MIN_SCAN_INTERVAL, HubEngine
from custom_components.openhome_local.drivers.base import BaseDriver
from custom_components.openhome_local.models import EntityType, OpenHomeDevice, OpenHomeEntity
from custom_components.openhome_local.registry import DeviceRegistry


class FakeDriver(BaseDriver):
    """Driver whose responses are scripted per test."""

    family = "fakefam"
    friendly_name = "Fake"

    def __init__(self, responses: dict[str, list] | None = None, raise_on: set | None = None):
        self.responses = responses or {}
        self.raise_on = raise_on or set()
        self.calls: list[str] = []
        self.commands: list[tuple[str, str, object]] = []

    async def probe(self, hass, device):
        return True

    async def async_update(self, device):
        self.calls.append(device.ip)
        if device.ip in self.raise_on:
            raise RuntimeError(f"boom {device.ip}")
        return list(self.responses.get(device.ip, []))

    async def async_command(self, device, key, value):
        self.commands.append((device.ip, key, value))


def make_device(ip: str, family: str = "fakefam", **kwargs) -> OpenHomeDevice:
    kwargs.setdefault("local", True)
    return OpenHomeDevice(ip=ip, family=family, **kwargs)


def make_entity(ip: str, key: str, state=None, **kwargs) -> OpenHomeEntity:
    return OpenHomeEntity(
        key=key,
        entity_type=EntityType.SENSOR,
        name=f"{key} on {ip}",
        device_ip=ip,
        family="fakefam",
        state=state,
        **kwargs,
    )


def build_engine(devices, driver=None, **kwargs):
    registry = DeviceRegistry(devices)
    drivers = {"fakefam": driver} if driver is not None else None
    return HubEngine(
        registry,
        families=["fakefam"],
        discovery_enabled=False,
        drivers=drivers,
        **kwargs,
    )


async def test_scan_stores_entities_and_marks_online():
    device = make_device("192.168.1.204")
    driver = FakeDriver({"192.168.1.204": [make_entity("192.168.1.204", "switch:0", True)]})
    engine = build_engine([device], driver)

    changed = await engine.async_scan_once()

    assert changed is True
    assert device.online is True
    assert len(engine.entities) == 1
    entity = next(iter(engine.entities.values()))
    assert entity.state is True
    assert entity.available is True


async def test_second_cycle_with_no_entities_marks_unavailable():
    device = make_device("192.168.1.204")
    driver = FakeDriver({"192.168.1.204": [make_entity("192.168.1.204", "switch:0", True)]})
    engine = build_engine([device], driver)

    await engine.async_scan_once()
    driver.responses["192.168.1.204"] = []  # device stops reporting
    changed = await engine.async_scan_once()

    assert changed is True
    assert device.online is False
    entity = next(iter(engine.entities.values()))
    assert entity.available is False  # kept, not deleted (stable ids)


async def test_state_changes_mutate_in_place():
    device = make_device("192.168.1.205")
    driver = FakeDriver({"192.168.1.205": [make_entity("192.168.1.205", "power", 10.0)]})
    engine = build_engine([device], driver)

    await engine.async_scan_once()
    stored = next(iter(engine.entities.values()))

    driver.responses["192.168.1.205"] = [make_entity("192.168.1.205", "power", 42.0)]
    changed = await engine.async_scan_once()

    assert changed is True
    assert len(engine.entities) == 1
    # same object identity -> HA entity wrappers stay valid
    assert next(iter(engine.entities.values())) is stored
    assert stored.state == 42.0


async def test_no_change_no_listener_call():
    device = make_device("192.168.1.177")
    entity = make_entity("192.168.1.177", "power", 7.0)
    driver = FakeDriver({"192.168.1.177": [entity]})
    notifications = []
    engine = build_engine([device], driver, on_update=lambda: notifications.append(1))

    await engine.async_scan_once()  # first scan: new entity -> changed
    assert notifications == [1]
    driver.responses["192.168.1.177"] = [make_entity("192.168.1.177", "power", 7.0)]
    changed = await engine.async_scan_once()  # identical -> no change
    assert changed is False
    assert notifications == [1]


async def test_error_isolation_between_devices():
    devices = [make_device("192.168.1.178"), make_device("192.168.1.177")]
    driver = FakeDriver(
        {"192.168.1.177": [make_entity("192.168.1.177", "power", 1.0)]},
        raise_on={"192.168.1.178"},
    )
    engine = build_engine(devices, driver)

    changed = await engine.async_scan_once()

    assert changed is True
    # registry iterates devices in IP-sorted order -> .177 before .178
    assert driver.calls == ["192.168.1.177", "192.168.1.178"]
    assert len(engine.entities) == 1  # only the healthy device produced entities


async def test_cloud_only_devices_are_never_polled():
    device = make_device("192.168.1.179", local=False)
    driver = FakeDriver({"192.168.1.179": [make_entity("192.168.1.179", "x", 1)]})
    engine = build_engine([device], driver)

    await engine.async_scan_once()

    assert driver.calls == []
    assert engine.entities == {}


async def test_scan_interval_is_clamped():
    engine = build_engine([], scan_interval=1)
    assert engine.scan_interval == MIN_SCAN_INTERVAL


async def test_discovery_updates_online_flags(monkeypatch):
    from custom_components.openhome_local import coordinator

    async def fake_scan(subnet, ports=(), timeout=1.0, concurrency=64, exclude=()):
        return {"192.168.1.180": [80]}

    monkeypatch.setattr(coordinator, "scan_subnet", fake_scan)
    devices = [make_device("192.168.1.180"), make_device("192.168.1.181")]
    registry = DeviceRegistry(devices)
    engine = HubEngine(
        registry,
        families=["fakefam"],
        subnet="192.168.1.0/24",
        discovery_enabled=True,
        drivers={"fakefam": FakeDriver()},
    )

    await engine.async_scan_once()

    assert registry.get("192.168.1.180").online is True
    assert registry.get("192.168.1.180").discovered is True
    assert registry.get("192.168.1.181").online is False


async def test_start_and_stop_loop():
    device = make_device("192.168.1.182")
    driver = FakeDriver({"192.168.1.182": [make_entity("192.168.1.182", "power", 5.0)]})
    engine = build_engine([device], driver, scan_interval=MIN_SCAN_INTERVAL)

    await engine.async_start()
    # give the first cycle a chance to run
    for _ in range(50):
        if engine.cycles >= 1:
            break
        await asyncio.sleep(0.02)
    await engine.async_stop()

    assert engine.cycles >= 1
    assert len(engine.entities) == 1