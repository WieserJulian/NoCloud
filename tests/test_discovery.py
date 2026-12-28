"""Tests for LAN discovery (no Home Assistant, no real network)."""
from __future__ import annotations

import asyncio

import pytest

from custom_components.openhome import discovery
from custom_components.openhome.discovery import (
    DEFAULT_PROBE_PORTS,
    FAMILY_PROBE_PORTS,
    iter_hosts,
    ports_for_families,
    probe_port,
    scan_subnet,
)


class FakeWriter:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def install_fake_socket(monkeypatch, open_map: dict[str, set[int]]):
    """Patch ``asyncio.open_connection`` so only ports in *open_map* connect."""

    async def fake_open_connection(ip, port, **kwargs):
        if port in open_map.get(ip, set()):
            return object(), FakeWriter()
        raise ConnectionRefusedError(f"connection to {ip}:{port} refused")

    monkeypatch.setattr(discovery.asyncio, "open_connection", fake_open_connection)


def test_iter_hosts_small_subnet():
    hosts = list(iter_hosts("192.168.1.0/30"))
    assert hosts == ["192.168.1.1", "192.168.1.2"]


def test_iter_hosts_single_host():
    assert list(iter_hosts("10.0.0.7/32")) == ["10.0.0.7"]


def test_iter_hosts_invalid():
    with pytest.raises(ValueError):
        list(iter_hosts("not-a-subnet"))


def test_ports_for_families_deduplicates():
    ports = ports_for_families(["shelly", "camera"])
    assert set(ports) == {80, 443, 554}
    assert ports == tuple(sorted(ports))
    # unknown family falls back to the default set
    assert ports_for_families(["nonexistent"]) == DEFAULT_PROBE_PORTS
    assert set(FAMILY_PROBE_PORTS["tuya"]) == {6668}


async def test_probe_port_open_and_closed(monkeypatch):
    install_fake_socket(monkeypatch, {"192.168.1.5": {80}})
    assert await probe_port("192.168.1.5", 80, timeout=0.2) is True
    assert await probe_port("192.168.1.5", 443, timeout=0.2) is False


async def test_scan_subnet_finds_open_ports(monkeypatch):
    open_map = {
        "192.168.1.1": {80},
        "192.168.1.2": {80, 443},
        "192.168.1.3": {6668},
    }
    install_fake_socket(monkeypatch, open_map)
    found = await scan_subnet(
        "192.168.1.0/29", ports=(80, 443, 6668), timeout=0.2, concurrency=8
    )
    assert found == {
        "192.168.1.1": [80],
        "192.168.1.2": [80, 443],
        "192.168.1.3": [6668],
    }


async def test_scan_subnet_exclude(monkeypatch):
    open_map = {"192.168.1.1": {80}, "192.168.1.2": {80}}
    install_fake_socket(monkeypatch, open_map)
    found = await scan_subnet(
        "192.168.1.0/29",
        ports=(80,),
        timeout=0.2,
        exclude=["192.168.1.1"],
    )
    assert "192.168.1.1" not in found
    assert "192.168.1.2" in found


async def test_scan_subnet_timeout_never_raises(monkeypatch):
    async def slow_open(ip, port, **kwargs):
        await asyncio.sleep(5)
        return object(), FakeWriter()

    monkeypatch.setattr(discovery.asyncio, "open_connection", slow_open)
    found = await scan_subnet(
        "192.168.1.0/30", ports=(80,), timeout=0.05, concurrency=4
    )
    assert found == {}