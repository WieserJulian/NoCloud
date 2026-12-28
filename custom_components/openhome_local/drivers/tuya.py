"""Tuya local protocol driver for OpenHome (TCP port 6668).

Wire protocol (reverse engineered; references: ``jasonacox/tinytuya``,
``rospogrigio/localtuya``/pytuya, ``ct-Open-Source/tuya-convert``, the
``apocaliss92/nodetuya`` protocol spec, ``blackapps38/tuya_local``).
See ``docs/families/tuya.md`` (German) for the device list and limits.

Frame (55AA family, protocol 3.1-3.4, big endian)::

    +--------------+-------+-------+--------+------------------------+---------------------+
    | preheader    | seqno | cmd   | length | payload region         | trailer + suffix    |
    | 00 00 55 AA  | u32   | u32   | u32   | retcode(u32) + body    | 4B/32B + 00 00 AA 55|
    +--------------+-------+-------+--------+------------------------+---------------------+

* ``length`` = len(payload region) + trailer size (8 for CRC32 on <= 3.3,
  36 for HMAC-SHA256 on >= 3.4).
* Received frames carry a 4-byte ``retcode`` (0 = OK) at the start of the
  payload region; sent frames carry retcode 0 as well.
* Protocol 3.5 uses different ``00 00 66 99`` framing with AES-GCM and is
  NOT implemented (TODO).

Crypto per protocol version:

* 3.2/3.3: AES over the JSON body; the 15-byte version header
  ``b"3.3" + 12*0x00`` is prepended as PLAINTEXT for every command except
  those in ``NO_PROTOCOL_HEADER_CMDS``.
* 3.4+: a 3-step session-key handshake (cmds 3/4/5) derives a session key
  (XOR of both nonces, then AES-ECB with the raw local key); the version
  header is encrypted TOGETHER with the body; the frame trailer is
  HMAC-SHA256 keyed with the session key.

Key derivation / cipher are configurable per device via ``device.attrs``:

* ``local_key`` (required): 16-char local key from the Tuya cloud account.
* ``device_id`` / ``tuya_device_id`` / ``gwId``: 16-20 char device id.
* ``tuya_version``: "3.3" (default) or "3.4".
* ``tuya_key_derivation``: "md5" (``md5(device_id + local_key)``, legacy
  firmware) or "raw" (local key used directly). Default derived from
  ``tuya_version``: md5 below 3.4, raw from 3.4 on.
* ``tuya_cipher_mode``: "cbc" (default, PKCS#7, zero IV) or "ecb"
  (the mode used by tinytuya/pytuya on the wire).
* ``tuya_iv``: hex string overriding the CBC IV (default 16 zero bytes).

TODO (limits)
-------------
* Protocol 3.5 (6699/GCM framing) is not supported; frames with the 6699
  preheader raise ``TuyaFrameError``.
* No background heartbeat task; the hub poll reconnects transparently.
* DP value scaling (Tuya "value" DPs often carry a scale point, e.g.
  temperature 23.5 degC encoded as 235) is only applied when the user
  provides ``attrs["dp_scale"] = {dp: 10}``.
* DP types/names/units/options are not fetched from the cloud; provide
  ``attrs["dp_types"]``, ``attrs["dp_names"]``, ``attrs["dp_units"]``,
  ``attrs["dp_options"]``, ``attrs["writable_dps"]`` to enrich entities.
* Zigbee sub-devices (``cid``) are not supported.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac as _hmac
import json
import logging
import os
import re
import struct
import time
import zlib
from typing import Any

from ..models import EntityType, OpenHomeDevice, OpenHomeEntity
from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

# --- protocol constants ----------------------------------------------------

TUYA_TCP_PORT = 6668

PREFIX_55AA_VALUE = 0x000055AA
PREFIX_55AA_BIN = b"\x00\x00\x55\xaa"
SUFFIX_55AA_VALUE = 0x0000AA55
PREFIX_6699_VALUE = 0x00006699  # protocol 3.5 — not supported (TODO)
PREFIX_6699_BIN = b"\x00\x00\x66\x99"

_HEADER_FMT = ">4I"  # preheader, seqno, cmd, length
_HEADER_LEN = struct.calcsize(_HEADER_FMT)  # 16
_MAX_PAYLOAD = 1440  # sanity ceiling (tinytuya uses 1440)

# Command codes (tinytuya/core/command_types.py, mirrored in pytuya).
CMD_SESS_KEY_NEG_START = 0x03
CMD_SESS_KEY_NEG_RESP = 0x04
CMD_SESS_KEY_NEG_FINISH = 0x05
CMD_CONTROL = 0x07
CMD_STATUS = 0x08
CMD_HEARTBEAT = 0x09
CMD_DP_QUERY = 0x0A
CMD_CONTROL_NEW = 0x0D
CMD_DP_QUERY_NEW = 0x10
CMD_UPDATEDPS = 0x12

#: commands that do NOT get the 15-byte version header prepended
NO_PROTOCOL_HEADER_CMDS = frozenset(
    {
        CMD_DP_QUERY,
        CMD_DP_QUERY_NEW,
        CMD_UPDATEDPS,
        CMD_HEARTBEAT,
        CMD_SESS_KEY_NEG_START,
        CMD_SESS_KEY_NEG_RESP,
        CMD_SESS_KEY_NEG_FINISH,
    }
)

_ZERO_IV = b"\x00" * 16
_RETCODE_OK = b"\x00\x00\x00\x00"


# --- errors -----------------------------------------------------------------


class TuyaError(Exception):
    """Base error for Tuya protocol/transport problems."""


class TuyaFrameError(TuyaError):
    """Malformed, truncated or unsupported frame."""


class TuyaDependencyError(TuyaError):
    """A required third-party package is missing."""


# --- crypto helpers (cryptography is imported lazily!) ----------------------


def _crypto():
    """Lazily import the ``cryptography`` package (never at module level)."""
    try:
        from cryptography.hazmat.primitives.ciphers import (  # noqa: PLC0415
            Cipher,
            algorithms,
            modes,
        )

        return Cipher, algorithms, modes
    except ImportError as err:  # pragma: no cover
        raise TuyaDependencyError(
            "The 'cryptography' package is required for the Tuya driver. "
            "Install it with: pip install cryptography "
            "(and add it to manifest.json requirements)."
        ) from err


def pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    """PKCS#7 pad *data* to a multiple of *block*."""
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


