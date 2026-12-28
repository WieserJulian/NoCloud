"""Offline stub-based tests for the OpenHome camera PLATFORM (``camera.py``).

Home Assistant is NOT installed in the test env. The HA modules that
``camera.py`` imports (``homeassistant.components.camera``,
``homeassistant.const``, ``homeassistant.helpers.entity``) are stubbed into
``sys.modules`` BEFORE the module is imported — same pattern as
``tests/test_init_services.py`` (voluptuous stub + FakeHass). The stubs are
installed at module import time and intentionally left in place: the real
packages do not exist here, and no other test file imports them.

The ``Camera`` stub mimics HA core 2025.1.0 (verified against
home-assistant/core @ 2025.1.0, ``homeassistant/components/camera/__init__.py``):

- ``Camera.__init__(self)`` takes NO arguments and sets ``_cache``, ``stream``,
  ``stream_options``, ``content_type``, ``access_tokens`` (deque), calls
  ``async_update_token()``, and initialises ``_create_stream_lock``,
  ``_webrtc_provider`` / ``_legacy_webrtc_provider``.
- Streams are exposed via the OVERRIDABLE ``async def stream_source() ->
  str | None`` (consumed by ``Camera.async_create_stream``) plus
  ``_attr_supported_features = CameraEntityFeature.STREAM`` (IntFlag,
  ``STREAM = 2``). There is NO ``async_set_stream_source`` setter in HA core.

Covers: H1 (stream_source override, no one-shot setter), H2 (Camera.__init__
actually runs), M1 (snapshot Basic-auth via HTTP header, never in the URL),
m3 (exception MESSAGES never reach the logs).
"""
from __future__ import annotations

import asyncio
import collections
import logging
import sys
import types
from enum import IntFlag

import pytest

from custom_components.openhome_local.drivers.camera_rtsp import CameraRtspDriver
from custom_components.openhome_local.models import (
    EntityType,
    OpenHomeDevice,
    OpenHomeEntity,
)


# ---------------------------------------------------------------------------
# HA stubs — installed into sys.modules BEFORE importing camera.py
# ---------------------------------------------------------------------------
def _install_ha_stubs() -> types.ModuleType:
    """Inject minimal ``homeassistant`` stubs; return the camera stub module."""

    class Entity:
        """Mimics ``homeassistant.helpers.entity.Entity`` (HA 2025.1.0)."""

        _attr_name: str | None = None
        _attr_unique_id: str | None = None
        _attr_should_poll: bool = True

        @property
        def unique_id(self) -> str | None:
            return self._attr_unique_id

        @property
        def name(self) -> str | None:
            return self._attr_name

        def async_write_ha_state(self) -> None:
            pass

        async def async_added_to_hass(self) -> None:
            pass

        async def async_will_remove_from_hass(self) -> None:
            pass

    class CameraEntityFeature(IntFlag):
        # verbatim from HA core: class CameraEntityFeature(IntFlag)
        ON_OFF = 1
        STREAM = 2

    class Camera(Entity):
        """Mimics ``homeassistant.components.camera.Camera`` (HA 2025.1.0)."""

        _attr_supported_features: CameraEntityFeature = CameraEntityFeature(0)

        def __init__(self) -> None:
            # real signature: ``Camera.__init__(self)`` — takes NO arguments
            self._cache: dict = {}
            self.stream = None
            self.stream_options: dict = {}
            self.content_type: str = "image/jpeg"
            self.access_tokens: collections.deque = collections.deque([], 2)
            self.async_update_token()
            self._create_stream_lock = None
            self._webrtc_provider = None
            self._legacy_webrtc_provider = None

        def async_update_token(self) -> None:
            self.access_tokens.append("stub-token")
            self.__dict__.pop("entity_picture", None)

        async def stream_source(self) -> str | None:
            """Overridable stream API (H1): returns None by default."""
            return None

        async def async_camera_image(self, width=None, height=None):
            return None

    camera_mod = types.ModuleType("homeassistant.components.camera")
    camera_mod.Camera = Camera
    camera_mod.CameraEntityFeature = CameraEntityFeature

    class Platform:
        CAMERA = "camera"

    const_mod = types.ModuleType("homeassistant.const")
    const_mod.Platform = Platform

    entity_mod = types.ModuleType("homeassistant.helpers.entity")
    entity_mod.Entity = Entity

    ha = types.ModuleType("homeassistant")
    ha.__path__ = []  # mark as package
    comps = types.ModuleType("homeassistant.components")
    comps.__path__ = []
    helpers = types.ModuleType("homeassistant.helpers")
    helpers.__path__ = []

    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.components"] = comps
    sys.modules["homeassistant.components.camera"] = camera_mod
    sys.modules["homeassistant.const"] = const_mod
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.entity"] = entity_mod
    return camera_mod


