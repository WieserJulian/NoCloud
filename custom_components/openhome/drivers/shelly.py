"""Shelly family driver for the OpenHome integration.

Handles Shelly Gen1/Gen2/Gen3 devices on the local network (port 80,
fully local — no cloud required):

* Gen2/Gen3: JSON-RPC over HTTP (``GET/POST /rpc/<Method>``).
* Gen1:      legacy ``/relay/<n>?url=turn=...`` for switching and
             ``/status`` for discovery; the RPC endpoints also work on
             most Gen1 firmware.
* Gen3 (e.g. Shelly 1 Mini G3, Shelly Pro 4PM): may require HTTP Basic
  auth. Credentials are read from ``device.attrs`` (never hardcoded)::

      device.attrs["shelly_auth"] = {"username": "<user>", "password": "<pw>"}
      # or: device.attrs["shelly_username"] / device.attrs["shelly_password"]

Third-party packages
--------------------
``aiohttp`` is imported lazily inside :meth:`ShellyDriver._request_json`
(it ships with Home Assistant core). Standalone installations need
``pip install aiohttp``.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, ClassVar

from ..models import EntityType, OpenHomeDevice, OpenHomeEntity
from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

FAMILY = "shelly"

# --- timeouts (seconds) ---
PROBE_TIMEOUT = 3.0
UPDATE_TIMEOUT = 6.0
COMMAND_TIMEOUT = 4.0

# --- momentary (auto-off) defaults ---
MOMENTARY_DEFAULT_SECONDS = 1.0
MOMENTARY_MIN_SECONDS = 0.05

# --- telemetry field candidates ---
# Different firmware generations name the same values differently;
# we accept all known variants.
POWER_FIELDS = ("active_power", "apower", "power", "a_power", "activepower")
VOLTAGE_FIELDS = ("voltage", "v_value", "v")
CURRENT_FIELDS = ("current", "a_value", "i")
# Energy counters are reported in Wh by Shelly firmware; the driver
# converts them to kWh for the sensor state.
ENERGY_FIELDS = (
    "total_act_energy",
    "aenergy",
    "act_energy",
    "energy",
    "etotal",
)
TEMP_FIELDS = ("temperature", "temp", "tC", "temperature_reported")

# Component key prefixes understood by the status parser.
_SWITCH_PREFIXES = ("switch:", "relay:")
_METER_PREFIXES = ("em:", "emeter:")


# --- errors ---------------------------------------------------------------


class ShellyError(Exception):
    """Base error for the Shelly driver."""


class ShellyDependencyError(ShellyError):
    """A required third-party package is missing (aiohttp)."""


class ShellyConnectionError(ShellyError):
    """The device could not be reached (network/timeout)."""


class ShellyApiError(ShellyError):
    """The device answered with an HTTP error or an RPC error payload."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload


# Sentinel returned by the probe helper when the device answered with
# HTTP 401/403 (reachable Shelly, but credentials are missing).
_AUTH_REQUIRED = object()


# --- small helpers --------------------------------------------------------


def _import_aiohttp():
    """Lazily import aiohttp with a clear error when it is missing."""
    try:
        import aiohttp  # noqa: PLC0415 - lazy on purpose (HA core dep)
    except ImportError as err:
        raise ShellyDependencyError(
            "The OpenHome shelly driver requires 'aiohttp'. It is part of "
            "Home Assistant core; for standalone use run: pip install aiohttp"
        ) from err
    return aiohttp


def _first_number(data: dict, fields: tuple[str, ...]) -> float | None:
    """Return the first numeric value found under *fields* in *data*."""
    for field in fields:
        if field not in data:
            continue
        value = data[field]
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _has_meter_data(data: dict) -> bool:
    """True if *data* looks like an energy-meter payload."""
    groups = (POWER_FIELDS, VOLTAGE_FIELDS, CURRENT_FIELDS, ENERGY_FIELDS)
    return any(field in data for group in groups for field in group)