def pkcs7_unpad(data: bytes, block: int = 16) -> bytes:
    """Remove PKCS#7 padding; raises ``TuyaError`` on invalid padding."""
    if not data or len(data) % block:
        raise TuyaError("invalid PKCS#7 padded length")
    pad = data[-1]
    if not 1 <= pad <= block or data[-pad:] != bytes([pad]) * pad:
        raise TuyaError("invalid PKCS#7 padding")
    return data[:-pad]


def version_to_float(version: str) -> float:
    """Parse a protocol version string ("3.3", "3.4", "5.0") to float."""
    try:
        return float(str(version).strip())
    except ValueError:
        return 3.3


def default_derivation(version: str) -> str:
    """Default key derivation for *version*: md5 (legacy) or raw (new)."""
    return "md5" if version_to_float(version) < 3.4 else "raw"


def derive_aes_key(device_id: str, local_key: str, derivation: str) -> bytes:
    """Derive the 16-byte AES key material.

    * ``"md5"`` — legacy firmware: ``md5(device_id + local_key)``
      (the derivation used by tuya-convert / early tuya_local tooling).
    * ``"raw"`` — newer firmware: the 16-char ``local_key`` directly.
    """
    if derivation == "md5":
        if not device_id:
            raise TuyaError(
                "md5 key derivation requires the device id "
                "(attrs['device_id'] / 'gwId')"
            )
        return hashlib.md5(
            f"{device_id}{local_key}".encode("utf-8")
        ).digest()
    if derivation == "raw":
        key = local_key.encode("latin-1", errors="replace")
        if len(key) != 16:
            raise TuyaError(
                f"local key must be 16 chars for 'raw' derivation "
                f"(got {len(key)})"
            )
        return key
    raise TuyaError(f"unknown key derivation {derivation!r}")


def aes_crypt(
    key: bytes,
    data: bytes,
    *,
    mode: str = "cbc",
    iv: bytes | None = None,
    decrypt: bool = False,
    pad: bool = True,
) -> bytes:
    """AES-128 encrypt/decrypt in CBC or ECB mode with optional PKCS#7.

    ``pad=False`` disables padding (used for the 16-byte session key
    derivation). Raises ``TuyaError`` on bad padding when decrypting.
    """
    Cipher, algorithms, modes = _crypto()
    if len(key) != 16:
        raise TuyaError(f"AES-128 requires a 16-byte key (got {len(key)})")
    if mode == "cbc":
        cipher_mode = modes.CBC(iv if iv is not None else _ZERO_IV)
    elif mode == "ecb":
        cipher_mode = modes.ECB()
    else:
        raise TuyaError(f"unknown cipher mode {mode!r}")
    cipher = Cipher(algorithms.AES(key), cipher_mode)
    op = cipher.decryptor() if decrypt else cipher.encryptor()
    if pad and not decrypt:
        data = pkcs7_pad(data)
    out = op.update(data)
    if pad and decrypt:
        out += op.finalize()
        out = pkcs7_unpad(out)
    elif not pad:
        # ECB/CBC without padding: block-aligned data only
        if len(data) % 16:
            raise TuyaError("unpadded AES requires block-aligned input")
    return out


