"""Offline tests for the OpenHome climate driver.

No network access: Modbus traffic is simulated with synthetic byte
frames over fake asyncio streams, MQTT via a monkeypatched
``_dyson_collect`` seam, HTTP via a monkeypatched ``_http_get`` seam.
Run with::

    cd openhome && python3 -m pytest tests/test_climate.py -q
"""
from __future__ import annotations

import asyncio
import json
import struct

import pytest

from custom_components.openhome_local.drivers import climate as climate_mod
from custom_components.openhome_local.drivers.climate import (
    LUXTRONIK_CORE_MAP,
    ClimateDriver,
    ModbusError,
    _build_read_request,
    _build_write_request,
    _decode_register,
    _flatten_json,
    _humanize,
    _slug,
)
from custom_components.openhome_local.models import EntityType, OpenHomeDevice


# ---------------------------------------------------------------------------
# helpers: fake Modbus streams + synthetic frames
# ---------------------------------------------------------------------------

def make_device(ip: str = "192.168.1.229", name: str = "Test climate",
                model: str = "", **attrs) -> OpenHomeDevice:
    return OpenHomeDevice(
        ip=ip, name=name, model=model, family="climate", attrs=attrs
    )


class FakeStreamReader:
    """Serves pre-canned response frames via readexactly()."""

    def __init__(self, frames: list[bytes]):
        self._buf = b"".join(frames)

    async def readexactly(self, n: int) -> bytes:
        if len(self._buf) < n:
            raise asyncio.IncompleteReadError(self._buf, n)
        data, self._buf = self._buf[:n], self._buf[n:]
        return data


class FakeStreamWriter:
    def __init__(self):
        self.written = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written += data

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


def mbap(tid: int, unit: int, pdu: bytes) -> bytes:
    """Wrap a PDU into a Modbus TCP frame."""
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


def fc3_response(tid: int, unit: int, values: list[int]) -> bytes:
    data = b"".join(struct.pack(">H", v) for v in values)
    pdu = struct.pack(">BB", 3, len(data)) + data
    return mbap(tid, unit, pdu)


def fc16_response(tid: int, unit: int, addr: int, count: int) -> bytes:
    return mbap(tid, unit, struct.pack(">BHH", 16, addr, count))


def exception_response(tid: int, unit: int, func: int, code: int) -> bytes:
    return mbap(tid, unit, struct.pack(">BB", func | 0x80, code))


def install_modbus(monkeypatch, frames: list[bytes],
                   connect_error: Exception | None = None):
    """Patch the Modbus seams so the driver talks to fake streams."""
    writer = FakeStreamWriter()

    async def fake_connect(host, port, timeout=climate_mod.MODBUS_TIMEOUT):
        if connect_error is not None:
            raise connect_error
        return FakeStreamReader(frames), writer

    monkeypatch.setattr(climate_mod, "_modbus_connect", fake_connect)
    return writer


def install_tcp(monkeypatch, connect_error: Exception | None = None):
    """Patch _open_tcp (used by the Dyson reachability probe)."""
    writer = FakeStreamWriter()

    async def fake_open(host, port, timeout):
        if connect_error is not None:
            raise connect_error
        return FakeStreamReader([]), writer

    monkeypatch.setattr(climate_mod, "_open_tcp", fake_open)
    return writer


def core_raw() -> list[int]:
    """Synthetic core-register raw values (0.1-scaled)."""
    return [
        0xFFCE,   # outdoor -5.0 °C (signed)
        220,      # inlet 22.0
        400,      # outlet 40.0
        300,      # condenser 30.0
        90,       # pressure 9.0 bar
        180,      # evap 18.0
        3500,     # compressor freq 350.0 Hz
        12345,    # compressor hours
    ]


# ---------------------------------------------------------------------------
# sub-type detection
# ---------------------------------------------------------------------------

def test_detect_subtype_explicit_attr_wins():
    dev = make_device(ip="192.168.1.229", name="Luxtronik WP",
                      climate_subtype="miele")
    dev.ports = [502]
    assert ClimateDriver.detect_subtype(dev) == "miele"


