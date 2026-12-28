"""Offline unit tests for the OpenHome infra family driver.

These tests run in a plain Python environment WITHOUT Home Assistant and
WITHOUT any network access. All I/O (HTTP, TCP, UDP) is mocked at the module
level or bypassed entirely; only pure parser/protocol-encoder logic and the
driver contract are exercised, using synthetic device data.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from custom_components.openhome_local.drivers import infra
from custom_components.openhome_local.drivers.infra import (
    DRIVER,
    KEY_BATTERY,
    KEY_CPU,
    KEY_INTERNET_ONLINE,
    KEY_MEMORY,
    KEY_ON_BATTERY,
    KEY_PLUG,
    KEY_POWER,
    KEY_STATUS,
    KEY_SYSTEM_HEALTHY,
    KEY_UPTIME,
    KEY_VOLUME_USED,
    KEY_WAN_IP,
    SUB_APC,
    SUB_BLNET,
    SUB_FRITZBOX,
    SUB_SYNOLOGY,
    SUB_TPLINK,
    SUB_UNIFI,
    InfraDriver,
    build_tplink_command,
    build_tplink_handshake,
    detect_subtype,
    dsm_auth_error,
    parse_apc_status,
    parse_dsm_cpu,
    parse_dsm_memory,
    parse_dsm_uptime,
    parse_dsm_version,
    parse_dsm_volumes,
    parse_fritz_model,
    parse_fritz_wan_ip,
    parse_tplink_device_id,
    parse_tplink_emeter,
    parse_tplink_handshake,
    parse_tplink_response,
    parse_tplink_sysinfo,
    parse_unifi_devices,
    parse_uptime_seconds,
    seconds_to_days,
    xor_autokey,
    xor_autokey_decrypt,
)
from custom_components.openhome_local.models import EntityType, OpenHomeDevice


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _device(ip: str = "192.168.1.211", **kwargs) -> OpenHomeDevice:
    kwargs.setdefault("family", "infra")
    # ``vendor`` is not a dataclass field; the driver reads it from attrs.
    vendor = kwargs.pop("vendor", None)
    attrs = dict(kwargs.pop("attrs", None) or {})
    if vendor:
        attrs.setdefault("vendor", vendor)
    return OpenHomeDevice(ip=ip, attrs=attrs, **kwargs)


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------
# XOR autokey cipher / TP-Link protocol encoder
# --------------------------------------------------------------------------
class TestXorAutokey:
    def test_known_first_byte(self):
        # key starts at 0xAB; first cipher byte = 0xAB ^ plaintext byte
        assert xor_autokey(b"A") == bytes([0xAB ^ 0x41])

    def test_chaining(self):
        # each emitted byte becomes the key for the next input byte
        data = b"AA"
        c1 = 0xAB ^ 0x41
        c2 = c1 ^ 0x41
        assert xor_autokey(data) == bytes([c1, c2])

    def test_roundtrip(self):
        # decrypt undoes encrypt (they feed back different byte streams)
        for text in (b"", b"x", b'{"system":{"get_sysinfo":{}}}', bytes(range(256))):
            assert xor_autokey_decrypt(xor_autokey(text)) == text
            assert xor_autokey(xor_autokey_decrypt(text)) == text


class TestTplinkHandshake:
    def test_build_layout(self):
        packet = build_tplink_handshake(0x01020304)
        assert len(packet) == 18
        assert packet[:10] == b"\x00" * 10
        assert packet[10:14] == b"\x04\x03\x02\x01"  # little-endian
        assert packet[14:] == b"\xff" * 4

    def test_build_discovery_default(self):
        assert build_tplink_handshake()[:14] == b"\x00" * 14

    def test_parse_valid(self):
        reply = b"\x00" * 10 + b"\xde\xad\xbe\xef" + b"\x00\x00"
        assert parse_tplink_handshake(reply) == 0xEFBEADDE

    def test_parse_too_short(self):
        assert parse_tplink_handshake(b"\x00" * 13) is None

    def test_parse_nonzero_prefix(self):
        # a JSON (XOR-encoded) reply must not be mistaken for a handshake
        assert parse_tplink_handshake(b"\xd0" + b"\x00" * 20) is None


class TestTplinkCommands:
    def test_command_roundtrip(self):
        payload = {"system": {"set_relay_state": {"state": 1}}}
        encoded = build_tplink_command(payload)
        decoded = parse_tplink_response(encoded)  # decrypt undoes the cipher
        assert decoded == payload

    def test_parse_length_prefixed_variant(self):
        import struct

        body = b'{"system":{"get_sysinfo":{"relay_state":0}}}'
        prefixed = struct.pack(">I", len(body)) + xor_autokey(body)
        parsed = parse_tplink_response(prefixed)
        assert parsed == json.loads(body)

    def test_parse_garbage(self):
        assert parse_tplink_response(b"not json at all !!") is None
        assert parse_tplink_response(b"") is None
        assert parse_tplink_response(None) is None  # type: ignore[arg-type]

    def test_device_id_normalization(self):
        assert parse_tplink_device_id(42) == 42
        assert parse_tplink_device_id("DEADBEEF") == 0xDEADBEEF
        assert parse_tplink_device_id("de:ad:be:ef") == 0xDEADBEEF
        assert parse_tplink_device_id("nonsense") == 0
        assert parse_tplink_device_id(None) == 0
        assert parse_tplink_device_id(True) == 0  # bool is not an id

    def test_sysinfo_extraction(self):
        sysinfo = parse_tplink_sysinfo(
            {"system": {"get_sysinfo": {"relay_state": 1, "model": "HS110"}}}
        )
        assert sysinfo == {"relay_state": 1, "model": "HS110"}
        assert parse_tplink_sysinfo(None) == {}
        assert parse_tplink_sysinfo({"other": {}}) == {}

    def test_emeter_extraction(self):
        assert (
            parse_tplink_emeter(
                {"emeter": {"get_realtime": {"power_mw": 42500, "voltage_mv": 230000}}}
            )
            == 42.5
        )
        # HS100 (no energy meter) replies with an error code or nothing
        assert parse_tplink_emeter({"emeter": {"get_realtime": {"err_code": -1}}}) is None
        assert parse_tplink_emeter({"emeter": {"get_realtime": {}}}) is None
        assert parse_tplink_emeter(None) is None


# --------------------------------------------------------------------------
# Synology DSM parsers
# --------------------------------------------------------------------------
class TestSynologyParsers:
    def test_uptime_and_version(self):
        payload = {"success": True, "data": {"uptime": 172800, "version_string": "7.2"}}
        assert parse_dsm_uptime(payload) == 172800.0
        assert parse_dsm_version(payload) == "7.2"
        assert parse_dsm_uptime({"success": False}) is None
        assert parse_dsm_version(None) is None

    def test_cpu_known_keys(self):
        assert parse_dsm_cpu([{"success": True, "data": {"cpu_usage": 12.5}}]) == 12.5

    def test_cpu_tolerant_keys(self):
        payload = {"data": {"cpu_total_usage": 33.0, "other": 99}}
        assert parse_dsm_cpu([payload]) == 33.0

    def test_cpu_out_of_range_ignored(self):
        assert parse_dsm_cpu([{"data": {"cpu_usage": 150}}]) is None
        assert parse_dsm_cpu([]) is None

    def test_memory_direct_and_computed(self):
        assert parse_dsm_memory([{"data": {"real_usage": 43.2}}]) == 43.2
        computed = parse_dsm_memory(
            [{"data": {"real_total": 1000, "real_free": 250}}]
        )
        assert computed == 75.0
        assert parse_dsm_memory([{"data": {}}]) is None

    def test_volumes_total_used(self):
        payload = {
            "data": {
                "volumes": [
                    {"total_size": 4_000_000, "used_size": 2_000_000},
                    {"totalSize": 2_000_000, "free": 1_500_000},
                ]
            }
        }
        assert parse_dsm_volumes(payload) == [50.0, 25.0]

    def test_volumes_empty_and_garbage(self):
        assert parse_dsm_volumes({"data": {}}) == []
        assert parse_dsm_volumes({"data": {"volumes": ["nope", 3]}}) == []
        assert parse_dsm_volumes(None) == []  # type: ignore[arg-type]

    def test_auth_error_detection(self):
        assert dsm_auth_error({"success": False, "error": {"code": 401}}) is True
        assert dsm_auth_error({"success": False, "error": {"code": 403}}) is True
        assert dsm_auth_error({"success": False, "error": {"code": 400}}) is True
        assert dsm_auth_error({"success": True, "data": {}}) is False
        assert dsm_auth_error("garbage") is False


# --------------------------------------------------------------------------
# APC status page scraper
# --------------------------------------------------------------------------
APC_HTML = """<html><body>
<table>
<tr><td>Battery Charge:</td><td>Battery Charge: 87 %</td></tr>
<tr><td>Status: On Battery</td></tr>
<tr><td>Device Uptime: 1d 2h 3m</td></tr>
</table>
</body></html>"""


class TestApcParser:
    def test_full_page(self):
        parsed = parse_apc_status(APC_HTML)
        assert parsed["battery"] == 87.0
        assert parsed["on_battery"] is True
        assert parsed["uptime"] == 86400 + 2 * 3600 + 3 * 60

    def test_on_power(self):
        html = "Status: On Power — Battery Charge: 100 % — Uptime 0:05:32"
        parsed = parse_apc_status(html)
        assert parsed["on_battery"] is False
        assert parsed["battery"] == 100.0
        assert parsed["uptime"] == 5 * 60 + 32

    def test_empty_and_garbage(self):
        parsed = parse_apc_status("")
        assert parsed == {
            "battery": None,
            "on_battery": None,
            "uptime": None,
            "status": None,
        }
        parsed = parse_apc_status("<html>login page, no data</html>")
        assert parsed["battery"] is None
        assert parsed["on_battery"] is None


class TestUptimeSeconds:
    def test_dhs(self):
        assert parse_uptime_seconds("Device Uptime: 1d 2h 3m") == 93780.0

    def test_hms(self):
        assert parse_uptime_seconds("Uptime 2:03:04") == 2 * 3600 + 184

    def test_raw(self):
        assert parse_uptime_seconds("uptime = 3600") == 3600.0

    def test_no_match(self):
        assert parse_uptime_seconds("nothing here") is None

    def test_seconds_to_days(self):
        assert seconds_to_days(172800) == 2.0
        assert seconds_to_days(None) is None
        assert seconds_to_days("bad") is None  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# UniFi parsers
# --------------------------------------------------------------------------
class TestUnifiParsers:
    PAYLOAD = {
        "data": [
            {
                "mac": "02:00:00:00:00:21",
                "name": "TestAP",
                "model": "U6-Lite",
                "ip": "192.168.1.212",
                "state": 1,
                "uptime": 259200,
            },
            {"mac": "aa:bb:cc:dd:ee:ff", "name": "Switch16", "state": "offline"},
        ]
    }

    def test_parse_data_wrapped(self):
        devices = parse_unifi_devices(self.PAYLOAD)
        assert len(devices) == 2
        assert devices[0]["mac"] == "020000000021"
        assert devices[0]["online"] is True
        assert devices[0]["uptime"] == 259200.0
        assert devices[1]["online"] is False

    def test_parse_bare_list(self):
        devices = parse_unifi_devices([{"mac": "x", "state": True}])
        assert devices[0]["online"] is True

    def test_parse_garbage(self):
        assert parse_unifi_devices(None) == []  # type: ignore[arg-type]
        assert parse_unifi_devices({"data": "nope"}) == []
        assert parse_unifi_devices({"other": []}) == []


# --------------------------------------------------------------------------
# FRITZ!Box parsers
# --------------------------------------------------------------------------
class TestFritzParsers:
    def test_wan_ip_from_lua(self):
        lua = (
            "var id = 'conn';\n"
            'var data = {"ExternalIPAddress" : "91.1.2.3", "Uptime" : 123};\n'
        )
        assert parse_fritz_wan_ip(lua) == "91.1.2.3"

    def test_wan_ip_invalid_octets(self):
        assert parse_fritz_wan_ip('"ExternalIPAddress": "999.1.1.1"') is None

    def test_wan_ip_missing(self):
        assert parse_fritz_wan_ip("<html>login page</html>") is None
        assert parse_fritz_wan_ip("") is None

    def test_model_from_upnp_xml(self):
        xml = (
            '<?xml version="1.0"?>'
            "<root><modelName>FRITZ!Box 4040</modelName></root>"
        )
        assert parse_fritz_model(xml) == "FRITZ!Box 4040"
        assert parse_fritz_model("<root/>") is None
        assert parse_fritz_model(None) is None  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# subtype detection
# --------------------------------------------------------------------------
class TestDetectSubtype:
    def test_synology_by_vendor(self):
        dev = _device(vendor="Synology Incorporated", ports=[5000, 5001])
        assert detect_subtype(dev) == SUB_SYNOLOGY

    def test_unifi_by_vendor(self):
        dev = _device(ip="192.168.1.212", vendor="Ubiquiti Inc", model="UniFi AP")
        assert detect_subtype(dev) == SUB_UNIFI

    def test_apc_by_model(self):
        dev = _device(ip="192.168.1.214", model="APC USV (UPS)")
        assert detect_subtype(dev) == SUB_APC

    def test_tplink_by_vendor(self):
        dev = _device(ip="192.168.1.215", vendor="TP-LINK TECHNOLOGIES CO.,LTD.")
        assert detect_subtype(dev) == SUB_TPLINK

    def test_fritzbox_by_port(self):
        dev = _device(ip="192.168.1.218", ports=[80, 443, 49000, 49443])
        assert detect_subtype(dev) == SUB_FRITZBOX

    def test_blnet_rejected_marker(self):
        dev = _device(
            ip="192.168.1.219",
            model="BL-NET Bootloader (Technische Alternative, UVR1611-CAN)",
        )
        assert detect_subtype(dev) == SUB_BLNET

    def test_explicit_override(self):
        dev = _device(attrs={"infra_subtype": "apc"})
        assert detect_subtype(dev) == SUB_APC

    def test_unknown(self):
        dev = _device(vendor="Some Vendor", model="Mystery", ports=[12345])
        assert detect_subtype(dev) is None


# --------------------------------------------------------------------------
# driver contract + mocked I/O
# --------------------------------------------------------------------------
class TestDriverContract:
    def test_driver_registry_shape(self):
        assert DRIVER is InfraDriver
        driver = InfraDriver()
        assert driver.family == "infra"
        assert driver.local_capable is True

    def test_probe_unknown_returns_false(self, monkeypatch):
        def boom(*args, **kwargs):  # must never be reached, but be safe
            raise AssertionError("network must not be used")

        monkeypatch.setattr(infra, "http_request", boom)
        monkeypatch.setattr(infra, "tcp_reachable", boom)
        monkeypatch.setattr(infra, "udp_exchange", boom)
        driver = InfraDriver()
        dev = _device(vendor="Mystery", model="X", ports=[])
        assert _run(driver.probe(None, dev)) is False

    def test_probe_blnet_returns_false_with_note(self):
        driver = InfraDriver()
        dev = _device(
            ip="192.168.1.219",
            model="BL-NET Bootloader (Technische Alternative, UVR1611-CAN)",
        )
        assert _run(driver.probe(None, dev)) is False
        assert "ta_blnet" in dev.attrs.get("openhome_local_note", "")

    def test_probe_never_raises(self, monkeypatch):
        async def raising_http(*args, **kwargs):
            raise RuntimeError("network exploded")

        monkeypatch.setattr(infra, "http_request", raising_http)
        driver = InfraDriver()
        dev = _device(vendor="Synology Incorporated", ports=[5000])
        assert _run(driver.probe(None, dev)) is False

    def test_update_unknown_returns_empty(self):
        driver = InfraDriver()
        dev = _device(vendor="Mystery", model="X", ports=[])
        assert _run(driver.async_update(dev)) == []

    def test_update_never_raises(self, monkeypatch):
        async def raising_udp(*args, **kwargs):
            raise RuntimeError("udp exploded")

        monkeypatch.setattr(infra, "udp_exchange", raising_udp)
        driver = InfraDriver()
        dev = _device(vendor="TP-LINK TECHNOLOGIES", ports=[9999])
        assert _run(driver.async_update(dev)) == []

    def test_command_non_tplink_readonly(self):
        driver = InfraDriver()
        dev = _device(vendor="Synology Incorporated", ports=[5000])
        with pytest.raises(NotImplementedError):
            _run(driver.async_command(dev, KEY_PLUG, True))

    def test_command_unknown_key(self):
        driver = InfraDriver()
        dev = _device(vendor="TP-LINK TECHNOLOGIES", ports=[9999])
        with pytest.raises(KeyError):
            _run(driver.async_command(dev, "sensor:nope", True))

    def test_synology_without_credentials_returns_empty(self):
        driver = InfraDriver()
        dev = _device(vendor="Synology Incorporated", ports=[5000, 5001])
        assert _run(driver.async_update(dev)) == []

    def test_unifi_minimal_mode_probe_only(self, monkeypatch):
        async def reachable(ip, port, timeout=2.0):
            return port == 22

        monkeypatch.setattr(infra, "tcp_reachable", reachable)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.212", vendor="Ubiquiti Inc", ports=[22])
        entities = _run(driver.async_update(dev))
        assert len(entities) == 1
        assert entities[0].key == KEY_STATUS
        assert entities[0].state is True
        assert entities[0].attributes.get("mode") == "probe-only"
        assert dev.online is True

    def test_unifi_offline_minimal_mode(self, monkeypatch):
        async def unreachable(ip, port, timeout=2.0):
            return False

        monkeypatch.setattr(infra, "tcp_reachable", unreachable)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.213", vendor="Ubiquiti Inc", ports=[])
        assert _run(driver.async_update(dev)) == []


class TestUnifiControllerMode:
    def _device(self):
        return _device(
            ip="192.168.1.212",
            mac="02:00:00:00:00:21",
            vendor="Ubiquiti Inc",
            model="UniFi AP",
            attrs={"unifi_token": "tok", "unifi_controller": "192.168.1.249"},
        )

    def test_controller_stats(self, monkeypatch):
        payload = {
            "data": [
                {
                    "mac": "02:00:00:00:00:21",
                    "name": "TestAP",
                    "model": "U6-Lite",
                    "ip": "192.168.1.212",
                    "state": 1,
                    "uptime": 259200,
                }
            ]
        }

        async def fake_get_json(url, **kwargs):
            assert "192.168.1.249" in url
            assert kwargs.get("headers", {}).get("X-Unifi-Token") == "tok"
            return payload

        monkeypatch.setattr(infra, "http_get_json", fake_get_json)
        driver = InfraDriver()
        entities = _run(driver.async_update(self._device()))
        by_key = {e.key: e for e in entities}
        assert by_key[KEY_STATUS].state is True
        assert by_key[KEY_UPTIME].state == 3.0
        assert by_key[KEY_UPTIME].unit == "d"

    def test_controller_unreachable_falls_back_to_probe(self, monkeypatch):
        async def fake_get_json(url, **kwargs):
            return None

        async def reachable(ip, port, timeout=2.0):
            return True

        monkeypatch.setattr(infra, "http_get_json", fake_get_json)
        monkeypatch.setattr(infra, "tcp_reachable", reachable)
        driver = InfraDriver()
        entities = _run(driver.async_update(self._device()))
        assert len(entities) == 1
        assert entities[0].key == KEY_STATUS


class TestTplinkDriver:
    SYSINFO = {
        "system": {
            "get_sysinfo": {
                "relay_state": 1,
                "model": "HS110",
                "alias": "Büro",
                "on_time": 3600,
                "fwVersion": "1.5.4",
            }
        }
    }
    EMETER = {"emeter": {"get_realtime": {"power_mw": 42500, "voltage_mv": 230000}}}

    def _fake_udp(self, monkeypatch, replies=None):
        replies = replies or {}

        async def fake_udp_exchange(ip, port, payloads, timeout=2.0):
            assert port == 9999
            cmd = json.loads(infra.xor_autokey_decrypt(payloads[0]).decode("utf-8"))
            for key, reply in replies.items():
                if key in cmd:
                    if reply is None:
                        return None
                    return infra.xor_autokey(json.dumps(reply).encode("utf-8"))
            return None

        monkeypatch.setattr(infra, "udp_exchange", fake_udp_exchange)

    def test_probe_and_update(self, monkeypatch):
        self._fake_udp(
            monkeypatch,
            {"system": self.SYSINFO, "emeter": self.EMETER},
        )
        driver = InfraDriver()
        dev = _device(ip="192.168.1.215", vendor="TP-LINK TECHNOLOGIES", ports=[9999])

        assert _run(driver.probe(None, dev)) is True
        assert dev.model == "HS110"
        assert dev.name == "Büro"

        entities = _run(driver.async_update(dev))
        by_key = {e.key: e for e in entities}
        assert by_key[KEY_PLUG].state is True
        assert by_key[KEY_PLUG].writable is True
        assert by_key[KEY_PLUG].entity_type == EntityType.SWITCH
        assert by_key[KEY_PLUG].attributes["model"] == "HS110"
        assert by_key[KEY_PLUG].attributes["firmware"] == "1.5.4"
        assert by_key[KEY_POWER].state == 42.5
        assert by_key[KEY_POWER].unit == "W"

    def test_hs100_without_emeter(self, monkeypatch):
        self._fake_udp(monkeypatch, {"system": self.SYSINFO, "emeter": None})
        driver = InfraDriver()
        dev = _device(ip="192.168.1.216", vendor="TP-LINK", ports=[9999])
        entities = _run(driver.async_update(dev))
        assert {e.key for e in entities} == {KEY_PLUG}

    def test_update_without_reply(self, monkeypatch):
        self._fake_udp(monkeypatch, {})
        driver = InfraDriver()
        dev = _device(ip="192.168.1.217", vendor="TP-LINK", ports=[9999])
        assert _run(driver.async_update(dev)) == []
        assert _run(driver.probe(None, dev)) is False

    def test_command_sends_set_relay_state(self, monkeypatch):
        sent: list[dict] = []

        async def fake_udp_exchange(ip, port, payloads, timeout=2.0):
            cmd = json.loads(infra.xor_autokey_decrypt(payloads[0]).decode("utf-8"))
            sent.append(cmd)
            return infra.xor_autokey(b'{"system":{"set_relay_state":{"err_code":0}}}')

        monkeypatch.setattr(infra, "udp_exchange", fake_udp_exchange)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.215", vendor="TP-LINK", ports=[9999])
        _run(driver.async_command(dev, KEY_PLUG, False))
        assert sent == [{"system": {"set_relay_state": {"state": 0}}}]

    def test_command_raises_when_silent(self, monkeypatch):
        async def silent(*args, **kwargs):
            return None

        monkeypatch.setattr(infra, "udp_exchange", silent)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.215", vendor="TP-LINK", ports=[9999])
        with pytest.raises(RuntimeError):
            _run(driver.async_command(dev, KEY_PLUG, True))


class TestApcDriver:
    def test_update_scrapes_status_page(self, monkeypatch):
        async def fake_http(url, **kwargs):
            return 200, APC_HTML

        monkeypatch.setattr(infra, "http_request", fake_http)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.214", model="APC USV (UPS)", ports=[443])
        entities = _run(driver.async_update(dev))
        by_key = {e.key: e for e in entities}
        assert by_key[KEY_BATTERY].state == 87.0
        assert by_key[KEY_BATTERY].unit == "%"
        assert by_key[KEY_UPTIME].state == 1.1
        assert by_key[KEY_ON_BATTERY].state is True
        assert by_key[KEY_ON_BATTERY].device_class == "problem"

    def test_update_without_data(self, monkeypatch):
        async def fake_http(url, **kwargs):
            return 200, "<html>login</html>"

        monkeypatch.setattr(infra, "http_request", fake_http)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.214", model="APC USV (UPS)")
        assert _run(driver.async_update(dev)) == []

    def test_probe_via_tcp_fallback(self, monkeypatch):
        async def fake_http(url, **kwargs):
            return None

        async def reachable(ip, port, timeout=2.0):
            return port == 443

        monkeypatch.setattr(infra, "http_request", fake_http)
        monkeypatch.setattr(infra, "tcp_reachable", reachable)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.214", model="APC USV (UPS)", ports=[443])
        assert _run(driver.probe(None, dev)) is True
        assert dev.attrs.get("apc_http") is False


class TestFritzDriver:
    def test_update_with_wan_ip(self, monkeypatch):
        async def fake_http(url, **kwargs):
            if "connection.lua" in url:
                return 200, '"ExternalIPAddress" : "91.1.2.3",'
            return 404, ""

        async def reachable(ip, port, timeout=2.0):
            return True

        monkeypatch.setattr(infra, "http_request", fake_http)
        monkeypatch.setattr(infra, "tcp_reachable", reachable)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.218", model="FRITZ!Box 4040", ports=[49000])
        entities = _run(driver.async_update(dev))
        by_key = {e.key: e for e in entities}
        assert by_key[KEY_WAN_IP].state == "91.1.2.3"
        assert by_key[KEY_INTERNET_ONLINE].state is True
        assert by_key[KEY_INTERNET_ONLINE].attributes == {}

    def test_update_wan_ip_blocked_falls_back_to_reachability(self, monkeypatch):
        async def fake_http(url, **kwargs):
            return 200, "<html>please log in</html>"

        async def reachable(ip, port, timeout=2.0):
            return True

        monkeypatch.setattr(infra, "http_request", fake_http)
        monkeypatch.setattr(infra, "tcp_reachable", reachable)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.218", model="FRITZ!Box 4040")
        entities = _run(driver.async_update(dev))
        by_key = {e.key: e for e in entities}
        assert KEY_WAN_IP not in by_key
        assert by_key[KEY_INTERNET_ONLINE].state is True
        assert by_key[KEY_INTERNET_ONLINE].attributes.get("info") == (
            "wan_ip_nicht_verfuegbar"
        )

    def test_probe_reads_model_from_upnp(self, monkeypatch):
        async def fake_http(url, **kwargs):
            if "rootDevice.xml" in url:
                return 200, "<root><modelName>FRITZ!Box 4040</modelName></root>"
            return None

        async def reachable(ip, port, timeout=2.0):
            return port == 49000

        monkeypatch.setattr(infra, "http_request", fake_http)
        monkeypatch.setattr(infra, "tcp_reachable", reachable)
        driver = InfraDriver()
        dev = _device(ip="192.168.1.218", vendor="AVM", ports=[49000])
        assert _run(driver.probe(None, dev)) is True


class TestSynologyDriver:
    def _make_dsm_fake(self, monkeypatch, state):
        """Route fake HTTP calls to synthetic DSM WebAPI responses."""

        async def fake_http(url, *, method="GET", params=None, data=None, **kwargs):
            if url.endswith("/webapi/auth.cgi"):
                state["logins"] += 1
                return 200, json.dumps(
                    {"success": True, "data": {"id": f"SID{state['logins']}"}}
                )
            if url.endswith("/webapi/query.cgi"):
                api = (params or {}).get("api")
                call = (params or {}).get("method")
                if api == "SYNO.Core.System" and call == "info":
                    state["info_calls"] += 1
                    if state["info_calls"] == 1 and state.get("expire_session"):
                        return 200, json.dumps(
                            {"success": False, "error": {"code": 401}}
                        )
                    return 200, json.dumps(
                        {
                            "success": True,
                            "data": {"uptime": 172800, "version_string": "7.2"},
                        }
                    )
                if api == "SYNO.Core.CPUUsage":
                    return 200, json.dumps({"success": True, "data": {"cpu_usage": 12.5}})
                if api == "SYNO.Core.System" and call == "usage":
                    return 200, json.dumps(
                        {"success": True, "data": {"real_usage": 43.2}}
                    )
                if api == "SYNO.Core.Storage":
                    return 200, json.dumps(
                        {
                            "success": True,
                            "data": {
                                "volumes": [
                                    {"total_size": 4_000_000, "used_size": 2_000_000},
                                    {"totalSize": 2_000_000, "free": 1_500_000},
                                ]
                            },
                        }
                    )
            return 404, ""

        monkeypatch.setattr(infra, "http_request", fake_http)

    def _device(self):
        return _device(
            ip="192.168.1.211",
            name="Beispiel NAS",
            vendor="Synology Incorporated",
            ports=[5000, 5001],
            attrs={"dsm_user": "hubuser", "dsm_pass": "hubpass"},
        )

    def test_probe_marks_dsm(self, monkeypatch):
        async def fake_http(url, **kwargs):
            if "query.cgi" in url:
                return 200, json.dumps({"success": True, "data": {}})
            return None

        monkeypatch.setattr(infra, "http_request", fake_http)
        driver = InfraDriver()
        dev = self._device()
        assert _run(driver.probe(None, dev)) is True
        assert dev.attrs["dsm_base"] == "http://192.168.1.211:5000"

    def test_update_full_metrics(self, monkeypatch):
        state = {"logins": 0, "info_calls": 0}
        self._make_dsm_fake(monkeypatch, state)
        driver = InfraDriver()
        entities = _run(driver.async_update(self._device()))
        by_key = {e.key: e for e in entities}
        assert by_key[KEY_CPU].state == 12.5
        assert by_key[KEY_CPU].unit == "%"
        assert by_key[KEY_MEMORY].state == 43.2
        assert by_key[KEY_VOLUME_USED].state == 50.0  # max of the two volumes
        assert by_key[KEY_VOLUME_USED].attributes["volumes"] == [50.0, 25.0]
        assert by_key[KEY_UPTIME].state == 2.0
        assert by_key[KEY_SYSTEM_HEALTHY].state is True
        assert state["logins"] == 1

    def test_update_relogin_on_expired_session(self, monkeypatch):
        state = {"logins": 0, "info_calls": 0, "expire_session": True}
        self._make_dsm_fake(monkeypatch, state)
        driver = InfraDriver()
        entities = _run(driver.async_update(self._device()))
        by_key = {e.key: e for e in entities}
        assert by_key[KEY_CPU].state == 12.5
        assert state["logins"] == 2  # re-login after 401

    def test_update_healthy_false_on_high_load(self, monkeypatch):
        async def fake_http(url, *, method="GET", params=None, data=None, **kwargs):
            if url.endswith("/webapi/auth.cgi"):
                return 200, json.dumps({"success": True, "data": {"id": "SID"}})
            api = (params or {}).get("api")
            call = (params or {}).get("method")
            if api == "SYNO.Core.System" and call == "info":
                return 200, json.dumps({"success": True, "data": {"uptime": 60}})
            if api == "SYNO.Core.CPUUsage":
                return 200, json.dumps({"success": True, "data": {"cpu_usage": 97.0}})
            if api == "SYNO.Core.System" and call == "usage":
                return 200, json.dumps({"success": True, "data": {"real_usage": 10.0}})
            if api == "SYNO.Core.Storage":
                return 200, json.dumps({"success": True, "data": {"volumes": []}})
            return 404, ""

        monkeypatch.setattr(infra, "http_request", fake_http)
        driver = InfraDriver()
        entities = _run(driver.async_update(self._device()))
        by_key = {e.key: e for e in entities}
        assert by_key[KEY_SYSTEM_HEALTHY].state is False