"""Infrastructure family driver (Synology / UniFi / APC UPS / TP-Link / FRITZ!Box).

One driver handles the whole ``infra`` family; the concrete *subtype* is
detected per device from ``device.attrs`` (vendor/model/name), open ports and
an optional explicit override ``attrs["infra_subtype"]``.

Subtypes and protocols (all strictly local, LAN 192.168.1.0/24)
---------------------------------------------------------------
- **synology** (192.168.1.7/.8/.9): Synology DSM WebAPI on ports 5000 (HTTP)
  / 5001 (HTTPS). Login via ``/webapi/auth.cgi`` (``SYNO.API.Auth``), then
  ``/webapi/query.cgi`` with ``SYNO.Core.System`` (info/usage),
  ``SYNO.Core.CPUUsage`` and ``SYNO.Core.Storage`` (volumes). Credentials are
  read from ``attrs["dsm_user"]`` / ``attrs["dsm_pass"]`` — never hardcoded.
- **unifi** (192.168.1.238-.248, note: .243 was never observed): devices only
  expose SSH (dropbear); there is no local web UI. Stats come from a UniFi
  Controller API (``attrs["unifi_token"]``, optional ``attrs["unifi_controller"]``
  and ``attrs["unifi_site"]``). Without a configured controller the driver is
  minimal: TCP probe + model from attrs only.
- **apc** (192.168.1.230): APC UPS network management card. The status page
  (``index.htm`` / ``home.htm`` over HTTP/HTTPS) is scraped with regexes — no
  SNMP dependency, no pip packages. Entities: battery charge %, uptime,
  on-battery binary sensor.
- **tplink** (192.168.1.250/.251/.253, HS100/HS110-era "Web Switch" plugs,
  firmware ~2015): the legacy "Smart Home Plug" LAN protocol on UDP 9999.
  A handshake packet (10 x 0x00, 4-byte little-endian device id, 4 x 0xFF)
  identifies the device; commands are JSON obfuscated with the XOR autokey
  cipher (initial key 0xAB, each emitted byte becomes the next key). The plug
  relay is writable; power sensing (HS110 ``emeter``) only if the firmware
  answers it. Telnet (port 23) is open on .250/.253 but is NOT used.
- **fritzbox** (192.168.1.254, FRITZ!Box 4040): AVM boxware/UPnP. The UPnP
  device description on port 49000 identifies the box; the WAN IP is read
  best-effort from ``/homeoffice/connection.lua`` (may require an authenticated
  boxware session on newer firmware — see docs/families/infra.md).

BL-NET (192.168.1.151, UVR1611-CAN bootloader) is explicitly NOT handled by
this driver — it stays with the existing ``ta_blnet`` integration (doc note
only, see ``docs/families/infra.md``).

Third-party packages
--------------------
``aiohttp`` is imported lazily inside the HTTP helpers (it ships with Home
Assistant core). UDP/TCP use the stdlib only (``socket``/``asyncio``), so this
module imports fine in a plain Python environment and the offline unit tests
need no network access.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import ssl
import struct
from typing import Any

from ..models import EntityType, OpenHomeDevice, OpenHomeEntity
from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

# --- subtype ids -------------------------------------------------------------
SUB_SYNOLOGY = "synology"
SUB_UNIFI = "unifi"
SUB_APC = "apc"
SUB_TPLINK = "tplink"
SUB_FRITZBOX = "fritzbox"
#: BL-NET / UVR1611 devices are handled by the existing ``ta_blnet``
#: integration; the infra driver rejects them explicitly.
SUB_BLNET = "blnet"

VALID_SUBTYPES = frozenset(
    {SUB_SYNOLOGY, SUB_UNIFI, SUB_APC, SUB_TPLINK, SUB_FRITZBOX, SUB_BLNET}
)

#: Vendor/model keywords used for heuristic subtype detection (lowercase).
_SUBTYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    SUB_SYNOLOGY: ("synology", "diskstation"),
    SUB_UNIFI: ("unifi", "ubiquiti"),
    SUB_APC: ("apc", "american power"),
    SUB_TPLINK: ("tp-link", "tplink", "tp link"),
    SUB_FRITZBOX: ("fritz", "avm "),
    SUB_BLNET: ("bl-net", "blnet", "uvr1611", "technische alternative"),
}

# --- network tuning ----------------------------------------------------------
HTTP_TIMEOUT: float = 6.0
TCP_TIMEOUT: float = 2.0
UDP_TIMEOUT: float = 2.0

UNIFI_PROBE_PORTS: tuple[int, ...] = (22, 443, 8443)
TPLINK_UDP_PORT: int = 9999

# --- entity keys (stable per device) -----------------------------------------
KEY_CPU = "sensor:cpu_load"
KEY_MEMORY = "sensor:memory"
KEY_VOLUME_USED = "sensor:volume_used"
KEY_UPTIME = "sensor:uptime"
KEY_SYSTEM_HEALTHY = "binary_sensor:system_healthy"
KEY_STATUS = "binary_sensor:status"
KEY_BATTERY = "sensor:battery_charge"
KEY_ON_BATTERY = "binary_sensor:on_battery"
KEY_PLUG = "switch:plug"
KEY_POWER = "sensor:power"
KEY_WAN_IP = "sensor:wan_ip"
KEY_INTERNET_ONLINE = "binary_sensor:internet_online"


# ===========================================================================
# pure helpers (no I/O — unit-tested offline)
# ===========================================================================
def seconds_to_days(seconds: float | int | None) -> float | None:
    """Convert seconds to days rounded to one decimal."""
    if seconds is None:
        return None
    try:
        return round(float(seconds) / 86400.0, 1)
    except (TypeError, ValueError):
        return None


def detect_subtype(device: OpenHomeDevice) -> str | None:
    """Return the infra subtype id for *device*, or None if unknown.

    Priority: explicit ``attrs["infra_subtype"]`` override, then vendor /
    model / name keywords, then open-port hints.
    """
    attrs = device.attrs or {}

    override = str(attrs.get("infra_subtype") or "").strip().lower()
    if override in VALID_SUBTYPES:
        return override

    haystack = " ".join(
        (
            str(attrs.get("vendor") or ""),
            str(device.model or ""),
            str(device.name or ""),
            str(attrs.get("model") or ""),
        )
    ).lower()
    for subtype, keywords in _SUBTYPE_KEYWORDS.items():
        if any(kw in haystack for kw in keywords):
            return subtype

    ports = set(device.ports or [])
    if ports & {5000, 5001}:
        return SUB_SYNOLOGY
    if 49000 in ports or 49443 in ports:
        return SUB_FRITZBOX
    if TPLINK_UDP_PORT in ports:
        return SUB_TPLINK
    return None


def _as_float(value: Any) -> float | None:
    """Coerce *value* to float if it is a plain number, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