def test_detect_subtype_by_name_and_model():
    assert ClimateDriver.detect_subtype(
        make_device(name="Wärmepumpe luxtronik")) == "luxtronik"
    assert ClimateDriver.detect_subtype(
        make_device(name="Dyson Pure Cool")) == "dyson"
    assert ClimateDriver.detect_subtype(
        make_device(name="Miele kitchen")) == "miele"
    assert ClimateDriver.detect_subtype(
        make_device(model="Climax MQX-3")) == "climax"


def test_detect_subtype_by_vendor():
    dev = make_device(name="generic", attrs=None)
    dev.attrs = {"vendor": "Dyson"}
    assert ClimateDriver.detect_subtype(dev) == "dyson"


def test_detect_subtype_by_ports():
    dev = make_device(ip="10.0.0.9", name="unknown box")
    dev.ports = [502]
    assert ClimateDriver.detect_subtype(dev) == "luxtronik"
    dev.ports = [1883]
    assert ClimateDriver.detect_subtype(dev) == "dyson"
    dev.ports = []
    assert ClimateDriver.detect_subtype(dev) is None


def test_detect_subtype_ip_hints_last_resort(monkeypatch):
    from custom_components.openhome_local.drivers import climate as climate_mod

    # _IP_HINTS ships EMPTY (real network layouts are user-specific and
    # must not be published); exercise the last-resort mechanism with
    # synthetic entries.
    monkeypatch.setattr(
        climate_mod,
        "_IP_HINTS",
        {
            "192.168.1.229": "luxtronik",
            "192.168.1.231": "dyson",
            "192.168.1.232": "miele",
            "192.168.1.233": "climax",
        },
    )
    for ip, expected in (
        ("192.168.1.229", "luxtronik"),
        ("192.168.1.231", "dyson"),
        ("192.168.1.232", "miele"),
        ("192.168.1.233", "climax"),
    ):
        dev = make_device(ip=ip, name="")
        assert ClimateDriver.detect_subtype(dev) == expected


def test_driver_registry_alias():
    from custom_components.openhome_local.drivers import get_driver

    assert climate_mod.DRIVER is ClimateDriver
    inst = get_driver("climate")
    assert isinstance(inst, ClimateDriver)
    assert inst.family == "climate"


# ---------------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------------

async def test_probe_unknown_device_returns_false():
    dev = make_device(ip="10.9.9.9", name="mystery")
    assert await ClimateDriver().probe(None, dev) is False


async def test_probe_never_raises_on_broken_attrs():
    dev = make_device(climate_subtype="luxtronik", modbus_port="not-a-number")
    # int() inside the probe would raise -> probe must swallow it
    assert await ClimateDriver().probe(None, dev) is False


async def test_probe_luxtronik_fc3_ok(monkeypatch):
    dev = make_device(name="Luxtronik Wärmepumpe")
    install_modbus(monkeypatch, [fc3_response(1, 1, [42])])
    assert await ClimateDriver().probe(None, dev) is True
    assert dev.attrs["climate_subtype"] == "luxtronik"
    assert dev.attrs["luxtronik_register0"] == 42
    assert dev.attrs["luxtronik_unit"] == 1


async def test_probe_luxtronik_falls_back_to_fc4(monkeypatch):
    dev = make_device(name="Luxtronik Wärmepumpe")
    fc4_frame = mbap(1, 1, struct.pack(">BB", 4, 2) + struct.pack(">H", 7))
    install_modbus(monkeypatch, [
        exception_response(1, 1, 3, 1),   # FC3 illegal data address
        fc4_frame,                        # FC4 input-register answer
    ])
    assert await ClimateDriver().probe(None, dev) is True
    assert dev.attrs["luxtronik_register0"] == 7


async def test_probe_luxtronik_unreachable(monkeypatch):
    dev = make_device(name="Luxtronik Wärmepumpe")
    install_modbus(monkeypatch, [], connect_error=ConnectionRefusedError())
    assert await ClimateDriver().probe(None, dev) is False


async def test_probe_luxtronik_both_functions_fail(monkeypatch):
    dev = make_device(name="Luxtronik Wärmepumpe")
    install_modbus(monkeypatch, [
        exception_response(1, 1, 3, 1),
        exception_response(1, 1, 4, 1),
    ])
    assert await ClimateDriver().probe(None, dev) is False


