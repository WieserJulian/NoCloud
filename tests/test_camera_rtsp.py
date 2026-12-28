"""Offline unit tests for the OpenHome camera RTSP driver.

These tests run in a plain Python environment WITHOUT Home Assistant and
WITHOUT any network access. All network calls (TCP probe, snapshot HTTP) are
mocked or bypassed; only pure URL-building and driver contract logic is
exercised.
"""
from __future__ import annotations

import asyncio

import pytest

from custom_components.openhome.drivers import camera_rtsp
from custom_components.openhome.drivers.camera_rtsp import (
    DRIVER,
    CameraRtspDriver,
    build_rtsp_url,
    build_snapshot_url,
    detect_brand,
)
from custom_components.openhome.models import EntityType, OpenHomeDevice


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _dahua(name: str = "CAM Test") -> OpenHomeDevice:
    return OpenHomeDevice(
        ip="192.168.1.131",
        mac="e0:50:8b:3c:df:15",
        family="camera",
        model="Dahua-IP-Kamera",
        name=name,
        ports=[80, 443, 554, 5000],
        attrs={"rtsp_user": "user", "rtsp_pass": "pass"},
    )


def _tapo(name: str = "Tapo Test") -> OpenHomeDevice:
    return OpenHomeDevice(
        ip="192.168.1.142",
        mac="b0:19:21:b5:a1:66",
        family="camera",
        model="TP-Link Tapo-Kamera",
        name=name,
        ports=[443, 554],
        attrs={"rtsp_user": "tu", "rtsp_pass": "tp"},
    )


def _update(drv: CameraRtspDriver, dev: OpenHomeDevice):
    """Run the coroutine ``async_update`` inside a plain synchronous test."""
    return asyncio.run(drv.async_update(dev))


# --------------------------------------------------------------------------
# URL builders
# --------------------------------------------------------------------------
def test_dahua_rtsp_url_main_stream():
    url = build_rtsp_url("192.168.1.131", "dahua", "user", "pass")
    assert url == "rtsp://user:pass@192.168.1.131:554/cam/realmonitor?channel=1&subtype=0"


def test_tapo_rtsp_url_stream1():
    url = build_rtsp_url("192.168.1.142", "tapo", "tu", "tp")
    assert url == "rtsp://tu:tp@192.168.1.142:554/stream1"


def test_rtsp_url_without_credentials_omits_authority():
    dahua = build_rtsp_url("192.168.1.133", "dahua")
    assert dahua == "rtsp://192.168.1.133:554/cam/realmonitor?channel=1&subtype=0"
    tapo = build_rtsp_url("192.168.1.143", "tapo")
    assert tapo == "rtsp://192.168.1.143:554/stream1"


def test_rtsp_url_percent_encodes_credentials():
    url = build_rtsp_url("10.0.0.1", "dahua", "us er", "p@ss:w/rd")
    # space, @, :, / must be encoded; host/path separator stays intact
    assert "us%20er:p%40ss%3Aw%2Frd@10.0.0.1:554" in url


def test_rtsp_url_subtype_override():
    url = build_rtsp_url("10.0.0.2", "dahua", subtype=1)
    assert url.endswith("/cam/realmonitor?channel=1&subtype=1")


def test_snapshot_url_dahua():
    assert build_snapshot_url("192.168.1.135", "dahua") == (
        "http://192.168.1.135/cgi-bin/snapshot.cgi"
    )


def test_snapshot_url_tapo_is_none():
    assert build_snapshot_url("192.168.1.142", "tapo") is None


def test_builders_reject_unknown_brand():
    with pytest.raises(ValueError):
        build_rtsp_url("10.0.0.1", "sony")
    with pytest.raises(ValueError):
        build_snapshot_url("10.0.0.1", "sony")


# --------------------------------------------------------------------------
# brand detection
# --------------------------------------------------------------------------
def test_detect_brand_from_model():
    assert detect_brand(_dahua()) == "dahua"
    assert detect_brand(_tapo()) == "tapo"


