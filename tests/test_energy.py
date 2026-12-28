"""Offline unit tests for the OpenHome energy driver (Fronius + KEBA).

No network access anywhere: all HTTP goes through a monkeypatched
``_get_json`` choke point, Modbus framing is tested against fake in-memory
streams, and ``aiohttp`` is only exercised via the missing-dependency path.
"""
from __future__ import annotations

import asyncio
import struct
import sys

import pytest

from custom_components.openhome_local.drivers import energy
from custom_components.openhome_local.drivers.energy import (
    DRIVER,
    EnergyDependencyError,
    EnergyDriver,
    _coerce_state,
    _import_aiohttp,
    _keba_values,
    _modbus_read,
    _to_kwh,
    detect_subtype,
)
from custom_components.openhome_local.models import EntityType, OpenHomeDevice

# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------
POWERFLOW_FULL = {
    "Head": {"StatusCode": 0, "ApiVersion": "1.0"},
    "Body": {
        "Data": {
            "Site": {
                "P": 4200.0,
                "Meter": -1500.0,   # negative = export
                "Load": 900.0,
                "Reliability": 100,
            },
            "Inverter_1": {"P": 4200.0},
        }
    },
}

POWERFLOW_PARTIAL = {"Body": {"Data": {"Site": {"P": 3000.0}}}}

INVERTER_WH = {
    "Body": {
        "Data": {
            "1": {
                "EnergyCounter": {"Unit": "Wh", "Value": 12345678.0},
                "TotalDailyEnergy": {"Unit": "Wh", "Value": 3400.0},
            }
        }
    }
}

INVERTER_KWH = {
    "Body": {
        "Data": {
            "EnergyCounter": {"Unit": "kWh", "Value": 12345.7},
            "TotalDailyEnergy": {"Unit": "kWh", "Value": 3.4},
        }
    }
}


def _fronius(ip: str = "192.168.1.224", **attrs) -> OpenHomeDevice:
    return OpenHomeDevice(
        ip=ip,
        family="energy",
        model="Fronius Symo GEN24 100 Plus (Hybrid)",
        name="Fronius-Beispiel",
        ports=[80, 443, 5000],
        attrs=attrs,
    )


def _keba(ip: str = "192.168.1.225", **attrs) -> OpenHomeDevice:
    return OpenHomeDevice(
        ip=ip,
        family="energy",
        model="KEBA KeContact P30 Wallbox",
        ports=[80],
        attrs=attrs,
    )


class _FakeApi:
    """Stands in for ``EnergyDriver._get_json``; maps path -> payload."""

    def __init__(self, mapping: dict):
        self.mapping = mapping
        self.calls: list = []

    async def __call__(self, ip, path, params=None, timeout=energy.HTTP_TIMEOUT):
        self.calls.append((ip, path, params))
        return self.mapping.get(path)


class _FakeWriter:
    def __init__(self):
        self.written = b""

    def write(self, data):
        self.written += data

    async def drain(self):
        pass

    def close(self):
        pass


def _mbap_response(function: int, registers: list[int]) -> bytes:
    data = struct.pack(f">{len(registers)}H", *registers)
    pdu = struct.pack(">BB", function, len(data)) + data
    return struct.pack(">HHHB", 0x1234, 0, len(pdu) + 1, 1) + pdu


# --------------------------------------------------------------------------
# driver metadata / registry
# --------------------------------------------------------------------------
def test_driver_registry_exposes_class():
    from custom_components.openhome_local.drivers.base import BaseDriver

    assert DRIVER is EnergyDriver
    assert issubclass(DRIVER, BaseDriver)
    assert DRIVER.family == "energy"
    assert DRIVER.local_capable is True


def test_registry_lookup_by_family():
    from custom_components.openhome_local.drivers import get_driver

    assert isinstance(get_driver("energy"), EnergyDriver)


# --------------------------------------------------------------------------
# subtype detection
# --------------------------------------------------------------------------
def test_detect_subtype_fronius():
    assert detect_subtype(_fronius()) == "fronius"


def test_detect_subtype_keba():
    assert detect_subtype(_keba()) == "keba"


def test_detect_subtype_from_attrs():
    assert detect_subtype(OpenHomeDevice(ip="10.0.0.1", attrs={"subtype": "keba"})) == "keba"
    assert detect_subtype(OpenHomeDevice(ip="10.0.0.2", attrs={"brand": "fronius"})) == "fronius"