async def test_probe_dyson_reachable_without_creds(monkeypatch):
    dev = make_device(ip="192.168.1.231", name="Dyson")
    install_tcp(monkeypatch)
    assert await ClimateDriver().probe(None, dev) is True
    assert dev.attrs["dyson_auth"] is True


async def test_probe_dyson_with_creds_flags_auth_false(monkeypatch):
    dev = make_device(ip="192.168.1.231", name="Dyson",
                      dyson_username="user", dyson_password="pw")
    install_tcp(monkeypatch)
    assert await ClimateDriver().probe(None, dev) is True
    assert dev.attrs["dyson_auth"] is False


async def test_probe_dyson_unreachable(monkeypatch):
    dev = make_device(ip="192.168.1.231", name="Dyson")
    install_tcp(monkeypatch, connect_error=TimeoutError())
    assert await ClimateDriver().probe(None, dev) is False


async def test_probe_miele_https_first(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele")
    calls = []

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        calls.append((url, verify))
        if url.startswith("https://"):
            return 200, "{}"
        return None, ""

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    assert await ClimateDriver().probe(None, dev) is True
    assert calls[0][0] == "https://192.168.1.232/api"
    assert calls[0][1] is False          # self-signed TLS -> no verify
    assert dev.attrs["miele_base"] == "https://192.168.1.232/api"


async def test_probe_miele_falls_back_to_http(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele")

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        if url.startswith("https://"):
            return None, ""
        return 200, "{}"

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    assert await ClimateDriver().probe(None, dev) is True
    assert dev.attrs["miele_base"] == "http://192.168.1.232/api"


async def test_probe_miele_unreachable(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele")

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        return None, ""

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    assert await ClimateDriver().probe(None, dev) is False


async def test_probe_climax_http_first(monkeypatch):
    dev = make_device(ip="192.168.1.233", name="Climax")

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        return 200, "<html/>"

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    assert await ClimateDriver().probe(None, dev) is True
    assert dev.attrs["climax_base"] == "http://192.168.1.233"


# ---------------------------------------------------------------------------
# async_update: Luxtronik
# ---------------------------------------------------------------------------

async def test_update_luxtronik_core_registers(monkeypatch):
    dev = make_device(name="Wärmepumpe", climate_subtype="luxtronik")
    install_modbus(monkeypatch, [fc3_response(1, 1, core_raw())])

    entities = await ClimateDriver().async_update(dev)
    by_key = {e.key: e for e in entities}

    assert "climate:main" in by_key
    main = by_key["climate:main"]
    assert main.entity_type == EntityType.CLIMATE
    assert main.state is None                     # no mode register configured
    assert "mode_note" in main.attributes
    assert main.attributes["outdoor_temperature"] == -5.0
    assert main.attributes["current_temperature"] == 40.0

    assert by_key["sensor:outdoor_temp"].state == -5.0   # signed decode
    assert by_key["sensor:inlet_temp"].state == 22.0
    assert by_key["sensor:outlet_temp"].state == 40.0
    assert by_key["sensor:pressure"].state == 9.0
    assert by_key["sensor:compressor_freq"].state == 350.0
    assert by_key["sensor:compressor_hours"].state == 12345
    assert by_key["sensor:outdoor_temp"].unit == "°C"
    assert by_key["sensor:pressure"].unit == "bar"


async def test_update_luxtronik_optional_registers(monkeypatch):
    dev = make_device(name="Wärmepumpe", climate_subtype="luxtronik",
                      luxtronik_registers={
                          "dhw_temp": 10, "set_temp": 11,
                          "mode": 12, "fault": 13,
                      })
    # read order: core, then LUX_OPTIONAL_DECODE order
    # (dhw_temp, set_temp, mode, fault)
    install_modbus(monkeypatch, [
        fc3_response(1, 1, core_raw()),
        fc3_response(1, 1, [450]),    # dhw 45.0 °C
        fc3_response(1, 1, [210]),    # set 21.0 °C
        fc3_response(1, 1, [1]),      # mode heat
        fc3_response(1, 1, [5]),      # fault code 5
    ])

    entities = await ClimateDriver().async_update(dev)
    by_key = {e.key: e for e in entities}

    assert by_key["climate:main"].state == "heat"
    assert "mode_note" not in by_key["climate:main"].attributes
    assert by_key["sensor:dhw_temp"].state == 45.0
    assert by_key["number:set_temp"].state == 21.0
    assert by_key["number:set_temp"].writable is False
    fault = by_key["binary_sensor:fault"]
    assert fault.state is True
    assert fault.attributes["fault_code"] == 5


async def test_update_luxtronik_write_registers_flag_writable(monkeypatch):
    dev = make_device(name="Wärmepumpe", climate_subtype="luxtronik",
                      luxtronik_registers={
                          "mode": 12, "write_mode": 12,
                          "set_temp": 11, "write_set_temp": 11,
                      })
    install_modbus(monkeypatch, [
        fc3_response(1, 1, core_raw()),
        fc3_response(1, 1, [210]),
        fc3_response(1, 1, [1]),
    ])
    entities = await ClimateDriver().async_update(dev)
    by_key = {e.key: e for e in entities}
    assert by_key["climate:main"].writable is True
    assert by_key["number:set_temp"].writable is True


async def test_update_luxtronik_core_exception_returns_empty(monkeypatch):
    dev = make_device(name="Wärmepumpe", climate_subtype="luxtronik")
    install_modbus(monkeypatch, [exception_response(1, 1, 3, 2)])
    assert await ClimateDriver().async_update(dev) == []


async def test_update_luxtronik_unreachable_returns_empty(monkeypatch):
    dev = make_device(name="Wärmepumpe", climate_subtype="luxtronik")
    install_modbus(monkeypatch, [], connect_error=OSError("no route"))
    assert await ClimateDriver().async_update(dev) == []


async def test_update_luxtronik_optional_register_failure_tolerated(
        monkeypatch):
    dev = make_device(name="Wärmepumpe", climate_subtype="luxtronik",
                      luxtronik_registers={"dhw_temp": 10, "mode": 12})
    install_modbus(monkeypatch, [
        fc3_response(1, 1, core_raw()),
        exception_response(1, 1, 3, 2),   # dhw not readable
        fc3_response(1, 1, [2]),          # mode dhw
    ])
    entities = await ClimateDriver().async_update(dev)
    by_key = {e.key: e for e in entities}
    assert "sensor:dhw_temp" not in by_key
    assert by_key["climate:main"].state == "dhw"


# ---------------------------------------------------------------------------
# async_update: Dyson
# ---------------------------------------------------------------------------

async def test_update_dyson_without_creds_is_unavailable(monkeypatch):
    dev = make_device(ip="192.168.1.231", name="Dyson", climate_subtype="dyson")

    async def boom(*args, **kwargs):  # must never be called
        raise AssertionError("_dyson_collect must not run without creds")

    monkeypatch.setattr(climate_mod, "_dyson_collect", boom)
    entities = await ClimateDriver().async_update(dev)
    assert len(entities) == 1
    ent = entities[0]
    assert ent.key == "climate:main"
    assert ent.available is False
    assert ent.attributes["dyson_auth"] is True
    hint = ent.attributes["hint"].lower()
    assert "dyson_username" in hint and "dyson_password" in hint
    assert dev.attrs["dyson_auth"] is True


async def test_update_dyson_parses_state_topics(monkeypatch):
    dev = make_device(ip="192.168.1.231", name="Dyson", climate_subtype="dyson",
                      dyson_serial="AB12-KW-DE",
                      dyson_username="user", dyson_password="pw")
    collected = {}

    async def fake_collect(host, port, username, password, topics,
                           timeout=climate_mod.MQTT_TIMEOUT):
        collected["args"] = (host, port, username, password, topics)
        return {
            "AB12-KW-DE/state": json.dumps(
                {"mode": "fan", "fanSpeed": 4, "filterLife": 60}),
            "AB12-KW-DE/status": json.dumps({"targetTemperature": 21.5}),
        }

    monkeypatch.setattr(climate_mod, "_dyson_collect", fake_collect)
    entities = await ClimateDriver().async_update(dev)
    by_key = {e.key: e for e in entities}

    host, port, user, pw, topics = collected["args"]
    assert (host, port) == ("192.168.1.231", 1883)
    assert (user, pw) == ("user", "pw")
    assert topics == ["AB12-KW-DE/state", "AB12-KW-DE/status"]

    assert by_key["climate:main"].state == "fan"
    assert by_key["climate:main"].available is True
    assert by_key["sensor:dyson-fanspeed"].state == 4
    assert by_key["sensor:dyson-filterlife"].state == 60
    assert by_key["sensor:dyson-targettemperature"].state == 21.5
    assert by_key["sensor:dyson-targettemperature"].unit == "°C"


async def test_update_dyson_collect_failure_returns_empty(monkeypatch):
    dev = make_device(ip="192.168.1.231", name="Dyson", climate_subtype="dyson",
                      dyson_username="user", dyson_password="pw")

    async def fail(*args, **kwargs):
        raise RuntimeError("broker rejected connection")

    monkeypatch.setattr(climate_mod, "_dyson_collect", fail)
    assert await ClimateDriver().async_update(dev) == []


async def test_update_dyson_unrecognised_payload_status_sensor(monkeypatch):
    dev = make_device(ip="192.168.1.231", name="Dyson", climate_subtype="dyson",
                      dyson_username="user", dyson_password="pw")

    async def fake_collect(*args, **kwargs):
        return {"AB12/state": "not json at all"}

    monkeypatch.setattr(climate_mod, "_dyson_collect", fake_collect)
    entities = await ClimateDriver().async_update(dev)
    assert len(entities) == 1
    assert entities[0].key == "dyson:status"
    assert entities[0].state == "online"


# ---------------------------------------------------------------------------
# async_update: Miele
# ---------------------------------------------------------------------------

async def test_update_miele_flattens_state_json(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele", climate_subtype="miele")
    seen = {}

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        seen["url"] = url
        return 200, json.dumps({
            "programPhase": {"active": 1.0},
            "temperature": {"target": 190.0},
        })

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    entities = await ClimateDriver().async_update(dev)
    assert seen["url"] == "https://192.168.1.232/api/state"
    by_key = {e.key: e for e in entities}
    assert by_key["sensor:miele-programphase-active"].state == 1.0
    temp = by_key["sensor:miele-temperature-target"]
    assert temp.state == 190.0 and temp.unit == "°C"
    for ent in entities:
        assert ent.attributes["sub_type"] == "miele"


async def test_update_miele_custom_status_path(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele", climate_subtype="miele",
                      miele_base="http://192.168.1.232/api",
                      miele_status_path="status")
    seen = {}

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        seen["url"] = url
        return 200, '{"active": true}'

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    await ClimateDriver().async_update(dev)
    assert seen["url"] == "http://192.168.1.232/api/status"


async def test_update_miele_http_error_returns_empty(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele", climate_subtype="miele")

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        return 404, "nope"

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    assert await ClimateDriver().async_update(dev) == []


async def test_update_miele_non_json_returns_empty(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele", climate_subtype="miele")

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        return 200, "<html>login</html>"

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    assert await ClimateDriver().async_update(dev) == []


async def test_update_miele_sensor_limit_15(monkeypatch):
    dev = make_device(ip="192.168.1.232", name="Miele", climate_subtype="miele")
    payload = {f"key{i}": float(i) for i in range(20)}

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        return 200, json.dumps(payload)

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    entities = await ClimateDriver().async_update(dev)
    assert len(entities) == 15


# ---------------------------------------------------------------------------
# async_update: Climax
# ---------------------------------------------------------------------------

async def test_update_climax_without_creds_is_unavailable():
    dev = make_device(ip="192.168.1.233", name="Climax",
                      climate_subtype="climax")
    entities = await ClimateDriver().async_update(dev)
    assert len(entities) == 1
    ent = entities[0]
    assert ent.key == "climate:main"
    assert ent.available is False
    hint = ent.attributes["hint"].lower()
    assert "configuration" in hint
    assert "climax_username" in hint and "climax_password" in hint


async def test_update_climax_parses_status_page(monkeypatch):
    dev = make_device(ip="192.168.1.233", name="Climax",
                      climate_subtype="climax",
                      climax_username="admin", climax_password="secret")
    seen = {}

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        seen["url"] = url
        seen["auth"] = auth
        if url.endswith("/status.htm"):
            return 200, "<html>Kühlbetrieb 18.5 °C</html>"
        return 404, ""

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    entities = await ClimateDriver().async_update(dev)
    by_key = {e.key: e for e in entities}
    assert seen["url"] == "http://192.168.1.233/status.htm"
    assert seen["auth"] == ("admin", "secret")
    assert by_key["climate:main"].state == "kühlbetrieb"
    assert by_key["sensor:climax-temperature"].state == 18.5


async def test_update_climax_falls_through_paths(monkeypatch):
    dev = make_device(ip="192.168.1.233", name="Climax",
                      climate_subtype="climax",
                      climax_username="admin", climax_password="secret")
    tried = []

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        tried.append(url)
        if url.endswith("/status.htm") or url.endswith("/status"):
            return 404, ""
        return 200, "<html>panel</html>"

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    entities = await ClimateDriver().async_update(dev)
    assert tried == [
        "http://192.168.1.233/status.htm",
        "http://192.168.1.233/status",
        "http://192.168.1.233/",
    ]
    # nothing recognised -> online status sensor with preview
    assert entities[0].key == "sensor:climax-status"
    assert entities[0].state == "online"
    assert "panel" in entities[0].attributes["preview"]


async def test_update_climax_all_paths_fail(monkeypatch):
    dev = make_device(ip="192.168.1.233", name="Climax",
                      climate_subtype="climax",
                      climax_username="admin", climax_password="secret")

    async def fake_get(url, timeout=climate_mod.HTTP_TIMEOUT,
                       auth=None, verify=True):
        return None, ""

    monkeypatch.setattr(climate_mod, "_http_get", fake_get)
    assert await ClimateDriver().async_update(dev) == []


async def test_update_unknown_subtype_returns_empty():
    dev = make_device(ip="10.9.9.9", name="mystery", climate_subtype="nope")
    assert await ClimateDriver().async_update(dev) == []


# ---------------------------------------------------------------------------
# commands (Luxtronik write path only)
# ---------------------------------------------------------------------------

def _parse_fc16_request(frame: bytes) -> tuple[int, int, list[int]]:
    """Extract (unit, address, values) from a written FC16 request."""
    func = frame[7]
    addr, count = struct.unpack(">HH", frame[8:12])
    byte_count = frame[12]
    values = list(struct.unpack(
        f">{byte_count // 2}H", frame[13:13 + byte_count]))
    assert func == 16
    return addr, count, values


async def test_command_luxtronik_set_temp(monkeypatch):
    dev = make_device(name="Wärmepumpe", climate_subtype="luxtronik",
                      luxtronik_registers={"write_set_temp": 100})
    writer = install_modbus(
        monkeypatch, [fc16_response(1, 1, 100, 1)])

    await ClimateDriver().async_command(dev, "number:set_temp", 22)
    addr, count, values = _parse_fc16_request(bytes(writer.written))
    assert (addr, count, values) == (100, 1, [220])   # 22 °C -> 220 (0.1)


async def test_command_luxtronik_set_temp_boundaries(monkeypatch):
    dev = make_device(name="WP", climate_subtype="luxtronik",
                      luxtronik_registers={"write_set_temp": 100})
    install_modbus(monkeypatch, [fc16_response(1, 1, 100, 1)] * 2)
    drv = ClimateDriver()
    await drv.async_command(dev, "number:set_temp", 5)
    await drv.async_command(dev, "number:set_temp", 60)


async def test_command_luxtronik_set_temp_out_of_range(monkeypatch):
    dev = make_device(name="WP", climate_subtype="luxtronik",
                      luxtronik_registers={"write_set_temp": 100})
    install_modbus(monkeypatch, [])
    with pytest.raises(ValueError):
        await ClimateDriver().async_command(dev, "number:set_temp", 100)
    with pytest.raises(ValueError):
        await ClimateDriver().async_command(dev, "number:set_temp", 1)
    with pytest.raises(ValueError):
        await ClimateDriver().async_command(dev, "number:set_temp", "warm")


async def test_command_luxtronik_mode(monkeypatch):
    dev = make_device(name="WP", climate_subtype="luxtronik",
                      luxtronik_registers={"write_mode": 50})
    writer = install_modbus(monkeypatch, [fc16_response(1, 1, 50, 1)])
    await ClimateDriver().async_command(dev, "climate:main", "heat")
    addr, _count, values = _parse_fc16_request(bytes(writer.written))
    assert addr == 50 and values == [1]


async def test_command_luxtronik_unknown_mode(monkeypatch):
    dev = make_device(name="WP", climate_subtype="luxtronik",
                      luxtronik_registers={"write_mode": 50})
    install_modbus(monkeypatch, [])
    with pytest.raises(ValueError):
        await ClimateDriver().async_command(dev, "climate:main", "turbo")


async def test_command_luxtronik_missing_write_register(monkeypatch):
    dev = make_device(name="WP", climate_subtype="luxtronik")
    install_modbus(monkeypatch, [])
    with pytest.raises(NotImplementedError):
        await ClimateDriver().async_command(dev, "climate:main", "heat")
    with pytest.raises(NotImplementedError):
        await ClimateDriver().async_command(dev, "number:set_temp", 21)


async def test_command_luxtronik_unknown_key(monkeypatch):
    dev = make_device(name="WP", climate_subtype="luxtronik",
                      luxtronik_registers={"write_mode": 50})
    install_modbus(monkeypatch, [])
    with pytest.raises(NotImplementedError):
        await ClimateDriver().async_command(dev, "switch:0", True)


async def test_command_read_only_subtypes_raise():
    drv = ClimateDriver()
    for subtype in ("dyson", "miele", "climax"):
        dev = make_device(climate_subtype=subtype)
        with pytest.raises(NotImplementedError):
            await drv.async_command(dev, "climate:main", "heat")


async def test_async_close_is_noop():
    dev = make_device()
    assert await ClimateDriver().async_close(dev) is None


# ---------------------------------------------------------------------------
# protocol / helper units
# ---------------------------------------------------------------------------

def test_build_read_request_frame():
    frame = _build_read_request(0x0101, 1, 3, 0, 8)
    tid, proto, length, unit = struct.unpack(">HHHB", frame[:7])
    assert (tid, proto, unit) == (0x0101, 0, 1)
    assert length == 6                      # pdu(5 bytes) + unit byte = 6
    func, addr, count = struct.unpack(">BHH", frame[7:12])
    assert (func, addr, count) == (3, 0, 8)


def test_build_write_request_frame():
    frame = _build_write_request(1, 1, 100, [220])
    func = frame[7]
    addr, count = struct.unpack(">HH", frame[8:12])
    byte_count = frame[12]
    value = struct.unpack(">H", frame[13:15])[0]
    assert func == 16 and addr == 100 and count == 1
    assert byte_count == 2 and value == 220


def test_decode_register_signed_and_unsigned():
    assert _decode_register(0xFFCE, 0.1, True) == -5.0
    assert _decode_register(0x0064, 0.1, True) == 10.0
    assert _decode_register(0xFFFF, 1.0, False) == 65535.0


def test_core_map_covers_expected_keys():
    keys = [entry[0] for entry in LUXTRONIK_CORE_MAP]
    assert keys == [
        "outdoor_temp", "inlet_temp", "outlet_temp", "condenser_temp",
        "pressure", "evap_temp", "compressor_freq", "compressor_hours",
    ]


def test_flatten_json_depth_and_types():
    # depth limit is 3: "a.b.c" is reached but its child "d" (depth 4)
    # is dropped; dicts themselves never produce entries.
    out = _flatten_json({"a": {"b": {"c": {"d": {"e": 1}}}}, "f": [2, "x"]})
    assert out == {"f[0]": 2, "f[1]": "x"}
    assert "a.b.c.d.e" not in out
    # three nesting levels do produce leaves
    out2 = _flatten_json({"x": {"y": {"z": 5}}})
    assert out2 == {"x.y.z": 5}


def test_slug_and_humanize():
    assert _slug("currentTemperature") == "currenttemperature"
    assert _slug("A/B!!") == "a-b"
    assert _slug("") == "item"
    assert _humanize("current_temperature") == "Current Temperature"
    assert _humanize("state.temperature.target") == "Target"


def test_modbus_error_is_exception():
    assert issubclass(ModbusError, Exception)