def test_detect_brand_from_explicit_attr():
    dev = OpenHomeDevice(ip="10.0.0.9", family="camera", attrs={"brand": "tapo"})
    assert detect_brand(dev) == "tapo"


def test_detect_brand_from_tplink_text():
    dev = OpenHomeDevice(ip="10.0.0.9", family="camera", model="TP-Link Camera")
    assert detect_brand(dev) == "tapo"


def test_detect_brand_unknown_returns_none():
    dev = OpenHomeDevice(ip="10.0.0.9", family="camera", model="Mystery Cam")
    assert detect_brand(dev) is None


# --------------------------------------------------------------------------
# driver metadata / registry
# --------------------------------------------------------------------------
def test_driver_registry_exposes_class():
    # The registry expects a *class* at ``DRIVER`` and instantiates it itself.
    from custom_components.openhome.drivers.base import BaseDriver

    assert DRIVER is CameraRtspDriver
    assert issubclass(DRIVER, BaseDriver)
    assert DRIVER.family == "camera"
    assert DRIVER.local_capable is True


def test_registry_lookup_by_family():
    from custom_components.openhome.drivers import get_driver

    drv = get_driver("camera")
    assert isinstance(drv, CameraRtspDriver)


# --------------------------------------------------------------------------
# async_update (pure, no network)
# --------------------------------------------------------------------------
def test_async_update_dahua_returns_single_camera_entity():
    drv = CameraRtspDriver()
    dev = _dahua()
    entities = _update(drv, dev)
    assert len(entities) == 1
    ent = entities[0]
    assert ent.key == "camera:main"
    assert ent.entity_type == EntityType.CAMERA
    assert ent.state is None
    assert ent.writable is False
    assert ent.attributes["brand"] == "dahua"
    assert ent.attributes["model"] == "Dahua-IP-Kamera"
    assert ent.attributes["rtsp_url"].startswith("rtsp://user:pass@192.168.1.131:554/")
    assert ent.attributes["snapshot_url"] == "http://192.168.1.131/cgi-bin/snapshot.cgi"


def test_async_update_tapo_has_no_snapshot():
    drv = CameraRtspDriver()
    dev = _tapo()
    ent = _update(drv, dev)[0]
    assert ent.attributes["brand"] == "tapo"
    assert ent.attributes["snapshot_url"] is None
    assert ent.attributes["rtsp_url"].endswith(":554/stream1")


def test_async_update_uses_driver_config_credentials():
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    dev = OpenHomeDevice(ip="192.168.1.133", family="camera", model="Dahua-IP-Kamera")
    ent = _update(drv, dev)[0]
    assert "cfguser:cfgpass@192.168.1.133" in ent.attributes["rtsp_url"]


def test_device_attrs_credentials_win_over_config():
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    dev = _dahua()  # attrs carry user/pass
    ent = _update(drv, dev)[0]
    assert "user:pass@192.168.1.131" in ent.attributes["rtsp_url"]
    assert "cfguser" not in ent.attributes["rtsp_url"]


def test_async_update_returns_empty_for_unknown_brand():
    drv = CameraRtspDriver()
    dev = OpenHomeDevice(ip="10.0.0.9", family="camera", model="Mystery Cam")
    assert _update(drv, dev) == []


def test_async_update_returns_empty_without_ip():
    drv = CameraRtspDriver()
    dev = OpenHomeDevice(ip="", family="camera", model="Dahua-IP-Kamera")
    assert _update(drv, dev) == []


def test_async_update_never_raises_on_bad_device(monkeypatch):
    drv = CameraRtspDriver()
    # Force an internal failure; update must swallow it and return [].
    def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(camera_rtsp, "build_rtsp_url", boom)
    assert _update(drv, _dahua()) == []


