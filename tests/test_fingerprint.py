"""Tests for read-only banner fingerprinting (no network, no Home Assistant).

The stream factory (``asyncio.open_connection``) is monkeypatched with fake
reader/writer objects serving canned banner bytes.
"""
from __future__ import annotations

import asyncio
import json
import ssl
import time

import pytest

from custom_components.openhome_local import fingerprint
from custom_components.openhome_local.fingerprint import (
    GET_REQUEST,
    MAX_BANNER_BYTES,
    FingerprintResult,
    classify_ports,
    fingerprint_host,
)


# ---------------------------------------------------------------------------
# fake streams
# ---------------------------------------------------------------------------


class FakeWriter:
    def __init__(self):
        self.written = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written += data

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


class FakeReader:
    def __init__(self, data: bytes):
        self._data = data

    async def read(self, n: int) -> bytes:
        return self._data[:n]


def make_connector(banners: dict[int, bytes], fail_ports=(), sleep_ports=(), record=None):
    """Return a fake ``asyncio.open_connection`` serving canned banners."""

    async def connect(ip, port, **kwargs):
        if record is not None:
            record.append({"ip": ip, "port": port, "kwargs": kwargs})
        if port in fail_ports:
            raise ConnectionRefusedError(f"refused {port}")
        if port in sleep_ports:
            await asyncio.sleep(30)  # will be cancelled by wait_for
        return FakeReader(banners.get(port, b"")), FakeWriter()

    return connect


SHELLY_BANNER = b"HTTP/1.1 200 OK\r\nServer: Shelly\r\nContent-Type: text/html\r\n\r\n"


# ---------------------------------------------------------------------------
# classify_ports (pure port heuristic)
# ---------------------------------------------------------------------------


def test_classify_ports_tuya_specific():
    assert classify_ports([6668]) == ("tuya", "high")
    assert classify_ports([80, 6668]) == ("tuya", "high")


def test_classify_ports_camera_medium():
    assert classify_ports([554]) == ("camera", "medium")
    assert classify_ports([80, 554]) == ("camera", "medium")


def test_classify_ports_meross_low():
    assert classify_ports([1883]) == ("meross", "low")


def test_classify_ports_no_hint():
    assert classify_ports([80]) == (None, "low")
    assert classify_ports([]) == (None, "low")
    assert classify_ports([23, 502]) == (None, "low")


def test_classify_ports_priority_tuya_over_camera():
    # 6668 is Tuya-specific and wins over the weaker RTSP hint
    assert classify_ports([554, 6668]) == ("tuya", "high")


# ---------------------------------------------------------------------------
# banner matching
# ---------------------------------------------------------------------------


async def test_banner_shelly_high(monkeypatch):
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: SHELLY_BANNER})
    )
    result = await fingerprint_host("192.168.1.177", [80])
    assert result.family_hint == "shelly"
    assert result.confidence == "high"
    assert result.evidence  # explains the match


@pytest.mark.parametrize(
    "banner,family",
    [
        (b"Server: Tuya Local", "tuya"),
        (b"Server: MerossCloud", "meross"),
        (b"Server: Dahua-AVS", "camera"),
        (b"tapo cam", "camera"),
        (b"Server: LuwiaIPC", "camera"),
        (b"Server: AVTech", "camera"),
        (b"Fronius Solar API", "energy"),
        (b"solar_api/v1", "energy"),
        (b"Server: KEBA", "energy"),
        (b"Server: Luxtronik", "climate"),
        (b"Server: Dyson", "climate"),
        (b"Server: Miele", "climate"),
        (b"Server: Synology DSM", "infra"),
        (b"Server: UniFi", "infra"),
        (b"Server: AVM Fritz!", "infra"),
        (b"American Power Conversion", "infra"),
        (b"Server: APC", "infra"),
        (b"TP-Link Smart Home", "infra"),
        (b"Server: Ubiquiti", "infra"),
    ],
)
async def test_banner_signatures(monkeypatch, banner, family):
    monkeypatch.setattr(asyncio, "open_connection", make_connector({80: banner}))
    result = await fingerprint_host("10.0.0.5", [80])
    assert result.family_hint == family
    assert result.confidence == "high"