# --- framing ----------------------------------------------------------------


def pack_frame(
    cmd: int,
    seq: int,
    payload_region: bytes,
    *,
    hmac_key: bytes | None = None,
) -> bytes:
    """Pack one 55AA frame around *payload_region* (retcode + body).

    With ``hmac_key=None`` the trailer is CRC32 + suffix (protocol <= 3.3);
    with a key it is HMAC-SHA256(key) + suffix (protocol >= 3.4).
    """
    if hmac_key is None:
        length = len(payload_region) + 8
        header = struct.pack(
            _HEADER_FMT, PREFIX_55AA_VALUE, seq, cmd, length
        )
        body = header + payload_region
        crc = zlib.crc32(body) & 0xFFFFFFFF
        return body + struct.pack(">2I", crc, SUFFIX_55AA_VALUE)
    length = len(payload_region) + 36
    header = struct.pack(
        _HEADER_FMT, PREFIX_55AA_VALUE, seq, cmd, length
    )
    body = header + payload_region
    mac = _hmac.new(hmac_key, body, hashlib.sha256).digest()
    return body + mac + struct.pack(">I", SUFFIX_55AA_VALUE)


class TuyaFrame:
    """One parsed 55AA frame (payload region without trailer)."""

    __slots__ = ("cmd", "seq", "payload", "trailer")

    def __init__(self, cmd: int, seq: int, payload: bytes, trailer: bytes):
        self.cmd = cmd
        self.seq = seq
        self.payload = payload
        self.trailer = trailer

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<TuyaFrame cmd=0x{self.cmd:02x} seq={self.seq} "
            f"payload={len(self.payload)}B>"
        )


class FrameParser:
    """Incremental 55AA stream parser with garbage tolerance.

    ``trailer_size`` must match the device family: 8 (CRC32, <= 3.3) or
    36 (HMAC-SHA256, >= 3.4). Frames are returned as :class:`TuyaFrame`;
    trailer verification happens in :meth:`TuyaCodec.unpack`.
    """

    def __init__(self, trailer_size: int = 8):
        if trailer_size not in (8, 36):
            raise TuyaError(f"bad trailer size {trailer_size}")
        self._buf = b""
        self._trailer_size = trailer_size

    def feed(self, data: bytes) -> list[TuyaFrame]:
        """Append received bytes; return all complete frames in *data*."""
        self._buf += data
        frames: list[TuyaFrame] = []
        while True:
            idx = self._buf.find(PREFIX_55AA_BIN)
            idx66 = self._buf.find(PREFIX_6699_BIN)
            if idx66 >= 0 and (idx < 0 or idx66 < idx):
                raise TuyaFrameError(
                    "protocol 3.5 (6699/AES-GCM framing) is not supported"
                )
            if idx < 0:
                # no preheader in sight — keep only a possible partial
                # prefix to avoid unbounded growth
                self._buf = self._buf[-3:] if len(self._buf) > 64 else b""
                return frames
            if idx > 0:
                _LOGGER.debug("Tuya: dropping %d garbage bytes", idx)
                self._buf = self._buf[idx:]
            if len(self._buf) < _HEADER_LEN:
                return frames
            prefix, seq, cmd, length = struct.unpack(
                _HEADER_FMT, self._buf[:_HEADER_LEN]
            )
            if prefix == PREFIX_6699_VALUE:
                raise TuyaFrameError(
                    "protocol 3.5 (6699/AES-GCM framing) is not supported"
                )
            if length < self._trailer_size or length > _MAX_PAYLOAD:
                raise TuyaFrameError(f"implausible frame length {length}")
            total = _HEADER_LEN + length
            if len(self._buf) < total:
                return frames  # wait for more bytes
            region = self._buf[_HEADER_LEN:total]
            frames.append(
                TuyaFrame(
                    cmd,
                    seq,
                    region[: -self._trailer_size],
                    region[-self._trailer_size:],
                )
            )
            self._buf = self._buf[total:]


# --- codec: version headers, payload crypto, frame pack/unpack --------------


def version_header(version: str) -> bytes:
    """15-byte version header ``b"3.3" + 12*0x00`` (tinytuya layout)."""
    return version.strip().encode("latin-1") + b"\x00" * 12


