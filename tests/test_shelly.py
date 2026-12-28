"""Offline tests for the OpenHome Shelly driver.

All HTTP access is mocked: the driver funnels every request through
``ShellyDriver._request_json``, which the tests replace with a fake.
No real network traffic ever happens. Run with::

    cd openhome && python3 -m pytest tests/test_shelly.py -q
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import types

import pytest

from custom_components.openhome_local.drivers import shelly as shelly_mod
from custom_components.openhome_local.drivers.shelly import (
    POWER_FIELDS,
    ShellyApiError,
    ShellyConnectionError,
    ShellyDependencyError,
    ShellyDriver,
    _as_bool,
    _credentials,
    _first_number,
    _momentary_duration,
)
from custom_components.openhome_local.models import EntityType, OpenHomeDevice


def make_device(ip: str = "192.168.1.222", name: str = "Test Shelly",
                model: str = "Shelly Plus1PM", **attrs) -> OpenHomeDevice:
    """Build a test device (a Shelly Plus 1PM-like inventory entry)."""
    return OpenHomeDevice(
        ip=ip, name=name, model=model, family="shelly", attrs=attrs
    )


class FakeHttp:
    """Stand-in for ``ShellyDriver._request_json``.

    Consumes queued responses in call order; an ``Exception`` instance in
    the queue is raised. Extra calls raise ``AssertionError``.
    """

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def __call__(self, device, path, *, params=None, body=None,
                       timeout=None):
        self.calls.append(
            {"device": device, "path": path, "params": params, "body": body}
        )
        if not self.responses:
            raise AssertionError(f"unexpected HTTP call: {path}")
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def install_fake_aiohttp(monkeypatch, status=200, body=None, raise_exc=None):
    """Inject a fake ``aiohttp`` module; returns the request call log."""
    calls: list[dict] = []

    class FakeClientTimeout:
        def __init__(self, total=None):
            self.total = total

    class FakeBasicAuth:
        def __init__(self, login, password):
            self.login = login
            self.password = password

    class FakeResponse:
        def __init__(self, status, body):
            self.status = status
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def text(self):
            if isinstance(self._body, str):
                return self._body
            return json.dumps(self._body)

    class FakeSession:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def request(self, method, url, *, params=None, json=None, auth=None):
            calls.append(
                {"method": method, "url": url, "params": params,
                 "json": json, "auth": auth}
            )
            if raise_exc is not None:
                raise raise_exc
            return FakeResponse(status, body)

    fake_module = types.SimpleNamespace(
        ClientSession=FakeSession,
        ClientTimeout=FakeClientTimeout,
        BasicAuth=FakeBasicAuth,
        ClientError=type("ClientError", (Exception,), {}),
    )
    monkeypatch.setitem(sys.modules, "aiohttp", fake_module)
    return calls


# --- pure helpers -----------------------------------------------------------


def test_build_url():
    driver = ShellyDriver()
    device = make_device(ip="192.168.1.221")
    assert (
        driver._build_url(device, "rpc/Shelly.GetStatus")
        == "http://192.168.1.221:80/rpc/Shelly.GetStatus"
    )
    assert (
        driver._build_url(device, "/status")
        == "http://192.168.1.221:80/status"
    )


def test_credentials_variants():
    assert _credentials(make_device(
        shelly_auth={"username": "u1", "password": "p1"})) == ("u1", "p1")
    assert _credentials(make_device(
        shelly_username="u2", shelly_password="p2")) == ("u2", "p2")
    assert _credentials(make_device(username="u3")) == ("u3", "")
    assert _credentials(make_device(
        shelly={"username": "u4", "password": "p4"})) == ("u4", "p4")
    assert _credentials(make_device()) is None


def test_as_bool():
    assert _as_bool(True) is True
    assert _as_bool(False) is False
    assert _as_bool("on") is True
    assert _as_bool("OFF") is False
    assert _as_bool(1) is True
    assert _as_bool(0) is False
    assert _as_bool("banana") is None
    assert _as_bool(None) is None


def test_first_number():
    assert _first_number({"apower": 12.5}, POWER_FIELDS) == 12.5
    assert _first_number({"power": 3}, POWER_FIELDS) == 3.0
    # booleans are not measurements
    assert _first_number({"apower": True}, POWER_FIELDS) is None
    assert _first_number({}, POWER_FIELDS) is None


def test_momentary_duration():
    device = make_device()
    assert _momentary_duration("momentary", device) == 1.0
    assert _momentary_duration("momentary:2.5", device) == 2.5
    assert _momentary_duration(
        "momentary", make_device(shelly={"momentary_seconds": 0.25})
    ) == 0.25
    # never below the safety minimum
    assert _momentary_duration("momentary:0.001", device) == 0.05


# --- HTTP layer (fake aiohttp, still offline) --------------------------------


def test_request_json_get(monkeypatch):
    calls = install_fake_aiohttp(
        monkeypatch, status=200, body={"switch:0": {"output": True}}
    )
    driver = ShellyDriver()
    result = asyncio.run(
        driver._request_json(make_device(), "rpc/Shelly.GetStatus")
    )
    assert result == {"switch:0": {"output": True}}
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == (
        "http://192.168.1.222:80/rpc/Shelly.GetStatus"
    )
    assert calls[0]["auth"] is None


def test_request_json_post_with_basic_auth(monkeypatch):
    calls = install_fake_aiohttp(monkeypatch, status=200, body={"was_on": False})
    driver = ShellyDriver()
    device = make_device(shelly_auth={"username": "user", "password": "pw"})
    result = asyncio.run(
        driver._request_json(
            device, "rpc/Switch.Set", body={"id": 0, "on": True}
        )
    )
    assert result == {"was_on": False}
    assert calls[0]["method"] == "POST"
    assert calls[0]["json"] == {"id": 0, "on": True}
    assert calls[0]["auth"].login == "user"
    assert calls[0]["auth"].password == "pw"


def test_request_json_http_error(monkeypatch):
    install_fake_aiohttp(monkeypatch, status=401, body={"error": "auth"})
    driver = ShellyDriver()
    with pytest.raises(ShellyApiError) as excinfo:
        asyncio.run(
            driver._request_json(make_device(), "rpc/Shelly.GetStatus")
        )
    assert excinfo.value.status == 401


def test_request_json_non_json_body(monkeypatch):
    install_fake_aiohttp(monkeypatch, status=200, body="<html>ok</html>")
    driver = ShellyDriver()
    result = asyncio.run(driver._request_json(make_device(), "relay/0"))
    assert result == {"_raw_text": "<html>ok</html>"}


def test_request_json_timeout(monkeypatch):
    install_fake_aiohttp(monkeypatch, raise_exc=asyncio.TimeoutError())
    driver = ShellyDriver()
    with pytest.raises(ShellyConnectionError, match="timeout"):
        asyncio.run(driver._request_json(make_device(), "rpc/X", timeout=1.0))


def test_request_json_connection_error(monkeypatch):
    install_fake_aiohttp(monkeypatch, raise_exc=OSError("network down"))
    driver = ShellyDriver()
    with pytest.raises(ShellyConnectionError, match="cannot reach"):
        asyncio.run(driver._request_json(make_device(), "rpc/X"))


def test_request_json_missing_aiohttp(monkeypatch):
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    driver = ShellyDriver()
    with pytest.raises(ShellyDependencyError, match="pip install aiohttp"):
        asyncio.run(driver._request_json(make_device(), "rpc/Shelly.GetStatus"))


# --- probe -------------------------------------------------------------------


def test_probe_enriches_device_info():
    driver = ShellyDriver()
    fake = FakeHttp({
        "id": "shellyplus1pm-020000000023",
        "mac": "02:00:00:00:00:23",
        "fw_id": "20240101-120000/v1.7.6",
        "model": "SNSW-001P16EU",
        "gen": 2,
        "device_name": "Shelly Plus1PM",
    })
    driver._request_json = fake

    async def main():
        device = make_device(name="", model="")
        assert await driver.probe(None, device) is True
        assert device.online is True
        shelly = device.attrs["shelly"]
        assert shelly["rpc"] is True
        assert shelly["model_hw"] == "SNSW-001P16EU"
        assert shelly["fw"] == "20240101-120000/v1.7.6"
        assert shelly["mac"] == "02:00:00:00:00:23"
        assert shelly["gen"] == 2
        assert device.mac == "02:00:00:00:00:23"
        assert device.name == "Shelly Plus1PM"
        assert len(fake.calls) == 1
        assert fake.calls[0]["path"] == "rpc/Shelly.GetDeviceInfo"

    asyncio.run(main())


def test_probe_falls_back_to_get_status():
    driver = ShellyDriver()
    fake = FakeHttp(
        {"error": {"code": -32601, "message": "Method not found"}},
        {"switch:0": {"output": False}},
    )
    driver._request_json = fake

    async def main():
        device = make_device()
        assert await driver.probe(None, device) is True
        assert device.attrs["shelly"]["rpc"] is True
        assert len(fake.calls) == 2
        assert fake.calls[1]["path"] == "rpc/Shelly.GetStatus"

    asyncio.run(main())


def test_probe_unreachable_returns_false():
    driver = ShellyDriver()
    fake = FakeHttp(
        ShellyConnectionError("down"),
        ShellyConnectionError("down"),
        ShellyConnectionError("down"),
    )
    driver._request_json = fake

    async def main():
        device = make_device()
        assert await driver.probe(None, device) is False
        assert device.online is False
        # GetDeviceInfo + GetStatus + legacy /status all tried
        assert len(fake.calls) == 3

    asyncio.run(main())


def test_probe_auth_required_returns_true():
    driver = ShellyDriver()
    fake = FakeHttp(ShellyApiError("HTTP 401", status=401))
    driver._request_json = fake

    async def main():
        device = make_device()
        assert await driver.probe(None, device) is True
        assert device.attrs["shelly"]["auth_required"] is True
        assert device.online is True
        # stops after the first 401 — no further requests
        assert len(fake.calls) == 1

    asyncio.run(main())


def test_probe_gen1_legacy_status():
    driver = ShellyDriver()
    fake = FakeHttp(
        {"error": {"code": -32601}},
        {"error": {"code": -32601}},
        {"things": [{"id": 0, "name": "switch", "ison": False}]},
    )
    driver._request_json = fake

    async def main():
        device = make_device()
        assert await driver.probe(None, device) is True
        assert device.attrs["shelly"]["gen"] == 1
        assert len(fake.calls) == 3
        assert fake.calls[2]["path"] == "status"

    asyncio.run(main())


# --- async_update -------------------------------------------------------------

PLUS1PM_STATUS = {
    "switch:0": {
        "id": 0,
        "source": "mqtt",
        "output": True,
        "apower": 43.2,
        "voltage": 231.5,
        "current": 0.19,
        "afreq": 50.0,
        "etotal": 12345.0,
    },
}


def test_update_plus1pm():
    driver = ShellyDriver()
    fake = FakeHttp(PLUS1PM_STATUS)
    driver._request_json = fake
    result: list = []

    async def main():
        result.extend(await driver.async_update(make_device()))

    asyncio.run(main())
    by_key = {e.key: e for e in result}
    assert set(by_key) == {"switch:0", "power:0", "voltage:0",
                           "current:0", "energy:0"}

    sw = by_key["switch:0"]
    assert sw.entity_type is EntityType.SWITCH
    assert sw.state is True
    assert sw.writable is True
    assert sw.device_ip == "192.168.1.222"
    assert sw.family == "shelly"

    assert by_key["power:0"].state == 43.2
    assert by_key["power:0"].unit == "W"
    assert by_key["power:0"].device_class == "power"
    assert by_key["power:0"].state_class == "measurement"
    assert by_key["voltage:0"].state == 231.5
    assert by_key["voltage:0"].unit == "V"
    assert by_key["voltage:0"].device_class == "voltage"
    assert by_key["current:0"].state == 0.19
    assert by_key["current:0"].unit == "A"
    assert by_key["current:0"].device_class == "current"
    # Wh -> kWh
    assert by_key["energy:0"].state == 12.345
    assert by_key["energy:0"].unit == "kWh"
    assert by_key["energy:0"].device_class == "energy"
    assert all(not e.writable for e in result if e is not sw)


def test_update_pro4pm_four_channels():
    driver = ShellyDriver()
    status = {
        f"switch:{i}": {"id": i, "output": False} for i in range(4)
    }
    for i in range(4):
        status[f"em:{i}"] = {
            "voltage": 230.0 + i,
            "current": 0.5 * i,
            "active_power": 100.0 * i,
            "total_act_energy": 5000.0 + i,
        }
    fake = FakeHttp(status)
    driver._request_json = fake
    result: list = []

    async def main():
        result.extend(await driver.async_update(make_device(ip="192.168.1.221")))

    asyncio.run(main())
    by_key = {e.key: e for e in result}
    assert len(result) == len(by_key) == 20  # 4 switches + 4x4 sensors
    assert by_key["switch:3"].state is False
    assert by_key["power:2"].state == 200.0
    assert by_key["energy:3"].state == 5.003  # 5003 Wh -> kWh
    assert by_key["voltage:1"].state == 231.0


def test_update_nested_em_channels():
    driver = ShellyDriver()
    status = {
        "switch:0": {"output": True},
        "em:0": {
            "a": {"voltage": 230.1, "current": 0.5, "active_power": 115.0},
            "b": {"voltage": 231.0, "current": 0.6, "active_power": 138.0},
        },
    }
    fake = FakeHttp(status)
    driver._request_json = fake
    result: list = []

    async def main():
        result.extend(await driver.async_update(make_device()))

    asyncio.run(main())
    by_key = {e.key: e for e in result}
    assert by_key["power:0:a"].state == 115.0
    assert by_key["power:0:b"].state == 138.0
    assert by_key["voltage:0:a"].state == 230.1
    assert "switch:0" in by_key


def test_update_gen1_relay_component():
    driver = ShellyDriver()
    fake = FakeHttp({"relay:0": {"ison": True}})
    driver._request_json = fake
    result: list = []

    async def main():
        result.extend(await driver.async_update(make_device()))

    asyncio.run(main())
    assert len(result) == 1
    assert result[0].key == "switch:0"
    assert result[0].state is True


def test_update_temperature_sensor():
    driver = ShellyDriver()
    fake = FakeHttp({"switch:0": {"output": False, "temperature": 55.6}})
    driver._request_json = fake
    result: list = []

    async def main():
        result.extend(await driver.async_update(make_device()))

    asyncio.run(main())
    by_key = {e.key: e for e in result}
    temp = by_key["temperature:0"]
    assert temp.state == 55.6
    assert temp.unit == "°C"
    assert temp.device_class == "temperature"


def test_update_error_returns_empty_list():
    driver = ShellyDriver()
    fake = FakeHttp(
        ShellyConnectionError("down"),
        ShellyConnectionError("down"),
    )
    driver._request_json = fake

    async def main():
        # RPC fails, legacy /status fallback fails too
        assert await driver.async_update(make_device()) == []

    asyncio.run(main())
    assert len(fake.calls) == 2


def test_update_timeout_returns_empty_list():
    driver = ShellyDriver()
    fake = FakeHttp(asyncio.TimeoutError(), asyncio.TimeoutError())
    driver._request_json = fake

    async def main():
        assert await driver.async_update(make_device()) == []

    asyncio.run(main())


def test_update_never_raises_on_unexpected_error():
    driver = ShellyDriver()
    fake = FakeHttp(RuntimeError("boom"), RuntimeError("boom"))
    driver._request_json = fake

    async def main():
        assert await driver.async_update(make_device()) == []

    asyncio.run(main())


def test_update_legacy_gen1_fallback():
    driver = ShellyDriver()
    fake = FakeHttp(
        ShellyApiError("HTTP 500", status=500),
        {"things": [
            {"id": 0, "name": "switch", "ison": False},
            {"id": 0, "name": "emeter", "voltage": 230.0, "current": 0.5,
             "active_power": 115.0, "total_act_energy": 2000.0},
        ]},
    )
    driver._request_json = fake
    result: list = []

    async def main():
        result.extend(await driver.async_update(make_device()))

    asyncio.run(main())
    by_key = {e.key: e for e in result}
    assert by_key["switch:0"].state is False
    assert by_key["power:0"].state == 115.0
    assert by_key["energy:0"].state == 2.0
    assert fake.calls[1]["path"] == "status"


# --- commands -----------------------------------------------------------------


def test_command_switch_on():
    driver = ShellyDriver()
    fake = FakeHttp({})
    driver._request_json = fake

    async def main():
        await driver.async_command(make_device(), "switch:0", True)

    asyncio.run(main())
    assert len(fake.calls) == 1
    assert fake.calls[0]["path"] == "rpc/Switch.Set"
    assert fake.calls[0]["body"] == {"id": 0, "on": True}


def test_command_switch_off_string():
    driver = ShellyDriver()
    fake = FakeHttp({})
    driver._request_json = fake

    async def main():
        await driver.async_command(make_device(), "switch:2", "off")

    asyncio.run(main())
    assert fake.calls[0]["body"] == {"id": 2, "on": False}


def test_command_momentary_pulses_and_auto_off():
    driver = ShellyDriver()
    fake = FakeHttp({}, {})
    driver._request_json = fake

    async def main():
        await driver.async_command(make_device(), "switch:0", "momentary:0.05")
        assert len(fake.calls) == 1
        assert fake.calls[0]["body"] == {"id": 0, "on": True}
        await asyncio.sleep(0.2)
        assert len(fake.calls) == 2
        assert fake.calls[1]["body"] == {"id": 0, "on": False}

    asyncio.run(main())


def test_command_momentary_default_duration_from_attrs():
    driver = ShellyDriver()
    fake = FakeHttp({}, {})
    driver._request_json = fake

    async def main():
        device = make_device(shelly={"momentary_seconds": 0.05})
        await driver.async_command(device, "switch:1", "momentary")
        await asyncio.sleep(0.2)
        assert len(fake.calls) == 2
        assert fake.calls[1]["body"] == {"id": 1, "on": False}

    asyncio.run(main())


def test_command_off_cancels_pending_momentary():
    driver = ShellyDriver()
    fake = FakeHttp({}, {})
    driver._request_json = fake

    async def main():
        device = make_device()
        await driver.async_command(device, "switch:0", "momentary:0.3")
        await driver.async_command(device, "switch:0", False)
        await asyncio.sleep(0.5)
        # on + off, but NO third (auto-off) call — timer was cancelled
        assert len(fake.calls) == 2
        assert fake.calls[1]["body"] == {"id": 0, "on": False}

    asyncio.run(main())


def test_async_close_cancels_momentary():
    driver = ShellyDriver()
    fake = FakeHttp({}, {})
    driver._request_json = fake

    async def main():
        device = make_device()
        await driver.async_command(device, "switch:0", "momentary:0.3")
        await driver.async_close(device)
        await asyncio.sleep(0.5)
        assert len(fake.calls) == 1  # only the initial "on"

    asyncio.run(main())


def test_command_invalid_key_raises():
    driver = ShellyDriver()
    fake = FakeHttp()
    driver._request_json = fake

    async def main():
        with pytest.raises(ValueError, match="switch:N"):
            await driver.async_command(make_device(), "button:0", True)

    asyncio.run(main())
    assert fake.calls == []


def test_command_invalid_value_raises():
    driver = ShellyDriver()
    fake = FakeHttp()
    driver._request_json = fake

    async def main():
        with pytest.raises(ValueError, match="momentary"):
            await driver.async_command(make_device(), "switch:0", "banana")

    asyncio.run(main())
    assert fake.calls == []


def test_command_gen1_legacy_fallback():
    driver = ShellyDriver()
    fake = FakeHttp(ShellyApiError("HTTP 404", status=404), {"ison": True})
    driver._request_json = fake

    async def main():
        device = make_device(shelly={"gen": 1})
        await driver.async_command(device, "switch:0", True)

    asyncio.run(main())
    assert len(fake.calls) == 2
    assert fake.calls[1]["path"] == "relay/0"
    assert fake.calls[1]["params"] == {"url": "turn=on"}


def test_command_gen2_does_not_use_legacy_fallback():
    driver = ShellyDriver()
    fake = FakeHttp(ShellyApiError("HTTP 404", status=404))
    driver._request_json = fake

    async def main():
        device = make_device(shelly={"gen": 2})
        with pytest.raises(ShellyApiError):
            await driver.async_command(device, "switch:0", True)

    asyncio.run(main())
    assert len(fake.calls) == 1


# --- registry & module hygiene ------------------------------------------------


def test_module_exposes_driver_singleton():
    assert shelly_mod.DRIVER is ShellyDriver
    assert ShellyDriver.family == "shelly"
    assert ShellyDriver.friendly_name == "Shelly"
    assert ShellyDriver.local_capable is True


def test_driver_registry_resolves_shelly():
    from custom_components.openhome_local.drivers import get_driver

    driver = get_driver("shelly")
    assert isinstance(driver, ShellyDriver)
    assert driver.family == "shelly"


def test_no_forbidden_top_level_imports():
    """No ``homeassistant`` imports and no third-party top-level imports.

    ``aiohttp`` must stay a lazy import inside methods.
    """
    source = pathlib.Path(shelly_mod.__file__).read_text(encoding="utf-8")
    allowed = {"__future__", "asyncio", "json", "logging", "typing"}
    for line in source.splitlines():
        # only column-0 import lines count as top-level
        if line.startswith("import ") or line.startswith("from "):
            if line.startswith("from ."):
                continue  # relative intra-package imports are fine
            assert "homeassistant" not in line, f"HA import: {line}"
            module = line.split()[1].split(".")[0]
            assert module in allowed, f"forbidden top-level import: {line}"
    # the lazy aiohttp import exists and is indented (inside a method)
    assert "\n        import aiohttp" in source