async def test_banner_match_is_case_insensitive(monkeypatch):
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: b"Server: SHELLY-PLUS-1"})
    )
    result = await fingerprint_host("10.0.0.5", [80])
    assert result.family_hint == "shelly"


async def test_no_match_lists_open_ports_in_evidence(monkeypatch):
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: b"HTTP/1.1 200 OK\r\n\r\n"})
    )
    result = await fingerprint_host("10.0.0.6", [80, 502])
    assert result.family_hint is None
    assert result.confidence == "low"
    assert any("80" in e for e in result.evidence)
    assert any("502" in e for e in result.evidence)


async def test_port_only_fallback_when_no_web_port(monkeypatch):
    # 6668 open but no HTTP port -> port heuristic only, no connection needed
    async def never(ip, port, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("no web port open, must not connect")

    monkeypatch.setattr(asyncio, "open_connection", never)
    result = await fingerprint_host("10.0.0.7", [6668])
    assert result.family_hint == "tuya"
    assert result.confidence == "high"


async def test_https_banner_on_443(monkeypatch):
    record = []
    monkeypatch.setattr(
        asyncio,
        "open_connection",
        make_connector({443: SHELLY_BANNER}, record=record),
    )
    result = await fingerprint_host("10.0.0.8", [443])
    assert result.family_hint == "shelly"
    # TLS with verification disabled (self-signed local devices)
    assert record[0]["kwargs"].get("ssl") is not None
    assert record[0]["kwargs"]["ssl"].verify_mode == ssl.CERT_NONE
    assert record[0]["kwargs"]["ssl"].check_hostname is False
    assert record[0]["kwargs"]["server_hostname"] == "10.0.0.8"


async def test_request_is_read_only_get(monkeypatch):
    writers = {}

    async def connect(ip, port, **kwargs):
        writer = FakeWriter()
        writers[port] = writer
        return FakeReader(SHELLY_BANNER), writer

    monkeypatch.setattr(asyncio, "open_connection", connect)
    await fingerprint_host("192.168.1.243", [80])

    sent = writers[80].written
    assert sent.startswith(b"GET / HTTP/1.1\r\n")
    assert sent == GET_REQUEST.format(host="192.168.1.243").encode("ascii")
    assert writers[80].closed is True  # connection closed after the grab


# ---------------------------------------------------------------------------
# failure paths: never raise
# ---------------------------------------------------------------------------


async def test_connect_error_never_raises(monkeypatch):
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({}, fail_ports={80})
    )
    result = await fingerprint_host("10.0.0.10", [80])
    assert result.family_hint is None
    assert result.confidence == "low"


async def test_timeout_never_raises(monkeypatch):
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({}, sleep_ports={80})
    )
    result = await fingerprint_host("10.0.0.11", [80], timeout=0.05)
    assert result.family_hint is None
    assert result.confidence == "low"