ha_camera = _install_ha_stubs()

# NOW (and only now) importable: camera.py pulls in the stubs above.
import custom_components.openhome_local.camera as camera_platform  # noqa: E402

CameraEntityFeature = ha_camera.CameraEntityFeature


# ---------------------------------------------------------------------------
# fakes (hub / device / entity)
# ---------------------------------------------------------------------------
class FakeEngine:
    def __init__(self, driver=None):
        self._driver = driver

    def driver_for(self, family):
        if self._driver is None:
            raise KeyError(family)
        return self._driver


class FakeHub:
    def __init__(self, device=None, driver=None):
        self._device = device
        self.engine = FakeEngine(driver)
        self.listeners: list = []

    def device(self, ip):
        return self._device

    def add_listener(self, callback):
        self.listeners.append(callback)

    def remove_listener(self, callback):
        if callback in self.listeners:
            self.listeners.remove(callback)


def _device(attrs=None, ip="192.168.1.234"):
    return OpenHomeDevice(
        ip=ip,
        family="camera",
        model="Dahua-IP-Kamera",
        name="Kamera Test",
        attrs=attrs if attrs is not None else {"rtsp_user": "user", "rtsp_pass": "pass"},
    )


def _entity(dev, attributes=None):
    if attributes is None:
        attributes = {
            "rtsp_url": "rtsp://192.168.1.234:554/cam/realmonitor?channel=1&subtype=0",
            "snapshot_url": "http://192.168.1.234/cgi-bin/snapshot.cgi",
            "brand": "dahua",
            "model": "Dahua-IP-Kamera",
        }
    return OpenHomeEntity(
        key="camera:main",
        entity_type=EntityType.CAMERA,
        name="Kamera Test",
        device_ip=dev.ip,
        family="camera",
        attributes=attributes,
    )


def _camera(dev=None, driver=None, attributes=None, hub=None):
    dev = dev if dev is not None else _device()
    driver = driver if driver is not None else CameraRtspDriver()
    hub = hub if hub is not None else FakeHub(device=dev, driver=driver)
    ent = _entity(dev, attributes)
    return camera_platform.OpenHomeCamera(hub, ent), hub, dev, ent


# ---------------------------------------------------------------------------
# aiohttp stub (aiohttp is NOT installed here; camera.py imports it lazily)
# ---------------------------------------------------------------------------
def _install_aiohttp_stub(calls, fail_with=None, status=200, body=b"\xff\xd8jpeg"):
    stub = types.ModuleType("aiohttp")

    class BasicAuth:
        def __init__(self, login, password, encoding="latin1"):
            self.login = login
            self.password = password

    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    class _Response:
        def __init__(self):
            self.status = status

        async def read(self):
            return body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Session:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, auth=None, ssl=None):
            calls.append({"url": url, "auth": auth, "ssl": ssl})
            if fail_with is not None:
                raise fail_with
            return _Response()

    stub.BasicAuth = BasicAuth
    stub.ClientTimeout = ClientTimeout
    stub.ClientSession = _Session
    return stub


