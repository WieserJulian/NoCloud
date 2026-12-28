"""RTSP/Snapshot driver for local IP cameras (Dahua and Tapo).

Protocol summary
----------------
- Dahua cameras expose RTSP on port 554 with the path
  ``/cam/realmonitor?channel=1&subtype=0`` (main stream) and an optional HTTP
  snapshot endpoint ``/cgi-bin/snapshot.cgi`` (Basic auth).
- Tapo cameras expose RTSP on port 554 with the path ``/stream1`` and use a
  dedicated camera account (created in the Tapo app). There is no official
  HTTP snapshot endpoint; the RTSP stream is sufficient.

Credentials are never hardcoded: they are read from ``device.attrs``
(``rtsp_user`` / ``rtsp_pass``, typically from the inventory) or from the
driver configuration (constructor arguments / instance attributes).

Notes
-----
- ``192.168.1.131`` ("CAM Terasse") has a broken ONVIF implementation (HA
  ``setup_retry`` timeouts). For this camera use the plain RTSP URL plus the
  snapshot endpoint instead of ONVIF. See ``ONVIF_BROKEN_IPS``.
- ``192.168.1.133`` has no HTTP port open (only 554/5000), so the HTTP
  snapshot probe will fail there; RTSP still works.
- ``aiohttp`` is imported lazily (it ships with Home Assistant core) so this
  module stays importable in a plain Python environment.

The driver is read-only: ``async_command`` is intentionally not overridden so
the base class raises ``NotImplementedError``.
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

from ..models import EntityType, OpenHomeDevice, OpenHomeEntity
from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

#: Standard RTSP port for both camera brands.
RTSP_PORT: int = 554

_DAHUA_RTSP_PATH = "/cam/realmonitor"
_TAPO_RTSP_PATH = "/stream1"
_DAHUA_SNAPSHOT_PATH = "/cgi-bin/snapshot.cgi"

KNOWN_BRANDS = ("dahua", "tapo")

#: Cameras with a known broken ONVIF implementation (HA "setup_retry"
#: timeouts, see netzwerk-audit). For these, use plain RTSP + snapshot
#: endpoint instead of ONVIF.
ONVIF_BROKEN_IPS = frozenset({"192.168.1.131"})

#: Entity key for the single "main stream" camera entity per device.
MAIN_ENTITY_KEY = "camera:main"


def detect_brand(device: OpenHomeDevice) -> str | None:
    """Return ``"dahua"`` or ``"tapo"`` for *device*, or None if unknown.

    Checks ``device.attrs["brand"]`` first, then falls back to model/name text.
    """
    brand = str(device.attrs.get("brand", "")).strip().lower()
    if brand in KNOWN_BRANDS:
        return brand
    text = f"{device.model} {device.name}".lower()
    if "tapo" in text or "tp-link" in text or "tplink" in text:
        return "tapo"
    if "dahua" in text:
        return "dahua"
    return None


def build_rtsp_url(
    ip: str,
    brand: str,
    user: str = "",
    password: str = "",
    channel: int = 1,
    subtype: int = 0,
) -> str:
    """Build the RTSP URL for *ip*.

    - Dahua: ``rtsp://user:pass@ip:554/cam/realmonitor?channel=1&subtype=0``
    - Tapo:  ``rtsp://user:pass@ip:554/stream1``

    Credentials are percent-encoded; when both are empty the authority
    component is omitted entirely.
    """
    if brand not in KNOWN_BRANDS:
        raise ValueError(f"unknown camera brand: {brand!r}")
    auth = ""
    if user or password:
        auth = f"{quote(str(user), safe='')}:{quote(str(password), safe='')}@"
    if brand == "dahua":
        return (
            f"rtsp://{auth}{ip}:{RTSP_PORT}{_DAHUA_RTSP_PATH}"
            f"?channel={channel}&subtype={subtype}"
        )
    return f"rtsp://{auth}{ip}:{RTSP_PORT}{_TAPO_RTSP_PATH}"


def build_snapshot_url(ip: str, brand: str) -> str | None:
    """Build the HTTP snapshot URL, or None when the brand has none.

    Only Dahua exposes ``/cgi-bin/snapshot.cgi``; Tapo has no official
    HTTP snapshot endpoint (the RTSP stream is used instead).
    """
    if brand not in KNOWN_BRANDS:
        raise ValueError(f"unknown camera brand: {brand!r}")
    if brand == "dahua":
        return f"http://{ip}{_DAHUA_SNAPSHOT_PATH}"
    return None


class CameraRtspDriver(BaseDriver):
    """Driver for the ``camera`` family (Dahua + Tapo, local RTSP only)."""

    family: str = "camera"
    friendly_name: str = "IP-Kameras (Dahua/Tapo)"
    local_capable: bool = True

    def __init__(self, rtsp_user: str = "", rtsp_pass: str = "") -> None:
        """Optional fallback credentials (device.attrs wins over these)."""
        self._default_user = rtsp_user
        self._default_pass = rtsp_pass
        #: Timeout in seconds for probe network checks.
        self.probe_timeout: float = 2.0

    # -- credentials -------------------------------------------------------

    def _credentials(self, device: OpenHomeDevice) -> tuple[str, str]:
        """Resolve (user, password) from device attrs or driver config."""
        user = device.attrs.get("rtsp_user") or self._default_user or ""
        password = device.attrs.get("rtsp_pass") or self._default_pass or ""
        return str(user), str(password)

    # -- network helpers (never raise) --------------------------------------

    async def _tcp_probe(self, host: str, port: int, timeout: float | None = None) -> bool:
        """Return True if a TCP connection to host:port succeeds within timeout."""
        t = self.probe_timeout if timeout is None else timeout
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=t
            )
        except Exception:  # noqa: BLE001 - probe must never raise
            return False
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        return True

    async def _snapshot_check(
        self, device: OpenHomeDevice, timeout: float | None = None
    ) -> bool | None:
        """Probe the Dahua snapshot endpoint (HTTP HEAD, per spec).

        Returns True if the endpoint answers (200, or 401/403 meaning the
        endpoint exists but credentials are missing/wrong), False if the
        request failed, and None if the check was skipped (aiohttp missing).

        HEAD is tried first; some Dahua firmwares answer HEAD on
        ``/cgi-bin/snapshot.cgi`` with 405/501, so a single GET retry is used
        as a fallback to keep the liveness check accurate.
        """
        t = self.probe_timeout if timeout is None else timeout
        url = build_snapshot_url(device.ip, "dahua")
        if not url:
            return None
        try:
            import aiohttp  # lazy: part of HA core, not needed in plain tests
        except ImportError:
            _LOGGER.debug(
                "aiohttp not available; skipping snapshot check for %s", device.ip
            )
            return None
        user, password = self._credentials(device)
        auth = aiohttp.BasicAuth(user, password) if (user or password) else None
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=t)
            ) as session:
                async with session.head(url, auth=auth) as resp:
                    if resp.status in (405, 501):
                        # HEAD not supported -> retry once with GET.
                        async with session.get(url, auth=auth) as get_resp:
                            return get_resp.status in (200, 401, 403)
                    return resp.status in (200, 401, 403)
        except Exception as err:  # noqa: BLE001 - probe must never raise
            _LOGGER.debug("snapshot check failed for %s: %s", device.ip, err)
            return False

    # -- driver contract ------------------------------------------------------

    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """Confirm the device is a reachable camera of this family.

        Checks TCP 554 and (for Dahua) the HTTP snapshot endpoint. Enriches
        ``device.attrs`` with brand/URLs in place. Never raises.
        """
        try:
            brand = detect_brand(device)
            if brand is None:
                _LOGGER.debug(
                    "camera probe: cannot detect brand for %s", device.ip
                )
                return False

            if not await self._tcp_probe(device.ip, RTSP_PORT, self.probe_timeout):
                return False

            user, password = self._credentials(device)
            device.attrs["brand"] = brand
            device.attrs["rtsp_url"] = build_rtsp_url(
                device.ip, brand, user, password
            )
            snapshot_url = build_snapshot_url(device.ip, brand)
            if snapshot_url:
                device.attrs["snapshot_url"] = snapshot_url
                try:
                    snapshot_ok = await self._snapshot_check(
                        device, self.probe_timeout
                    )
                except Exception:  # noqa: BLE001 - never let probe raise
                    snapshot_ok = None
                device.attrs["snapshot_ok"] = snapshot_ok
            if device.ip in ONVIF_BROKEN_IPS:
                device.attrs["onvif_broken"] = True
            device.online = True
            return True
        except Exception:  # noqa: BLE001 - probe must never raise
            _LOGGER.debug("camera probe failed for %s", getattr(device, "ip", "?"))
            return False

    async def async_update(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        """Return the single read-only camera entity for *device*.

        Pure URL construction (no network I/O). Returns an empty list when
        the device has no IP or the brand cannot be determined; never raises.
        """
        try:
            if not device.ip:
                return []
            brand = str(device.attrs.get("brand") or detect_brand(device) or "")
            if brand not in KNOWN_BRANDS:
                return []
            user, password = self._credentials(device)
            rtsp_url = build_rtsp_url(device.ip, brand, user, password)
            snapshot_url = build_snapshot_url(device.ip, brand)

            device.attrs["brand"] = brand
            device.attrs["rtsp_url"] = rtsp_url
            if snapshot_url:
                device.attrs["snapshot_url"] = snapshot_url

            name = device.name or f"{brand.capitalize()} camera"
            return [
                OpenHomeEntity(
                    key=MAIN_ENTITY_KEY,
                    entity_type=EntityType.CAMERA,
                    name=name,
                    device_ip=device.ip,
                    family=self.family,
                    state=None,
                    icon="mdi:cctv",
                    writable=False,
                    available=True,
                    attributes={
                        "rtsp_url": rtsp_url,
                        "snapshot_url": snapshot_url,
                        "brand": brand,
                        "model": device.model,
                    },
                )
            ]
        except Exception as err:  # noqa: BLE001 - update must never raise
            _LOGGER.warning(
                "camera update failed for %s: %s",
                getattr(device, "ip", "?"),
                err,
            )
            return []


DRIVER = CameraRtspDriver
