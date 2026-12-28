"""Climate platform for OpenHome.

Renders ``EntityType.CLIMATE`` entities generically. Family drivers are
expected to provide these attributes on the entity (all optional):

- ``hvac_modes`` (list), ``hvac_mode`` (current), ``preset_modes`` (list),
  ``fan_modes`` (list), ``fan_speed`` (current), ``swing_modes`` (list)
- ``current_temperature``, ``target_temperature``, ``temperature_unit``
- ``min_temp``, ``max_temp``, ``target_temp_step``

The state of the entity itself is used as the current HVAC mode if the
``hvac_mode`` attribute is missing. Everything degrades gracefully: a
driver that only reports ``on``/``off`` still renders a simple climate.
"""
from __future__ import annotations

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import Platform

from .const import DOMAIN
from .entity import OpenHomeEntityBase
from .models import EntityType

PLATFORM = Platform.CLIMATE

_VALID_HVAC = {member.value for member in HVACMode}


def _enum_values(enum_cls) -> set[str]:
    return {member.value for member in enum_cls}


class OpenHomeClimate(OpenHomeEntityBase, ClimateEntity):
    """A heating/cooling point reported by a family driver."""

    _attr_name = None  # use entity name from driver via base

    def __init__(self, hub, entity) -> None:
        super().__init__(hub, entity)
        self._attr_supported_features = self._features()

    def _features(self) -> ClimateEntityFeature:
        attrs = self._entity.attributes or {}
        features = ClimateEntityFeature.TARGET_TEMPERATURE
        if attrs.get("preset_modes"):
            features |= ClimateEntityFeature.PRESET_MODE
        if attrs.get("fan_modes") or attrs.get("fan_speed_list"):
            features |= ClimateEntityFeature.FAN_MODE
        if attrs.get("swing_modes"):
            features |= ClimateEntityFeature.SWING_MODE
        return features

    @property
    def temperature_unit(self) -> str:
        return str(self._entity.attributes.get("temperature_unit", "°C"))

    @property
    def hvac_modes(self) -> list[HVACMode]:
        raw = self._entity.attributes.get("hvac_modes")
        modes = [mode for mode in (raw or []) if mode in _VALID_HVAC]
        return modes or [HVACMode.OFF]

    @property
    def hvac_mode(self) -> HVACMode | None:
        current = self._entity.attributes.get("hvac_mode", self._entity.state)
        if current in _VALID_HVAC:
            return HVACMode(current)
        return None

    @property
    def current_temperature(self) -> float | None:
        return self._coerce(self._entity.attributes.get("current_temperature"))

    @property
    def target_temperature(self) -> float | None:
        return self._coerce(self._entity.attributes.get("target_temperature"))

    @property
    def min_temp(self) -> float:
        return self._coerce(self._entity.attributes.get("min_temp"), default=5.0)

    @property
    def max_temp(self) -> float:
        return self._coerce(self._entity.attributes.get("max_temp"), default=35.0)

    @property
    def target_temperature_step(self) -> float | None:
        return self._coerce(self._entity.attributes.get("target_temp_step"), default=1.0)

    @property
    def preset_modes(self) -> list[str] | None:
        raw = self._entity.attributes.get("preset_modes")
        return [str(mode) for mode in raw] if raw else None

    @property
    def preset_mode(self) -> str | None:
        value = self._entity.attributes.get("preset_mode")
        return str(value) if value is not None else None

    @property
    def fan_modes(self) -> list[str] | None:
        raw = self._entity.attributes.get("fan_modes") or self._entity.attributes.get(
            "fan_speed_list"
        )
        return [str(mode) for mode in raw] if raw else None

    @property
    def fan_mode(self) -> str | None:
        value = self._entity.attributes.get("fan_speed") or self._entity.attributes.get(
            "fan_mode"
        )
        return str(value) if value is not None else None

    @property
    def swing_modes(self) -> list[str] | None:
        raw = self._entity.attributes.get("swing_modes")
        return [str(mode) for mode in raw] if raw else None

    @property
    def swing_mode(self) -> str | None:
        value = self._entity.attributes.get("swing_mode")
        return str(value) if value is not None else None

    @staticmethod
    def _coerce(value, default=None):
        try:
            if value is None:
                return default
            return float(value)
        except (TypeError, ValueError):
            return default

    # Command contract for climate drivers: semantic keys instead of the
    # generic entity key, so one climate entity can carry several setpoints:
    #   "hvac_mode" -> str, "target_temperature" -> float,
    #   "preset_mode" / "fan_mode" / "swing_mode" -> str
    async def _send(self, key: str, value) -> None:
        await self._hub.async_command(self._entity.device_ip, key, value)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self._send("hvac_mode", hvac_mode.value)

    async def async_set_temperature(self, **kwargs) -> None:
        temperature = kwargs.get("temperature")
        if temperature is not None:
            await self._send("target_temperature", temperature)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self._send("preset_mode", preset_mode)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self._send("fan_mode", fan_mode)

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self._send("swing_mode", swing_mode)


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    hub = hass.data[DOMAIN]["hub"]
    added: set[str] = set()

    def _add_new() -> None:
        new = [
            OpenHomeClimate(hub, entity)
            for entity in hub.entities(EntityType.CLIMATE)
            if entity.unique_id not in added
        ]
        if new:
            added.update(entity.unique_id for entity in new)
            async_add_entities(new, True)

    _add_new()
    entry.async_on_unload(hub.add_listener(_add_new))