# ---------------------------------------------------------------------------
# H2: Camera.__init__ must actually run
# ---------------------------------------------------------------------------
def test_camera_init_runs_base_camera_init():
    """H2: MRO is OpenHomeCamera -> OpenHomeEntityBase -> Camera; the base
    does not chain, so Camera.__init__ must be called explicitly."""
    cam, hub, dev, ent = _camera()
    # no AttributeError: everything Camera.__init__ sets is present
    assert isinstance(cam.access_tokens, collections.deque)
    assert cam._webrtc_provider is None
    assert cam._create_stream_lock is None
    assert cam.stream is None
    assert cam.content_type == "image/jpeg"
    # base-class state intact as well
    assert cam._hub is hub
    assert cam._entity is ent
    assert cam._attr_unique_id == ent.unique_id
    assert cam._attr_name == "Kamera Test"


def test_camera_name_falls_back_to_german_default():
    dev = _device()
    dev.name = ""
    ent = _entity(dev)
    ent.name = ""
    cam = camera_platform.OpenHomeCamera(FakeHub(device=dev), ent)
    assert cam._attr_name == "Kamera"


# ---------------------------------------------------------------------------
# H1: streams via stream_source() override + STREAM feature flag
# ---------------------------------------------------------------------------
def test_camera_advertises_stream_feature():
    cam, *_ = _camera()
    assert cam._attr_supported_features & CameraEntityFeature.STREAM


def test_no_one_shot_stream_setter_exists():
    """H1: HA core has NO ``async_set_stream_source`` — we must not call it."""
    cam, *_ = _camera()
    assert not hasattr(cam, "async_set_stream_source")
    assert not hasattr(ha_camera.Camera, "async_set_stream_source")


def test_async_added_to_hass_only_registers_listener():
    """H1: entity add no longer attempts a stream-source set (that raised
    AttributeError before the fix); it just wires the hub listener."""
    cam, hub, *_ = _camera()

    async def run():
        await cam.async_added_to_hass()

    asyncio.run(run())
    assert len(hub.listeners) == 1

    asyncio.run(cam.async_will_remove_from_hass())
    assert hub.listeners == []


def test_stream_source_delegates_to_stream_url():
    """H1: stream_source() re-evaluates the URL on demand via _stream_url()."""
    cam, *_ = _camera()
    calls: list[int] = []

    def fake_stream_url():
        calls.append(1)
        return "rtsp://sentinel:554/x"

    cam._stream_url = fake_stream_url
    assert asyncio.run(cam.stream_source()) == "rtsp://sentinel:554/x"
    assert asyncio.run(cam.stream_source()) == "rtsp://sentinel:554/x"
    assert calls == [1, 1]  # re-evaluated on EVERY call, never cached


def test_stream_source_returns_internal_url_with_credentials():
    """The internal stream path keeps the full (credentialled) URL — and
    the PUBLIC attribute surface stays credential-free."""
    cam, hub, dev, ent = _camera()
    url = asyncio.run(cam.stream_source())
    assert url == (
        "rtsp://user:pass@192.168.1.234:554/cam/realmonitor?channel=1&subtype=0"
    )
    public = cam.extra_state_attributes
    assert public is not None
    for value in public.values():
        assert "user:pass@" not in str(value)
        assert "@" not in str(value)


def test_stream_source_uses_driver_defaults_when_attrs_empty():
    dev = _device(attrs={})
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    cam, *_ = _camera(dev=dev, driver=drv)
    assert asyncio.run(cam.stream_source()) == (
        "rtsp://cfguser:cfgpass@192.168.1.234:554/cam/realmonitor?channel=1&subtype=0"
    )


def test_stream_source_none_when_device_missing():
    """Guarded: a missing device must not raise during stream setup."""
    cam, *_ = _camera(hub=FakeHub(device=None, driver=CameraRtspDriver()))
    assert asyncio.run(cam.stream_source()) is None