def _credentials(device: OpenHomeDevice) -> tuple[str, str] | None:
    """Extract HTTP Basic auth credentials from device attrs (never hardcode).

    Supported layouts::

        attrs["shelly_auth"] = {"username": ..., "password": ...}
        attrs["shelly_username"] / attrs["shelly_password"]
        attrs["username"] / attrs["password"]
        attrs["shelly"]["username"] / attrs["shelly"]["password"]
    """
    attrs = getattr(device, "attrs", None) or {}

    auth = attrs.get("shelly_auth")
    if isinstance(auth, dict):
        user = auth.get("username") or auth.get("user")
        if user:
            return str(user), str(auth.get("password") or "")

    shelly = attrs.get("shelly")
    if isinstance(shelly, dict):
        user = shelly.get("username") or shelly.get("user")
        if user:
            return str(user), str(shelly.get("password") or "")

    user = attrs.get("shelly_username") or attrs.get("username")
    if user:
        password = attrs.get("shelly_password") or attrs.get("password") or ""
        return str(user), str(password)

    return None


def _momentary_duration(value: str, device: OpenHomeDevice) -> float:
    """Parse a momentary duration from the command value or device attrs.

    Accepts ``"momentary"`` (default duration) and ``"momentary:1.5"``
    (explicit seconds). Device attr ``shelly.momentary_seconds`` overrides
    the default.
    """
    _, _, rest = value.partition(":")
    if rest:
        try:
            return max(MOMENTARY_MIN_SECONDS, float(rest))
        except ValueError:
            pass
    attrs = getattr(device, "attrs", None) or {}
    shelly = attrs.get("shelly")
    if isinstance(shelly, dict) and "momentary_seconds" in shelly:
        try:
            return max(MOMENTARY_MIN_SECONDS, float(shelly["momentary_seconds"]))
        except (TypeError, ValueError):
            pass
    return MOMENTARY_DEFAULT_SECONDS