def test_detect_subtype_kecontact_text():
    dev = OpenHomeDevice(ip="10.0.0.3", model="KeContact P30")
    assert detect_subtype(dev) == "keba"


def test_detect_subtype_unknown_returns_none():
    assert detect_subtype(OpenHomeDevice(ip="10.0.0.4", model="Mystery")) is None


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------
def test_to_kwh_converts_wh():
    assert _to_kwh(12345678.0, "Wh") == 12345.678
    assert _to_kwh(3400, "Wh") == 3.4


def test_to_kwh_keeps_kwh_values():
    assert _to_kwh(12.3456, "kWh") == 12.346


def test_coerce_state():
    assert _coerce_state("charging") is True
    assert _coerce_state("idle") is False
    assert _coerce_state(True) is True
    assert _coerce_state(0) is False
    assert _coerce_state(2) is True
    assert _coerce_state("weird") is None
    assert _coerce_state(None) is None


def test_keba_values_nested_mapping():
    payload = {
        "Status": {
            "ChargingState": "charging",
            "Current": 13.5,
            "ChargingPower": 3100,
            "MaxCurrentAllowed": 10,
        }
    }
    assert _keba_values(payload) == {
        "charging_state": True,
        "current": 13.5,
        "power": 3100.0,
        "max_current": 10.0,
    }


def test_keba_values_empty_for_unknown_payload():
    assert _keba_values({"foo": "bar", "n": [1, 2]}) == {}


# --------------------------------------------------------------------------
# Fronius async_update (fixtures only, no network)
# --------------------------------------------------------------------------
async def test_fronius_update_full_payload(monkeypatch):
    drv = EnergyDriver()
    fake = _FakeApi(
        {
            energy.FRONIUS_POWERFLOW_PATH: POWERFLOW_FULL,
            energy.FRONIUS_INVERTER_PATH: INVERTER_WH,
        }
    )
    monkeypatch.setattr(drv, "_get_json", fake)
    entities = await drv.async_update(_fronius())
    by_key = {e.key: e for e in entities}

    assert set(by_key) == {
        "sensor:pv_power",
        "sensor:grid_power",
        "sensor:load_power",
        "sensor:pv_energy_today",
        "sensor:pv_energy_total",
    }
    pv = by_key["sensor:pv_power"]
    assert pv.state == 4200.0
    assert pv.unit == "W"
    assert pv.device_class == "power"
    assert pv.state_class == "measurement"
    assert pv.writable is False
    assert by_key["sensor:grid_power"].state == -1500.0  # export
    assert by_key["sensor:load_power"].state == 900.0

    total = by_key["sensor:pv_energy_total"]
    assert total.state == 12345.678  # Wh -> kWh
    assert total.unit == "kWh"
    assert total.device_class == "energy"
    assert total.state_class == "total_increasing"
    assert by_key["sensor:pv_energy_today"].state == 3.4

    # inverter endpoint got the documented query params
    assert fake.calls[1][2] == {"Scope": "Device", "DataSection": "Common"}


async def test_fronius_update_partial_site_skips_missing_fields(monkeypatch):
    drv = EnergyDriver()
    monkeypatch.setattr(
        drv, "_get_json", _FakeApi({energy.FRONIUS_POWERFLOW_PATH: POWERFLOW_PARTIAL})
    )
    entities = await drv.async_update(_fronius())
    assert [e.key for e in entities] == ["sensor:pv_power"]


async def test_fronius_energy_kwh_unit_not_divided(monkeypatch):
    drv = EnergyDriver()
    monkeypatch.setattr(
        drv, "_get_json", _FakeApi({energy.FRONIUS_INVERTER_PATH: INVERTER_KWH})
    )
    by_key = {e.key: e for e in await drv.async_update(_fronius())}
    assert by_key["sensor:pv_energy_total"].state == 12345.7
    assert by_key["sensor:pv_energy_today"].state == 3.4


async def test_fronius_update_no_data_returns_empty(monkeypatch):
    drv = EnergyDriver()
    monkeypatch.setattr(drv, "_get_json", _FakeApi({}))
    assert await drv.async_update(_fronius()) == []


async def test_fronius_update_never_raises(monkeypatch):
    drv = EnergyDriver()

    async def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(drv, "_get_json", boom)
    assert await drv.async_update(_fronius()) == []