# ---------------------------------------------------------------------------
# M1: snapshot fetch authenticates via HTTP header, never via the URL
# ---------------------------------------------------------------------------
def test_snapshot_fetch_sends_basic_auth_header_never_url(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(sys.modules, "aiohttp", _install_aiohttp_stub(calls))
    cam, *_ = _camera()
    result = asyncio.run(cam.async_camera_image())
    assert result == b"\xff\xd8jpeg"
    assert len(calls) == 1
    call = calls[0]
    # URL stays credential-free ...
    assert call["url"] == "http://192.168.1.234/cgi-bin/snapshot.cgi"
    assert "@" not in call["url"]
    assert "user" not in call["url"]
    # ... credentials travel via the auth header object instead
    assert call["auth"] is not None
    assert call["auth"].login == "user"
    assert call["auth"].password == "pass"


def test_snapshot_fetch_auth_prefers_device_attrs_over_driver_defaults(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(sys.modules, "aiohttp", _install_aiohttp_stub(calls))
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    cam, *_ = _camera(driver=drv)  # device attrs: user/pass
    asyncio.run(cam.async_camera_image())
    assert calls[0]["auth"].login == "user"
    assert calls[0]["auth"].password == "pass"


def test_snapshot_fetch_uses_driver_defaults_when_attrs_empty(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(sys.modules, "aiohttp", _install_aiohttp_stub(calls))
    drv = CameraRtspDriver(rtsp_user="cfguser", rtsp_pass="cfgpass")
    cam, *_ = _camera(dev=_device(attrs={}), driver=drv)
    asyncio.run(cam.async_camera_image())
    assert calls[0]["auth"].login == "cfguser"
    assert calls[0]["auth"].password == "cfgpass"


def test_snapshot_fetch_no_auth_when_no_credentials(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(sys.modules, "aiohttp", _install_aiohttp_stub(calls))
    cam, *_ = _camera(dev=_device(attrs={}), driver=CameraRtspDriver())
    result = asyncio.run(cam.async_camera_image())
    assert result == b"\xff\xd8jpeg"
    assert calls[0]["auth"] is None


def test_snapshot_fetch_without_snapshot_url_returns_none(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(sys.modules, "aiohttp", _install_aiohttp_stub(calls))
    cam, *_ = _camera(attributes={"rtsp_url": "rtsp://192.168.1.234:554/x"})
    assert asyncio.run(cam.async_camera_image()) is None
    assert calls == []  # no HTTP request at all


def test_snapshot_auth_guarded_when_device_missing(monkeypatch):
    """hub.device() returning None must not break the snapshot fetch."""
    calls: list[dict] = []
    monkeypatch.setitem(sys.modules, "aiohttp", _install_aiohttp_stub(calls))
    cam, *_ = _camera(hub=FakeHub(device=None, driver=CameraRtspDriver()))
    result = asyncio.run(cam.async_camera_image())
    assert result == b"\xff\xd8jpeg"
    assert calls[0]["auth"] is None


# ---------------------------------------------------------------------------
# m3: exception messages must never reach the logs
# ---------------------------------------------------------------------------
def test_snapshot_failure_logs_type_not_message(monkeypatch, caplog):
    calls: list[dict] = []
    secret = "rtsp://user:pass@10.0.0.9/leak"
    stub = _install_aiohttp_stub(
        calls, fail_with=RuntimeError(f"boom {secret}")
    )
    monkeypatch.setitem(sys.modules, "aiohttp", stub)
    cam, *_ = _camera()
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(cam.async_camera_image())
    assert result is None
    assert "RuntimeError" in caplog.text  # type IS logged ...
    assert "boom" not in caplog.text  # ... but never the message itself
    assert "user:pass@" not in caplog.text
    assert secret not in caplog.text


def test_snapshot_non_200_returns_none(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setitem(
        sys.modules, "aiohttp", _install_aiohttp_stub(calls, status=401)
    )
    cam, *_ = _camera()
    assert asyncio.run(cam.async_camera_image()) is None
    assert len(calls) == 1