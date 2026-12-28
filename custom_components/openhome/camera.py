"""Camera platform for OpenHome.

Renders ``EntityType.CAMERA`` entities. Drivers are expected to provide:

- ``rtsp_url`` attribute — used as the live stream source
- ``snapshot_url`` attribute — optional JPEG snapshot endpoint (Basic-Auth
  credentials, if needed, are embedded in the URL by the driver)
- ``brand`` / ``model`` attributes — informational only
"""
from __future__ import annotations

import logging

from homeassistant.components.camera import Camera
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

_LOGGER = logging.getLogger(__name__)

PLATFORM = Platform.CAMERA


class OpenHomeCamera(OpenHomeEntityBase, Camera):
    """An IP camera stream/snapshot reported by a family driver."""

    def __init__(self, hub, entity) -> None:
        super().__init__(hub, entity)
        self._attr_name = entity.name or "Kamera"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        rtsp_url = self._entity.attributes.get("rtsp_url")
        if rtsp_url:
            try:
                await self.async_set_stream_source(rtsp_url)
            except Exception as err:  # noqa: BLE001 - stream setup must not break setup
                _LOGGER.warning(
                    "Could not set stream source for %s: %s",
                    self._entity.device_ip,
                    err,
                )

    async def async_camera_image(self, width=None, height=None):
        """Fetch a snapshot from the camera's HTTP endpoint, if available."""
        snapshot_url = self._entity.attributes.get("snapshot_url")
        if not snapshot_url:
            return None
        try:
            import aiohttp  # lazy: part of Home Assistant core
        except ImportError as err:  # pragma: no cover
            _LOGGER.error("aiohttp missing, cannot fetch snapshot: %s", err)
            return None
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(snapshot_url, ssl=False) as response:
                    if response.status != 200:
                        _LOGGER.debug(
                            "Snapshot %s returned HTTP %s",
                            snapshot_url,
                            response.status,
                        )
                        return None
                    return await response.read()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Snapshot fetch failed for %s: %s", self._entity.device_ip, err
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