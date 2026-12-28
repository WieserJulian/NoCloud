"""Energy family driver: Fronius solar inverters + KEBA KeContact P30 wallbox.

Fronius (public Solar API, HTTP :80): probe via ``/api/heartbeat`` (newer
firmware) or ``GetPowerFlowRealtimeData.fcgi`` as reachability fallback;
power from ``Body.Data.Site`` (``P`` PV, ``Meter`` grid — negative = export,
``Load``); counters from ``GetInverterRealtimeData`` (``EnergyCounter`` /
``TotalDailyEnergy``, Wh values — the driver converts to kWh). Missing
fields are skipped, never invented.

KEBA (no reliable public local API — best effort only): probe is TCP 80
plus ``GET /`` (any HTTP answer counts). Updates try the configurable
``attrs["keba_endpoints"]`` list (defaults below) and map JSON fields
defensively; the device never raises: nothing parseable -> it stays online
via the probe and ``async_update`` returns []. Optional Modbus-TCP client
(stdlib FC 3/4, port 502) via ``attrs["modbus_enabled"]``.

Writes: KEBA entities only, and only via ``attrs["keba_command_path"]``
(the audit found no confirmed KEBA write endpoint). Fronius is read-only.
``aiohttp`` is imported lazily (ships with HA core); see
``docs/families/energy.md`` for the dependency note.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import struct

from ..models import EntityType, OpenHomeDevice, OpenHomeEntity
from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

HTTP_PORT: int = 80        # audit: port 80 is open on all four devices
HTTP_TIMEOUT: float = 5.0  # update request timeout (s)

FRONIUS_HEARTBEAT_PATH = "/api/heartbeat"
FRONIUS_POWERFLOW_PATH = "/solar_api/v1/GetPowerFlowRealtimeData.fcgi"
FRONIUS_INVERTER_PATH = "/solar_api/v1/GetInverterRealtimeData.fcgi"
FRONIUS_INVERTER_PARAMS = {"Scope": "Device", "DataSection": "Common"}

#: KEBA endpoints tried in order (first one yielding data wins).
KEBA_DEFAULT_ENDPOINTS = (
    "/api/externalCharging", "/status", "/data/status.htm",
)
#: Fallback min/max/step for the writable max-current number entity.
KEBA_MAX_CURRENT_LIMITS = {"min": 6.0, "max": 32.0, "step": 1.0}
#: Default Modbus register map (KEBA convention: input registers, FC 4).
#: Verify addresses against the firmware manual before enabling.
DEFAULT_MODBUS_MAP = (
    {"key": "charging_state", "function": 4, "start": 300, "count": 1},
    {"key": "current", "function": 4, "start": 302, "count": 1, "scale": 0.1},
)

_COUNTER_NAMES = ("EnergyCounter", "TotalDailyEnergy", "EnergyCounterDay")
_KEBA_STATE_KEYS = frozenset(
    {"chargingstate", "chargestate", "evchargingstate", "state", "status"})
_KEBA_CURRENT_KEYS = frozenset(
    {"current", "chargingcurrent", "icharger", "currenta", "phasecurrent"})
_KEBA_POWER_KEYS = frozenset({"power", "chargingpower", "activepower"})
_KEBA_MAXCURRENT_KEYS = frozenset(
    {"maxcurrent", "maxcurrentallowed", "currentlimit", "limitedcurrent"})
_KEBA_TRUE = frozenset({"charging", "charge", "on", "enabled", "true", "1"})
_KEBA_FALSE = frozenset(
    {"idle", "off", "disabled", "stopped", "finished", "complete", "false", "0"})


class EnergyDependencyError(RuntimeError):
    """Raised when a required third-party package (aiohttp) is missing."""


def _import_aiohttp():
    """Lazily import aiohttp with a clear error when it is missing."""
    try:
        import aiohttp  # noqa: PLC0415 - lazy on purpose (HA core dep)
    except ImportError as err:
        raise EnergyDependencyError(
            "The openhome energy driver requires 'aiohttp'. It is part of "
            "Home Assistant core; for standalone use run: pip install aiohttp"
        ) from err
    return aiohttp


def detect_subtype(device: OpenHomeDevice) -> str | None:
    """Return ``"fronius"`` or ``"keba"`` for *device*, or None if unknown.

    Checks ``attrs["subtype"]``/``attrs["brand"]`` first, then model/name text.
    """
    brand = str(
        device.attrs.get("subtype") or device.attrs.get("brand") or ""
    ).strip().lower()
    if brand in ("fronius", "keba"):
        return brand
    text = f"{device.model} {device.name}".lower()
    if "fronius" in text:
        return "fronius"
    if "keba" in text or "kecontact" in text:
        return "keba"
    return None


def _num(value) -> float | None:
    """Return *value* as float, or None when it is not a plain number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _to_kwh(value: float, unit: str = "Wh") -> float:
    """Convert a Wh counter reading to kWh (rounded like the shelly driver)."""
    if str(unit).strip().lower() == "kwh":
        return round(float(value), 3)
    return round(float(value) / 1000.0, 3)


