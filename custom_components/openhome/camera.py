"""Camera platform for OpenHome.

Renders ``EntityType.CAMERA`` entities. Drivers are expected to provide:

- ``rtsp_url`` attribute — CREDENTIAL-FREE stream URL
  (``rtsp://<ip>:554/<path>``), safe for the HA frontend/API/recorder.
  The full URL with credentials is built on demand from the device attrs
  (``rtsp_user``/``rtsp_pass``) at stream-setup time and never stored.
- ``snapshot_url`` attribute — optional JPEG snapshot endpoint; the URL
  never contains credentials (Basic-Auth, if required, must not be
  embedded in the URL).
- ``brand`` / ``model`` attributes — informational only
"""
from __future__ import annotations

import logging

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.const import Platform

from .const import DOMAIN
from .drivers import camera_rtsp
from .entity import OpenHomeEntityBase
from .models import EntityType

_LOGGER = logging.getLogger(__name__)

PLATFORM = Platform.CAMERA


class OpenHomeCamera(OpenHomeEntityBase, Camera):
    """An IP camera stream/snapshot reported by a family driver."""

    def __init__(self, hub, entity) -> None:
        super().__init__(hub, entity)
        # H2: OpenHomeEntityBase.__init__ does not chain to Camera.__init__,
        # so we must call it explicitly. Camera.__init__ takes no args and
        # sets up _webrtc_provider, _create_stream_lock, access_tokens, etc.
        Camera.__init__(self)
        self._attr_name = entity.name or "Kamera"
        # H1: streams are exposed via the overridable ``stream_source()``
        # method (evaluated on demand by HA at stream creation), NOT via a
        # one-shot setter — advertise the STREAM feature accordingly.
        self._attr_supported_features = CameraEntityFeature.STREAM

    def _stream_url(self) -> str | None:
        """Full RTSP URL with credentials, built on demand — never stored.

        Security: the credentials are resolved from the device attrs (or the
        driver's configured defaults) at this point only; the result is
        passed directly to the HA camera stream setup and must never be
        logged or persisted.
        """
        try:
            device = self._hub.device(self._entity.device_ip)
        except Exception:  # noqa: BLE001 - stream setup must not break setup
            device = None
        if device is None:
            return None
        try:
            driver = self._hub.engine.driver_for(
                device.family or self._entity.family
            )
        except Exception:  # noqa: BLE001 - fall back to attrs-only build
            driver = None
        builder = getattr(driver, "internal_stream_url", None)
        if callable(builder):
            try:
                return builder(device)
            except Exception:  # noqa: BLE001 - fall back to attrs-only build
                pass
        return camera_rtsp.build_internal_rtsp_url(device)

    async def stream_source(self) -> str | None:
        """Return the RTSP source for the HA stream setup (HLS/WebRTC).

        HA calls this on demand when a stream is created (see
        ``Camera.async_create_stream``); the URL is therefore re-evaluated
        at stream time and never stored.

        Security: the returned URL contains credentials and is handed ONLY
        to the internal stream consumer. Never log it and never write it to
        entity attributes, device attrs, events, or the recorder. The
        credential-free public URL lives in the entity attributes instead.
        """
        return self._stream_url()

    def _snapshot_auth(self, aiohttp):
        """Resolve Basic-Auth credentials for the snapshot endpoint.

        Same precedence as :func:`camera_rtsp.build_internal_rtsp_url`:
        device attrs (``rtsp_user``/``rtsp_pass``) win over the
        driver-configured defaults. The credentials are returned for the
        HTTP auth HEADER — they must NEVER be embedded in the URL.
        Never raises; returns None when no credentials are configured.
        """
        try:
            device = self._hub.device(self._entity.device_ip)
        except Exception:  # noqa: BLE001 - snapshot must not break setup
            return None
        if device is None:
            return None
        user = password = ""
        try:
            driver = self._hub.engine.driver_for(
                device.family or self._entity.family
            )
            resolver = getattr(driver, "_credentials", None)
            if callable(resolver):
                user, password = resolver(device)
        except Exception:  # noqa: BLE001 - fall back to attrs-only
            pass
        if not (user or password):
            user = str(device.attrs.get("rtsp_user") or "")
            password = str(device.attrs.get("rtsp_pass") or "")
        if not (user or password):
            return None
        return aiohttp.BasicAuth(user, password)

    async def async_camera_image(self, width=None, height=None):
        """Fetch a snapshot from the camera's HTTP endpoint, if available.

        Basic auth (when configured) is sent as an HTTP auth HEADER via
        ``aiohttp.BasicAuth`` — never embedded in the snapshot URL.
        """
        snapshot_url = self._entity.attributes.get("snapshot_url")
        if not snapshot_url:
            return None
        try:
            import aiohttp  # lazy: part of Home Assistant core
        except ImportError as err:  # pragma: no cover
            _LOGGER.error("aiohttp missing, cannot fetch snapshot: %s", err)
            return None
        auth = self._snapshot_auth(aiohttp)
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    snapshot_url, auth=auth, ssl=False
                ) as response:
                    if response.status != 200:
                        _LOGGER.debug(
                            "Snapshot %s returned HTTP %s",
                            snapshot_url,
                            response.status,
                        )
                        return None
                    return await response.read()
        except Exception as err:  # noqa: BLE001
            # m3: log the exception TYPE only — a message could interpolate
            # a URL and leak credentials into the logs.
            _LOGGER.warning(
                "Snapshot fetch failed for %s: %s",
                self._entity.device_ip,
                type(err).__name__,
            )
            return None


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeCamera(hub, entity)
            for entity in hub.entities(EntityType.CAMERA)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))