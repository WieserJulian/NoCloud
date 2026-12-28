"""Offline unit tests for the OpenHome Meross driver.

No network access and no real ``paho-mqtt``: every I/O boundary sits in
two small driver methods (``_tcp_probe`` and ``_mqtt_exchange``) which
are monkeypatched per test. ``cryptography`` is available in the test
env but every crypto test degrades gracefully via ``importorskip``.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import sys
from pathlib import Path

import pytest

from custom_components.openhome_local.drivers import meross as meross_mod
from custom_components.openhome_local.drivers.meross import DRIVER, MerossDriver
from custom_components.openhome_local.models import EntityType, OpenHomeDevice

DRIVER_SRC = Path(meross_mod.__file__).read_text(encoding="utf-8")

FORBIDDEN_TOP_LEVEL = {"homeassistant", "paho", "cryptography"}


@pytest.fixture()
def driver() -> MerossDriver:
    return MerossDriver()


@pytest.fixture()
def device() -> OpenHomeDevice:
    return OpenHomeDevice(
        ip="192.168.1.220",
        mac="02:00:00:00:00:22",
        family="meross",
        model="Meross Smart Plug (MSS310)",
        name="Buecherregal",
        ports=[80],
        attrs={"local_key": "TESTKEY-not-a-real-key"},
    )


def _message(payload: dict, method: str = "getack") -> dict:
    """Wrap *payload* into a plausible Meross-style response message."""
    return {
        "header": {
            "namespace": "appliance",
            "messageid": "a" * 32,
            "payloadVersion": 1,
            "method": method,
            "from": "02:00:00:00:00:22",
            "timestamp": 1700000000,
        },
        "payload": payload,
    }


# --- module contract ----------------------------------------------------------


def test_no_forbidden_top_level_imports():
    """No top-level homeassistant/paho/cryptography imports (lazy only)."""
    tree = ast.parse(DRIVER_SRC)
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in FORBIDDEN_TOP_LEVEL
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            assert root not in FORBIDDEN_TOP_LEVEL


def test_driver_metadata():
    from custom_components.openhome_local.drivers.base import BaseDriver

    # The registry expects a *class* at ``DRIVER`` and instantiates it itself.
    assert DRIVER is MerossDriver
    assert issubclass(DRIVER, BaseDriver)
    assert DRIVER.family == "meross"
    assert DRIVER.local_capable is True
    assert DRIVER.friendly_name == "Meross"


def test_driver_registered_in_registry():
    from custom_components.openhome_local.drivers import get_driver

    inst = get_driver("meross")
    assert isinstance(inst, MerossDriver)


# --- identifiers / topics ------------------------------------------------------


def test_device_id_from_mac(device, driver):
    assert driver._device_id(device) == "020000000022"


def test_device_id_explicit_attr_wins(device, driver):
    device.attrs["device_id"] = "ABC123DEF"
    assert driver._device_id(device) == "abc123def"


def test_device_id_fallback_to_ip(device, driver):
    device.mac = ""
    assert driver._device_id(device) == "1921681220"


def test_client_id_is_mac_based(device, driver):
    assert "020000000022" in driver._client_id(device)


def test_topics_default(device, driver):
    assert driver._topics(device) == {
        "control": "appliance/020000000022.control",
        "state": "appliance/020000000022.state",
    }


def test_topics_override_via_attrs(device, driver):
    device.attrs["topics"] = {"control": "custom/c", "state": "custom/s"}
    assert driver._topics(device) == {
        "control": "custom/c",
        "state": "custom/s",
    }


# --- message building ----------------------------------------------------------


def test_build_header_fields(device, driver):
    header = driver._build_header(device, "get")
    assert header["namespace"] == "appliance"
    assert header["payloadVersion"] == 1
    assert header["method"] == "get"
    assert header["from"] == device.mac
    assert isinstance(header["timestamp"], int)
    assert len(header["messageid"]) == 32
    # messageid must be random per message
    assert driver._build_header(device, "get")["messageid"] != header["messageid"]


def test_build_message_unencrypted_passthrough(device, driver):
    payload = {"plug": {}}
    message = driver._build_message(device, "set", payload)
    assert message["payload"] == payload
    assert message["header"]["method"] == "set"


def test_build_message_encrypted(device, driver):
    pytest.importorskip("cryptography")
    device.attrs["encrypt"] = True
    message = driver._build_message(device, "get", {"plug": {}})
    assert "encrypt" in message["payload"]
    raw = base64.b64decode(message["payload"]["encrypt"])
    # 16 byte IV + whole-block ciphertext
    assert len(raw) >= 32
    assert (len(raw) - 16) % 16 == 0


# --- crypto primitives ----------------------------------------------------------


def test_pkcs7_roundtrip():
    for length in (0, 1, 15, 16, 17, 47):
        data = bytes((i * 7) % 256 for i in range(length))
        padded = MerossDriver._pkcs7_pad(data)
        assert len(padded) % 16 == 0
        assert MerossDriver._pkcs7_unpad(padded) == data


def test_encrypt_decrypt_roundtrip(device, driver):
    pytest.importorskip("cryptography")
    device.attrs["encrypt"] = True
    payload = {"plug": {"togglex": {"channel": 0, "onoff": 1}}}
    message = driver._build_message(device, "set", payload)
    decoded = driver._decode_message(device, message)
    assert decoded["payload"] == payload
    assert decoded["header"] == message["header"]


def test_decrypt_with_wrong_key_fails(device, driver):
    pytest.importorskip("cryptography")
    device.attrs["encrypt"] = True
    message = driver._build_message(device, "set", {"plug": {}})
    blob = message["payload"]["encrypt"]
    device.attrs["local_key"] = "some-other-key"
    assert driver._decrypt_payload(device, blob) is None


def test_encrypt_fallback_without_cryptography(device, driver, monkeypatch):
    device.attrs["encrypt"] = True
    monkeypatch.setattr(
        MerossDriver, "_import_cipher", staticmethod(lambda: None)
    )
    payload = {"plug": {}}
    # unencrypted fallback instead of crashing
    assert driver._encrypt_payload(device, payload) == payload
    assert driver._decrypt_payload(device, "whatever") is None


def test_decode_message_leaves_plaintext_alone(device, driver):
    message = _message({"plug": {"togglex": [{"channel": 0, "onoff": 0}]}})
    assert driver._decode_message(device, message) == message


# --- paho client factory (fake module, no real paho) ---------------------------


class _FakeClient:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.auth = None

    def username_pw_set(self, user, password):
        self.auth = (user, password)


class _FakeMqttV1:
    MQTTv311 = "3.1.1"
    Client = _FakeClient


class _CallbackAPIVersion:
    CLIENT_V2 = "CLIENT_V2"


class _FakeMqttV2(_FakeMqttV1):
    CallbackAPIVersion = _CallbackAPIVersion


def test_new_mqtt_client_v1(device, driver):
    client = driver._new_mqtt_client(_FakeMqttV1, device)
    assert client.kwargs["client_id"] == "020000000022"
    assert client.kwargs["protocol"] == "3.1.1"
    assert client.auth == ("TESTKEY-not-a-real-key", "TESTKEY-not-a-real-key")


def test_new_mqtt_client_v2(device, driver):
    client = driver._new_mqtt_client(_FakeMqttV2, device)
    assert client.args == ("CLIENT_V2",)
    assert client.kwargs["client_id"] == "020000000022"
    assert client.auth is not None


def test_new_mqtt_client_without_key_has_no_auth(device, driver):
    device.attrs.pop("local_key")
    client = driver._new_mqtt_client(_FakeMqttV1, device)
    assert client.auth is None


def test_import_paho_missing_gives_clear_error(monkeypatch):
    # ``sys.modules["paho"] = None`` blocks the import like a missing package
    monkeypatch.setitem(sys.modules, "paho", None)
    with pytest.raises(RuntimeError, match="pip install paho-mqtt"):
        MerossDriver._import_paho()


# --- TCP probe -------------------------------------------------------------------


class _FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_tcp_probe_open(monkeypatch):
    calls = []

    def fake_connect(addr, timeout=None):
        calls.append((addr, timeout))
        return _FakeConn()

    monkeypatch.setattr(
        meross_mod.socket, "create_connection", fake_connect
    )
    assert MerossDriver._tcp_probe("192.168.1.220", 1883, timeout=0.5) is True
    assert calls == [(("192.168.1.220", 1883), 0.5)]


@pytest.mark.parametrize(
    "err",
    [ConnectionRefusedError, OSError, TimeoutError],
)
def test_tcp_probe_errors_return_false(monkeypatch, err):
    def fake_connect(addr, timeout=None):
        raise err("nope")

    monkeypatch.setattr(
        meross_mod.socket, "create_connection", fake_connect
    )
    assert MerossDriver._tcp_probe("192.168.1.220", 1883) is False


def test_probe_reachable_enriches_attrs(device, driver, monkeypatch):
    monkeypatch.setattr(driver, "_tcp_probe", lambda ip, port: True)
    reachable = asyncio.run(driver.probe(None, device))
    assert reachable is True
    assert device.online is True
    assert 1883 in device.ports
    assert device.attrs["mqtt_reachable"] is True
    assert "1883" in device.attrs.get("note", "")


def test_probe_unreachable_does_not_raise(device, driver, monkeypatch):
    monkeypatch.setattr(driver, "_tcp_probe", lambda ip, port: False)
    reachable = asyncio.run(driver.probe(None, device))
    assert reachable is False
    assert device.online is False
    assert 1883 not in device.ports
    assert device.attrs["mqtt_reachable"] is False


def test_probe_never_raises_on_internal_error(device, driver, monkeypatch):
    def boom(ip, port):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(driver, "_tcp_probe", boom)
    assert asyncio.run(driver.probe(None, device)) is False


# --- async_update: parsing --------------------------------------------------------


def _fake_exchange(monkeypatch, driver, messages, calls=None):
    """Replace ``_mqtt_exchange`` with an offline stub."""

    def _exchange(dev, method, payload, timeout=meross_mod.DEFAULT_TIMEOUT):
        if calls is not None:
            calls.append((dev, method, payload, timeout))
        if isinstance(messages, Exception):
            raise messages
        return list(messages)

    monkeypatch.setattr(driver, "_mqtt_exchange", _exchange)


def _by_key(entities):
    return {entity.key: entity for entity in entities}


def test_update_switch_entity(device, driver, monkeypatch):
    msg = _message(
        {
            "plug": {
                "system": {"getack": {}},
                "togglex": [{"channel": 0, "onoff": 1}],
            }
        }
    )
    _fake_exchange(monkeypatch, driver, [msg])
    entities = asyncio.run(driver.async_update(device))
    switch = _by_key(entities)["switch:0"]
    assert switch.entity_type is EntityType.SWITCH
    assert switch.state is True
    assert switch.writable is True
    assert switch.family == "meross"
    assert switch.device_ip == "192.168.1.220"
    assert switch.unique_id == "meross-220-switch:0"
    assert switch.name == "Buecherregal Switch"
    assert device.online is True


def test_update_multichannel_switches(device, driver, monkeypatch):
    msg = _message(
        {
            "plug": {
                "togglex": [
                    {"channel": 0, "onoff": 1},
                    {"channel": 1, "onoff": 0},
                ]
            }
        }
    )
    _fake_exchange(monkeypatch, driver, [msg])
    entities = _by_key(asyncio.run(driver.async_update(device)))
    assert entities["switch:0"].state is True
    assert entities["switch:1"].state is False
    assert entities["switch:1"].name == "Buecherregal Switch 1"


def test_update_switch_string_onoff(device, driver, monkeypatch):
    msg = _message({"plug": {"togglex": {"channel": 0, "onoff": "on"}}})
    _fake_exchange(monkeypatch, driver, [msg])
    entities = _by_key(asyncio.run(driver.async_update(device)))
    assert entities["switch:0"].state is True

    msg = _message({"plug": {"togglex": {"channel": 0, "onoff": "off"}}})
    _fake_exchange(monkeypatch, driver, [msg])
    entities = _by_key(asyncio.run(driver.async_update(device)))
    assert entities["switch:0"].state is False


def test_update_meter_sensors(device, driver, monkeypatch):
    msg = _message(
        {
            "plug": {
                "togglex": [{"channel": 0, "onoff": 1}],
                "channel": {
                    "power": 12.5,
                    "voltage": 230.1,
                    "current": 0.05,
                    "energy": 1.234,
                },
            }
        }
    )
    _fake_exchange(monkeypatch, driver, [msg])
    entities = _by_key(asyncio.run(driver.async_update(device)))

    expected = {
        "power:0": (12.5, "W", "power", "measurement"),
        "voltage:0": (230.1, "V", "voltage", "measurement"),
        "current:0": (0.05, "A", "current", "measurement"),
        "energy:0": (1.234, "kWh", "energy", "total_increasing"),
    }
    for key, (state, unit, device_class, state_class) in expected.items():
        entity = entities[key]
        assert entity.entity_type is EntityType.SENSOR
        assert entity.state == state
        assert entity.unit == unit
        assert entity.device_class == device_class
        assert entity.state_class == state_class
        assert entity.writable is False
        assert entity.unique_id == f"meross-220-{key}"


def test_update_meter_other_channel(device, driver, monkeypatch):
    msg = _message({"plug": {"channel": [{"channel": 1, "power": 7.0}]}})
    _fake_exchange(monkeypatch, driver, [msg])
    entities = _by_key(asyncio.run(driver.async_update(device)))
    power = entities["power:1"]
    assert power.state == 7.0
    assert power.unit == "W"
    assert power.name == "Buecherregal Power 1"


def test_update_garage_door(device, driver, monkeypatch):
    msg = _message(
        {"garageDoorControl": {"channel": 0, "state": "opening"}}
    )
    _fake_exchange(monkeypatch, driver, [msg])
    entities = _by_key(asyncio.run(driver.async_update(device)))
    garage = entities["garage:0"]
    assert garage.entity_type is EntityType.BINARY_SENSOR
    assert garage.state == "on"
    assert garage.device_class == "door"
    assert garage.attributes["raw_state"] == "opening"
    assert garage.writable is False

    msg = _message({"garageDoorControl": {"channel": 0, "state": "closed"}})
    _fake_exchange(monkeypatch, driver, [msg])
    entities = _by_key(asyncio.run(driver.async_update(device)))
    assert entities["garage:0"].state == "off"


def test_update_ignores_unknown_states(device, driver, monkeypatch):
    msg = _message({"plug": {"togglex": []}, "other": {"state": "fancy"}})
    _fake_exchange(monkeypatch, driver, [msg])
    assert asyncio.run(driver.async_update(device)) == []


def test_update_requests_plug_get(device, driver, monkeypatch):
    calls = []
    _fake_exchange(monkeypatch, driver, [], calls=calls)
    asyncio.run(driver.async_update(device))
    assert len(calls) == 1
    dev, method, payload, timeout = calls[0]
    assert dev is device
    assert method == "get"
    assert payload == {"plug": {}}
    assert timeout == meross_mod.DEFAULT_TIMEOUT


# --- async_update: error paths ----------------------------------------------------


def test_update_connection_error_returns_empty(device, driver, monkeypatch):
    _fake_exchange(
        monkeypatch, driver, ConnectionRefusedError("refused")
    )
    assert asyncio.run(driver.async_update(device)) == []
    assert device.online is False


def test_update_missing_paho_returns_empty(device, driver, monkeypatch):
    _fake_exchange(
        monkeypatch,
        driver,
        RuntimeError("paho-mqtt fehlt — pip install paho-mqtt"),
    )
    assert asyncio.run(driver.async_update(device)) == []


def test_update_empty_response_keeps_device_offline(device, driver, monkeypatch):
    _fake_exchange(monkeypatch, driver, [])
    assert asyncio.run(driver.async_update(device)) == []
    assert device.online is False


# --- async_command ----------------------------------------------------------------


def _fake_send(monkeypatch, driver, calls=None, error=None):
    def _send(dev, payload):
        if calls is not None:
            calls.append((dev, payload))
        if error is not None:
            raise error
        return True

    monkeypatch.setattr(driver, "_mqtt_send_command", _send)


@pytest.mark.parametrize(
    ("value", "onoff"),
    [(True, 1), (False, 0), ("on", 1), ("OFF", 0), ("off", 0), (1, 1), (0, 0)],
)
def test_command_switch_values(device, driver, monkeypatch, value, onoff):
    calls = []
    _fake_send(monkeypatch, driver, calls=calls)
    asyncio.run(driver.async_command(device, "switch:0", value))
    dev, payload = calls[0]
    assert dev is device
    assert payload == {
        "plug": {"togglex": {"channel": 0, "onoff": onoff}}
    }


def test_command_channel_two(device, driver, monkeypatch):
    calls = []
    _fake_send(monkeypatch, driver, calls=calls)
    asyncio.run(driver.async_command(device, "switch:2", "on"))
    _dev, payload = calls[0]
    assert payload["plug"]["togglex"]["channel"] == 2
    assert payload["plug"]["togglex"]["onoff"] == 1


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("sensor:0", True),
        ("switch:abc", True),
        ("switch:0", "maybe"),
        ("switch:0", None),
        ("switch:0", [1]),
    ],
)
def test_command_invalid_key_or_value(device, driver, monkeypatch, key, value):
    # invalid input must fail *before* any network I/O happens
    calls = []
    _fake_send(monkeypatch, driver, calls=calls)
    with pytest.raises(ValueError):
        asyncio.run(driver.async_command(device, key, value))
    assert calls == []


def test_command_connection_error_is_runtime_error(device, driver, monkeypatch):
    _fake_send(
        monkeypatch, driver, error=ConnectionRefusedError("refused")
    )
    with pytest.raises(RuntimeError, match="failed"):
        asyncio.run(driver.async_command(device, "switch:0", True))


def test_mqtt_send_command_returns_true(device, driver, monkeypatch):
    calls = []

    def _exchange(dev, method, payload, timeout=meross_mod.COMMAND_TIMEOUT):
        calls.append((dev, method, payload))
        return []

    monkeypatch.setattr(driver, "_mqtt_exchange", _exchange)
    result = driver._mqtt_send_command(
        device, {"plug": {"togglex": {"channel": 0, "onoff": 1}}}
    )
    assert result is True
    assert calls[0][1] == "set"


def test_async_close_is_noop(device, driver):
    assert asyncio.run(driver.async_close(device)) is None


def test_driver_is_stateless_instance():
    """Any instance of the exported class is a usable, stateless driver."""
    other = MerossDriver()
    assert isinstance(other, DRIVER)
    assert other.family == "meross"