class TuyaCodec:
    """Per-device framing + payload crypto (stateless apart from keys)."""

    def __init__(
        self,
        device_id: str,
        local_key: str,
        version: str = "3.3",
        *,
        derivation: str | None = None,
        cipher_mode: str = "cbc",
        iv: bytes | None = None,
    ):
        self.device_id = device_id
        self.local_key = local_key
        self.version = str(version)
        self.vfloat = version_to_float(self.version)
        self.derivation = derivation or default_derivation(self.version)
        self.cipher_mode = cipher_mode
        self.iv = iv if iv is not None else _ZERO_IV
        self.aes_key = derive_aes_key(device_id, local_key, self.derivation)
        # During the 3.4+ handshake the *raw* local key protects frames;
        # afterwards the negotiated session key takes over (set via
        # ``use_session_key``).
        self.raw_key = local_key.encode("latin-1", errors="replace")
        self.hmac_key: bytes | None = (
            self.raw_key if self.vfloat >= 3.4 else None
        )
        self._negotiated = False

    # -- payload crypto --

    def use_session_key(self, session_key: bytes) -> None:
        """Switch to the negotiated session key (protocol >= 3.4)."""
        if self.vfloat < 3.4:
            raise TuyaError("session keys only exist for protocol >= 3.4")
        self.aes_key = session_key
        self.hmac_key = session_key
        self._negotiated = True

    def encrypt_body(self, cmd: int, plain: bytes) -> bytes:
        """Encrypt a plaintext JSON body for *cmd* (TX path)."""
        if self.vfloat >= 3.4:
            # 3.4+: the version header is encrypted together with the body
            if cmd not in NO_PROTOCOL_HEADER_CMDS:
                plain = version_header(self.version) + plain
            return aes_crypt(
                self.aes_key, plain, mode=self.cipher_mode, iv=self.iv
            )
        # 3.2/3.3: encrypt first, then prepend the plaintext version header
        ct = aes_crypt(self.aes_key, plain, mode=self.cipher_mode, iv=self.iv)
        if cmd not in NO_PROTOCOL_HEADER_CMDS:
            ct = version_header(self.version) + ct
        return ct

    def decrypt_body(self, cmd: int, data: bytes) -> bytes:
        """Decrypt a payload region body (RX path, retcode already gone)."""
        if self.vfloat >= 3.4:
            pt = aes_crypt(
                self.aes_key, data, mode=self.cipher_mode, iv=self.iv,
                decrypt=True,
            )
            vh = version_header(self.version)
            if pt.startswith(vh):
                pt = pt[len(vh):]
            return pt
        vh = version_header(self.version)
        if data.startswith(vh):
            data = data[len(vh):]
        return aes_crypt(
            self.aes_key, data, mode=self.cipher_mode, iv=self.iv,
            decrypt=True,
        )

    # -- frame level --

    def pack(self, cmd: int, seq: int, plain: bytes) -> bytes:
        """Build a full TX frame: retcode(0) + encrypted body + trailer."""
        region = _RETCODE_OK + self.encrypt_body(cmd, plain)
        return pack_frame(cmd, seq, region, hmac_key=self.hmac_key)

    def unpack(self, frame: TuyaFrame) -> Any:
        """Verify + decode a received frame. Returns parsed JSON (dict) or
        raw bytes for non-JSON bodies; ``{}`` for empty ACKs."""
        body = frame.payload
        if len(body) < 4:
            raise TuyaFrameError("frame payload shorter than retcode")
        retcode = struct.unpack(">I", body[:4])[0]
        if retcode != 0:
            raise TuyaError(f"device returned retcode {retcode}")
        data = body[4:]
        # trailer verification (the trailer covers header + payload region)
        if self.hmac_key is not None:
            header = struct.pack(
                _HEADER_FMT, PREFIX_55AA_VALUE, frame.seq, frame.cmd,
                len(frame.payload) + 36,
            )
            expect = _hmac.new(
                self.hmac_key, header + frame.payload, hashlib.sha256
            ).digest()
            if not _hmac.compare_digest(expect, frame.trailer[:32]):
                raise TuyaFrameError("HMAC verification failed")
        else:
            header = struct.pack(
                _HEADER_FMT, PREFIX_55AA_VALUE, frame.seq, frame.cmd,
                len(frame.payload) + 8,
            )
            crc = zlib.crc32(header + frame.payload) & 0xFFFFFFFF
            if crc != struct.unpack(">I", frame.trailer[:4])[0]:
                raise TuyaFrameError("CRC32 verification failed")
        if not data:
            return {}  # empty ACK (heartbeat/control)
        plain = self.decrypt_body(frame.cmd, data)
        if not plain:
            return {}
        try:
            return json.loads(plain.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return plain


# --- payload builders / status parsing ---------------------------------------


def _dumps(obj: dict) -> bytes:
    """Compact JSON (no spaces — devices ignore payloads with spaces)."""
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def build_query_payload(device_id: str, version: str) -> bytes:
    """DP query body: legacy shape for <= 3.3, empty object for 3.4+."""
    if version_to_float(version) >= 3.4:
        return _dumps({})
    return _dumps(
        {"gwId": device_id, "devId": device_id, "uid": "", "t": ""}
    )


def build_control_payload(
    device_id: str, version: str, dps: dict, t: int | None = None
) -> bytes:
    """Set-DPs body. 3.4+ wraps in {"protocol":5,"t":...,"data":{"dps":...}}."""
    t = int(time.time()) if t is None else t
    if version_to_float(version) >= 3.4:
        return _dumps({"protocol": 5, "t": t, "data": {"dps": dps}})
    return _dumps(
        {"devId": device_id, "uid": "", "t": str(t), "dps": dps}
    )


def parse_status(obj: Any) -> dict:
    """Normalize a decoded status/query reply into a ``{dp: value}`` dict.

    Handles ``{"dps": {...}}`` (<= 3.3) and the 3.4+/3.5 wrapper
    ``{"protocol": 5, "data": {"dps": {...}}}``.
    """
    if not isinstance(obj, dict):
        return {}
    dps = obj.get("dps")
    if isinstance(dps, dict):
        return dps
    data = obj.get("data")
    if isinstance(data, dict) and isinstance(data.get("dps"), dict):
        return data["dps"]
    return {}


def derive_session_key(
    local_nonce: bytes, remote_nonce: bytes, local_key: bytes, version: str
) -> bytes:
    """Derive the 16-byte session key for the 3.4+ handshake.

    ``session = AES-ECB(raw_local_key, local_nonce XOR remote_nonce)``
    (no padding). Protocol 3.5 uses a GCM variant instead — TODO.
    """
    if version_to_float(version) >= 3.5:
        raise TuyaError("protocol 3.5 session keys (GCM) are not supported")
    if len(local_nonce) != 16 or len(remote_nonce) != 16:
        raise TuyaError("session nonces must be 16 bytes")
    xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce))
    return aes_crypt(local_key, xored, mode="ecb", pad=False)