# --------------------------------------------------------------------------
# Fronius probe / heartbeat
# --------------------------------------------------------------------------
async def test_probe_fronius_success_enriches_device(monkeypatch):
    drv = EnergyDriver()

    async def ok_tcp(host, port, timeout=None):
        assert (host, port) == ("192.168.1.224", 80)
        return True

    async def ok_heartbeat(device):
        return True

    monkeypatch.setattr(drv, "_tcp_ok", ok_tcp)
    monkeypatch.setattr(drv, "_fronius_heartbeat", ok_heartbeat)
    dev = _fronius()
    assert await drv.probe(None, dev) is True
    assert dev.online is True
    assert dev.attrs["subtype"] == "fronius"


async def test_fronius_heartbeat_success_flag(monkeypatch):
    drv = EnergyDriver()
    monkeypatch.setattr(
        drv, "_get_json", _FakeApi({energy.FRONIUS_HEARTBEAT_PATH: {"Success": True}})
    )
    assert await drv._fronius_heartbeat(_fronius()) is True


async def test_fronius_heartbeat_falls_back_to_powerflow(monkeypatch):
    """Older firmware has no /api/heartbeat -> powerflow as fallback."""
    drv = EnergyDriver()
    fake = _FakeApi(
        {
            energy.FRONIUS_HEARTBEAT_PATH: None,
            energy.FRONIUS_POWERFLOW_PATH: POWERFLOW_FULL,
        }
    )
    monkeypatch.setattr(drv, "_get_json", fake)
    dev = _fronius(ip="192.168.1.223")
    assert await drv._fronius_heartbeat(dev) is True
    assert [c[1] for c in fake.calls] == [
        energy.FRONIUS_HEARTBEAT_PATH,
        energy.FRONIUS_POWERFLOW_PATH,
    ]


async def test_fronius_heartbeat_false_when_nothing_answers(monkeypatch):
    drv = EnergyDriver()
    monkeypatch.setattr(drv, "_get_json", _FakeApi({}))
    assert await drv._fronius_heartbeat(_fronius()) is False


# --------------------------------------------------------------------------
# KEBA probe
# --------------------------------------------------------------------------
async def test_probe_keba_success(monkeypatch):
    drv = EnergyDriver()

    async def ok_tcp(host, port, timeout=None):
        assert port == 80
        return True

    async def ok_http(device):
        return True

    monkeypatch.setattr(drv, "_tcp_ok", ok_tcp)
    monkeypatch.setattr(drv, "_keba_http_ok", ok_http)
    dev = _keba()
    assert await drv.probe(None, dev) is True
    assert dev.online is True
    assert dev.attrs["subtype"] == "keba"


async def test_probe_keba_silent_http_returns_false(monkeypatch):
    drv = EnergyDriver()

    async def ok_tcp(host, port, timeout=None):
        return True

    async def silent_http(device):
        return False

    monkeypatch.setattr(drv, "_tcp_ok", ok_tcp)
    monkeypatch.setattr(drv, "_keba_http_ok", silent_http)
    dev = _keba()
    assert await drv.probe(None, dev) is False
    assert dev.online is False


async def test_probe_tcp_closed_returns_false(monkeypatch):
    drv = EnergyDriver()

    async def closed_tcp(host, port, timeout=None):
        return False

    monkeypatch.setattr(drv, "_tcp_ok", closed_tcp)
    assert await drv.probe(None, _fronius()) is False


async def test_probe_unknown_device_never_touches_network(monkeypatch):
    drv = EnergyDriver()

    async def fail_tcp(*args, **kwargs):
        raise AssertionError("TCP probe must not run for unknown devices")

    monkeypatch.setattr(drv, "_tcp_ok", fail_tcp)
    dev = OpenHomeDevice(ip="10.0.0.9", family="energy", model="Mystery")
    assert await drv.probe(None, dev) is False