def _entity(device, key, entity_type, name, state, unit="", icon="",
            device_class="", state_class="", writable=False, attributes=None):
    """Build one ``OpenHomeEntity`` wired to *device*."""
    return OpenHomeEntity(
        key=key, entity_type=entity_type, name=name, device_ip=device.ip,
        family=device.family or "energy", state=state, unit=unit, icon=icon,
        device_class=device_class, state_class=state_class,
        writable=writable, attributes=attributes or {},
    )


def _sensor(device, key, name, state, unit, device_class, state_class,
            icon=""):
    """Build a read-only sensor entity with stable ``sensor:<key>`` id."""
    return _entity(device, f"sensor:{key}", EntityType.SENSOR, name, state,
                   unit=unit, icon=icon, device_class=device_class,
                   state_class=state_class)


def _counter_section(data) -> dict:
    """Locate the dict holding the energy counters (may be per channel)."""
    if not isinstance(data, dict):
        return {}
    if any(name in data for name in _COUNTER_NAMES):
        return data
    for channel in sorted(data, key=str):
        sub = data[channel]
        if isinstance(sub, dict) and any(n in sub for n in _COUNTER_NAMES):
            return sub
    return {}


def _extract_counter(section: dict, name: str) -> tuple[float | None, str]:
    """Return (value, unit) for one counter entry; (None, "Wh") if absent."""
    entry = section.get(name)
    if isinstance(entry, dict):
        return _num(entry.get("Value")), str(entry.get("Unit") or "Wh")
    return _num(entry), "Wh"


def _keba_lookup(obj, wanted, depth=0):
    """Depth-first search for the first *scalar* value whose key matches.

    Containers never match directly — they only route the search deeper, so
    a ``{"Status": {...}}`` wrapper does not shadow the real field inside.
    """
    if depth > 6 or not isinstance(obj, (dict, list)):
        return None
    if isinstance(obj, dict):
        for key, value in obj.items():
            if (str(key).strip().lower().replace("_", "") in wanted
                    and not isinstance(value, (dict, list))):
                return value
        children = obj.values()
    else:
        children = obj
    for child in children:
        found = _keba_lookup(child, wanted, depth + 1)
        if found is not None:
            return found
    return None