def _as_bool(value: Any) -> bool | None:
    """Normalize a command value to True/False, or None if not possible."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("on", "true", "1", "an"):
            return True
        if lowered in ("off", "false", "0", "aus"):
            return False
    return None


# --- driver ---------------------------------------------------------------


class ShellyDriver(BaseDriver):
    """Local HTTP driver for Shelly Gen1/Gen2/Gen3 devices."""

    family: ClassVar[str] = FAMILY
    friendly_name: ClassVar[str] = "Shelly"
    local_capable: ClassVar[bool] = True

    def __init__(self) -> None:
        self._momentary: dict[str, asyncio.TimerHandle] = {}

    # -- discovery ----------------------------------------------------------

    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """Confirm the device is a reachable Shelly and enrich ``device.attrs``.

        Never raises: unreachable devices simply return ``False``. A device
        that answers with HTTP 401/403 counts as reachable (Gen3 with auth
        enabled but no credentials configured) and returns ``True`` with
        ``attrs["shelly"]["auth_required"] = True``.
        """
        shelly = device.attrs.setdefault("shelly", {})
        shelly.setdefault("rpc", False)

        data = await self._rpc_probe(device, "Shelly.GetDeviceInfo")
        if data is _AUTH_REQUIRED:
            return self._probe_auth_required(device)
        if isinstance(data, dict):
            self._enrich_device_info(device, data)
            return True

        data = await self._rpc_probe(device, "Shelly.GetStatus")
        if data is _AUTH_REQUIRED:
            return self._probe_auth_required(device)
        if isinstance(data, dict) and data:
            shelly["rpc"] = True
            device.online = True
            return True

        # Gen1 fallback: legacy plain-text/JSON status endpoint.
        try:
            legacy = await asyncio.wait_for(
                self._request_json(device, "status", timeout=PROBE_TIMEOUT),
                PROBE_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - probe must never raise
            legacy = None
        if isinstance(legacy, dict) and isinstance(legacy.get("things"), list):
            shelly["gen"] = 1
            device.online = True
            return True

        return False

    async def _rpc_probe(
        self, device: OpenHomeDevice, method: str
    ) -> dict | None | object:
        """Call an RPC method for probing; never raises.

        Returns the parsed dict, ``None`` on failure, or ``_AUTH_REQUIRED``
        when the device answered with HTTP 401/403.
        """
        try:
            data = await asyncio.wait_for(
                self._request_json(device, f"rpc/{method}", timeout=PROBE_TIMEOUT),
                PROBE_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except ShellyApiError as err:
            if err.status in (401, 403):
                return _AUTH_REQUIRED
            _LOGGER.debug(
                "OpenHome shelly: probe %s on %s failed: %s",
                method, device.ip, err,
            )
            return None
        except asyncio.TimeoutError:
            _LOGGER.debug(
                "OpenHome shelly: probe %s on %s timed out", method, device.ip
            )
            return None
        except Exception as err:  # noqa: BLE001 - probe must never raise
            _LOGGER.debug(
                "OpenHome shelly: probe %s on %s failed: %s",
                method, device.ip, err,
            )
            return None
        if isinstance(data, dict) and "error" in data:
            # RPC-level error (e.g. method unknown on Gen1 firmware).
            return None
        return data if isinstance(data, dict) else None

    def _probe_auth_required(self, device: OpenHomeDevice) -> bool:
        shelly = device.attrs.setdefault("shelly", {})
        shelly["auth_required"] = True
        device.online = True
        _LOGGER.warning(
            "OpenHome shelly: %s requires HTTP auth but no credentials are "
            "configured. Provide them via device.attrs['shelly_auth'] = "
            '{"username": ..., "password": ...} (Gen3).',
            device.ip,
        )
        return True

    def _enrich_device_info(
        self, device: OpenHomeDevice, info: dict
    ) -> None:
        """Merge ``Shelly.GetDeviceInfo`` data into the device record."""
        shelly = device.attrs.setdefault("shelly", {})
        shelly["rpc"] = True
        device.online = True
        if info.get("model"):
            shelly["model_hw"] = str(info["model"])
        firmware = info.get("fw_id") or info.get("fw")
        if firmware:
            shelly["fw"] = str(firmware)
        mac = info.get("mac")
        if mac:
            shelly["mac"] = str(mac)
            if not device.mac:
                device.mac = str(mac)
        gen = info.get("gen")
        if isinstance(gen, int):
            shelly["gen"] = gen
        device_name = info.get("device_name")
        if device_name and not device.name:
            device.name = str(device_name)
        if not device.model and shelly.get("model_hw"):
            device.model = shelly["model_hw"]

    # -- polling ----------------------------------------------------------

    async def async_update(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        """Poll the device and return its entities.

        Returns an empty list (and logs) on any error or timeout — never
        raises, so one broken device cannot break the hub scan.
        """
        status: dict | None = None
        try:
            data = await asyncio.wait_for(
                self._request_json(
                    device, "rpc/Shelly.GetStatus", timeout=UPDATE_TIMEOUT
                ),
                UPDATE_TIMEOUT,
            )
            if isinstance(data, dict) and data and "error" not in data:
                status = data
        except asyncio.CancelledError:
            raise
        except ShellyError as err:
            _LOGGER.warning(
                "OpenHome shelly: poll failed for %s: %s", device.ip, err
            )
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "OpenHome shelly: poll timed out for %s", device.ip
            )
        except Exception as err:  # noqa: BLE001 - update must never raise
            _LOGGER.warning(
                "OpenHome shelly: unexpected poll error for %s: %s",
                device.ip, err,
            )

        if status is None:
            # Gen1 fallback: legacy /status endpoint.
            legacy = await self._legacy_status(device)
            if legacy is not None:
                return self._parse_legacy_status(device, legacy)
            return []
        return self._parse_status(device, status)

    async def _legacy_status(self, device: OpenHomeDevice) -> dict | None:
        """Fetch the Gen1 legacy ``/status`` endpoint (never raises)."""
        try:
            data = await asyncio.wait_for(
                self._request_json(device, "status", timeout=UPDATE_TIMEOUT),
                UPDATE_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            return None
        if isinstance(data, dict) and isinstance(data.get("things"), list):
            return data
        return None

    def _parse_status(
        self, device: OpenHomeDevice, status: dict
    ) -> list[OpenHomeEntity]:
        """Turn a ``Shelly.GetStatus`` payload into entities."""
        entities: list[OpenHomeEntity] = []
        seen: set[str] = set()

        for comp_key, comp in status.items():
            if not isinstance(comp, dict):
                continue
            if comp_key.startswith(_SWITCH_PREFIXES):
                _, idx = comp_key.split(":", 1)
                state = comp.get("output")
                if not isinstance(state, bool):
                    state = comp.get("ison")  # Gen1 naming
                if isinstance(state, bool):
                    key = f"switch:{idx}"
                    if key not in seen:
                        seen.add(key)
                        entities.append(
                            OpenHomeEntity(
                                key=key,
                                entity_type=EntityType.SWITCH,
                                name=f"Switch {idx}",
                                device_ip=device.ip,
                                family=self.family,
                                state=state,
                                icon="mdi:electric-switch",
                                writable=True,
                                attributes={"channel": idx},
                            )
                        )
                self._add_meter_sensors(entities, seen, comp, device, idx)
                temp = _first_number(comp, TEMP_FIELDS)
                if temp is not None:
                    self._add_temperature(entities, seen, device, idx, temp)
            elif comp_key.startswith(_METER_PREFIXES):
                _, idx = comp_key.split(":", 1)
                self._add_em_component(entities, seen, device, idx, comp)

        # Device-level temperature fallback (some firmware exposes it
        # top-level instead of inside a component).
        temp = _first_number(status, TEMP_FIELDS)
        if temp is not None and not any(
            e.key.startswith("temperature:") for e in entities
        ):
            self._add_temperature(entities, seen, device, "0", temp)

        return entities

    def _add_meter_sensors(
        self,
        entities: list[OpenHomeEntity],
        seen: set[str],
        data: dict,
        device: OpenHomeDevice,
        channel: str,
    ) -> None:
        """Add power/voltage/current/energy sensors for one channel."""
        specs = (
            ("power", POWER_FIELDS, "W", "power", "mdi:flash", "Power"),
            ("voltage", VOLTAGE_FIELDS, "V", "voltage",
             "mdi:lightning-bolt", "Voltage"),
            ("current", CURRENT_FIELDS, "A", "current",
             "mdi:current-ac", "Current"),
            ("energy", ENERGY_FIELDS, "kWh", "energy",
             "mdi:counter", "Energy"),
        )
        for metric, fields, unit, device_class, icon, title in specs:
            value = _first_number(data, fields)
            if value is None:
                continue
            key = f"{metric}:{channel}"
            if key in seen:
                continue
            seen.add(key)
            if metric == "energy":
                # Shelly reports energy counters in Wh; render kWh.
                value = round(value / 1000.0, 3)
            entities.append(
                OpenHomeEntity(
                    key=key,
                    entity_type=EntityType.SENSOR,
                    name=f"{title} {channel}",
                    device_ip=device.ip,
                    family=self.family,
                    state=value,
                    unit=unit,
                    icon=icon,
                    device_class=device_class,
                    state_class="measurement",
                    attributes={"channel": channel},
                )
            )

    def _add_em_component(
        self,
        entities: list[OpenHomeEntity],
        seen: set[str],
        device: OpenHomeDevice,
        idx: str,
        comp: dict,
    ) -> None:
        """Add sensors for an ``em:``/``emeter:`` component.

        Handles both flat payloads (one meter per component) and nested
        per-phase payloads (e.g. ``em:0`` containing sub-objects for each
        phase); nested channels get keys like ``power:0:a``.
        """
        if _has_meter_data(comp):
            self._add_meter_sensors(entities, seen, comp, device, idx)
            return
        for sub_key, sub in comp.items():
            if isinstance(sub, dict) and _has_meter_data(sub):
                self._add_meter_sensors(
                    entities, seen, sub, device, f"{idx}:{sub_key}"
                )

    def _add_temperature(
        self,
        entities: list[OpenHomeEntity],
        seen: set[str],
        device: OpenHomeDevice,
        channel: str,
        value: float,
    ) -> None:
        key = f"temperature:{channel}"
        if key in seen:
            return
        seen.add(key)
        entities.append(
            OpenHomeEntity(
                key=key,
                entity_type=EntityType.SENSOR,
                name=f"Temperature {channel}",
                device_ip=device.ip,
                family=self.family,
                state=value,
                unit="°C",
                icon="mdi:thermometer",
                device_class="temperature",
                state_class="measurement",
                attributes={"channel": channel},
            )
        )

    def _parse_legacy_status(
        self, device: OpenHomeDevice, data: dict
    ) -> list[OpenHomeEntity]:
        """Parse a Gen1 legacy ``/status`` payload (``things`` array)."""
        entities: list[OpenHomeEntity] = []
        seen: set[str] = set()
        for thing in data.get("things", []):
            if not isinstance(thing, dict):
                continue
            name = str(thing.get("name", ""))
            idx = str(thing.get("id", 0))
            if name in ("switch", "relay"):
                state = thing.get("ison")
                if not isinstance(state, bool):
                    state = thing.get("output")
                if isinstance(state, bool):
                    key = f"switch:{idx}"
                    if key not in seen:
                        seen.add(key)
                        entities.append(
                            OpenHomeEntity(
                                key=key,
                                entity_type=EntityType.SWITCH,
                                name=f"Switch {idx}",
                                device_ip=device.ip,
                                family=self.family,
                                state=state,
                                icon="mdi:electric-switch",
                                writable=True,
                                attributes={"channel": idx},
                            )
                        )
            elif name in ("emeter", "em"):
                self._add_meter_sensors(entities, seen, thing, device, idx)
            elif name == "temperature":
                temp = _first_number(thing, TEMP_FIELDS)
                if temp is not None:
                    self._add_temperature(entities, seen, device, idx, temp)
        return entities

    # -- commands -----------------------------------------------------------

    async def async_command(
        self, device: OpenHomeDevice, key: str, value: Any
    ) -> None:
        """Control a relay.

        ``key`` must be ``"switch:N"``. Accepted ``value``:

        * ``True`` / ``False`` (also ``"on"``/``"off"`` strings)
        * ``"momentary"`` — pulse on, then auto-off after the default
          duration; ``"momentary:1.5"`` overrides the duration in seconds.
        """
        if not isinstance(key, str) or not key.startswith("switch:"):
            raise ValueError(
                f"shelly: unsupported command key {key!r} (expected 'switch:N')"
            )
        try:
            idx = int(key.split(":", 1)[1])
        except ValueError as err:
            raise ValueError(
                f"shelly: invalid channel in {key!r}"
            ) from err

        if isinstance(value, str) and value.strip().lower().startswith("momentary"):
            duration = _momentary_duration(value, device)
            await self._switch_set(device, idx, True)
            self._schedule_momentary_off(device, key, idx, duration)
            return

        state = _as_bool(value)
        if state is None:
            raise ValueError(
                f"shelly: unsupported value {value!r} for {key} "
                "(use True/False or 'momentary[:SECONDS]')"
            )
        self._cancel_momentary(device, key)
        await self._switch_set(device, idx, state)

    async def _switch_set(
        self, device: OpenHomeDevice, idx: int, on: bool
    ) -> None:
        """Send Switch.Set (RPC), with Gen1 legacy fallback."""
        body = {"id": idx, "on": bool(on)}
        try:
            await self._request_json(
                device, "rpc/Switch.Set", body=body, timeout=COMMAND_TIMEOUT
            )
            return
        except ShellyError as err:
            shelly = (getattr(device, "attrs", None) or {}).get("shelly") or {}
            gen = shelly.get("gen")
            if gen not in (None, 1):
                raise
            # Gen1 (or unknown generation): try the legacy relay endpoint.
            legacy_path = f"relay/{idx}"
            legacy_params = {"url": f"turn={'on' if on else 'off'}"}
            try:
                await self._request_json(
                    device,
                    legacy_path,
                    params=legacy_params,
                    timeout=COMMAND_TIMEOUT,
                )
                return
            except ShellyError as legacy_err:
                _LOGGER.debug(
                    "OpenHome shelly: legacy relay fallback for %s failed: %s",
                    device.ip, legacy_err,
                )
                raise err from legacy_err

    def _schedule_momentary_off(
        self, device: OpenHomeDevice, key: str, idx: int, duration: float
    ) -> None:
        """Turn the relay back off after *duration* seconds."""
        token = f"{device.ip}|{key}"
        self._cancel_momentary(device, key)
        loop = asyncio.get_running_loop()
        handle = loop.call_later(
            duration, lambda: self._momentary_fired(device, key, idx)
        )
        self._momentary[token] = handle

    def _momentary_fired(
        self, device: OpenHomeDevice, key: str, idx: int
    ) -> None:
        token = f"{device.ip}|{key}"
        self._momentary.pop(token, None)
        asyncio.ensure_future(self._momentary_off_task(device, key, idx))

    async def _momentary_off_task(
        self, device: OpenHomeDevice, key: str, idx: int
    ) -> None:
        try:
            await self._switch_set(device, idx, False)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - fire and forget
            _LOGGER.warning(
                "OpenHome shelly: momentary auto-off failed for %s %s: %s",
                device.ip, key, err,
            )

    def _cancel_momentary(self, device: OpenHomeDevice, key: str) -> None:
        token = f"{device.ip}|{key}"
        handle = self._momentary.pop(token, None)
        if handle is not None:
            handle.cancel()

    async def async_close(self, device: OpenHomeDevice) -> None:
        """Cancel pending momentary timers for this device."""
        prefix = f"{device.ip}|"
        for token in [t for t in self._momentary if t.startswith(prefix)]:
            handle = self._momentary.pop(token, None)
            if handle is not None:
                handle.cancel()

    # -- HTTP layer ----------------------------------------------------------

    def _build_url(self, device: OpenHomeDevice, path: str) -> str:
        """Build the local HTTP URL for *path* on the device."""
        return f"http://{device.ip}:80/{path.lstrip('/')}"

    async def _request_json(
        self,
        device: OpenHomeDevice,
        path: str,
        *,
        params: dict | None = None,
        body: Any = None,
        timeout: float = UPDATE_TIMEOUT,
    ) -> Any:
        """Single HTTP choke point: perform one request, return parsed JSON.

        Raises :class:`ShellyConnectionError` / :class:`ShellyApiError` /
        :class:`ShellyDependencyError`; callers translate these into
        "device unavailable" behaviour. Tests monkeypatch this method.
        """
        aiohttp = _import_aiohttp()
        url = self._build_url(device, path)

        auth = None
        creds = _credentials(device)
        if creds is not None:
            auth = aiohttp.BasicAuth(creds[0], creds[1])

        try:
            session_timeout = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(
                timeout=session_timeout
            ) as session:
                async with session.request(
                    "POST" if body is not None else "GET",
                    url,
                    params=params,
                    json=body,
                    auth=auth,
                ) as resp:
                    status = resp.status
                    text = await resp.text()
        except ShellyDependencyError:
            raise
        except asyncio.TimeoutError as err:
            raise ShellyConnectionError(
                f"timeout after {timeout}s contacting {url}"
            ) from err
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - any transport error
            raise ShellyConnectionError(
                f"cannot reach {url}: {err}"
            ) from err

        data = None
        if text:
            try:
                data = json.loads(text)
            except ValueError:
                data = None
        if status >= 400:
            raise ShellyApiError(
                f"HTTP {status} from {url}: {text[:200]!r}",
                status=status,
                payload=data,
            )
        if data is None:
            # 2xx with a non-JSON body (e.g. legacy Gen1 endpoints).
            return {"_raw_text": text} if text else {}
        return data


DRIVER = ShellyDriver