async def test_probe_never_raises(monkeypatch):
    drv = EnergyDriver()

    async def bad_tcp(*args, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr(drv, "_tcp_ok", bad_tcp)
    assert await drv.probe(None, _keba()) is False


# --------------------------------------------------------------------------
# KEBA update (endpoint mapping, best effort)
# --------------------------------------------------------------------------
async def test_keba_update_maps_first_endpoint_with_data(monkeypatch):
    drv = EnergyDriver()
    fake = _FakeApi(
        {
            "/api/externalCharging": {"chargingState": "charging", "current": 13.5},
            "/status": {"never": "reached"},
        }
    )
    monkeypatch.setattr(drv, "_get_json", fake)
    entities = await drv.async_update(_keba())
    by_key = {e.key: e for e in entities}

    assert set(by_key) == {"switch:charging_enabled", "sensor:current"}
    switch = by_key["switch:charging_enabled"]
    assert switch.entity_type == EntityType.SWITCH
    assert switch.state is True
    assert switch.writable is True
    cur = by_key["sensor:current"]
    assert cur.state == 13.5
    assert cur.unit == "A"
    assert cur.device_class == "current"
    # polling stops after the first endpoint that yielded data
    assert [c[1] for c in fake.calls] == ["/api/externalCharging"]


async def test_keba_update_custom_endpoints_attr(monkeypatch):
    drv = EnergyDriver()
    fake = _FakeApi({"/my/status": {"power": 2200}})
    monkeypatch.setattr(drv, "_get_json", fake)
    dev = _keba(keba_endpoints=["/nope", "/my/status"])
    entities = await drv.async_update(dev)
    assert [e.key for e in entities] == ["sensor:charging_power"]
    assert entities[0].state == 2200.0
    assert entities[0].unit == "W"
    assert [c[1] for c in fake.calls] == ["/nope", "/my/status"]


async def test_keba_update_max_current_number_entity(monkeypatch):
    drv = EnergyDriver()
    monkeypatch.setattr(drv, "_get_json", _FakeApi({"/status": {"maxCurrent": 10}}))
    ent = (await drv.async_update(_keba()))[0]
    assert ent.key == "number:max_current"
    assert ent.entity_type == EntityType.NUMBER
    assert ent.state == 10.0
    assert ent.unit == "A"
    assert ent.writable is True
    assert ent.attributes == {"min": 6.0, "max": 32.0, "step": 1.0}


async def test_keba_max_current_custom_limits(monkeypatch):
    drv = EnergyDriver()
    monkeypatch.setattr(drv, "_get_json", _FakeApi({"/status": {"maxCurrent": 8}}))
    dev = _keba(keba_max_current_limits={"min": 6, "max": 16, "step": 2})
    ent = (await drv.async_update(dev))[0]
    assert ent.attributes == {"min": 6.0, "max": 16.0, "step": 2.0}


async def test_keba_update_nothing_parseable_returns_empty(monkeypatch):
    drv = EnergyDriver()
    fake = _FakeApi(
        {
            "/api/externalCharging": {"html-ish": "<html>...</html>"},
            "/status": None,
            "/data/status.htm": {"unrelated": 42},
        }
    )
    monkeypatch.setattr(drv, "_get_json", fake)
    # device stays reachable via probe, but entities are empty
    assert await drv.async_update(_keba()) == []
    assert len(fake.calls) == 3  # all default endpoints tried


async def test_keba_update_never_raises(monkeypatch):
    drv = EnergyDriver()

    async def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(drv, "_get_json", boom)
    assert await drv.async_update(_keba()) == []


async def test_update_unknown_device_skips_http(monkeypatch):
    drv = EnergyDriver()
    fake = _FakeApi({})
    monkeypatch.setattr(drv, "_get_json", fake)
    dev = OpenHomeDevice(ip="10.0.0.9", family="energy", model="Mystery")
    assert await drv.async_update(dev) == []
    assert fake.calls == []


# --------------------------------------------------------------------------
# Modbus option (fake streams — stdlib client, no network)
# --------------------------------------------------------------------------
async def test_modbus_read_request_and_response_framing(monkeypatch):
    reader = asyncio.StreamReader()
    reader.feed_data(_mbap_response(4, [500]))
    reader.feed_eof()
    writer = _FakeWriter()

    async def fake_open(host, port, **kwargs):
        assert (host, port) == ("192.168.1.225", 502)
        return reader, writer

    monkeypatch.setattr(energy.asyncio, "open_connection", fake_open)
    assert await _modbus_read("192.168.1.225", 4, 300, 1) == [500]

    req = writer.written
    # MBAP header: random tid, protocol 0, length 6, unit 1
    tid, proto, length, unit = struct.unpack(">HHHB", req[:7])
    assert (proto, length, unit) == (0, 6, 1)
    assert isinstance(tid, int)
    # PDU: function 4, start 300, count 1
    assert struct.unpack(">BHH", req[7:12]) == (4, 300, 1)


async def test_modbus_exception_response_raises(monkeypatch):
    reader = asyncio.StreamReader()
    reader.feed_data(_mbap_response(0x84, [2]))  # error bit set
    reader.feed_eof()

    async def fake_open(host, port, **kwargs):
        return reader, _FakeWriter()

    monkeypatch.setattr(energy.asyncio, "open_connection", fake_open)
    with pytest.raises(ValueError):
        await _modbus_read("10.0.0.1", 4, 300, 1)


async def test_keba_modbus_values_feed_entities(monkeypatch):
    drv = EnergyDriver()
    dev = _keba(modbus_enabled=True)

    def _pair(registers):
        reader = asyncio.StreamReader()
        reader.feed_data(_mbap_response(4, registers))
        reader.feed_eof()
        return reader, _FakeWriter()

    # default map: status register 300 first, current register 302 (scale 0.1)
    pairs = [_pair([1]), _pair([135])]

    async def fake_open(host, port, **kwargs):
        assert port == 502
        return pairs.pop(0)

    monkeypatch.setattr(energy.asyncio, "open_connection", fake_open)
    monkeypatch.setattr(drv, "_get_json", _FakeApi({}))  # no HTTP data
    entities = await drv.async_update(dev)
    by_key = {e.key: e for e in entities}
    assert by_key["switch:charging_enabled"].state is True
    assert by_key["sensor:current"].state == pytest.approx(13.5)


async def test_keba_modbus_failure_does_not_break_update(monkeypatch):
    drv = EnergyDriver()
    dev = _keba(modbus_enabled=True)

    async def closed(*args, **kwargs):
        raise OSError("modbus port closed")

    monkeypatch.setattr(energy.asyncio, "open_connection", closed)
    monkeypatch.setattr(drv, "_get_json", _FakeApi({}))
    assert await drv.async_update(dev) == []


# --------------------------------------------------------------------------
# missing aiohttp (lazy import contract)
# --------------------------------------------------------------------------
def test_import_aiohttp_missing_raises_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    with pytest.raises(EnergyDependencyError, match="pip install aiohttp"):
        _import_aiohttp()


async def test_update_returns_empty_when_aiohttp_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    drv = EnergyDriver()
    assert await drv.async_update(_fronius()) == []
    assert await drv.async_update(_keba()) == []


async def test_probe_returns_false_when_aiohttp_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    drv = EnergyDriver()

    async def ok_tcp(*args, **kwargs):
        return True

    monkeypatch.setattr(drv, "_tcp_ok", ok_tcp)
    assert await drv.probe(None, _fronius()) is False
    assert await drv.probe(None, _keba()) is False


# --------------------------------------------------------------------------
# write contract (KEBA only, opt-in path)
# --------------------------------------------------------------------------
async def test_command_fronius_is_read_only():
    drv = EnergyDriver()
    with pytest.raises(NotImplementedError):
        await drv.async_command(_fronius(), "sensor:pv_power", 1)


async def test_command_keba_without_path_configured_raises():
    drv = EnergyDriver()
    with pytest.raises(NotImplementedError, match="keba_command_path"):
        await drv.async_command(_keba(), "switch:charging_enabled", True)


async def test_command_unknown_key_raises():
    drv = EnergyDriver()
    dev = _keba(keba_command_path="/api/x")
    with pytest.raises(KeyError):
        await drv.async_command(dev, "sensor:current", 5)


async def test_command_keba_sends_params(monkeypatch):
    drv = EnergyDriver()
    dev = _keba(keba_command_path="/api/charge")
    fake = _FakeApi({"/api/charge": {"ok": True}})
    monkeypatch.setattr(drv, "_get_json", fake)

    await drv.async_command(dev, "switch:charging_enabled", True)
    assert fake.calls[-1] == ("192.168.1.225", "/api/charge", {"enable": "1"})
    await drv.async_command(dev, "number:max_current", 13.5)
    assert fake.calls[-1][2] == {"maxcurrent": "13.5"}


async def test_command_keba_no_answer_raises(monkeypatch):
    drv = EnergyDriver()
    dev = _keba(keba_command_path="/api/charge")
    monkeypatch.setattr(drv, "_get_json", _FakeApi({}))
    with pytest.raises(RuntimeError):
        await drv.async_command(dev, "switch:charging_enabled", False)


async def test_async_close_is_noop():
    assert await EnergyDriver().async_close(_keba()) is None