def _coerce_state(value) -> bool | None:
    """Map a KEBA charging-state value to True/False, or None if unknown."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _KEBA_TRUE:
            return True
        if token in _KEBA_FALSE:
            return False
    return None


def _keba_values(payload) -> dict:
    """Extract recognized fields from a KEBA JSON payload ({} when none)."""
    out: dict = {}
    state = _coerce_state(_keba_lookup(payload, _KEBA_STATE_KEYS))
    if state is not None:
        out["charging_state"] = state
    for field, keys in (("current", _KEBA_CURRENT_KEYS),
                        ("power", _KEBA_POWER_KEYS),
                        ("max_current", _KEBA_MAXCURRENT_KEYS)):
        value = _num(_keba_lookup(payload, keys))
        if value is not None:
            out[field] = value
    return out


async def _read_exactly(reader, count: int) -> bytes:
    data = await reader.readexactly(count)
    if len(data) != count:
        raise ValueError("connection closed mid-frame")
    return data


async def _modbus_read(ip, function, start, count, unit=1, port=502,
                       timeout=3.0) -> list[int]:
    """One Modbus-TCP read (FC 3/4). Raises on any failure — caller decides."""
    pdu = struct.pack(">BHH", function, start, count)
    request = struct.pack(">HHHB", random.getrandbits(16), 0,
                          len(pdu) + 1, unit) + pdu
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(ip, port), timeout)
    try:
        writer.write(request)
        await writer.drain()
        struct.unpack(">HHHB", await _read_exactly(reader, 7))  # MBAP header
        func, byte_count = struct.unpack(">BB", await _read_exactly(reader, 2))
        data = await _read_exactly(reader, byte_count)
        if func & 0x80:
            raise ValueError(f"Modbus exception response: {data!r}")
        # byte_count counts BYTES; FC 3/4 payloads are always an even count.
        return list(struct.unpack(f">{byte_count // 2}H", data))
    finally:
        writer.close()


class EnergyDriver(BaseDriver):
    """Driver for the ``energy`` family (Fronius solar + KEBA wallbox)."""

    family: str = "energy"
    friendly_name: str = "Energie (Fronius/KEBA)"
    local_capable: bool = True

    def __init__(self) -> None:
        self.probe_timeout: float = 3.0  # probe network checks (s)

    async def _tcp_ok(self, host, port, timeout=None) -> bool:
        """True if a TCP connection to host:port succeeds within timeout."""
        t = self.probe_timeout if timeout is None else timeout
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=t)
        except Exception:  # noqa: BLE001 - probe must never raise
            return False
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
        return True

    async def _get_json(self, ip, path, params=None,
                        timeout=HTTP_TIMEOUT) -> dict | None:
        """GET ``http://<ip><path>``; parsed JSON object or None.

        Single HTTP choke point; never raises for transport/parse errors —
        only ``EnergyDependencyError`` when aiohttp is missing. Tests
        monkeypatch this method.
        """
        aiohttp = _import_aiohttp()
        url = f"http://{ip}{path}"
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.get(url, params=params) as resp:
                    if resp.status >= 400:
                        _LOGGER.debug("GET %s -> HTTP %s", url, resp.status)
                        return None
                    text = await resp.text()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - any transport error
            _LOGGER.debug("GET %s failed: %s", url, err)
            return None
        if not text:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            _LOGGER.debug("GET %s returned a non-JSON body", url)
            return None
        return data if isinstance(data, dict) else None

    async def _fronius_heartbeat(self, device) -> bool:
        """True if the Fronius Solar API answers (heartbeat or powerflow)."""
        data = await self._get_json(device.ip, FRONIUS_HEARTBEAT_PATH)
        if isinstance(data, dict) and data.get("Success"):
            return True
        # Older firmware (audit host .158) lacks /api/heartbeat; the
        # powerflow endpoint doubles as the reachability check.
        data = await self._get_json(device.ip, FRONIUS_POWERFLOW_PATH)
        if not isinstance(data, dict):
            return False
        site = ((data.get("Body") or {}).get("Data") or {}).get("Site")
        return isinstance(site, dict)

    async def _keba_http_ok(self, device) -> bool:
        """True if the wallbox answers any HTTP request on port 80."""
        aiohttp = _import_aiohttp()
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.probe_timeout)
            ) as session:
                async with session.get(f"http://{device.ip}/"):
                    return True  # any HTTP answer counts as reachable
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - probe must never raise
            _LOGGER.debug("KEBA probe GET / failed for %s: %s", device.ip, err)
            return False

    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """Confirm a reachable Fronius/KEBA unit; enrich attrs. Never raises."""
        try:
            subtype = detect_subtype(device)
            if subtype is None:
                _LOGGER.debug("energy probe: unknown device %s",
                              getattr(device, "ip", "?"))
                return False
            device.attrs["subtype"] = subtype
            if not await self._tcp_ok(device.ip, HTTP_PORT, self.probe_timeout):
                return False
            if subtype == "fronius":
                reachable = await self._fronius_heartbeat(device)
            else:
                reachable = await self._keba_http_ok(device)
            if not reachable:
                return False
            device.online = True
            return True
        except EnergyDependencyError as err:
            _LOGGER.warning("energy probe aborted: %s", err)
            return False
        except Exception:  # noqa: BLE001 - probe must never raise
            _LOGGER.debug("energy probe failed for %s",
                          getattr(device, "ip", "?"))
            return False

    async def async_update(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        """Poll *device*; return its current entities. Never raises."""
        try:
            subtype = str(device.attrs.get("subtype")
                          or detect_subtype(device) or "")
            if subtype == "fronius":
                return await self._update_fronius(device)
            if subtype == "keba":
                return await self._update_keba(device)
            return []
        except EnergyDependencyError as err:
            _LOGGER.warning("energy update aborted: %s", err)
            return []
        except Exception as err:  # noqa: BLE001 - update must never raise
            _LOGGER.debug("energy update failed for %s: %s",
                          getattr(device, "ip", "?"), err)
            return []

    async def async_command(self, device, key, value) -> None:
        """Write a KEBA wallbox setting via ``attrs["keba_command_path"]``.

        Fronius is read-only; without a configured path this raises
        ``NotImplementedError`` (no confirmed KEBA write endpoint in audit).
        """
        subtype = str(device.attrs.get("subtype")
                      or detect_subtype(device) or "")
        if subtype != "keba":
            raise NotImplementedError(
                "openhome energy: only KEBA wallbox entities are writable")
        if key == "switch:charging_enabled":
            params = {"enable": "1" if value else "0"}
        elif key == "number:max_current":
            params = {"maxcurrent": f"{float(value):g}"}
        else:
            raise KeyError(f"unknown KEBA entity key: {key!r}")
        path = str(device.attrs.get("keba_command_path") or "")
        if not path:
            raise NotImplementedError(
                "KEBA write endpoint not configured; "
                "set attrs['keba_command_path']")
        if await self._get_json(device.ip, path, params=params) is None:
            raise RuntimeError(
                f"KEBA command {key!r} via {path} got no usable answer")

    async def _update_fronius(self, device) -> list[OpenHomeEntity]:
        """Parse Solar API power flow + energy counters into entities."""
        entities: list[OpenHomeEntity] = []
        power = await self._get_json(device.ip, FRONIUS_POWERFLOW_PATH)
        if isinstance(power, dict):
            site = ((power.get("Body") or {}).get("Data") or {}).get("Site") or {}
            for key, name, field, icon in (
                ("pv_power", "PV power", "P", "mdi:solar-power"),
                ("grid_power", "Grid power", "Meter", "mdi:transmission-tower"),
                ("load_power", "Load power", "Load", "mdi:home-lightning-bolt"),
            ):
                value = _num(site.get(field))
                if value is not None:
                    entities.append(_sensor(device, key, name, value, "W",
                                            "power", "measurement", icon))
        energy = await self._get_json(device.ip, FRONIUS_INVERTER_PATH,
                                      params=FRONIUS_INVERTER_PARAMS)
        if isinstance(energy, dict):
            section = _counter_section(
                (energy.get("Body") or {}).get("Data") or {})
            for key, name, field, icon in (
                ("pv_energy_total", "PV energy total", "EnergyCounter",
                 "mdi:solar-power"),
                ("pv_energy_today", "PV energy today", "TotalDailyEnergy",
                 "mdi:counter"),
            ):
                value, unit = _extract_counter(section, field)
                if value is None and field == "TotalDailyEnergy":
                    value, unit = _extract_counter(section, "EnergyCounterDay")
                if value is not None:
                    entities.append(_sensor(device, key, name,
                                            _to_kwh(value, unit), "kWh",
                                            "energy", "total_increasing", icon))
        return entities

    async def _update_keba(self, device) -> list[OpenHomeEntity]:
        """Best-effort KEBA entities; empty list when nothing is parseable."""
        values = await self._keba_poll(device)
        entities: list[OpenHomeEntity] = []
        if values.get("power") is not None:
            entities.append(_sensor(device, "charging_power", "Charging power",
                                    values["power"], "W", "power",
                                    "measurement", "mdi:ev-station"))
        if values.get("current") is not None:
            entities.append(_sensor(device, "current", "Charging current",
                                    values["current"], "A", "current",
                                    "measurement", "mdi:current-ac"))
        if values.get("charging_state") is not None:
            entities.append(_entity(
                device, "switch:charging_enabled", EntityType.SWITCH,
                "Charging enabled", bool(values["charging_state"]),
                icon="mdi:ev-plug-type-2", writable=True))
        if values.get("max_current") is not None:
            limits = device.attrs.get("keba_max_current_limits") or {}
            entities.append(_entity(
                device, "number:max_current", EntityType.NUMBER,
                "Max current", values["max_current"], unit="A",
                icon="mdi:swap-horizontal", writable=True,
                attributes={k: float(limits.get(k, v))
                            for k, v in KEBA_MAX_CURRENT_LIMITS.items()}))
        return entities

    async def _keba_poll(self, device) -> dict:
        """Try the configured HTTP endpoints, then optional Modbus."""
        values: dict = {}
        endpoints = device.attrs.get("keba_endpoints") or KEBA_DEFAULT_ENDPOINTS
        for path in endpoints:
            payload = await self._get_json(device.ip, str(path))
            if not isinstance(payload, dict):
                continue
            found = _keba_values(payload)
            if found:
                values.update(found)
                break  # first endpoint yielding data wins
        if device.attrs.get("modbus_enabled"):
            try:
                for key, value in (await self._modbus_values(device)).items():
                    values.setdefault(key, value)
            except Exception as err:  # noqa: BLE001 - never break the update
                _LOGGER.debug("KEBA modbus read failed for %s: %s",
                              device.ip, err)
        return values

    async def _modbus_values(self, device) -> dict:
        """Read the configured Modbus-TCP register map (FC 3/4)."""
        out: dict = {}
        for spec in device.attrs.get("modbus_registers") or DEFAULT_MODBUS_MAP:
            try:
                registers = await _modbus_read(
                    device.ip, int(spec.get("function", 4)),
                    int(spec["start"]), int(spec.get("count", 1)),
                    unit=int(spec.get("unit", 1)),
                    timeout=self.probe_timeout + 2.0)
            except Exception:  # noqa: BLE001 - skip a single bad register
                continue
            if registers:
                raw = (registers[0] if len(registers) == 1
                       else (registers[0] << 16) | registers[1])
                out[str(spec["key"])] = raw * float(spec.get("scale", 1.0))
        return out


DRIVER = EnergyDriver