# --- Synology DSM -----------------------------------------------------------
def _dsm_data(payload: Any) -> dict:
    """Return the ``data`` dict of a DSM WebAPI JSON payload ({} on error)."""
    if not isinstance(payload, dict):
        return {}
    if payload.get("success") is False:
        return {}
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def dsm_auth_error(payload: Any) -> bool:
    """True if a DSM payload signals an invalid/missing session (codes 105/400-403)."""
    if not isinstance(payload, dict) or payload.get("success") is not False:
        return False
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code in (105, 106, 400, 401, 402, 403)


def parse_dsm_uptime(payload: Any) -> float | None:
    """Extract uptime (seconds) from ``SYNO.Core.System`` info payload."""
    uptime = _as_float(_dsm_data(payload).get("uptime"))
    return uptime


def parse_dsm_version(payload: Any) -> str | None:
    """Extract the DSM version string (tolerant across DSM releases)."""
    data = _dsm_data(payload)
    for key in ("version_string", "version"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def parse_dsm_cpu(payloads: list[Any]) -> float | None:
    """Extract CPU load in % from one or more metric payloads.

    Tolerant across DSM versions: tries well-known keys first, then any
    ``cpu*usage/total`` style numeric key.
    """
    for payload in payloads:
        data = _dsm_data(payload)
        for key in ("cpu_usage", "cpu_total", "total_usage", "cpu_1min_avg"):
            value = _as_float(data.get(key))
            if value is not None and 0.0 <= value <= 100.0:
                return value
        for key, value in data.items():
            num = _as_float(value)
            if (
                num is not None
                and 0.0 <= num <= 100.0
                and "cpu" in str(key).lower()
                and any(w in str(key).lower() for w in ("usage", "total", "percent"))
            ):
                return num
    return None


def parse_dsm_memory(payloads: list[Any]) -> float | None:
    """Extract memory usage in % from one or more metric payloads."""
    for payload in payloads:
        data = _dsm_data(payload)
        for key in ("real_usage", "mem_usage", "memory_usage"):
            value = _as_float(data.get(key))
            if value is not None and 0.0 <= value <= 100.0:
                return value
        total = _as_float(data.get("real_total"))
        free = _as_float(data.get("real_free"))
        if total and free is not None and total > 0:
            return round((total - free) / total * 100.0, 1)
        for key, value in data.items():
            num = _as_float(value)
            if (
                num is not None
                and 0.0 <= num <= 100.0
                and "mem" in str(key).lower()
                and "usage" in str(key).lower()
            ):
                return num
    return None


def parse_dsm_volumes(payload: Any) -> list[float]:
    """Extract per-volume used % from a ``SYNO.Core.Storage`` list payload.

    Handles ``total_size``/``used_size`` as well as ``totalSize``/``usedSize``
    and total/free variants. Returns an empty list if nothing is parseable.
    """
    data = _dsm_data(payload)
    volumes = data.get("volumes")
    if not isinstance(volumes, list):
        volumes = data.get("units") if isinstance(data.get("units"), list) else []

    percents: list[float] = []
    for vol in volumes:
        if not isinstance(vol, dict):
            continue
        total = used = free = None
        for key, value in vol.items():
            num = _as_float(value)
            if num is None:
                continue
            lkey = str(key).lower()
            if total is None and ("total" in lkey and "size" in lkey or lkey in ("size", "capacity", "totalsize")):
                total = num
            elif "used" in lkey:
                used = num
            elif free is None and ("free" in lkey or "available" in lkey):
                free = num
        if used is None and total is not None and free is not None:
            used = total - free
        if total and used is not None and total > 0:
            percents.append(round(used / total * 100.0, 1))
    return percents


# --- APC UPS ----------------------------------------------------------------
_APC_BATTERY_PATTERNS = (
    re.compile(r"battery\s*charge[^0-9]{0,24}(\d{1,3})", re.IGNORECASE),
    re.compile(r"battery\s*level[^0-9]{0,24}(\d{1,3})", re.IGNORECASE),
    re.compile(r"(\d{1,3})\s*%\s*[^0-9a-zA-Z]{0,8}battery", re.IGNORECASE),
)
_APC_ON_BATTERY_PATTERNS = (
    re.compile(r"on\s*battery", re.IGNORECASE),
    re.compile(r"onbattery\s*[:=]\s*['\"]?true", re.IGNORECASE),
)
_APC_ON_POWER_PATTERNS = (
    re.compile(r"on\s*power", re.IGNORECASE),
    re.compile(r"online\s*:\s*true", re.IGNORECASE),
)
_APC_UPTIME_DHS_PATTERNS = re.compile(
    r"uptime[^0-9]{0,16}(\d+)\s*d[^0-9]{0,8}(\d+)\s*h[^0-9]{0,8}(\d+)", re.IGNORECASE
)
_APC_UPTIME_HMS_PATTERNS = re.compile(
    r"uptime[^0-9]{0,16}(\d+):(\d{1,2}):(\d{1,2})", re.IGNORECASE
)
_APC_UPTIME_RAW_PATTERNS = re.compile(r"uptime[^0-9]{0,16}(\d+)", re.IGNORECASE)
_APC_STATUS_PATTERNS = re.compile(
    r"(?:status|state)\s*[:=]\s*['\"]?([A-Za-z][A-Za-z /-]{2,40})", re.IGNORECASE
)


def parse_uptime_seconds(text: str) -> float | None:
    """Parse an uptime mention from free text.

    Supports ``Nd Nh Nm``, ``H:MM:SS`` and a bare seconds value following the
    word "uptime". Returns None when nothing matches.
    """
    match = _APC_UPTIME_DHS_PATTERNS.search(text)
    if match:
        days, hours, minutes = (int(g) for g in match.groups())
        return float(days * 86400 + hours * 3600 + minutes * 60)
    match = _APC_UPTIME_HMS_PATTERNS.search(text)
    if match:
        hours, minutes, seconds = (int(g) for g in match.groups())
        return float(hours * 3600 + minutes * 60 + seconds)
    match = _APC_UPTIME_RAW_PATTERNS.search(text)
    if match:
        return float(match.group(1))
    return None


def parse_apc_status(html: str) -> dict[str, Any]:
    """Scrape battery charge, on-battery state, uptime and status from an APC
    UPS network management card status page.

    Returns a dict with keys ``battery`` (float % or None),
    ``on_battery`` (bool or None), ``uptime`` (seconds or None) and
    ``status`` (str or None). Never raises.
    """
    result: dict[str, Any] = {
        "battery": None,
        "on_battery": None,
        "uptime": None,
        "status": None,
    }
    if not html:
        return result

    for pattern in _APC_BATTERY_PATTERNS:
        match = pattern.search(html)
        if match:
            value = int(match.group(1))
            if 0 <= value <= 100:
                result["battery"] = float(value)
                break

    for pattern in _APC_ON_BATTERY_PATTERNS:
        if pattern.search(html):
            result["on_battery"] = True
            break
    if result["on_battery"] is None:
        for pattern in _APC_ON_POWER_PATTERNS:
            if pattern.search(html):
                result["on_battery"] = False
                break

    result["uptime"] = parse_uptime_seconds(html)

    match = _APC_STATUS_PATTERNS.search(html)
    if match:
        result["status"] = match.group(1).strip()
    return result


# --- UniFi ------------------------------------------------------------------
def _normalize_mac(value: Any) -> str:
    """Lowercase MAC without separators for comparisons."""
    return re.sub(r"[^0-9a-f]", "", str(value or "").lower())


def parse_unifi_devices(payload: Any) -> list[dict[str, Any]]:
    """Normalize a UniFi controller device list payload.

    Accepts ``{"data": [...]}``, ``{"devices": [...]}`` or a bare list and
    returns one dict per device with keys ``mac``, ``name``, ``model``,
    ``ip``, ``online`` (bool or None) and ``uptime`` (seconds or None).
    """
    items: Any = payload
    if isinstance(payload, dict):
        items = payload.get("data")
        if not isinstance(items, list):
            items = payload.get("devices")
    if not isinstance(items, list):
        return []

    devices: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        state = item.get("state")
        online: bool | None
        if isinstance(state, bool):
            online = state
        elif isinstance(state, (int, float)):
            online = bool(state)
        elif isinstance(state, str):
            online = state.strip().lower() in ("online", "active", "up", "connected")
        else:
            online = None
        devices.append(
            {
                "mac": _normalize_mac(item.get("mac")),
                "name": str(item.get("name") or item.get("device_name") or ""),
                "model": str(item.get("model") or ""),
                "ip": str(item.get("ip") or ""),
                "online": online,
                "uptime": _as_float(item.get("uptime")),
            }
        )
    return devices


def find_unifi_device(
    devices: list[dict[str, Any]], target: OpenHomeDevice
) -> dict[str, Any] | None:
    """Match *target* against a parsed UniFi device list by MAC, IP or name."""
    target_mac = _normalize_mac(target.mac)
    target_name = (target.name or "").strip().lower()
    for entry in devices:
        if target_mac and entry.get("mac") == target_mac:
            return entry
        if entry.get("ip") == target.ip:
            return entry
        if target_name and entry.get("name", "").lower() == target_name:
            return entry
    return None


# --- TP-Link (legacy Kasa "Smart Home Plug" protocol, UDP 9999) --------------
XOR_INIT_KEY: int = 0xAB


def xor_autokey(data: bytes) -> bytes:
    """Encrypt with the XOR autokey cipher used by TP-Link Smart Home devices.

    The key starts at 0xAB; each *emitted* (cipher) byte becomes the key for
    the next plaintext byte: ``out[i] = data[i] ^ out[i-1]``. The inverse is
    :func:`xor_autokey_decrypt` (the two transforms are not identical).
    """
    key = XOR_INIT_KEY
    out = bytearray()
    for byte in data:
        key ^= byte
        out.append(key)
    return bytes(out)


def xor_autokey_decrypt(data: bytes) -> bytes:
    """Decrypt a TP-Link Smart Home reply (inverse of :func:`xor_autokey`).

    Decryption feeds back the *received* cipher byte: ``out[i] = data[i] ^
    data[i-1]`` with the initial key 0xAB.
    """
    key = XOR_INIT_KEY
    out = bytearray()
    for byte in data:
        out.append(key ^ byte)
        key = byte
    return bytes(out)


def build_tplink_handshake(device_id: int = 0) -> bytes:
    """Build the handshake packet: 10 x 0x00 + device id (LE, 4 bytes) + 4 x 0xFF."""
    return b"\x00" * 10 + struct.pack("<I", device_id & 0xFFFFFFFF) + b"\xff" * 4


def parse_tplink_handshake(data: bytes) -> int | None:
    """Extract the little-endian device id from a handshake reply.

    The reply starts with 10 zero bytes followed by the 4-byte device id;
    shorter or malformed replies yield None.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 14:
        return None
    if any(data[:10]):
        return None
    return int(struct.unpack_from("<I", bytes(data), 10)[0])


def build_tplink_command(payload: dict[str, Any]) -> bytes:
    """Encode a JSON command with the XOR autokey cipher (UDP mode: no length
    prefix)."""
    return xor_autokey(json.dumps(payload, separators=(",", ":")).encode("utf-8"))


def parse_tplink_response(data: bytes) -> dict[str, Any] | None:
    """Decode a TP-Link UDP reply (XOR autokey + JSON).

    Tolerates an optional 4-byte big-endian length prefix some firmware adds.
    Returns None for garbage.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    candidates = [bytes(data)]
    if len(data) > 4:
        declared = struct.unpack_from(">I", bytes(data), 0)[0]
        if declared == len(data) - 4:
            candidates.append(bytes(data[4:]))
    for candidate in candidates:
        try:
            decoded = json.loads(
                xor_autokey_decrypt(candidate).decode("utf-8", errors="strict")
            )
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(decoded, dict):
            return decoded
    return None


def parse_tplink_device_id(value: Any) -> int:
    """Normalize ``attrs["tplink_device_id"]`` (int or hex string) to an int."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value & 0xFFFFFFFF
    if isinstance(value, str):
        text = value.strip().replace(":", "").replace(" ", "")
        try:
            return int(text, 16) & 0xFFFFFFFF
        except ValueError:
            pass
    return 0


def parse_tplink_sysinfo(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Extract ``system.get_sysinfo`` fields (relay_state, model, alias,
    on_time, device id) from a decoded response."""
    result: dict[str, Any] = {}
    if not isinstance(payload, dict):
        return result
    sysinfo = payload.get("system")
    if isinstance(sysinfo, dict):
        info = sysinfo.get("get_sysinfo")
        if isinstance(info, dict):
            result = dict(info)
    return result


def parse_tplink_emeter(payload: dict[str, Any] | None) -> float | None:
    """Extract current power draw in watts from an ``emeter.get_realtime``
    response; None if the device has no energy meter (HS100) or errored."""
    if not isinstance(payload, dict):
        return None
    emeter = payload.get("emeter")
    if not isinstance(emeter, dict):
        return None
    realtime = emeter.get("get_realtime")
    if not isinstance(realtime, dict):
        return None
    if "err_code" in realtime and realtime.get("err_code"):
        return None
    power_mw = _as_float(realtime.get("power_mw"))
    if power_mw is None:
        return None
    return round(power_mw / 1000.0, 1)


# --- FRITZ!Box ---------------------------------------------------------------
_FRITZ_WAN_IP_PATTERNS = (
    re.compile(
        r"ExternalIPAddress[\"']?\s*[:=]\s*[\"']?(\d{1,3}(?:\.\d{1,3}){3})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:wan|external)[\s_]?ip[^0-9]{0,8}(\d{1,3}(?:\.\d{1,3}){3})",
        re.IGNORECASE,
    ),
)
_FRITZ_MODEL_PATTERNS = re.compile(r"<modelName>\s*([^<]+?)\s*</modelName>")
_IPV4_OCTET = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _valid_ipv4(text: str) -> bool:
    if not _IPV4_OCTET.match(text):
        return False
    return all(0 <= int(part) <= 255 for part in text.split("."))


def parse_fritz_wan_ip(text: str) -> str | None:
    """Extract the WAN IP from boxware ``connection.lua`` output (or any text
    containing an ``ExternalIPAddress`` field). None if absent/invalid."""
    if not text:
        return None
    for pattern in _FRITZ_WAN_IP_PATTERNS:
        match = pattern.search(text)
        if match and _valid_ipv4(match.group(1)):
            return match.group(1)
    return None


def parse_fritz_model(xml: str) -> str | None:
    """Extract ``modelName`` from a UPnP root device description XML."""
    if not xml:
        return None
    match = _FRITZ_MODEL_PATTERNS.search(xml)
    if match:
        return match.group(1).strip()
    return None


# ===========================================================================
# network helpers (stdlib + lazy aiohttp)
# ===========================================================================
def _import_aiohttp():
    """Lazy aiohttp import so the module stays importable without HA."""
    try:
        import aiohttp  # noqa: PLC0415

        return aiohttp
    except ImportError:  # pragma: no cover - aiohttp ships with HA core
        _LOGGER.error("aiohttp is not available; HTTP infra devices are skipped")
        return None


def _unverified_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def http_request(
    url: str,
    *,
    method: str = "GET",
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    auth: tuple[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> tuple[int, str] | None:
    """Perform an HTTP(S) request, return ``(status, text)`` or None on error.

    Never raises. Uses an unverified TLS context (LAN devices with self-signed
    certificates).
    """
    aiohttp = _import_aiohttp()
    if aiohttp is None:
        return None
    try:
        ssl_ctx = _unverified_ssl_context()
        client_auth = aiohttp.BasicAuth(*auth) if auth else None
        timeout_obj = aiohttp.ClientTimeout(total=timeout)
        connector = aiohttp.TCPConnector(ssl=ssl_ctx)
        async with aiohttp.ClientSession(
            timeout=timeout_obj, connector=connector
        ) as session:
            async with session.request(
                method,
                url,
                params=params,
                data=data,
                headers=headers,
                auth=client_auth,
                ssl=ssl_ctx,
            ) as resp:
                text = await resp.text(errors="replace")
                return resp.status, text
    except Exception as err:  # noqa: BLE001 - probe/update must never raise
        _LOGGER.debug("HTTP %s %s failed: %s", method, url, err)
        return None


async def http_get_json(url: str, **kwargs: Any) -> dict[str, Any] | None:
    """GET *url* and parse the body as JSON; None on any failure."""
    result = await http_request(url, **kwargs)
    if result is None:
        return None
    _status, text = result
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def tcp_reachable(ip: str, port: int, timeout: float = TCP_TIMEOUT) -> bool:
    """True if a TCP connection to *ip*:*port* can be established."""
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port), timeout
        )
    except (OSError, asyncio.TimeoutError, ValueError):
        return False
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:  # noqa: BLE001 - best effort
        pass
    return True


def _udp_exchange_sync(
    ip: str, port: int, payloads: list[bytes], timeout: float
) -> bytes | None:
    """Blocking UDP exchange: send each payload in order, return the first
    reply received (stdlib socket, short timeouts)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        for payload in payloads:
            try:
                sock.sendto(payload, (ip, port))
            except OSError:
                return None
            try:
                data, _addr = sock.recvfrom(65535)
                return data
            except (socket.timeout, TimeoutError, OSError):
                continue
        return None
    finally:
        sock.close()


async def udp_exchange(
    ip: str,
    port: int,
    payloads: list[bytes],
    timeout: float = UDP_TIMEOUT,
) -> bytes | None:
    """Async wrapper around :func:`_udp_exchange_sync` (runs in a thread)."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_udp_exchange_sync, ip, port, payloads, timeout),
            timeout + 1.0,
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("UDP exchange with %s:%s failed: %s", ip, port, err)
        return None


# ===========================================================================
# driver
# ===========================================================================
class InfraDriver(BaseDriver):
    """Driver for the ``infra`` family (see module docstring)."""

    family: str = "infra"
    friendly_name: str = "Infrastruktur (Synology/UniFi/APC/TP-Link/FRITZ!Box)"
    local_capable: bool = True

    def __init__(self) -> None:
        #: cached DSM session ids per IP
        self._dsm_sid: dict[str, str] = {}
        #: cached TP-Link device ids per IP
        self._tplink_ids: dict[str, int] = {}

    # -- contract -----------------------------------------------------------
    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """Detect and confirm the infra subtype. Never raises."""
        try:
            return await self._probe(device)
        except Exception as err:  # noqa: BLE001 - hard rule: probe never raises
            _LOGGER.debug("infra probe error for %s: %s", device.ip, err)
            return False

    async def _probe(self, device: OpenHomeDevice) -> bool:
        subtype = detect_subtype(device)
        if subtype is None:
            _LOGGER.debug("infra: %s not recognized as an infra device", device.ip)
            return False
        if subtype == SUB_BLNET:
            device.attrs["openhome_note"] = (
                "BL-NET/Geraet wird von der bestehenden ta_blnet-Integration "
                "verwaltet — kein OpenHome-Driver (siehe docs/families/infra.md)."
            )
            return False
        if subtype == SUB_SYNOLOGY:
            return await self._probe_synology(device)
        if subtype == SUB_UNIFI:
            return await self._probe_unifi(device)
        if subtype == SUB_APC:
            return await self._probe_apc(device)
        if subtype == SUB_TPLINK:
            return await self._probe_tplink(device)
        if subtype == SUB_FRITZBOX:
            return await self._probe_fritzbox(device)
        return False

    async def async_update(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        """Poll the device; return its entities. Errors yield an empty list."""
        try:
            subtype = detect_subtype(device)
            if subtype is None or subtype == SUB_BLNET:
                return []
            if subtype == SUB_SYNOLOGY:
                return await self._update_synology(device)
            if subtype == SUB_UNIFI:
                return await self._update_unifi(device)
            if subtype == SUB_APC:
                return await self._update_apc(device)
            if subtype == SUB_TPLINK:
                return await self._update_tplink(device)
            if subtype == SUB_FRITZBOX:
                return await self._update_fritzbox(device)
        except Exception as err:  # noqa: BLE001 - hard rule: update never raises
            _LOGGER.debug("infra update error for %s: %s", device.ip, err)
        return []

    async def async_command(
        self, device: OpenHomeDevice, key: str, value: Any
    ) -> None:
        """Write commands. Only the TP-Link plug switch is writable."""
        if detect_subtype(device) != SUB_TPLINK:
            raise NotImplementedError(
                f"infra/{detect_subtype(device) or 'unknown'} is read-only"
            )
        if key != KEY_PLUG:
            raise KeyError(f"unknown infra entity key: {key}")
        state = 1 if value else 0
        ok = await self._tplink_send(
            device, {"system": {"set_relay_state": {"state": state}}}
        )
        if not ok:
            raise RuntimeError(f"TP-Link plug {device.ip} did not answer")

    async def async_close(self, device: OpenHomeDevice) -> None:
        self._dsm_sid.pop(device.ip, None)
        self._tplink_ids.pop(device.ip, None)

    # -- entity factory ------------------------------------------------------
    @staticmethod
    def _entity(
        device: OpenHomeDevice,
        key: str,
        entity_type: EntityType,
        name: str,
        state: Any = None,
        unit: str = "",
        icon: str = "",
        device_class: str = "",
        state_class: str = "",
        writable: bool = False,
        attributes: dict[str, Any] | None = None,
        available: bool = True,
    ) -> OpenHomeEntity:
        return OpenHomeEntity(
            key=key,
            entity_type=entity_type,
            name=name,
            device_ip=device.ip,
            family=InfraDriver.family,
            state=state,
            unit=unit,
            icon=icon,
            device_class=device_class,
            state_class=state_class,
            writable=writable,
            attributes=attributes or {},
            available=available,
        )

    # -- Synology DSM --------------------------------------------------------
    @staticmethod
    def _synology_bases(device: OpenHomeDevice) -> list[str]:
        explicit = str((device.attrs or {}).get("dsm_base") or "").rstrip("/")
        bases = [explicit] if explicit else []
        bases.append(f"http://{device.ip}:5000")
        bases.append(f"https://{device.ip}:5001")
        return bases

    @staticmethod
    def _synology_credentials(device: OpenHomeDevice) -> tuple[str, str] | None:
        attrs = device.attrs or {}
        user = str(attrs.get("dsm_user") or attrs.get("username") or "")
        password = str(attrs.get("dsm_pass") or attrs.get("password") or "")
        if user and password:
            return user, password
        return None

    async def _probe_synology(self, device: OpenHomeDevice) -> bool:
        """Confirm DSM by the WebAPI marker (JSON with a ``success`` key)."""
        params = {"api": "SYNO.API.Info", "version": "1", "method": "query"}
        for base in self._synology_bases(device):
            result = await http_request(
                f"{base}/webapi/query.cgi", params=params, timeout=4.0
            )
            if result is None:
                continue
            _status, text = result
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            if isinstance(payload, dict) and "success" in payload:
                device.attrs["dsm_base"] = base
                device.online = True
                return True
        return False

    async def _dsm_login(self, device: OpenHomeDevice, base: str) -> str | None:
        creds = self._synology_credentials(device)
        if creds is None:
            return None
        user, password = creds
        params = {
            "api": "SYNO.API.Auth",
            "version": "1",
            "method": "login",
            "account": user,
            "passwd": password,
            "format": "sid",
        }
        result = await http_request(
            f"{base}/webapi/auth.cgi", method="POST", data=params, timeout=5.0
        )
        if result is None:
            return None
        _status, text = result
        try:
            payload = json.loads(text)
        except ValueError:
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        sid = data.get("id") if isinstance(data, dict) else None
        if not sid and isinstance(data, dict):
            sid = data.get("sid")
        return str(sid) if sid else None

    async def _dsm_query(
        self, device: OpenHomeDevice, base: str, sid: str, api: str, method: str
    ) -> dict[str, Any] | None:
        params = {"api": api, "version": "1", "method": method, "_sid": sid}
        headers = {"Cookie": f"sid={sid}"}
        return await http_get_json(
            f"{base}/webapi/query.cgi", params=params, headers=headers, timeout=5.0
        )

    async def _update_synology(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        creds = self._synology_credentials(device)
        if creds is None:
            _LOGGER.debug(
                "synology %s: no dsm_user/dsm_pass in attrs — skipping metrics",
                device.ip,
            )
            return []

        base = device.attrs.get("dsm_base") or self._synology_bases(device)[0]
        sid = self._dsm_sid.get(device.ip)
        if not sid:
            for candidate in self._synology_bases(device):
                sid = await self._dsm_login(device, candidate)
                if sid:
                    base = candidate
                    self._dsm_sid[device.ip] = sid
                    break
            if not sid:
                return []

        async def collect() -> list[OpenHomeEntity]:
            info, cpu_usage, mem_payload, storage = await asyncio.gather(
                self._dsm_query(device, base, sid, "SYNO.Core.System", "info"),
                self._dsm_query(device, base, sid, "SYNO.Core.CPUUsage", "get"),
                self._dsm_query(device, base, sid, "SYNO.Core.System", "usage"),
                self._dsm_query(device, base, sid, "SYNO.Core.Storage", "list"),
            )
            if dsm_auth_error(info) or dsm_auth_error(storage):
                raise _DsmSessionExpired()

            entities: list[OpenHomeEntity] = []
            version = parse_dsm_version(info)
            if version:
                device.attrs["dsm_version"] = version

            cpu = parse_dsm_cpu([cpu_usage, mem_payload])
            if cpu is not None:
                entities.append(
                    self._entity(
                        device,
                        KEY_CPU,
                        EntityType.SENSOR,
                        "CPU-Auslastung",
                        state=round(cpu, 1),
                        unit="%",
                        icon="mdi:cpu-64-bit",
                        state_class="measurement",
                    )
                )

            memory = parse_dsm_memory([mem_payload, cpu_usage])
            if memory is not None:
                entities.append(
                    self._entity(
                        device,
                        KEY_MEMORY,
                        EntityType.SENSOR,
                        "Speichernutzung",
                        state=round(memory, 1),
                        unit="%",
                        icon="mdi:memory",
                        state_class="measurement",
                    )
                )

            volumes = parse_dsm_volumes(storage)
            if volumes:
                entities.append(
                    self._entity(
                        device,
                        KEY_VOLUME_USED,
                        EntityType.SENSOR,
                        "Volumenbelegung",
                        state=max(volumes),
                        unit="%",
                        icon="mdi:harddisk",
                        state_class="measurement",
                        attributes={"volumes": volumes},
                    )
                )

            uptime = parse_dsm_uptime(info)
            uptime_days = seconds_to_days(uptime)
            if uptime_days is not None:
                entities.append(
                    self._entity(
                        device,
                        KEY_UPTIME,
                        EntityType.SENSOR,
                        "Laufzeit",
                        state=uptime_days,
                        unit="d",
                        icon="mdi:clock-outline",
                        state_class="measurement",
                    )
                )

            # system_healthy: True while every known metric stays below its
            # threshold; omitted when nothing could be read at all.
            checks: list[tuple[float, float]] = []
            if cpu is not None:
                checks.append((cpu, 90.0))
            if memory is not None:
                checks.append((memory, 95.0))
            checks.extend((value, 95.0) for value in volumes)
            if checks:
                healthy = all(value < threshold for value, threshold in checks)
                entities.append(
                    self._entity(
                        device,
                        KEY_SYSTEM_HEALTHY,
                        EntityType.BINARY_SENSOR,
                        "System OK",
                        state=healthy,
                        icon="mdi:heart-pulse",
                        attributes={"dsm_version": version} if version else {},
                    )
                )
            return entities

        try:
            return await collect()
        except _DsmSessionExpired:
            self._dsm_sid.pop(device.ip, None)
            sid = await self._dsm_login(device, base)
            if not sid:
                return []
            self._dsm_sid[device.ip] = sid
            try:
                return await collect()
            except Exception:  # noqa: BLE001
                return []

    # -- UniFi ---------------------------------------------------------------
    async def _probe_unifi(self, device: OpenHomeDevice) -> bool:
        open_ports: list[int] = []
        for port in UNIFI_PROBE_PORTS:
            if await tcp_reachable(device.ip, port):
                open_ports.append(port)
        if not open_ports:
            return False
        device.attrs["unifi_open_ports"] = open_ports
        device.online = True
        return True

    @staticmethod
    def _unifi_endpoints(device: OpenHomeDevice) -> list[str]:
        attrs = device.attrs or {}
        controller = str(attrs.get("unifi_controller") or device.ip).rstrip("/")
        site = str(attrs.get("unifi_site") or "default")
        return [
            f"https://{controller}/proxy/network/v2/api/site/{site}/devices",
            f"https://{controller}/v2/api/site/{site}/devices",
        ]

    async def _update_unifi(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        attrs = device.attrs or {}
        token = str(attrs.get("unifi_token") or "")
        if token:
            headers = {"X-Unifi-Token": token, "Accept": "application/json"}
            for url in self._unifi_endpoints(device):
                payload = await http_get_json(url, headers=headers, timeout=6.0)
                if payload is None:
                    continue
                devices = parse_unifi_devices(payload)
                entry = find_unifi_device(devices, device)
                if entry is None:
                    continue
                entities: list[OpenHomeEntity] = []
                if entry.get("name") and not device.name:
                    device.name = entry["name"]
                if entry.get("model") and not device.model:
                    device.model = entry["model"]
                if entry.get("online") is not None:
                    entities.append(
                        self._entity(
                            device,
                            KEY_STATUS,
                            EntityType.BINARY_SENSOR,
                            "Status",
                            state=entry["online"],
                            icon="mdi:access-point",
                            device_class="connectivity",
                        )
                    )
                uptime_days = seconds_to_days(entry.get("uptime"))
                if uptime_days is not None:
                    entities.append(
                        self._entity(
                            device,
                            KEY_UPTIME,
                            EntityType.SENSOR,
                            "Laufzeit",
                            state=uptime_days,
                            unit="d",
                            icon="mdi:clock-outline",
                            state_class="measurement",
                        )
                    )
                if entities:
                    return entities

        # Minimal mode: no controller stats available — TCP probe only.
        reachable = False
        for port in UNIFI_PROBE_PORTS:
            if await tcp_reachable(device.ip, port):
                reachable = True
                break
        device.online = reachable
        if not reachable:
            return []
        return [
            self._entity(
                device,
                KEY_STATUS,
                EntityType.BINARY_SENSOR,
                "Status",
                state=True,
                icon="mdi:access-point",
                device_class="connectivity",
                attributes={"mode": "probe-only"},
            )
        ]

    # -- APC UPS -------------------------------------------------------------
    @staticmethod
    def _apc_urls(device: OpenHomeDevice) -> list[str]:
        ip = device.ip
        return [
            f"http://{ip}/index.htm",
            f"http://{ip}/home.htm",
            f"https://{ip}/index.htm",
            f"https://{ip}/home.htm",
        ]

    async def _probe_apc(self, device: OpenHomeDevice) -> bool:
        for url in self._apc_urls(device):
            result = await http_request(url, timeout=4.0)
            if result is None:
                continue
            status, text = result
            if status == 200 and text.strip():
                device.attrs["apc_url"] = url
                device.online = True
                return True
        # Fall back to a plain TCP check (card reachable but UI not scrapable).
        for port in (80, 443):
            if await tcp_reachable(device.ip, port):
                device.attrs["apc_http"] = False
                device.online = True
                return True
        return False

    async def _update_apc(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        url = (device.attrs or {}).get("apc_url")
        urls = [url] if url else self._apc_urls(device)
        scraped: dict[str, Any] = {}
        for candidate in urls:
            result = await http_request(candidate, timeout=5.0)
            if result is None:
                continue
            status, text = result
            if status != 200 or not text.strip():
                continue
            parsed = parse_apc_status(text)
            if any(
                parsed[key] is not None
                for key in ("battery", "on_battery", "uptime")
            ):
                scraped = parsed
                device.attrs["apc_url"] = candidate
                break

        if not scraped:
            return []

        entities: list[OpenHomeEntity] = []
        if scraped.get("battery") is not None:
            entities.append(
                self._entity(
                    device,
                    KEY_BATTERY,
                    EntityType.SENSOR,
                    "Batterieladung",
                    state=scraped["battery"],
                    unit="%",
                    icon="mdi:battery",
                    state_class="measurement",
                )
            )
        uptime_days = seconds_to_days(scraped.get("uptime"))
        if uptime_days is not None:
            entities.append(
                self._entity(
                    device,
                    KEY_UPTIME,
                    EntityType.SENSOR,
                    "Laufzeit",
                    state=uptime_days,
                    unit="d",
                    icon="mdi:clock-outline",
                    state_class="measurement",
                )
            )
        if scraped.get("on_battery") is not None:
            entities.append(
                self._entity(
                    device,
                    KEY_ON_BATTERY,
                    EntityType.BINARY_SENSOR,
                    "Akkubetrieb",
                    state=scraped["on_battery"],
                    icon="mdi:battery-alert",
                    device_class="problem",
                    attributes={"status": scraped.get("status")}
                    if scraped.get("status")
                    else {},
                )
            )
        return entities

    # -- TP-Link plugs -------------------------------------------------------
    async def _tplink_device_id(self, device: OpenHomeDevice) -> int:
        cached = self._tplink_ids.get(device.ip)
        if cached is not None:
            return cached
        attrs = device.attrs or {}
        device_id = parse_tplink_device_id(attrs.get("tplink_device_id"))
        if device_id:
            self._tplink_ids[device.ip] = device_id
        return device_id

    async def _tplink_send(
        self, device: OpenHomeDevice, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Send one XOR-encoded JSON command over UDP 9999, return decoded JSON."""
        data = await udp_exchange(
            device.ip, TPLINK_UDP_PORT, [build_tplink_command(payload)]
        )
        return parse_tplink_response(data) if data else None

    async def _tplink_sysinfo(
        self, device: OpenHomeDevice, with_handshake: bool = False
    ) -> dict[str, Any]:
        """Query ``system.get_sysinfo``; optionally run the handshake first."""
        device_id = await self._tplink_device_id(device)
        payloads = [build_tplink_command({"system": {"get_sysinfo": {}}})]
        if with_handshake:
            payloads.insert(0, build_tplink_handshake(device_id))
        data = await udp_exchange(device.ip, TPLINK_UDP_PORT, payloads)
        if not data:
            return {}
        # A handshake reply is not JSON — detect and remember the device id.
        handshake_id = parse_tplink_handshake(data)
        if handshake_id is not None and handshake_id > 0:
            self._tplink_ids[device.ip] = handshake_id
            device.attrs["tplink_device_id"] = handshake_id
            data = await udp_exchange(
                device.ip,
                TPLINK_UDP_PORT,
                [build_tplink_command({"system": {"get_sysinfo": {}}})],
            )
            if not data:
                return {}
        return parse_tplink_sysinfo(parse_tplink_response(data))

    async def _probe_tplink(self, device: OpenHomeDevice) -> bool:
        sysinfo = await self._tplink_sysinfo(device)
        if not sysinfo:
            # Some firmware only answers the binary handshake first.
            sysinfo = await self._tplink_sysinfo(device, with_handshake=True)
        if not sysinfo:
            return False
        device.online = True
        if sysinfo.get("model") and not device.model:
            device.model = str(sysinfo["model"])
        if sysinfo.get("alias") and not device.name:
            device.name = str(sysinfo["alias"])
        device_id = sysinfo.get("deviceId")
        if device_id:
            self._tplink_ids[device.ip] = parse_tplink_device_id(device_id)
            device.attrs["tplink_device_id"] = self._tplink_ids[device.ip]
        return True

    async def _update_tplink(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        sysinfo = await self._tplink_sysinfo(device)
        if not sysinfo:
            sysinfo = await self._tplink_sysinfo(device, with_handshake=True)
        if not sysinfo:
            return []

        entities: list[OpenHomeEntity] = []
        attributes: dict[str, Any] = {}
        if sysinfo.get("model"):
            attributes["model"] = str(sysinfo["model"])
        if sysinfo.get("alias"):
            attributes["alias"] = str(sysinfo["alias"])
        fw = sysinfo.get("fw_version") or sysinfo.get("fwVersion") or sysinfo.get("swVer")
        if fw:
            attributes["firmware"] = str(fw)

        relay = sysinfo.get("relay_state")
        if relay is not None:
            entities.append(
                self._entity(
                    device,
                    KEY_PLUG,
                    EntityType.SWITCH,
                    "Steckdose",
                    state=bool(relay),
                    icon="mdi:power-socket-de",
                    writable=True,
                    attributes=attributes,
                )
            )
            on_time = _as_float(sysinfo.get("on_time"))
            if on_time is not None:
                attributes["on_time_s"] = on_time

        # Energy metering exists only on HS110-style firmware; ignore errors.
        emeter = await self._tplink_send(device, {"emeter": {"get_realtime": {}}})
        power = parse_tplink_emeter(emeter)
        if power is not None:
            entities.append(
                self._entity(
                    device,
                    KEY_POWER,
                    EntityType.SENSOR,
                    "Verbrauch",
                    state=power,
                    unit="W",
                    icon="mdi:flash",
                    state_class="measurement",
                )
            )
        return entities

    # -- FRITZ!Box -----------------------------------------------------------
    async def _probe_fritzbox(self, device: OpenHomeDevice) -> bool:
        reachable = await tcp_reachable(device.ip, 49000) or await tcp_reachable(
            device.ip, 80
        )
        if not reachable:
            return False
        device.online = True
        result = await http_request(
            f"http://{device.ip}:49000/rootDevice.xml", timeout=4.0
        )
        if result is not None:
            _status, text = result
            model = parse_fritz_model(text)
            if model and not device.model:
                device.model = model
        return True

    @staticmethod
    def _fritz_credentials(device: OpenHomeDevice) -> tuple[str, str] | None:
        attrs = device.attrs or {}
        user = str(attrs.get("fritz_user") or "")
        password = str(attrs.get("fritz_pass") or "")
        if user and password:
            return user, password
        return None

    async def _update_fritzbox(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        wan_ip: str | None = None
        lua_url = f"http://{device.ip}/homeoffice/connection.lua"
        result = await http_request(lua_url, timeout=5.0)
        if result is not None:
            _status, text = result
            wan_ip = parse_fritz_wan_ip(text)
        if wan_ip is None:
            creds = self._fritz_credentials(device)
            if creds is not None:
                result = await http_request(
                    lua_url, auth=creds, timeout=5.0
                )
                if result is not None:
                    wan_ip = parse_fritz_wan_ip(result[1])

        reachable = await tcp_reachable(device.ip, 80) or await tcp_reachable(
            device.ip, 49000
        )
        device.online = reachable

        entities: list[OpenHomeEntity] = []
        if wan_ip is not None:
            entities.append(
                self._entity(
                    device,
                    KEY_WAN_IP,
                    EntityType.SENSOR,
                    "WAN-IP",
                    state=wan_ip,
                    icon="mdi:web",
                )
            )
        online: bool
        if wan_ip is not None:
            online = _valid_ipv4(wan_ip) and wan_ip != "0.0.0.0"
        else:
            # boxware blocked unauthenticated access — fall back to plain
            # reachability of the box (documented limitation).
            online = reachable
        entities.append(
            self._entity(
                device,
                KEY_INTERNET_ONLINE,
                EntityType.BINARY_SENSOR,
                "Internet online",
                state=online,
                icon="mdi:web-check",
                device_class="connectivity",
                attributes={}
                if wan_ip is not None
                else {"info": "wan_ip_nicht_verfuegbar"},
            )
        )
        return entities


class _DsmSessionExpired(Exception):
    """Internal signal: the cached DSM session id was rejected."""


DRIVER = InfraDriver