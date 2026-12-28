"""Climate family driver for OpenHome (heat pumps, fans, local HTTP climate).

One driver handles the whole ``climate`` family. The concrete sub-type is
detected per device from ``attrs`` / model+name text / vendor / open ports /
(a documented last-resort) IP hints:

``luxtronik``
    Luxtronik 2.x heat-pump controller — Modbus TCP port 502. Pure-stdlib
    Modbus client (function 3/4 read, function 16 write, ``struct`` frames).
    The core register map follows the public community documentation
    (heatpump24.com / luxtronik2mqtt project). Extended registers
    (mode/fault/DHW/setpoint) are firmware-dependent and therefore opt-in
    via device attrs.

``dyson``
    Dyson fan / air purifier — local MQTT broker on port 1883.
    HONEST LIMITATION: the network audit showed that an unauthenticated
    (blank) MQTT CONNECT is rejected — Dyson requires a proprietary
    handshake. Full local control is ONLY possible with extracted
    credentials (serial + local auth). Without them the device is marked
    unavailable and ``attrs["dyson_auth"] = True`` is set. ``paho-mqtt``
    is imported lazily.

``miele``
    Miele appliance — Miele@home local API ``https://<ip>/api``
    (self-signed TLS -> unverified SSL context; lazy ``aiohttp``).
    Minimal behaviour: probe the API, expose read-only sensors when it
    answers, otherwise the device stays unavailable.

``climax``
    Climax HTTP web interface (MQX panel) — status page fetch with Basic
    auth. Credentials MUST come from configuration (device attrs
    ``climax_username`` / ``climax_password``); they are never stored in
    this repository. Without credentials the device is marked unavailable
    with a "credentials via configuration" hint.

NOT handled by this driver (existing Home Assistant integrations, see
``docs/families/climate.md``): BL-NET thermostat (``ta_blnet``),
Samsung AC (``samsung_ac_local``), WiNET oven (``winet``).

Third-party packages: ``paho-mqtt`` (Dyson) and ``aiohttp`` (Miele/Climax)
are imported lazily inside methods — never at module top level. Add them
to ``manifest.json`` ``requirements`` to enable those sub-types.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import ssl
import struct
import time
from typing import Any

from ..models import EntityType, OpenHomeDevice, OpenHomeEntity
from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

# --- timeouts (seconds) ---
MODBUS_TIMEOUT = 5.0
HTTP_TIMEOUT = 8.0
MQTT_TIMEOUT = 6.0

#: known climate sub-types
SUBTYPES = ("luxtronik", "dyson", "miele", "climax")

#: Last-resort IP -> sub-type hints. Ships EMPTY: real network layouts are
#: user-specific and must not be published. Text/vendor/port detection and
#: the explicit ``climate_subtype`` attr always take precedence; users who
#: need the last resort should set ``attrs["climate_subtype"]`` on the
#: device or extend this map in their local deployment.
_IP_HINTS: dict[str, str] = {}

# --- Luxtronik Modbus register map ---------------------------------------
# Public community register documentation for Luxtronik 2.x controllers
# (heatpump24.com "Modbus" docs / luxtronik2mqtt project). 16-bit values;
# temperatures are scaled 0.1 °C and signed, pressure/frequency 0.1 and
# unsigned, hours unscaled.
# (key, register, scale, signed)
LUXTRONIK_CORE_MAP: tuple[tuple[str, int, float, bool], ...] = (
    ("outdoor_temp", 0, 0.1, True),
    ("inlet_temp", 1, 0.1, True),    # sole / inlet (carrier fluid return)
    ("outlet_temp", 2, 0.1, True),   # flow / outlet temperature ("Ist")
    ("condenser_temp", 3, 0.1, True),
    ("pressure", 4, 0.1, False),
    ("evap_temp", 5, 0.1, True),
    ("compressor_freq", 6, 0.1, False),
    ("compressor_hours", 7, 1.0, False),
)

# Extended registers are firmware/version dependent. They are only read
# when the user supplies register numbers via
# ``attrs["luxtronik_registers"] = {"mode": 42, "fault": 43, ...}``.
# key -> (scale, signed)
LUX_OPTIONAL_DECODE: dict[str, tuple[float, bool]] = {
    "dhw_temp": (0.1, True),
    "set_temp": (0.1, True),
    "mode": (1.0, False),
    "fault": (1.0, False),
}
#: register keys usable for writing (FC16)
LUX_WRITE_KEYS = ("write_mode", "write_set_temp")

#: typical operating-mode codes (firmware dependent — verify per device)
LUX_MODE_VALUES = {0: "off", 1: "heat", 2: "dhw", 3: "cool", 4: "auto"}
_LUX_COMMAND_MODES = {"off": 0, "heat": 1, "dhw": 2, "cool": 3, "auto": 4}

_TID_COUNTER = itertools.count(1)


def _next_tid() -> int:
    """Next Modbus transaction id (wraps in the 16-bit range)."""
    return next(_TID_COUNTER) & 0xFFFF or 1


class ModbusError(Exception):
    """Modbus protocol or transport error."""


def _build_read_request(tid: int, unit: int, function: int,
                        address: int, count: int) -> bytes:
    """Build a Modbus TCP request frame for FC3/FC4."""
    pdu = struct.pack(">BHH", function, address, count)
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


def _build_write_request(tid: int, unit: int, address: int,
                         values: list[int]) -> bytes:
    """Build a Modbus TCP request frame for FC16 (write multiple registers)."""
    count = len(values)
    data = b"".join(struct.pack(">H", v & 0xFFFF) for v in values)
    pdu = struct.pack(">BHHB", 16, address, count, len(data)) + data
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


async def _read_response(reader, timeout: float) -> tuple[int, bytes]:
    """Read one Modbus TCP response frame.

    Returns ``(function, body)`` where body starts after the function code.
    Raises :class:`ModbusError` on short frames or Modbus exceptions.
    """
    header = await asyncio.wait_for(reader.readexactly(7), timeout)
    _tid, _proto, length, _unit = struct.unpack(">HHHB", header)
    if length < 2:
        raise ModbusError(f"short Modbus frame (length={length})")
    body = await asyncio.wait_for(reader.readexactly(length - 1), timeout)
    function = body[0]
    if function & 0x80:
        code = body[1] if len(body) > 1 else 0
        raise ModbusError(
            f"Modbus exception {code} for function {function & 0x7F}"
        )
    return function, body[1:]


async def _modbus_read_registers(reader, writer, tid: int, unit: int,
                                 function: int, address: int, count: int,
                                 timeout: float = MODBUS_TIMEOUT) -> list[int]:
    """Read *count* registers via FC3 (holding) or FC4 (input)."""
    writer.write(_build_read_request(tid, unit, function, address, count))
    await writer.drain()
    func, body = await _read_response(reader, timeout)
    if func != function:
        raise ModbusError(f"unexpected function {func} (wanted {function})")
    byte_count = body[0]
    data = body[1:1 + byte_count]
    if len(data) != byte_count or byte_count != count * 2:
        raise ModbusError(
            f"truncated register data ({len(data)} != {byte_count})"
        )
    return list(struct.unpack(f">{count}H", data))


async def _modbus_write_registers(reader, writer, tid: int, unit: int,
                                  address: int, values: list[int],
                                  timeout: float = MODBUS_TIMEOUT) -> None:
    """Write *values* to consecutive registers via FC16."""
    writer.write(_build_write_request(tid, unit, address, values))
    await writer.drain()
    func, body = await _read_response(reader, timeout)
    if func != 16:
        raise ModbusError(f"unexpected function {func} (wanted 16)")
    if len(body) < 4:
        raise ModbusError("short FC16 echo response")
    echo_addr, echo_count = struct.unpack(">HH", body[:4])
    if echo_addr != address or echo_count != len(values):
        raise ModbusError("FC16 echo mismatch")


async def _close_writer(writer) -> None:
    """Best-effort close of a StreamWriter."""
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:  # pragma: no cover - transport already gone
        pass


def _decode_register(raw: int, scale: float, signed: bool) -> float:
    """Decode one 16-bit Modbus register value."""
    if signed and raw & 0x8000:
        raw -= 0x10000
    return round(raw * scale, 2)


# --- network seams (module level so tests can monkeypatch them) -----------


async def _open_tcp(host: str, port: int, timeout: float) -> tuple:
    """Open a plain TCP connection with timeout (test seam)."""
    return await asyncio.wait_for(asyncio.open_connection(host, port), timeout)


async def _modbus_connect(host: str, port: int,
                          timeout: float = MODBUS_TIMEOUT) -> tuple:
    """Open a Modbus TCP connection (test seam)."""
    return await _open_tcp(host, port, timeout)


async def _http_get(url: str, timeout: float = HTTP_TIMEOUT,
                    auth: tuple[str, str] | None = None,
                    verify: bool = True) -> tuple[int | None, str]:
    """GET *url* via aiohttp (lazy import).

    Returns ``(status, body)``; ``(None, "")`` on any error. ``verify=False``
    disables certificate checks (needed for self-signed LAN devices such as
    Miele). Never raises.
    """
    try:
        import aiohttp
    except ImportError:
        _LOGGER.warning(
            "aiohttp is required for HTTP climate devices (Miele/Climax)"
        )
        return None, ""
    ssl_context = None
    if url.startswith("https://") and not verify:
        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
    try:
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            request_auth = aiohttp.BasicAuth(*auth) if auth else None
            async with session.get(
                url, ssl=ssl_context, auth=request_auth
            ) as resp:
                body = await resp.text(errors="replace")
                return resp.status, body
    except Exception as err:
        _LOGGER.debug("HTTP GET %s failed: %s", url, err)
        return None, ""


def _new_mqtt_client(mqtt_module, client_id: str):
    """Create a paho MQTT client, tolerating the v1/v2 API difference."""
    try:
        return mqtt_module.Client(
            mqtt_module.CallbackAPIVersion.VERSION2, client_id=client_id
        )
    except AttributeError:  # paho-mqtt 1.x has no CallbackAPIVersion
        return mqtt_module.Client(client_id=client_id)


async def _dyson_collect(host: str, port: int, username: str, password: str,
                         topics: list[str],
                         timeout: float = MQTT_TIMEOUT) -> dict[str, str]:
    """Connect once to the Dyson MQTT broker and collect topic payloads.

    Uses ``paho-mqtt`` (lazy import) in a worker thread. Raises on connect
    failure / rejected auth / timeout — callers must handle that.
    """
    def _run() -> dict[str, str]:
        try:
            import paho.mqtt.client as mqtt
        except ImportError as err:
            raise RuntimeError(
                "paho-mqtt is required for Dyson local MQTT "
                "(pip install paho-mqtt)"
            ) from err
        received: dict[str, str] = {}
        connect_rc: list[int] = []
        client = _new_mqtt_client(mqtt, "openhome_local-dyson")

        def _on_connect(_client, _userdata, _flags, rc, *_args):
            connect_rc.append(rc)

        def _on_message(_client, _userdata, msg, *_args):
            try:
                received[msg.topic] = msg.payload.decode("utf-8", "replace")
            except Exception:  # pragma: no cover - malformed payload
                pass

        client.on_connect = _on_connect
        client.on_message = _on_message
        client.username_pw_set(username, password)
        client.connect(host, port, keepalive=10)
        client.loop_start()
        try:
            for topic in topics:
                client.subscribe(topic, qos=0)
            deadline = time.monotonic() + timeout
            while not connect_rc and time.monotonic() < deadline:
                time.sleep(0.05)
            if connect_rc and connect_rc[0] != 0:
                raise RuntimeError(
                    f"Dyson MQTT broker rejected the connection (rc="
                    f"{connect_rc[0]}); credentials may be wrong"
                )
            # Wait briefly for the device to publish its state topics.
            deadline = time.monotonic() + timeout
            while not received and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            client.loop_stop()
            client.disconnect()
        return received

    return await asyncio.wait_for(asyncio.to_thread(_run), timeout + 5.0)


# --- small parsing helpers -------------------------------------------------


def _flatten_json(obj: Any, prefix: str = "", depth: int = 0,
                  out: dict[str, Any] | None = None) -> dict[str, Any]:
    """Flatten nested JSON into ``{"dotted.key": scalar}`` (depth <= 3)."""
    if out is None:
        out = {}
    if depth > 3:
        return out
    if isinstance(obj, dict):
        for key, value in obj.items():
            _flatten_json(
                value, f"{prefix}.{key}" if prefix else str(key),
                depth + 1, out,
            )
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            _flatten_json(value, f"{prefix}[{index}]", depth + 1, out)
    elif isinstance(obj, (int, float, str, bool)) and prefix:
        out[prefix] = obj
    return out


def _slug(text: str) -> str:
    """Stable, entity-key-safe slug for a JSON/topic key."""
    safe = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return safe or "item"


def _humanize(key: str) -> str:
    """Turn ``current_temperature`` / ``currentTemperature`` into a label."""
    leaf = key.replace("[", " ").replace("]", " ").split(".")[-1]
    leaf = re.sub(r"[_\-]+", " ", leaf)
    leaf = re.sub(r"(?<=[a-z0-9])([A-Z])", r" \1", leaf)
    return leaf.strip().title() or key


class ClimateDriver(BaseDriver):
    """Driver for the ``climate`` family (one driver, several sub-types)."""

    family = "climate"
    friendly_name = "Heizung/Klima"
    local_capable = True

    # -- sub-type detection ------------------------------------------------

    @staticmethod
    def detect_subtype(device: OpenHomeDevice) -> str | None:
        """Detect the climate sub-type of *device* (None if unknown).

        Priority: explicit ``attrs["climate_subtype"]`` > model/name text >
        vendor attr > open ports > documented audit IP hints.
        """
        attrs = device.attrs or {}
        explicit = str(attrs.get("climate_subtype") or "").lower()
        if explicit in SUBTYPES:
            return explicit

        text = f"{device.model} {device.name}".lower()
        vendor = str(attrs.get("vendor") or "").lower()
        haystacks = (text, vendor)
        for subtype in SUBTYPES:
            if any(subtype in hay for hay in haystacks):
                return subtype

        ports = set(device.ports or [])
        if 502 in ports:
            return "luxtronik"
        if 1883 in ports:
            return "dyson"

        return _IP_HINTS.get(device.ip)

    # -- probe ---------------------------------------------------------------

    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """Confirm the device is a supported climate sub-type and reachable.

        Never raises — returns False for unreachable/unknown devices.
        May enrich ``device.attrs`` in place.
        """
        try:
            subtype = self.detect_subtype(device)
            if subtype is None:
                return False
            attrs = device.attrs if device.attrs is not None else {}
            device.attrs = attrs
            attrs["climate_subtype"] = subtype
            if subtype == "luxtronik":
                return await self._probe_luxtronik(device)
            if subtype == "dyson":
                return await self._probe_dyson(device)
            if subtype == "miele":
                return await self._probe_miele(device)
            return await self._probe_climax(device)
        except Exception:  # probe must never raise
            _LOGGER.debug(
                "climate probe failed for %s", device.ip, exc_info=True
            )
            return False

    async def _probe_luxtronik(self, device: OpenHomeDevice) -> bool:
        """Reachability via a Modbus register read (FC3, then FC4)."""
        attrs = device.attrs or {}
        port = int(attrs.get("modbus_port") or 502)
        unit = int(attrs.get("modbus_unit") or 1)
        try:
            reader, writer = await _modbus_connect(device.ip, port)
        except Exception:
            _LOGGER.debug("Luxtronik %s not reachable on port %s",
                          device.ip, port)
            return False
        try:
            for function in (3, 4):
                try:
                    regs = await _modbus_read_registers(
                        reader, writer, _next_tid(), unit, function, 0, 1
                    )
                    attrs["luxtronik_unit"] = unit
                    attrs["luxtronik_register0"] = regs[0]
                    return True
                except ModbusError:
                    continue
            return False
        finally:
            await _close_writer(writer)

    @staticmethod
    def _dyson_port(device: OpenHomeDevice) -> int:
        attrs = device.attrs or {}
        port = attrs.get("dyson_port")
        if port:
            return int(port)
        return 1883

    async def _probe_dyson(self, device: OpenHomeDevice) -> bool:
        """TCP-reachability of the MQTT broker; flags the auth requirement.

        The audit showed Dyson rejects unauthenticated CONNECTs, so without
        configured credentials the device can only be *marked* — actual
        polling happens in :meth:`_update_dyson`.
        """
        attrs = device.attrs or {}
        port = self._dyson_port(device)
        try:
            _reader, writer = await _open_tcp(device.ip, port, 3.0)
        except Exception:
            _LOGGER.debug("Dyson %s not reachable on MQTT port %s",
                          device.ip, port)
            return False
        await _close_writer(writer)
        has_creds = bool(attrs.get("dyson_username")
                         and attrs.get("dyson_password"))
        attrs["dyson_auth"] = not has_creds
        return True

    async def _probe_miele(self, device: OpenHomeDevice) -> bool:
        """Probe the Miele@home local API (https first, then http)."""
        for scheme in ("https", "http"):
            base = f"{scheme}://{device.ip}/api"
            status, _body = await _http_get(base, verify=False)
            if status is not None:
                device.attrs["miele_base"] = base
                return True
        return False

    async def _probe_climax(self, device: OpenHomeDevice) -> bool:
        """Probe the Climax web interface (http first, then https)."""
        for scheme in ("http", "https"):
            base = f"{scheme}://{device.ip}"
            status, _body = await _http_get(base, verify=False)
            if status is not None:
                device.attrs["climax_base"] = base
                return True
        return False

    # -- async_update ---------------------------------------------------------

    async def async_update(
        self, device: OpenHomeDevice
    ) -> list[OpenHomeEntity]:
        """Poll *device* and return its entities. Never raises; errors and
        unreachable devices yield an empty list (hub marks them unavailable).
        """
        try:
            subtype = (device.attrs or {}).get("climate_subtype") \
                or self.detect_subtype(device)
            if subtype is None:
                return []
            if subtype == "luxtronik":
                return await self._update_luxtronik(device)
            if subtype == "dyson":
                return await self._update_dyson(device)
            if subtype == "miele":
                return await self._update_miele(device)
            if subtype == "climax":
                return await self._update_climax(device)
            return []
        except Exception:
            _LOGGER.debug(
                "climate update failed for %s", device.ip, exc_info=True
            )
            return []

    async def _update_luxtronik(
        self, device: OpenHomeDevice
    ) -> list[OpenHomeEntity]:
        """Read the Luxtronik Modbus register map and build entities."""
        attrs = device.attrs or {}
        port = int(attrs.get("modbus_port") or 502)
        unit = int(attrs.get("modbus_unit") or 1)
        try:
            reader, writer = await _modbus_connect(device.ip, port)
        except Exception:
            _LOGGER.info("Luxtronik %s not reachable (Modbus %s)",
                         device.ip, port)
            return []
        try:
            values: dict[str, float] = {}
            try:
                regs = await _modbus_read_registers(
                    reader, writer, _next_tid(), unit, 3,
                    0, len(LUXTRONIK_CORE_MAP),
                )
            except ModbusError as err:
                _LOGGER.debug("Luxtronik %s core read failed: %s",
                              device.ip, err)
                return []
            for (key, _reg, scale, signed), raw in zip(
                LUXTRONIK_CORE_MAP, regs
            ):
                values[key] = _decode_register(raw, scale, signed)

            opt = attrs.get("luxtronik_registers") or {}
            for key, (scale, signed) in LUX_OPTIONAL_DECODE.items():
                reg = opt.get(key)
                if not isinstance(reg, int) or reg < 0:
                    continue
                try:
                    regs = await _modbus_read_registers(
                        reader, writer, _next_tid(), unit, 3, reg, 1
                    )
                    values[key] = _decode_register(regs[0], scale, signed)
                except ModbusError as err:
                    _LOGGER.debug(
                        "Luxtronik %s optional register %s not readable: %s",
                        device.ip, key, err,
                    )
            return self._luxtronik_entities(device, values, opt)
        except Exception:
            _LOGGER.debug("Luxtronik update failed for %s", device.ip,
                          exc_info=True)
            return []
        finally:
            await _close_writer(writer)

    def _luxtronik_entities(
        self, device: OpenHomeDevice, values: dict[str, float],
        opt: dict[str, Any],
    ) -> list[OpenHomeEntity]:
        """Render Luxtronik register values as OpenHome entities."""
        base_name = device.name or device.model or "Luxtronik heat pump"
        mode_configured = "mode" in opt
        mode = None
        if mode_configured and "mode" in values:
            mode = LUX_MODE_VALUES.get(
                int(values["mode"]), f"unknown({int(values['mode'])})"
            )
        writable = any(key in opt for key in LUX_WRITE_KEYS)

        entities = [OpenHomeEntity(
            key="climate:main",
            entity_type=EntityType.CLIMATE,
            name=base_name,
            device_ip=device.ip,
            family=self.family,
            state=mode,
            writable=writable,
            icon="mdi:thermostat",
            attributes={
                "current_temperature": values.get("outlet_temp"),
                "outdoor_temperature": values.get("outdoor_temp"),
                "sub_type": "luxtronik",
                **({} if mode_configured else {
                    "mode_note": "configure attrs luxtronik_registers.mode "
                                 "to report the operating mode",
                }),
            },
        )]

        sensor_specs = (
            ("outdoor_temp", "Outdoor temperature", "°C",
             "mdi:thermometer"),
            ("inlet_temp", "Inlet temperature (sole)", "°C",
             "mdi:thermometer"),
            ("outlet_temp", "Outlet temperature", "°C",
             "mdi:thermometer"),
            ("condenser_temp", "Condenser temperature", "°C",
             "mdi:thermometer"),
            ("pressure", "Pressure", "bar", "mdi:gauge"),
            ("evap_temp", "Evaporation temperature", "°C",
             "mdi:thermometer"),
            ("compressor_freq", "Compressor frequency", "Hz",
             "mdi:sine-wave"),
            ("compressor_hours", "Compressor hours", "h", "mdi:timer"),
            ("dhw_temp", "Domestic hot water temperature", "°C",
             "mdi:thermometer-water"),
        )
        for key, name, unit, icon in sensor_specs:
            if key not in values:
                continue
            entities.append(OpenHomeEntity(
                key=f"sensor:{key}",
                entity_type=EntityType.SENSOR,
                name=name,
                device_ip=device.ip,
                family=self.family,
                state=values[key],
                unit=unit,
                icon=icon,
                device_class="temperature" if unit == "°C" else "",
                state_class="measurement",
                attributes={"sub_type": "luxtronik"},
            ))

        if "set_temp" in values:
            entities.append(OpenHomeEntity(
                key="number:set_temp",
                entity_type=EntityType.NUMBER,
                name="Target temperature",
                device_ip=device.ip,
                family=self.family,
                state=values["set_temp"],
                unit="°C",
                icon="mdi:thermometer",
                writable="write_set_temp" in opt,
                attributes={"sub_type": "luxtronik"},
            ))

        if "fault" in values:
            fault_code = int(values["fault"])
            entities.append(OpenHomeEntity(
                key="binary_sensor:fault",
                entity_type=EntityType.BINARY_SENSOR,
                name="Fault",
                device_ip=device.ip,
                family=self.family,
                state=fault_code != 0,
                icon="mdi:alert-outline",
                device_class="problem",
                attributes={
                    "sub_type": "luxtronik",
                    "fault_code": fault_code,
                },
            ))
        return entities

    async def _update_dyson(
        self, device: OpenHomeDevice
    ) -> list[OpenHomeEntity]:
        """Poll the Dyson MQTT broker once; unavailable without credentials.

        Honest limitation: full local control is ONLY possible with
        extracted credentials (the audit confirmed Dyson rejects
        unauthenticated blank CONNECTs). Without them this returns a single
        unavailable entity and sets ``attrs["dyson_auth"] = True``.
        """
        attrs = device.attrs or {}
        base_name = device.name or device.model or "Dyson fan"
        username = attrs.get("dyson_username")
        password = attrs.get("dyson_password")
        if not username or not password:
            attrs["dyson_auth"] = True
            return [OpenHomeEntity(
                key="climate:main",
                entity_type=EntityType.CLIMATE,
                name=base_name,
                device_ip=device.ip,
                family=self.family,
                state=None,
                available=False,
                icon="mdi:fan",
                attributes={
                    "dyson_auth": True,
                    "hint": (
                        "Dyson requires a proprietary MQTT handshake — the "
                        "network audit confirmed an unauthenticated blank "
                        "CONNECT is rejected. Full local control is only "
                        "possible with extracted credentials: provide "
                        "dyson_username/dyson_password (and dyson_serial) "
                        "via configuration."
                    ),
                },
            )]

        attrs["dyson_auth"] = False
        serial = str(
            attrs.get("dyson_serial")
            or (device.mac or "").replace(":", "").upper()
        )
        port = self._dyson_port(device)
        topics = list(attrs.get("dyson_topics")
                      or [f"{serial}/state", f"{serial}/status"])
        try:
            payloads = await _dyson_collect(
                device.ip, port, str(username), str(password), topics
            )
        except Exception as err:
            _LOGGER.info("Dyson %s MQTT poll failed: %s", device.ip, err)
            return []

        flat: dict[str, Any] = {}
        for _topic, payload in payloads.items():
            try:
                parsed = json.loads(payload)
            except (ValueError, TypeError):
                continue
            _flatten_json(parsed, "", 0, flat)

        entities: list[OpenHomeEntity] = []
        mode_value: str | None = None
        current_temp: float | None = None
        for key, value in list(flat.items())[:24]:
            low = key.lower()
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                if "temp" in low:
                    if current_temp is None:
                        current_temp = float(value)
                    entities.append(OpenHomeEntity(
                        key=f"sensor:dyson-{_slug(key)}",
                        entity_type=EntityType.SENSOR,
                        name=_humanize(key),
                        device_ip=device.ip,
                        family=self.family,
                        state=value,
                        unit="°C",
                        icon="mdi:thermometer",
                        device_class="temperature",
                        state_class="measurement",
                        attributes={"sub_type": "dyson"},
                    ))
                elif any(word in low for word in
                         ("speed", "fan", "humidity", "filter", "fault",
                          "hour", "oscil")):
                    entities.append(OpenHomeEntity(
                        key=f"sensor:dyson-{_slug(key)}",
                        entity_type=EntityType.SENSOR,
                        name=_humanize(key),
                        device_ip=device.ip,
                        family=self.family,
                        state=value,
                        icon="mdi:fan",
                        state_class="measurement",
                        attributes={"sub_type": "dyson"},
                    ))
            elif isinstance(value, str) and "mode" in low:
                mode_value = value.lower()

        if mode_value is not None:
            entities.insert(0, OpenHomeEntity(
                key="climate:main",
                entity_type=EntityType.CLIMATE,
                name=base_name,
                device_ip=device.ip,
                family=self.family,
                state=mode_value,
                icon="mdi:fan",
                attributes={
                    "sub_type": "dyson",
                    "current_temperature": current_temp,
                },
            ))
        entities = entities[:12]
        if not entities:
            entities.append(OpenHomeEntity(
                key="dyson:status",
                entity_type=EntityType.SENSOR,
                name="Dyson status",
                device_ip=device.ip,
                family=self.family,
                state="online",
                icon="mdi:fan",
                attributes={
                    "sub_type": "dyson",
                    "topics": topics,
                    "note": "connected; no recognised state fields",
                },
            ))
        return entities

    async def _update_miele(
        self, device: OpenHomeDevice
    ) -> list[OpenHomeEntity]:
        """Read-only Miele@home local API poll; empty list when unreachable."""
        attrs = device.attrs or {}
        base = str(attrs.get("miele_base") or f"https://{device.ip}/api")
        status_path = str(attrs.get("miele_status_path") or "/state")
        url = base.rstrip("/") + "/" + status_path.lstrip("/")
        status, text = await _http_get(url, verify=False)
        if status is None or status >= 400:
            _LOGGER.debug("Miele %s status unavailable (HTTP %s)",
                          device.ip, status)
            return []
        try:
            data = json.loads(text)
        except ValueError:
            _LOGGER.debug("Miele %s returned non-JSON status", device.ip)
            return []
        flat = _flatten_json(data)
        entities: list[OpenHomeEntity] = []
        for key, value in list(flat.items())[:15]:
            if isinstance(value, bool) or not isinstance(
                value, (int, float, str)
            ):
                continue
            low = key.lower()
            is_temp = "temp" in low and isinstance(value, (int, float))
            entities.append(OpenHomeEntity(
                key=f"sensor:miele-{_slug(key)}",
                entity_type=EntityType.SENSOR,
                name=_humanize(key),
                device_ip=device.ip,
                family=self.family,
                state=value,
                unit="°C" if is_temp else "",
                icon="mdi:thermometer" if is_temp
                else "mdi:information-outline",
                device_class="temperature" if is_temp else "",
                state_class="measurement" if is_temp else "",
                attributes={"sub_type": "miele"},
            ))
        return entities

    async def _update_climax(
        self, device: OpenHomeDevice
    ) -> list[OpenHomeEntity]:
        """Fetch the Climax status page (Basic auth from configuration)."""
        attrs = device.attrs or {}
        base_name = device.name or device.model or "Climax device"
        username = attrs.get("climax_username")
        password = attrs.get("climax_password")
        if not username or not password:
            return [OpenHomeEntity(
                key="climate:main",
                entity_type=EntityType.CLIMATE,
                name=base_name,
                device_ip=device.ip,
                family=self.family,
                state=None,
                available=False,
                icon="mdi:air-conditioner",
                attributes={
                    "hint": (
                        "Credentials via configuration required "
                        "(attrs climax_username/climax_password). "
                        "Credentials are never stored in this repository."
                    ),
                },
            )]
        base = str(attrs.get("climax_base") or f"http://{device.ip}")
        paths = list(attrs.get("climax_status_paths")
                     or ["/status.htm", "/status", "/"])
        last_status: int | None = None
        for path in paths:
            status, text = await _http_get(
                base.rstrip("/") + str(path),
                auth=(str(username), str(password)),
                verify=False,
            )
            last_status = status
            if status is None or status >= 400 or not text:
                continue
            return self._climax_entities(device, base_name, text)
        _LOGGER.debug("Climax %s status page not reachable (HTTP %s)",
                      device.ip, last_status)
        return []

    def _climax_entities(
        self, device: OpenHomeDevice, base_name: str, text: str
    ) -> list[OpenHomeEntity]:
        """Parse a Climax status page into read-only entities."""
        entities: list[OpenHomeEntity] = []
        mode_match = re.search(
            r"\b(heizen|kuehlen|kühlbetrieb|kühlung|kühlen|entfeuchten|"
            r"lüften|lueften|heating|cooling|dehumidif\w*|fan|auto|dry)\b",
            text,
            re.IGNORECASE,
        )
        if mode_match:
            entities.append(OpenHomeEntity(
                key="climate:main",
                entity_type=EntityType.CLIMATE,
                name=base_name,
                device_ip=device.ip,
                family=self.family,
                state=mode_match.group(1).lower(),
                writable=False,
                icon="mdi:air-conditioner",
                attributes={
                    "sub_type": "climax",
                    "read_only": True,
                },
            ))
        temp_match = re.search(
            r"(-?\d{1,3}(?:[.,]\d{1,2})?)\s*°?\s*C\b", text
        )
        if temp_match:
            try:
                temp = float(temp_match.group(1).replace(",", "."))
            except ValueError:  # pragma: no cover - regex guards this
                temp = None
            if temp is not None:
                entities.append(OpenHomeEntity(
                    key="sensor:climax-temperature",
                    entity_type=EntityType.SENSOR,
                    name="Temperature",
                    device_ip=device.ip,
                    family=self.family,
                    state=temp,
                    unit="°C",
                    icon="mdi:thermometer",
                    device_class="temperature",
                    state_class="measurement",
                    attributes={"sub_type": "climax"},
                ))
        if not entities:
            entities.append(OpenHomeEntity(
                key="sensor:climax-status",
                entity_type=EntityType.SENSOR,
                name="Climax status",
                device_ip=device.ip,
                family=self.family,
                state="online",
                icon="mdi:air-conditioner",
                attributes={"sub_type": "climax", "preview": text[:160]},
            ))
        return entities

    # -- commands -------------------------------------------------------------

    async def async_command(
        self, device: OpenHomeDevice, key: str, value: Any
    ) -> None:
        """Write a command (Luxtronik only, and only with configured write
        registers via ``attrs["luxtronik_registers"]``).

        Supported keys (semantic aliases used by the generic HA climate
        platform are accepted as well):
        - ``climate:main`` (alias ``hvac_mode``) — operating mode
          (``off``/``heat``/``dhw``/``cool``/``auto``), needs ``write_mode``
          register.
        - ``number:set_temp`` (alias ``target_temperature``) — target
          temperature in °C, needs ``write_set_temp`` register.

        Raises ``NotImplementedError`` for read-only sub-types or missing
        write-register configuration; other sub-types stay read-only.
        """
        attrs = device.attrs or {}
        subtype = attrs.get("climate_subtype") or self.detect_subtype(device)
        if subtype != "luxtronik":
            raise NotImplementedError(
                f"climate sub-type {subtype!r} is read-only in OpenHome"
            )
        opt = attrs.get("luxtronik_registers") or {}
        port = int(attrs.get("modbus_port") or 502)
        unit = int(attrs.get("modbus_unit") or 1)

        if key in ("climate:main", "hvac_mode"):
            reg = opt.get("write_mode")
            if reg is None:
                raise NotImplementedError(
                    "mode write register not configured "
                    "(attrs luxtronik_registers.write_mode)"
                )
            if value not in _LUX_COMMAND_MODES:
                raise ValueError(f"unknown mode {value!r}")
            values = [_LUX_COMMAND_MODES[value]]
            address = int(reg)
        elif key in ("number:set_temp", "target_temperature"):
            reg = opt.get("write_set_temp")
            if reg is None:
                raise NotImplementedError(
                    "setpoint write register not configured "
                    "(attrs luxtronik_registers.write_set_temp)"
                )
            try:
                temp = float(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"invalid target temperature {value!r}"
                ) from None
            if not 5.0 <= temp <= 60.0:
                raise ValueError("target temperature out of range 5..60 °C")
            values = [int(round(temp * 10))]
            address = int(reg)
        else:
            raise NotImplementedError(f"key {key!r} is not writable")

        reader, writer = await _modbus_connect(device.ip, port)
        try:
            await _modbus_write_registers(
                reader, writer, _next_tid(), unit, address, values
            )
        finally:
            await _close_writer(writer)


#: module-level alias required by the driver registry (drivers/__init__.py)
DRIVER = ClimateDriver





