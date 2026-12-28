"""Offline unit tests for the OpenHome camera RTSP driver.

These tests run in a plain Python environment WITHOUT Home Assistant and
WITHOUT any network access. All network calls (TCP probe, snapshot HTTP) are
mocked or bypassed; only pure URL-building and driver contract logic is
exercised.
"""
from __future__ import annotations

import asyncio

import pytest

from custom_components.openhome_local.drivers import camera_rtsp
from custom_components.openhome_local.drivers.camera_rtsp import (
    DRIVER,
    CameraRtspDriver,
    build_rtsp_url,
    build_snapshot_url,
    detect_brand,
)
from custom_components.openhome_local.models import EntityType, OpenHomeDevice


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _dahua(name: str = "CAM Test") -> OpenHomeDevice:
    return OpenHomeDevice(
        ip="192.168.1.234",
        mac="02:00:00:00:00:24",
        family="camera",
        model="Dahua-IP-Kamera",
        name=name,
        ports=[80, 443, 554, 5000],
        attrs={"rtsp_user": "user", "rtsp_pass": "pass"},
    )


def _tapo(name: str = "Tapo Test") -> OpenHomeDevice:
    return OpenHomeDevice(
        ip="192.168.1.237",
        mac="02:00:00:00:00:25",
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
    url = build_rtsp_url("192.168.1.234", "dahua", "user", "pass")
    assert url == "rtsp://user:pass@192.168.1.234:554/cam/realmonitor?channel=1&subtype=0"


def test_tapo_rtsp_url_stream1():
    url = build_rtsp_url("192.168.1.237", "tapo", "tu", "tp")
    assert url == "rtsp://tu:tp@192.168.1.237:554/stream1"


def test_rtsp_url_without_credentials_omits_authority():
    dahua = build_rtsp_url("192.168.1.235", "dahua")
    assert dahua == "rtsp://192.168.1.235:554/cam/realmonitor?channel=1&subtype=0"
    tapo = build_rtsp_url("192.168.1.210", "tapo")
    assert tapo == "rtsp://192.168.1.210:554/stream1"


def test_rtsp_url_percent_encodes_credentials():
    url = build_rtsp_url("10.0.0.1", "dahua", "us er", "p@ss:w/rd")
    # space, @, :, / must be encoded; host/path separator stays intact
    assert "us%20er:p%40ss%3Aw%2Frd@10.0.0.1:554" in url


def test_rtsp_url_subtype_override():
    url = build_rtsp_url("10.0.0.2", "dahua", subtype=1)
    assert url.endswith("/cam/realmonitor?channel=1&subtype=1")


def test_snapshot_url_dahua():
    assert build_snapshot_url("192.168.1.236", "dahua") == (
        "http://192.168.1.236/cgi-bin/snapshot.cgi"
    )


def test_snapshot_url_tapo_is_none():
    assert build_snapshot_url("192.168.1.237", "tapo") is None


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
    from custom_components.openhome_local.drivers.base import BaseDriver

    assert DRIVER is CameraRtspDriver
    assert issubclass(DRIVER, BaseDriver)
    assert DRIVER.family == "camera"
    assert DRIVER.local_capable is True


def test_registry_lookup_by_family():
    from custom_components.openhome_local.drivers import get_driver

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
    # SECURITY: attributes are credential-free (rtsp://<ip>:554/<path>)
    assert ent.attributes["rtsp_url"] == (
        "rtsp://192.168.1.234:554/cam/realmonitor?channel=1&subtype=0"
    )
    assert ent.attributes["snapshot_url"] == "http://192.168.1.234/cgi-bin/snapshot.cgi"


def test_async_update_tapo_has_no_snapshot():
    drv = CameraRtspDriver()
    dev = _tapo()
    ent = _update(drv, dev)[0]
    assert ent.attributes["brand"] == "tapo"
    assert ent.attributes["snapshot_url"] is None
    assert ent.attributes["rtsp_url"] == "rtsp://192.168.1.237:554/stream1"


def test_async_update_driver_config_credentials_stay_out_of_attributes():
    """Driver-configured fallback credentials must never reach attributes."""
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    dev = OpenHomeDevice(ip="192.168.1.235", family="camera", model="Dahua-IP-Kamera")
    ent = _update(drv, dev)[0]
    url = ent.attributes["rtsp_url"]
    assert url == "rtsp://192.168.1.235:554/cam/realmonitor?channel=1&subtype=0"
    assert "cfguser" not in url
    assert "cfgpass" not in url
    # ...but the internal consumption path still yields the full URL
    internal = drv.internal_stream_url(dev)
    assert internal is not None
    assert "cfguser:cfgpass@192.168.1.235" in internal


def test_device_attrs_credentials_win_over_config_for_internal_url():
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    dev = _dahua()  # attrs carry user/pass
    ent = _update(drv, dev)[0]
    # public surface: credential-free
    url = ent.attributes["rtsp_url"]
    assert "user" not in url
    assert "pass" not in url
    assert "cfguser" not in url
    # internal consumption: attrs credentials win over driver defaults
    internal = drv.internal_stream_url(dev)
    assert internal is not None
    assert "user:pass@192.168.1.234" in internal
    assert "cfguser" not in internal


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
# credential masking (SECURITY)
#
# Public surfaces (entity attributes, device.attrs["rtsp_url"]) must never
# contain credentials — plain OR percent-encoded. The full URL exists only
# transiently for internal consumption (stream setup).
# --------------------------------------------------------------------------
def _public_surfaces(drv: CameraRtspDriver, dev: OpenHomeDevice) -> list[str]:
    """Collect every public string surface the driver produces for *dev*."""
    surfaces: list[str] = []
    ent = _update(drv, dev)[0]
    surfaces.extend(str(v) for v in ent.attributes.values() if v)
    # explicit: snapshot_url is a public surface too (reviewer gap closure)
    surfaces.append(str(ent.attributes.get("snapshot_url") or ""))
    surfaces.append(str(dev.attrs.get("rtsp_url", "")))
    surfaces.append(str(dev.attrs.get("snapshot_url") or ""))
    return surfaces


def test_attributes_never_contain_plain_credentials_dahua():
    drv = CameraRtspDriver()
    dev = _dahua()  # rtsp_user="user", rtsp_pass="pass"
    for surface in _public_surfaces(drv, dev):
        assert "user:pass@" not in surface
        assert "user:" not in surface
        assert "@192.168.1.234" not in surface


def test_attributes_never_contain_plain_credentials_tapo():
    drv = CameraRtspDriver()
    dev = _tapo()  # rtsp_user="tu", rtsp_pass="tp"
    for surface in _public_surfaces(drv, dev):
        assert "tu:tp@" not in surface
        assert "@192.168.1.237" not in surface


def test_attributes_never_contain_percent_encoded_credentials():
    """Tricky passwords (@, :, /, space) must not leak in encoded form."""
    drv = CameraRtspDriver()
    dev = OpenHomeDevice(
        ip="10.0.0.1",
        family="camera",
        model="Dahua-IP-Kamera",
        attrs={"rtsp_user": "us er", "rtsp_pass": "p@ss:w/rd"},
    )
    surfaces = _public_surfaces(drv, dev)
    # percent-encoded fragments of "p@ss:w/rd" and "us er"
    assert "p%40ss" not in "".join(surfaces)
    assert "p%3A" not in "".join(surfaces).lower()
    assert "w%2Frd" not in "".join(surfaces)
    assert "us%20er" not in "".join(surfaces)
    # plain fragments
    joined = "".join(surfaces)
    assert "p@ss" not in joined
    assert "us er" not in joined
    # no authority component at all
    for surface in surfaces:
        assert "@" not in surface


def test_attributes_masking_with_driver_config_credentials():
    """Even constructor-configured defaults stay out of public surfaces."""
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    dev = OpenHomeDevice(
        ip="10.0.0.2", family="camera", model="TP-Link Tapo-Kamera"
    )
    for surface in _public_surfaces(drv, dev):
        assert "cfguser" not in surface
        assert "cfgpass" not in surface
        assert "@" not in surface


def test_probe_masks_rtsp_url_in_device_attrs(monkeypatch):
    drv = CameraRtspDriver()

    async def fake_tcp(host, port, timeout=None):
        return True

    monkeypatch.setattr(drv, "_tcp_probe", fake_tcp)
    dev = _dahua()
    assert asyncio.run(drv.probe(None, dev)) is True
    url = dev.attrs["rtsp_url"]
    assert url == "rtsp://192.168.1.234:554/cam/realmonitor?channel=1&subtype=0"
    assert "user" not in url
    assert "@" not in url


def test_internal_url_still_contains_credentials():
    """The internal consumption path must keep working (full URL)."""
    dev = _dahua()
    url = camera_rtsp.build_internal_rtsp_url(dev)
    assert url == (
        "rtsp://user:pass@192.168.1.234:554/cam/realmonitor?channel=1&subtype=0"
    )


def test_internal_url_percent_encodes_credentials():
    dev = OpenHomeDevice(
        ip="10.0.0.1",
        family="camera",
        model="Dahua-IP-Kamera",
        attrs={"rtsp_user": "us er", "rtsp_pass": "p@ss:w/rd"},
    )
    url = camera_rtsp.build_internal_rtsp_url(dev)
    assert url is not None
    assert "us%20er:p%40ss%3Aw%2Frd@10.0.0.1:554" in url


def test_internal_url_prefers_device_attrs_over_defaults():
    dev = _tapo()  # attrs: tu/tp
    url = camera_rtsp.build_internal_rtsp_url(dev, "cfguser", "cfgpass")
    assert url is not None
    assert "tu:tp@192.168.1.237:554/stream1" in url
    assert "cfguser" not in url


def test_internal_url_uses_defaults_when_attrs_empty():
    dev = OpenHomeDevice(
        ip="10.0.0.9", family="camera", model="TP-Link Tapo-Kamera"
    )
    url = camera_rtsp.build_internal_rtsp_url(dev, "cfguser", "cfgpass")
    assert url is not None
    assert "cfguser:cfgpass@10.0.0.9:554/stream1" in url


def test_internal_url_returns_none_without_ip_or_brand():
    assert camera_rtsp.build_internal_rtsp_url(
        OpenHomeDevice(ip="", family="camera", model="Dahua-IP-Kamera")
    ) is None
    assert camera_rtsp.build_internal_rtsp_url(
        OpenHomeDevice(ip="10.0.0.9", family="camera", model="Mystery Cam")
    ) is None


def test_driver_internal_stream_url_uses_config_defaults():
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    dev = OpenHomeDevice(ip="10.0.0.9", family="camera", model="Dahua-IP-Kamera")
    assert drv.internal_stream_url(dev) == (
        "rtsp://cfguser:cfgpass@10.0.0.9:554/cam/realmonitor?channel=1&subtype=0"
    )


def test_public_url_equals_internal_url_minus_authority():
    """Sanity: masking only removes the authority, path/query stay intact."""
    drv = CameraRtspDriver()
    dev = _dahua()
    public = _update(drv, dev)[0].attributes["rtsp_url"]
    internal = drv.internal_stream_url(dev)
    assert internal is not None
    assert internal.startswith("rtsp://user:pass@")
    assert "rtsp://" + internal.split("@", 1)[1] == public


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
    # ONVIF_BROKEN_IPS ships empty; flag the fixture IP for this test
    monkeypatch.setattr(camera_rtsp, "ONVIF_BROKEN_IPS", frozenset({dev.ip}))
    assert asyncio.run(drv.probe(None, dev)) is True
    assert dev.online is True
    assert dev.attrs["brand"] == "dahua"
    # SECURITY: device.attrs["rtsp_url"] is credential-free
    assert dev.attrs["rtsp_url"] == (
        "rtsp://192.168.1.234:554/cam/realmonitor?channel=1&subtype=0"
    )
    assert dev.attrs["snapshot_url"] == "http://192.168.1.234/cgi-bin/snapshot.cgi"
    assert dev.attrs["snapshot_ok"] is True
    # fixture IP is flagged as ONVIF-broken (see monkeypatch above)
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


# --------------------------------------------------------------------------
# m1: brand attr normalization (capitalized/mixed-case YAML values)
# --------------------------------------------------------------------------
def test_internal_url_normalizes_capitalized_brand_attr():
    dev = OpenHomeDevice(ip="10.0.0.3", family="camera", attrs={"brand": " Dahua "})
    assert camera_rtsp.build_internal_rtsp_url(dev) == (
        "rtsp://10.0.0.3:554/cam/realmonitor?channel=1&subtype=0"
    )


def test_internal_url_normalizes_uppercase_brand_attr():
    dev = OpenHomeDevice(ip="10.0.0.4", family="camera", attrs={"brand": "TAPO"})
    assert camera_rtsp.build_internal_rtsp_url(dev) == (
        "rtsp://10.0.0.4:554/stream1"
    )


def test_async_update_normalizes_capitalized_brand_attr():
    dev = OpenHomeDevice(ip="10.0.0.5", family="camera", attrs={"brand": "Dahua"})
    ent = _update(CameraRtspDriver(), dev)[0]
    assert ent.attributes["brand"] == "dahua"
    assert ent.attributes["rtsp_url"] == (
        "rtsp://10.0.0.5:554/cam/realmonitor?channel=1&subtype=0"
    )


def test_probe_normalizes_capitalized_brand_attr(monkeypatch):
    drv = CameraRtspDriver()

    async def fake_tcp(host, port, timeout=None):
        return True

    async def fake_snapshot(device, timeout=None):
        return True

    monkeypatch.setattr(drv, "_tcp_probe", fake_tcp)
    monkeypatch.setattr(drv, "_snapshot_check", fake_snapshot)
    dev = OpenHomeDevice(ip="10.0.0.6", family="camera", attrs={"brand": "Tapo"})
    assert asyncio.run(drv.probe(None, dev)) is True
    assert dev.attrs["brand"] == "tapo"
    assert dev.attrs["rtsp_url"] == "rtsp://10.0.0.6:554/stream1"


def test_unknown_brand_attr_still_falls_back_to_model_text():
    """Normalization must not break the model/name fallback detection."""
    dev = OpenHomeDevice(
        ip="10.0.0.7", family="camera", model="TP-Link Tapo-Kamera",
        attrs={"brand": "SOMETHING-ELSE"},
    )
    assert detect_brand(dev) == "tapo"
    ent = _update(CameraRtspDriver(), dev)[0]
    assert ent.attributes["brand"] == "tapo"


# --------------------------------------------------------------------------
# m2: probe empty-IP guard (mirrors async_update)
# --------------------------------------------------------------------------
def test_probe_returns_false_without_ip(monkeypatch):
    drv = CameraRtspDriver()

    async def fail_tcp(host, port, timeout=None):  # pragma: no cover
        raise AssertionError("TCP probe must not run without an IP")

    monkeypatch.setattr(drv, "_tcp_probe", fail_tcp)
    dev = OpenHomeDevice(ip="", family="camera", model="Dahua-IP-Kamera")
    assert asyncio.run(drv.probe(None, dev)) is False
    assert dev.online is False


# --------------------------------------------------------------------------
# SECURITY: probe masking, parameterized over brand x credential flavor.
# EVERY device.attrs value the driver produces must be credential-free
# (plain OR percent-encoded); rtsp_url AND snapshot_url included.
# --------------------------------------------------------------------------
@pytest.mark.parametrize("brand", ["dahua", "tapo"])
@pytest.mark.parametrize("flavor", ["plain", "tricky", "no_creds", "driver_cfg"])
def test_probe_masks_credentials_in_all_device_attrs(monkeypatch, brand, flavor):
    if brand == "dahua":
        ip, model = "192.168.1.234", "Dahua-IP-Kamera"
    else:
        ip, model = "192.168.1.237", "TP-Link Tapo-Kamera"

    drv_kwargs: dict = {}
    attrs: dict = {}
    forbidden: list[str] = []
    if flavor == "plain":
        attrs = {"rtsp_user": "user", "rtsp_pass": "pass"}
        forbidden = ["user", "pass"]
    elif flavor == "tricky":
        attrs = {"rtsp_user": "us er", "rtsp_pass": "p@ss:w/rd"}
        # percent-encoded fragments (compared case-insensitively)
        forbidden = ["us%20er", "p%40ss", "%3a", "w%2frd", "us er", "p@ss"]
    elif flavor == "driver_cfg":
        drv_kwargs = {"rtsp_user": "cfguser", "rtsp_pass": "cfgpass"}
        forbidden = ["cfguser", "cfgpass"]
    # flavor == "no_creds": neither device attrs nor driver defaults

    drv = CameraRtspDriver(**drv_kwargs)

    async def fake_tcp(host, port, timeout=None):
        return True

    async def fake_snapshot(device, timeout=None):
        return True

    monkeypatch.setattr(drv, "_tcp_probe", fake_tcp)
    monkeypatch.setattr(drv, "_snapshot_check", fake_snapshot)
    dev = OpenHomeDevice(ip=ip, family="camera", model=model, attrs=attrs)
    assert asyncio.run(drv.probe(None, dev)) is True

    # every driver-produced attrs value must be credential-free
    for key, value in dev.attrs.items():
        if key in ("rtsp_user", "rtsp_pass"):
            continue  # user-supplied inventory inputs, not driver output
        text = str(value).lower()
        for frag in forbidden:
            assert frag not in text, f"attrs[{key!r}]={value!r} leaks {frag!r}"
        # no authority component on ANY public surface
        assert "@" not in str(value), f"attrs[{key!r}]={value!r} has an authority"

    # the credential-bearing URL exists ONLY via the internal consumption path
    internal = drv.internal_stream_url(dev)
    assert internal is not None
    if flavor == "plain":
        assert f"user:pass@{ip}" in internal
    elif flavor == "tricky":
        assert f"us%20er:p%40ss%3Aw%2Frd@{ip}" in internal
    elif flavor == "driver_cfg":
        assert f"cfguser:cfgpass@{ip}" in internal
    else:  # no_creds
        assert "@" not in internal