async def test_unexpected_exception_never_raises(monkeypatch):
    async def broken(ip, port, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(asyncio, "open_connection", broken)
    result = await fingerprint_host("10.0.0.12", [80, 443])
    assert result.confidence == "low"


async def test_read_is_bounded(monkeypatch):
    captured = {}

    class BigReader(FakeReader):
        async def read(self, n):
            captured["n"] = n
            return await super().read(n)

    async def connect(ip, port, **kwargs):
        return BigReader(b"x" * (MAX_BANNER_BYTES * 2)), FakeWriter()

    monkeypatch.setattr(asyncio, "open_connection", connect)
    result = await fingerprint_host("10.0.0.13", [80])
    assert captured["n"] == MAX_BANNER_BYTES
    assert result.confidence == "low"  # garbage banner -> no match


# ---------------------------------------------------------------------------
# result shape
# ---------------------------------------------------------------------------


def test_fingerprint_result_to_dict_json_serializable():
    result = FingerprintResult("shelly", "high", ["banner matches 'shelly'"])
    data = result.to_dict("192.168.1.178", [80, 443])
    assert data == {
        "ip": "192.168.1.178",
        "ports": [80, 443],
        "family_hint": "shelly",
        "confidence": "high",
        "evidence": ["banner matches 'shelly'"],
    }
    json.dumps(data)  # must not raise


# ---------------------------------------------------------------------------
# header-preferred matching (ambiguous needles)
# ---------------------------------------------------------------------------


async def test_ambiguous_needle_in_body_is_ignored(monkeypatch):
    """'apc'/'dsm'/'avm' in HTML/JS body text must not fake a family match."""
    banner = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/html\r\n"
        b"\r\n"
        b"<html><body><p>random page mentioning apc dsm avm somewhere</p></body></html>"
    )
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: banner})
    )
    result = await fingerprint_host("10.0.0.30", [80])
    assert result.family_hint is None
    assert result.confidence == "low"


async def test_ambiguous_needle_in_header_counts(monkeypatch):
    banner = b"HTTP/1.1 200 OK\r\nServer: Synology DSM\r\n\r\n<html></html>"
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: banner})
    )
    result = await fingerprint_host("10.0.0.31", [80])
    assert result.family_hint == "infra"
    assert result.confidence == "high"


async def test_banner_without_blank_line_is_all_headers(monkeypatch):
    """Raw TCP banners (no HTTP blank line) are treated as headers entirely."""
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: b"apc ups responds"})
    )
    result = await fingerprint_host("10.0.0.32", [80])
    assert result.family_hint == "infra"
    assert result.confidence == "high"


# ---------------------------------------------------------------------------
# M2: hard per-host wall-clock deadline (covers hung drain/close)
# ---------------------------------------------------------------------------


async def test_hanging_drain_hits_deadline(monkeypatch):
    """A host whose stream hangs past MAX_HOST_SECONDS must not stall the batch."""
    monkeypatch.setattr(fingerprint, "MAX_HOST_SECONDS", 0.1)

    class HangingWriter(FakeWriter):
        async def drain(self):
            await asyncio.sleep(30)  # broken TCP stack: drain never finishes

    async def connect(ip, port, **kwargs):
        return FakeReader(b""), HangingWriter()

    monkeypatch.setattr(asyncio, "open_connection", connect)
    start = time.monotonic()
    result = await fingerprint_host("10.0.0.40", [80])
    elapsed = time.monotonic() - start

    assert result.confidence == "low"
    assert result.family_hint is None
    assert any("deadline" in e for e in result.evidence)
    assert elapsed < 2.0  # bounded by the deadline, not the 30s hang


async def test_deadline_is_max_host_seconds_for_default_timeout(monkeypatch):
    captured = {}
    real_wait_for = asyncio.wait_for

    async def spy(aw, delay, *args, **kwargs):
        captured.setdefault("delay", delay)  # first call = outer deadline
        return await real_wait_for(aw, delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "wait_for", spy)
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: SHELLY_BANNER})
    )
    result = await fingerprint_host("10.0.0.41", [80])
    assert captured["delay"] == fingerprint.MAX_HOST_SECONDS
    assert result.family_hint == "shelly"


async def test_deadline_scales_with_explicit_timeout(monkeypatch):
    captured = {}
    real_wait_for = asyncio.wait_for

    async def spy(aw, delay, *args, **kwargs):
        captured.setdefault("delay", delay)  # first call = outer deadline
        return await real_wait_for(aw, delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "wait_for", spy)
    monkeypatch.setattr(
        asyncio, "open_connection", make_connector({80: SHELLY_BANNER})
    )
    result = await fingerprint_host("10.0.0.42", [80], timeout=5.0)
    assert captured["delay"] == 11.0  # 2 * timeout + 1
    assert result.family_hint == "shelly"