# --------------------------------------------------------------------------
# probe (network mocked — must never raise, must never hit the network)
#
# Async tests are driven with asyncio.run() so the suite needs nothing
# beyond pytest itself (no pytest-asyncio plugin).
# --------------------------------------------------------------------------
def test_probe_success_enriches_device(monkeypatch):
    drv = CameraRtspDriver()

    async def fake_tcp(host, port, timeout=None):
        assert port == 554
        return True

    async def fake_snapshot(device, timeout=None):
        return True

    monkeypatch.setattr(drv, "_tcp_probe", fake_tcp)
    monkeypatch.setattr(drv, "_snapshot_check", fake_snapshot)

    dev = _dahua()
    assert asyncio.run(drv.probe(None, dev)) is True
    assert dev.online is True
    assert dev.attrs["brand"] == "dahua"
    assert dev.attrs["rtsp_url"].startswith("rtsp://user:pass@192.168.1.131:554/")
    assert dev.attrs["snapshot_url"] == "http://192.168.1.131/cgi-bin/snapshot.cgi"
    assert dev.attrs["snapshot_ok"] is True
    # .131 is flagged as ONVIF-broken
    assert dev.attrs["onvif_broken"] is True


def test_probe_tcp_closed_returns_false(monkeypatch):
    drv = CameraRtspDriver()

    async def fake_tcp(host, port, timeout=None):
        return False

    monkeypatch.setattr(drv, "_tcp_probe", fake_tcp)
    dev = _dahua()
    assert asyncio.run(drv.probe(None, dev)) is False
    assert dev.online is False


def test_probe_never_raises_when_tcp_raises(monkeypatch):
    drv = CameraRtspDriver()

    async def bad_tcp(host, port, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(drv, "_tcp_probe", bad_tcp)
    # probe must swallow the exception and return False
    assert asyncio.run(drv.probe(None, _dahua())) is False


def test_probe_snapshot_failure_does_not_block(monkeypatch):
    """RTSP open but snapshot endpoint down -> camera still reachable."""
    drv = CameraRtspDriver()

    async def fake_tcp(host, port, timeout=None):
        return True

    async def failing_snapshot(device, timeout=None):
        raise RuntimeError("snapshot blew up")

    monkeypatch.setattr(drv, "_tcp_probe", fake_tcp)
    monkeypatch.setattr(drv, "_snapshot_check", failing_snapshot)

    dev = _dahua()
    assert asyncio.run(drv.probe(None, dev)) is True
    assert dev.attrs["snapshot_ok"] is None


def test_probe_unknown_brand_returns_false_without_network(monkeypatch):
    drv = CameraRtspDriver()

    async def fail_tcp(host, port, timeout=None):  # pragma: no cover - must not run
        raise AssertionError("TCP probe should not run for unknown brand")

    monkeypatch.setattr(drv, "_tcp_probe", fail_tcp)
    dev = OpenHomeDevice(ip="10.0.0.9", family="camera", model="Mystery Cam")
    assert asyncio.run(drv.probe(None, dev)) is False


def test_probe_tapo_skips_snapshot(monkeypatch):
    drv = CameraRtspDriver()

    async def fake_tcp(host, port, timeout=None):
        return True

    async def fail_snapshot(device, timeout=None):  # pragma: no cover - must not run
        raise AssertionError("Tapo has no snapshot endpoint; must be skipped")

    monkeypatch.setattr(drv, "_tcp_probe", fake_tcp)
    monkeypatch.setattr(drv, "_snapshot_check", fail_snapshot)

    dev = _tapo()
    assert asyncio.run(drv.probe(None, dev)) is True
    assert dev.attrs["brand"] == "tapo"
    assert "snapshot_url" not in dev.attrs
    assert dev.attrs.get("onvif_broken") is None


# --------------------------------------------------------------------------
# read-only contract
# --------------------------------------------------------------------------
def test_async_command_raises_not_implemented():
    drv = CameraRtspDriver()
    with pytest.raises(NotImplementedError):
        asyncio.run(drv.async_command(_dahua(), "camera:main", True))


def test_async_close_is_noop():
    drv = CameraRtspDriver()
    assert asyncio.run(drv.async_close(_dahua())) is None