async def tcp_open(ip: str, port: int, timeout: float):
    """Thin wrapper around asyncio.open_connection (test seam)."""
    return await asyncio.wait_for(
        asyncio.open_connection(ip, port), timeout=timeout
    )


# --- connection --------------------------------------------------------------

_QUERY_CMDS = {CMD_DP_QUERY, CMD_DP_QUERY_NEW, CMD_STATUS}


class TuyaConnection:
    """Async TCP connection to one Tuya device (port 6668).

    Handles the optional 3.4+ session-key handshake, DP queries and DP
    sets. One connection per device; the driver caches instances.
    """

    def __init__(
        self,
        device: OpenHomeDevice,
        *,
        open_fn=None,
        nonce: bytes | None = None,
        timeout: float = 6.0,
    ):
        attrs = device.attrs or {}
        self.device = device
        self.device_id = str(
            attrs.get("device_id")
            or attrs.get("tuya_device_id")
            or attrs.get("gwId")
            or ""
        )
        self.local_key = str(attrs.get("local_key") or "")
        if not self.local_key:
            raise TuyaError("device has no local_key attr")
        self.version = str(attrs.get("tuya_version") or "3.3")
        derivation = attrs.get("tuya_key_derivation") or None
        cipher_mode = str(attrs.get("tuya_cipher_mode") or "cbc")
        iv = None
        if attrs.get("tuya_iv"):
            try:
                iv = bytes.fromhex(str(attrs["tuya_iv"]))
            except ValueError as err:
                raise TuyaError("attrs['tuya_iv'] is not hex") from err
            if len(iv) != 16:
                raise TuyaError("attrs['tuya_iv'] must be 16 bytes")
        self.codec = TuyaCodec(
            self.device_id,
            self.local_key,
            self.version,
            derivation=derivation,
            cipher_mode=cipher_mode,
            iv=iv,
        )
        self.timeout = timeout
        self._open_fn = open_fn or tcp_open
        self._nonce = nonce  # injectable for tests
        self._seq = 0
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._parser = FrameParser(
            trailer_size=36
            if version_to_float(self.version) >= 3.4
            else 8
        )
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._writer is not None

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        return self._seq

    async def close(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # pragma: no cover - best effort
                pass

    async def _connect(self) -> None:
        if self._writer is not None:
            return
        self._parser = FrameParser(
            trailer_size=36
            if version_to_float(self.version) >= 3.4
            else 8
        )
        self._reader, self._writer = await self._open_fn(
            self.device.ip, TUYA_TCP_PORT, self.timeout
        )
        if version_to_float(self.version) >= 3.4:
            await self._negotiate_session_key()

    async def _negotiate_session_key(self) -> None:
        """3-step session-key handshake (cmds 3/4/5), protocol >= 3.4.

        The handshake itself uses AES-ECB with the RAW local key (tinytuya
        wire behaviour); afterwards the codec switches to the session key.
        """
        local_nonce = self._nonce or os.urandom(16)
        raw = self.codec.raw_key
        # step 1: client -> device, payload = local nonce
        await self._send_raw(
            CMD_SESS_KEY_NEG_START,
            _RETCODE_OK
            + aes_crypt(raw, local_nonce, mode="ecb", pad=False),
            hmac_key=raw,
        )
        # step 2: device -> client: remote_nonce(16) || HMAC(raw, local_nonce)
        resp = await self._read_frame(CMD_SESS_KEY_NEG_RESP, self.timeout)
        assert resp is not None  # _read_frame raises on timeout
        payload = resp.payload[4:]  # strip retcode
        payload = aes_crypt(raw, payload, mode="ecb", decrypt=True, pad=False)
        if len(payload) < 48:
            raise TuyaFrameError("session-key response too short")
        remote_nonce, mac = payload[:16], payload[16:48]
        expect = _hmac.new(raw, local_nonce, hashlib.sha256).digest()
        if not _hmac.compare_digest(expect, mac):
            raise TuyaError("session-key handshake: HMAC mismatch")
        # step 3: client -> device, payload = HMAC(raw, remote_nonce)
        finish = _hmac.new(raw, remote_nonce, hashlib.sha256).digest()
        await self._send_raw(
            CMD_SESS_KEY_NEG_FINISH,
            _RETCODE_OK
            + aes_crypt(raw, finish, mode="ecb", pad=False),
            hmac_key=raw,
        )
        self.codec.use_session_key(
            derive_session_key(local_nonce, remote_nonce, raw, self.version)
        )
        _LOGGER.debug(
            "Tuya %s: session key negotiated (v%s)", self.device.ip,
            self.version,
        )

    async def _send_raw(
        self, cmd: int, payload_region: bytes, *, hmac_key: bytes | None
    ) -> None:
        if self._writer is None:
            raise TuyaError("not connected")
        seq = self._next_seq()
        frame = pack_frame(cmd, seq, payload_region, hmac_key=hmac_key)
        self._writer.write(frame)
        await self._writer.drain()

    async def _send(self, cmd: int, plain: bytes) -> int:
        seq = self._next_seq()
        frame = self.codec.pack(cmd, seq, plain)
        assert self._writer is not None
        self._writer.write(frame)
        await self._writer.drain()
        return seq

    async def _read_frame(
        self, want_cmd: int | None, timeout: float
    ) -> TuyaFrame | None:
        """Read frames until one with *want_cmd* arrives (None = any)."""
        if self._reader is None:
            raise TuyaError("not connected")
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            try:
                data = await asyncio.wait_for(
                    self._reader.read(4096), timeout=remaining
                )
            except asyncio.TimeoutError:
                return None
            if not data:
                raise TuyaError("connection closed by device")
            for frame in self._parser.feed(data):
                if want_cmd is None or frame.cmd == want_cmd:
                    return frame

    async def query_dps(self, timeout: float | None = None) -> dict:
        """Send a DP query and return the ``{dp: value}`` dict."""
        timeout = timeout or self.timeout
        async with self._lock:
            await self._connect()
            vfloat = version_to_float(self.version)
            cmd = CMD_DP_QUERY_NEW if vfloat >= 3.4 else CMD_DP_QUERY
            plain = build_query_payload(self.device_id, self.version)
            await self._send(cmd, plain)
            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TuyaError("DP query timed out")
                frame = await self._read_frame(None, remaining)
                if frame is None:
                    raise TuyaError("DP query timed out")
                decoded = self.codec.unpack(frame)
                dps = parse_status(decoded)
                if dps:
                    return dps
                # empty ACK or heartbeat — keep waiting

    async def set_dps(self, dps: dict, timeout: float | None = None) -> bool:
        """Send a DP set command; True once the device ACKs (or we time
        out waiting for an explicit answer — control ACKs may be empty)."""
        timeout = timeout or self.timeout
        async with self._lock:
            await self._connect()
            vfloat = version_to_float(self.version)
            cmd = CMD_CONTROL_NEW if vfloat >= 3.4 else CMD_CONTROL
            plain = build_control_payload(
                self.device_id, self.version, dps
            )
            await self._send(cmd, plain)
            try:
                frame = await self._read_frame(
                    None, min(timeout, 3.0)
                )
            except TuyaError:
                raise
            if frame is None:
                # no explicit ACK within the grace period; the hub will
                # reflect the new state on the next poll
                _LOGGER.debug(
                    "Tuya %s: no ACK for set %s (assuming success)",
                    self.device.ip, dps,
                )
                return True
            self.codec.unpack(frame)  # verify trailer/retcode
            return True


# --- entity mapping ----------------------------------------------------------

_KEY_RE = re.compile(r"^(switch|number|select):(\d+)$")

# name-substring -> (icon, unit, device_class) heuristics
_NAME_HINTS: list[tuple[str, tuple[str, str, str]]] = [
    ("batter", ("mdi:battery", "%", "battery")),
    ("temp", ("mdi:thermometer", "°C", "temperature")),
    ("humidity", ("mdi:water-percent", "%", "humidity")),
    ("illumin", ("mdi:brightness-5", "lx", "illuminance")),
    ("motion", ("mdi:motion-sensor", "", "")),
    ("occupan", ("mdi:motion-sensor", "", "")),
    ("contact", ("mdi:electric-switch", "", "")),
    ("power", ("mdi:flash", "W", "power")),
    ("energy", ("mdi:lightning-bolt", "kWh", "energy")),
    ("voltage", ("mdi:flash-outline", "V", "voltage")),
    ("current", ("mdi:current-ac", "A", "current")),
    ("switch", ("mdi:toggle-switch", "", "")),
    ("light", ("mdi:lightbulb", "", "")),
    ("valve", ("mdi:valve", "", "")),
]


def _hints_for(name: str) -> tuple[str, str, str]:
    low = name.lower()
    for needle, hints in _NAME_HINTS:
        if needle in low:
            return hints
    return ("mdi:circle-outline", "", "")


def dp_entities(
    device: OpenHomeDevice, dps: dict, label: str | None = None
) -> list[OpenHomeEntity]:
    """Map a ``{dp: value}`` dict to OpenHome entities.

    Mapping (kept minimal on purpose):

    * bool            -> ``switch:<dp>`` (writable)
    * int/float       -> ``sensor:<dp>``; additionally ``number:<dp>``
      (writable) when the DP is known writable (``attrs["writable_dps"]``)
    * enum (options known via ``attrs["dp_options"]``) -> ``select:<dp>``
    * str             -> ``sensor:<dp>`` (read-only)
    * raw/other       -> skipped

    Optional attrs enrich the entities: ``dp_types``, ``dp_names``,
    ``dp_units``, ``dp_options``, ``writable_dps``, ``dp_scale``.
    """
    attrs = device.attrs or {}
    dp_types = {str(k): v for k, v in (attrs.get("dp_types") or {}).items()}
    dp_names = {str(k): v for k, v in (attrs.get("dp_names") or {}).items()}
    dp_units = {str(k): v for k, v in (attrs.get("dp_units") or {}).items()}
    dp_options = {str(k): v for k, v in (attrs.get("dp_options") or {}).items()}
    dp_scale = {str(k): v for k, v in (attrs.get("dp_scale") or {}).items()}
    writable_dps = {str(d) for d in (attrs.get("writable_dps") or [])}
    if label is None:
        label = (
            device.name
            or device.model
            or f"Tuya {device.ip.rsplit('.', 1)[-1]}"
        )
    entities: list[OpenHomeEntity] = []
    for dp_key, value in dps.items():
        dp = str(dp_key)
        if not dp.isdigit():
            continue
        name = dp_names.get(dp, f"{label} DP{dp}")
        unit = dp_units.get(dp, "")
        scale = dp_scale.get(dp)
        shown = value
        if isinstance(scale, (int, float)) and scale and isinstance(
            value, (int, float)
        ) and not isinstance(value, bool):
            shown = value / scale
        icon, hint_unit, device_class = _hints_for(name)
        unit = unit or hint_unit
        common = {
            "device_ip": device.ip,
            "family": device.family or "tuya",
            "unit": unit,
            "device_class": device_class,
        }
        tuya_type = dp_types.get(dp)
        if isinstance(value, bool) or tuya_type == "bool":
            state = bool(value)
            entities.append(
                OpenHomeEntity(
                    key=f"switch:{dp}",
                    entity_type=EntityType.SWITCH,
                    name=name,
                    writable=True,
                    state=state,
                    icon="mdi:toggle-switch",
                    attributes={"dp": int(dp)},
                    **common,
                )
            )
        elif isinstance(value, (int, float)):
            entities.append(
                OpenHomeEntity(
                    key=f"sensor:{dp}",
                    entity_type=EntityType.SENSOR,
                    name=name,
                    state=shown,
                    icon=icon,
                    state_class="measurement",
                    attributes={"dp": int(dp)},
                    **common,
                )
            )
            if dp in writable_dps or tuya_type == "enum":
                entities.append(
                    OpenHomeEntity(
                        key=f"number:{dp}",
                        entity_type=EntityType.NUMBER,
                        name=f"{name} (set)",
                        state=shown,
                        writable=True,
                        icon=icon,
                        attributes={"dp": int(dp)},
                        **common,
                    )
                )
        elif isinstance(value, str):
            options = dp_options.get(dp)
            if options or tuya_type == "enum":
                entities.append(
                    OpenHomeEntity(
                        key=f"select:{dp}",
                        entity_type=EntityType.SELECT,
                        name=name,
                        state=value,
                        writable=True,
                        icon="mdi:form-select",
                        attributes={
                            "dp": int(dp),
                            "options": list(options or []),
                        },
                        **common,
                    )
                )
            else:
                entities.append(
                    OpenHomeEntity(
                        key=f"sensor:{dp}",
                        entity_type=EntityType.SENSOR,
                        name=name,
                        state=value,
                        icon=icon,
                        attributes={"dp": int(dp)},
                        **common,
                    )
                )
        # else: raw/base64 or unknown type -> skip
    return entities


def convert_command(key: str, value: Any) -> tuple[int, Any]:
    """Parse an entity key + user value into ``(dp, tuya_value)``."""
    match = _KEY_RE.match(key)
    if not match:
        raise ValueError(f"not a writable Tuya entity key: {key!r}")
    kind, dp = match.group(1), int(match.group(2))
    if kind == "switch":
        if isinstance(value, str):
            bool_value = value.strip().lower() in ("on", "true", "1", "an")
        else:
            bool_value = bool(value)
        return dp, bool_value
    if kind == "number":
        return dp, float(value)
    # select: pass option strings through; numeric enums go as int
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return dp, int(value.strip())
    return dp, value


# --- driver -------------------------------------------------------------------


class TuyaDriver(BaseDriver):
    """OpenHome driver for Tuya devices with local port 6668."""

    family = "tuya"
    friendly_name = "Tuya (local)"
    local_capable = True

    def __init__(self) -> None:
        self._conns: dict[str, TuyaConnection] = {}

    # -- connection cache --

    def _get_conn(self, device: OpenHomeDevice) -> TuyaConnection | None:
        if not (device.attrs or {}).get("local_key"):
            return None
        conn = self._conns.get(device.ip)
        if conn is None:
            conn = TuyaConnection(device)
            self._conns[device.ip] = conn
        return conn

    async def _drop_conn(self, ip: str) -> None:
        conn = self._conns.pop(ip, None)
        if conn is not None:
            await conn.close()

    # -- BaseDriver contract --

    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """TCP 6668 reachability check (+ optional handshake sniff).

        Never raises: unreachable devices simply return False.
        """
        try:
            reader, writer = await tcp_open(
                device.ip, TUYA_TCP_PORT, timeout=3.0
            )
        except Exception as err:  # noqa: BLE001 - probe must not raise
            _LOGGER.debug("Tuya probe %s failed: %s", device.ip, err)
            return False
        try:
            # optional handshake sniff: some firmware sends an unsolicited
            # first packet right after TCP connect
            try:
                data = await asyncio.wait_for(reader.read(64), timeout=1.0)
                if data:
                    _LOGGER.debug(
                        "Tuya %s: %d unsolicited bytes after connect "
                        "(handshake sniff)",
                        device.ip,
                        len(data),
                    )
            except Exception:  # noqa: BLE001 - sniff is best effort
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        device.attrs.setdefault("tuya_port", TUYA_TCP_PORT)
        device.attrs.setdefault("tuya_version", "3.3")
        if not device.attrs.get("local_key"):
            device.attrs["tuya_key_required"] = True
            _LOGGER.info(
                "Tuya %s: port 6668 open but no local_key in attrs — run "
                "scripts/tuya_key_extract.py (or the HACS 'tuya_local' "
                "key extraction) to obtain it",
                device.ip,
            )
        return True

    async def async_update(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        """Poll DPs; any error degrades to an empty list (never raises)."""
        try:
            conn = self._get_conn(device)
        except TuyaError as err:
            _LOGGER.debug("Tuya %s: %s", device.ip, err)
            return []
        if conn is None:
            return []
        try:
            dps = await conn.query_dps()
        except Exception as err:  # noqa: BLE001 - update must not raise
            _LOGGER.debug("Tuya %s update failed: %s", device.ip, err)
            await self._drop_conn(device.ip)
            return []
        return dp_entities(device, dps)

    async def async_command(
        self, device: OpenHomeDevice, key: str, value: Any
    ) -> None:
        """Dispatch a set command (switch:/number:/select: keys)."""
        dp, tuya_value = convert_command(key, value)
        conn = self._get_conn(device)
        if conn is None:
            raise TuyaError(
                f"Tuya {device.ip}: cannot command — no local_key attr"
            )
        try:
            await conn.set_dps({str(dp): tuya_value})
        except TuyaError:
            await self._drop_conn(device.ip)
            raise

    async def async_close(self, device: OpenHomeDevice) -> None:
        await self._drop_conn(device.ip)


DRIVER = TuyaDriver
