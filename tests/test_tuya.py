"""Offline unit tests for the OpenHome Tuya driver + key-extraction script.

Everything here is synthetic: a small device-side protocol emulator
(:class:`FakeTuyaDevice`) speaks the real 55AA wire protocol over in-memory
fake streams, so no network access and no real devices are involved.

Async tests are plain ``async def`` functions — ``tests/conftest.py`` runs
them via ``asyncio.run`` (no pytest-asyncio needed). ``cryptography`` is
available in the test env; crypto tests degrade gracefully via
``importorskip``.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import struct
import zlib
from pathlib import Path

import pytest

from custom_components.openhome_local.drivers import tuya as tv
from custom_components.openhome_local.models import EntityType, OpenHomeDevice

ROOT = Path(__file__).resolve().parents[1]  # .../openhome
SCRIPT_PATH = ROOT / "scripts" / "tuya_key_extract.py"

# Fixed synthetic credentials — NOT real secrets (16-char fixtures only).
DEVICE_ID = "abcdefghijklmno"
LOCAL_KEY = "0123456789abcdef"
CLIENT_NONCE = b"clientnonce00000"  # 16 bytes
REMOTE_NONCE = b"remotenonce00000"  # 16 bytes

FORBIDDEN_TOP_LEVEL = {"homeassistant", "cryptography"}


# --- script module loading (stdlib-only, offline) -----------------------------


def _load_script():
    spec = importlib.util.spec_from_file_location("tuya_key_extract", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def script():
    return _load_script()


@pytest.fixture(scope="module")
def script_src() -> str:
    return SCRIPT_PATH.read_text(encoding="utf-8")


# --- device-side protocol emulator --------------------------------------------


class FakeTuyaDevice:
    """Emulates one Tuya device's side of the 55AA protocol (in memory).

    ``feed()`` consumes bytes the client "sent"; responses land in ``outbox``
    which the fake stream reader hands back. Supports protocol 3.3 (CRC32
    trailer, md5-derived AES key, plaintext version header) and 3.4 (HMAC
    trailer, session-key negotiation cmds 3/4/5, encrypted version header).
    """

    def __init__(self, version: str = "3.3", dps: dict | None = None,
                 *, remote_nonce: bytes = REMOTE_NONCE,
                 device_id: str = DEVICE_ID, local_key: str = LOCAL_KEY):
        self.device_id = device_id
        self.local_key = local_key
        self.raw = local_key.encode("latin-1")
        self.version = version
        self.vf = tv.version_to_float(version)
        self.aes_key = tv.derive_aes_key(
            device_id, local_key, tv.default_derivation(version)
        )
        self.dps = dict(dps or {})
        self.remote_nonce = remote_nonce
        self.session_key: bytes | None = None
        self.client_nonce: bytes | None = None
        self.last_set: dict | None = None
        self.outbox = bytearray()
        self._parser = tv.FrameParser(
            trailer_size=36 if self.vf >= 3.4 else 8
        )
        self._seq = 0

    # -- stream plumbing --

    def feed(self, data: bytes) -> None:
        for frame in self._parser.feed(data):
            self._handle(frame)

    def _frame_hmac_key(self) -> bytes | None:
        """Trailer key for frames we send (None => CRC32 on <= 3.3)."""
        if self.vf >= 3.4:
            return self.session_key or self.raw
        return None

    def _reply(self, cmd: int, payload_region: bytes,
               *, hmac_key: bytes | None = "default") -> None:
        if hmac_key == "default":
            hmac_key = self._frame_hmac_key()
        self._seq += 1
        self.outbox.extend(
            tv.pack_frame(cmd, self._seq, payload_region, hmac_key=hmac_key)
        )

    # -- request handling --

    def _handle(self, frame: tv.TuyaFrame) -> None:
        region = frame.payload
        assert region[:4] == b"\x00\x00\x00\x00", "client retcode != 0"
        body = region[4:]
        cmd = frame.cmd
        if cmd == tv.CMD_SESS_KEY_NEG_START:
            self._neg_start(body)
        elif cmd == tv.CMD_SESS_KEY_NEG_FINISH:
            self._neg_finish(body)
        elif cmd in (tv.CMD_DP_QUERY, tv.CMD_DP_QUERY_NEW):
            self._send_status()
        elif cmd in (tv.CMD_CONTROL, tv.CMD_CONTROL_NEW):
            self._handle_control(cmd, body)
        else:
            pytest.fail(f"unexpected cmd 0x{cmd:02x} from client")

    def _neg_start(self, body: bytes) -> None:
        # payload: local nonce, AES-ECB with the RAW key, no padding
        self.client_nonce = tv.aes_crypt(
            self.raw, body, mode="ecb", decrypt=True, pad=False
        )
        mac = hmac.new(self.raw, self.client_nonce, hashlib.sha256).digest()
        ct = tv.aes_crypt(
            self.raw, self.remote_nonce + mac, mode="ecb", pad=False
        )
        self._reply(
            tv.CMD_SESS_KEY_NEG_RESP, tv._RETCODE_OK + ct, hmac_key=self.raw
        )

    def _neg_finish(self, body: bytes) -> None:
        finish = tv.aes_crypt(
            self.raw, body, mode="ecb", decrypt=True, pad=False
        )
        expect = hmac.new(self.raw, self.remote_nonce, hashlib.sha256).digest()
        assert finish == expect, "client sent wrong finish HMAC"
        assert self.client_nonce is not None
        self.session_key = tv.derive_session_key(
            self.client_nonce, self.remote_nonce, self.raw, self.version
        )
        # (no reply — the client does not wait for one after cmd 5)

    def _handle_control(self, cmd: int, body: bytes) -> None:
        if self.vf >= 3.4:
            pt = tv.aes_crypt(
                self.session_key, body, mode="cbc", decrypt=True
            )
            vh = tv.version_header(self.version)
            if pt.startswith(vh):
                pt = pt[len(vh):]
            obj = json.loads(pt.decode("utf-8"))
            dps = (obj.get("data") or {}).get("dps")
        else:
            vh = tv.version_header(self.version)
            if body.startswith(vh):
                body = body[len(vh):]
            obj = json.loads(
                tv.aes_crypt(
                    self.aes_key, body, mode="cbc", decrypt=True
                ).decode("utf-8")
            )
            dps = obj.get("dps")
        assert isinstance(dps, dict), "control payload has no dps"
        self.last_set = dps
        self.dps.update(dps)  # emulate the state change
        self._reply(cmd, tv._RETCODE_OK)  # empty ACK

    def _send_status(self) -> None:
        payload = tv._dumps({"dps": self.dps})
        if self.vf >= 3.4:
            ct = tv.aes_crypt(
                self.session_key,
                tv.version_header(self.version) + payload,
                mode="cbc",
            )
            self._reply(tv.CMD_STATUS, tv._RETCODE_OK + ct)
        else:
            ct = tv.aes_crypt(self.aes_key, payload, mode="cbc")
            self._reply(
                tv.CMD_STATUS,
                tv._RETCODE_OK + tv.version_header(self.version) + ct,
            )


class _FakeReader:
    def __init__(self, device: FakeTuyaDevice):
        self._device = device

    async def read(self, n: int = -1) -> bytes:
        if not self._device.outbox:
            return b""  # EOF
        data = bytes(self._device.outbox)
        self._device.outbox.clear()
        return data[:n] if 0 < n < len(data) else data


class _FakeWriter:
    def __init__(self, device: FakeTuyaDevice):
        self._device = device
        self.closed = False

    def write(self, data: bytes) -> None:
        self._device.feed(data)  # device reacts synchronously

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


def make_fake_open(device: FakeTuyaDevice | None):
    """Build an ``open_fn``/``tcp_open`` replacement bound to *device*."""

    async def fake_open(ip: str, port: int, timeout: float):
        if device is None or port != tv.TUYA_TCP_PORT:
            raise OSError(f"connection refused ({ip}:{port})")
        return _FakeReader(device), _FakeWriter(device)

    return fake_open


class _DeadReader:
    async def read(self, n: int = -1) -> bytes:
        return b""  # immediate EOF


class _DeadWriter:
    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


def _device(attrs: dict | None = None, ip: str = "192.168.1.226",
            **kwargs) -> OpenHomeDevice:
    base = {
        "device_id": DEVICE_ID,
        "local_key": LOCAL_KEY,
    }
    base.update(attrs or {})
    return OpenHomeDevice(
        ip=ip, mac="aa:bb:cc:dd:ee:ff", family="tuya",
        model="Smart Plug (TS0601)", name="Testgeraet", **kwargs,
        attrs=base,
    )


# --- module contract -----------------------------------------------------------


def test_no_forbidden_top_level_imports():
    """No top-level homeassistant/cryptography imports (lazy only)."""
    import ast

    src = Path(tv.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in FORBIDDEN_TOP_LEVEL
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            assert root not in FORBIDDEN_TOP_LEVEL


def test_driver_metadata():
    from custom_components.openhome_local.drivers.base import BaseDriver

    # The registry expects a *class* at ``DRIVER`` and instantiates it itself.
    assert tv.DRIVER is tv.TuyaDriver
    assert isinstance(tv.DRIVER, type)
    assert issubclass(tv.DRIVER, BaseDriver)
    assert tv.DRIVER.family == "tuya"
    assert tv.DRIVER.local_capable is True
    assert tv.DRIVER.friendly_name


def test_driver_registered_in_registry():
    from custom_components.openhome_local.drivers import get_driver

    inst = get_driver("tuya")
    assert isinstance(inst, tv.TuyaDriver)
    assert inst is get_driver("tuya")  # singleton cache


def test_crypto_lazy_dependency_error(monkeypatch):
    """``cryptography`` is imported lazily with a pip-install hint."""
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.split(".")[0] == "cryptography":
            raise ImportError("no cryptography here")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(tv.TuyaDependencyError) as excinfo:
        tv._crypto()
    assert "pip install cryptography" in str(excinfo.value)

# --- version / key derivation helpers ------------------------------------------


def test_version_to_float():
    assert tv.version_to_float("3.3") == 3.3
    assert tv.version_to_float("3.4") == 3.4
    assert tv.version_to_float(" 3.5 ") == 3.5
    assert tv.version_to_float("5.0") == 5.0
    assert tv.version_to_float("garbage") == 3.3  # safe fallback


def test_default_derivation_mapping():
    assert tv.default_derivation("3.2") == "md5"
    assert tv.default_derivation("3.3") == "md5"
    assert tv.default_derivation("3.4") == "raw"
    assert tv.default_derivation("3.5") == "raw"


def test_derive_aes_key_md5():
    got = tv.derive_aes_key(DEVICE_ID, LOCAL_KEY, "md5")
    assert got == hashlib.md5(
        f"{DEVICE_ID}{LOCAL_KEY}".encode("utf-8")
    ).digest()
    assert len(got) == 16


def test_derive_aes_key_raw():
    assert tv.derive_aes_key(DEVICE_ID, LOCAL_KEY, "raw") == LOCAL_KEY.encode()


def test_derive_aes_key_errors():
    with pytest.raises(tv.TuyaError):
        tv.derive_aes_key("", LOCAL_KEY, "md5")  # md5 needs the device id
    with pytest.raises(tv.TuyaError):
        tv.derive_aes_key(DEVICE_ID, "short", "raw")  # raw needs 16 chars
    with pytest.raises(tv.TuyaError):
        tv.derive_aes_key(DEVICE_ID, LOCAL_KEY, "bogus")


def test_pkcs7_roundtrip():
    for length in (0, 1, 15, 16, 17, 47):
        data = bytes((i * 7) % 256 for i in range(length))
        padded = tv.pkcs7_pad(data)
        assert len(padded) % 16 == 0
        assert tv.pkcs7_unpad(padded) == data


def test_pkcs7_empty_and_full_block():
    assert tv.pkcs7_pad(b"", 16) == b"\x10" * 16
    assert tv.pkcs7_unpad(b"\x10" * 16) == b""


def test_pkcs7_invalid_padding():
    with pytest.raises(tv.TuyaError):
        tv.pkcs7_unpad(b"", 16)
    with pytest.raises(tv.TuyaError):
        tv.pkcs7_unpad(b"\x00" * 16, 16)  # pad byte 0 is invalid
    with pytest.raises(tv.TuyaError):
        tv.pkcs7_unpad(b"more-than-one-block\x02\x03", 16)


# --- AES crypto ------------------------------------------------------------------


def test_aes_cbc_roundtrip():
    pytest.importorskip("cryptography")
    key = LOCAL_KEY.encode()
    data = b"hello tuya world!!"  # 18 bytes -> needs padding
    ct = tv.aes_crypt(key, data, mode="cbc")
    assert len(ct) % 16 == 0 and ct != data
    assert tv.aes_crypt(key, ct, mode="cbc", decrypt=True) == data


def test_aes_cbc_default_zero_iv():
    pytest.importorskip("cryptography")
    key = LOCAL_KEY.encode()
    data = b"same data, same iv"
    assert tv.aes_crypt(key, data) == tv.aes_crypt(
        key, data, iv=b"\x00" * 16
    )


def test_aes_ecb_roundtrip():
    pytest.importorskip("cryptography")
    key = LOCAL_KEY.encode()
    data = b"0123456789abcdef"  # exactly one block
    ct = tv.aes_crypt(key, data, mode="ecb")
    assert tv.aes_crypt(key, ct, mode="ecb", decrypt=True) == data
    # ECB is deterministic: same plaintext block -> same ciphertext block
    assert tv.aes_crypt(key, data, mode="ecb") == ct


def test_aes_unpadded_must_be_block_aligned():
    pytest.importorskip("cryptography")
    key = LOCAL_KEY.encode()
    ct = tv.aes_crypt(key, b"0123456789abcdef", mode="ecb", pad=False)
    assert len(ct) == 16
    assert tv.aes_crypt(
        key, ct, mode="ecb", decrypt=True, pad=False
    ) == b"0123456789abcdef"
    with pytest.raises(tv.TuyaError):
        tv.aes_crypt(key, b"not-16-bytes!!", mode="ecb", pad=False)


def test_aes_crypt_errors():
    pytest.importorskip("cryptography")
    with pytest.raises(tv.TuyaError):
        tv.aes_crypt(b"short", b"data")  # not a 16-byte key
    with pytest.raises(tv.TuyaError):
        tv.aes_crypt(LOCAL_KEY.encode(), b"data", mode="gcm")


# --- framing ---------------------------------------------------------------------


def test_pack_frame_crc32_layout():
    region = b"\x00\x00\x00\x00abc"
    frame = tv.pack_frame(0x08, 42, region)  # hmac_key=None -> CRC32
    prefix, seq, cmd, length = struct.unpack(">4I", frame[:16])
    assert prefix == 0x000055AA
    assert seq == 42 and cmd == 0x08
    assert length == len(region) + 8
    assert len(frame) == 16 + length
    # trailer: CRC32 over header+payload, then the 00 00 AA 55 suffix
    body = frame[: 16 + len(region)]
    crc = struct.unpack(">I", frame[16 + len(region): 16 + len(region) + 4])[0]
    assert crc == zlib.crc32(body) & 0xFFFFFFFF
    assert struct.unpack(">I", frame[-4:])[0] == 0x0000AA55


def test_pack_frame_hmac_layout():
    region = b"\x00\x00\x00\x00abc"
    key = LOCAL_KEY.encode()
    frame = tv.pack_frame(0x08, 7, region, hmac_key=key)
    prefix, seq, cmd, length = struct.unpack(">4I", frame[:16])
    assert prefix == 0x000055AA and seq == 7 and cmd == 0x08
    assert length == len(region) + 36
    assert len(frame) == 16 + length
    body = frame[: 16 + len(region)]
    mac = frame[16 + len(region): 16 + len(region) + 32]
    assert mac == hmac.new(key, body, hashlib.sha256).digest()
    assert struct.unpack(">I", frame[-4:])[0] == 0x0000AA55


def test_frame_parser_roundtrip():
    region = tv._RETCODE_OK + b"hello"
    frame = tv.pack_frame(0x0A, 1, region)
    frames = tv.FrameParser(8).feed(frame)
    assert len(frames) == 1
    assert frames[0].cmd == 0x0A and frames[0].seq == 1
    assert frames[0].payload == region
    assert len(frames[0].trailer) == 8


def test_frame_parser_multiple_frames_one_chunk():
    f1 = tv.pack_frame(0x08, 1, tv._RETCODE_OK + b"aa")
    f2 = tv.pack_frame(0x09, 2, tv._RETCODE_OK)
    frames = tv.FrameParser(8).feed(f1 + f2)
    assert [f.cmd for f in frames] == [0x08, 0x09]


def test_frame_parser_partial_feed():
    frame = tv.pack_frame(0x08, 1, tv._RETCODE_OK + b"payload-data")
    parser = tv.FrameParser(8)
    assert parser.feed(frame[:10]) == []  # header not even complete
    assert parser.feed(frame[10:18]) == []  # wait for the rest
    frames = parser.feed(frame[18:])
    assert len(frames) == 1


def test_frame_parser_drops_garbage():
    frame = tv.pack_frame(0x08, 1, tv._RETCODE_OK + b"x")
    frames = tv.FrameParser(8).feed(b"\x01\x02\x03garbage" + frame)
    assert len(frames) == 1
    assert frames[0].payload == tv._RETCODE_OK + b"x"


def test_frame_parser_6699_raises():
    with pytest.raises(tv.TuyaFrameError):
        tv.FrameParser(8).feed(b"\x00\x00\x66\x99" + b"\x00" * 32)


def test_frame_parser_6699_before_55aa_raises():
    frame = tv.pack_frame(0x08, 1, tv._RETCODE_OK)
    with pytest.raises(tv.TuyaFrameError):
        tv.FrameParser(8).feed(b"\x00\x00\x66\x99junk" + frame)


def test_frame_parser_bad_trailer_size():
    with pytest.raises(tv.TuyaError):
        tv.FrameParser(12)


def test_frame_parser_implausible_length():
    # header claims length 4 (< trailer size 8) -> reject
    header = struct.pack(">4I", 0x000055AA, 1, 0x08, 4)
    with pytest.raises(tv.TuyaFrameError):
        tv.FrameParser(8).feed(header + b"\x00" * 8)


# --- codec ------------------------------------------------------------------------


def test_codec_33_control_roundtrip():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.3")
    plain = b'{"devId":"x","t":"1","dps":{"1":true}}'
    raw = codec.pack(tv.CMD_CONTROL, 5, plain)
    frames = tv.FrameParser(8).feed(raw)
    assert len(frames) == 1
    frame = frames[0]
    # payload region = retcode + PLAINTEXT version header + ciphertext
    assert frame.payload[:4] == b"\x00\x00\x00\x00"
    assert frame.payload[4:19] == b"3.3" + b"\x00" * 12
    assert codec.unpack(frame) == json.loads(plain)


def test_codec_33_query_has_no_version_header():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.3")
    raw = codec.pack(tv.CMD_DP_QUERY, 1, b"{}")
    frame = tv.FrameParser(8).feed(raw)[0]
    body = frame.payload[4:]
    vh = tv.version_header("3.3")
    assert not body.startswith(vh)
    assert len(body) == 16  # encrypted "{}" is exactly one padded block


def test_codec_34_header_is_encrypted_and_hmac():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.4")
    assert codec.derivation == "raw"  # default for >= 3.4
    plain = b'{"protocol":5,"t":100,"data":{"dps":{"1":true}}}'
    raw = codec.pack(tv.CMD_CONTROL_NEW, 1, plain)
    frame = tv.FrameParser(36).feed(raw)[0]
    body = frame.payload[4:]
    # version header must be INSIDE the ciphertext on 3.4
    assert not body.startswith(tv.version_header("3.4"))
    assert len(frame.trailer) == 36
    assert codec.unpack(frame) == json.loads(plain)


def test_codec_33_crc_tamper_detected():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.3")
    raw = bytearray(codec.pack(tv.CMD_CONTROL, 1, b'{"dps":{"1":true}}'))
    raw[20] ^= 0xFF  # flip a ciphertext byte
    frame = tv.FrameParser(8).feed(bytes(raw))[0]
    with pytest.raises(tv.TuyaFrameError):
        codec.unpack(frame)


def test_codec_34_hmac_tamper_detected():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.4")
    raw = bytearray(codec.pack(tv.CMD_CONTROL_NEW, 1, b'{"data":{"dps":{}}}'))
    raw[20] ^= 0xFF
    frame = tv.FrameParser(36).feed(bytes(raw))[0]
    with pytest.raises(tv.TuyaFrameError):
        codec.unpack(frame)


def test_codec_retcode_error():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.3")
    region = struct.pack(">I", 1000) + b""  # retcode != 0
    frame = tv.FrameParser(8).feed(tv.pack_frame(0x08, 1, region))[0]
    with pytest.raises(tv.TuyaError):
        codec.unpack(frame)


def test_codec_empty_ack_returns_dict():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.3")
    frame = tv.FrameParser(8).feed(
        tv.pack_frame(0x08, 1, tv._RETCODE_OK)
    )[0]
    assert codec.unpack(frame) == {}


def test_codec_short_payload_raises():
    pytest.importorskip("cryptography")
    codec = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.3")
    frame = tv.TuyaFrame(0x08, 1, b"\x00\x00", b"\x00" * 8)
    with pytest.raises(tv.TuyaFrameError):
        codec.unpack(frame)


def test_codec_use_session_key_only_34_plus():
    codec33 = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.3")
    with pytest.raises(tv.TuyaError):
        codec33.use_session_key(b"k" * 16)
    codec34 = tv.TuyaCodec(DEVICE_ID, LOCAL_KEY, "3.4")
    codec34.use_session_key(b"sessionkey12345")
    assert codec34._negotiated is True
    assert codec34.aes_key == b"sessionkey12345"
    assert codec34.hmac_key == b"sessionkey12345"


def test_version_header_layout():
    assert tv.version_header("3.3") == b"3.3" + b"\x00" * 12
    assert len(tv.version_header("3.4")) == 15


# --- session key derivation (3.4+) ------------------------------------------------


def test_derive_session_key_math():
    pytest.importorskip("cryptography")
    raw = LOCAL_KEY.encode()
    xored = bytes(a ^ b for a, b in zip(CLIENT_NONCE, REMOTE_NONCE))
    expect = tv.aes_crypt(raw, xored, mode="ecb", pad=False)
    got = tv.derive_session_key(CLIENT_NONCE, REMOTE_NONCE, raw, "3.4")
    assert got == expect
    assert len(got) == 16


def test_derive_session_key_gcm_unsupported():
    with pytest.raises(tv.TuyaError):
        tv.derive_session_key(
            CLIENT_NONCE, REMOTE_NONCE, b"k" * 16, "3.5"
        )


def test_derive_session_key_bad_nonce_len():
    with pytest.raises(tv.TuyaError):
        tv.derive_session_key(b"short", REMOTE_NONCE, b"k" * 16, "3.4")


# --- payload builders ----------------------------------------------------------------


def test_build_query_payload_33():
    body = tv.build_query_payload(DEVICE_ID, "3.3")
    assert body == (
        b'{"gwId":"abcdefghijklmno","devId":"abcdefghijklmno",'
        b'"uid":"","t":""}'
    )
    assert b" " not in body  # compact JSON — devices ignore spaced payloads


def test_build_query_payload_34():
    assert tv.build_query_payload(DEVICE_ID, "3.4") == b"{}"


def test_build_control_payload_33():
    body = tv.build_control_payload(DEVICE_ID, "3.3", {"1": True}, t=100)
    assert body == (
        b'{"devId":"abcdefghijklmno","uid":"","t":"100","dps":{"1":true}}'
    )


def test_build_control_payload_34_wrapper():
    body = tv.build_control_payload(DEVICE_ID, "3.4", {"2": 23.5}, t=100)
    assert json.loads(body) == {
        "protocol": 5, "t": 100, "data": {"dps": {"2": 23.5}}
    }
    assert b" " not in body


def test_build_control_payload_34_default_t():
    body = tv.build_control_payload(DEVICE_ID, "3.4", {"1": True})
    obj = json.loads(body)
    assert isinstance(obj["t"], int) and obj["t"] > 1_600_000_000


def test_parse_status_shapes():
    assert tv.parse_status({"dps": {"1": True}}) == {"1": True}
    assert tv.parse_status(
        {"protocol": 5, "data": {"dps": {"2": 3}}}
    ) == {"2": 3}
    assert tv.parse_status("not-a-dict") == {}
    assert tv.parse_status(None) == {}
    assert tv.parse_status([]) == {}
    assert tv.parse_status({"dps": "wrong"}) == {}
    assert tv.parse_status({"data": {"nope": 1}}) == {}


# --- entity mapping --------------------------------------------------------------------


def test_dp_entities_bool_is_writable_switch():
    ents = tv.dp_entities(_device(), {"1": True})
    assert len(ents) == 1
    e = ents[0]
    assert e.key == "switch:1"
    assert e.entity_type is EntityType.SWITCH
    assert e.state is True
    assert e.writable is True
    assert e.attributes == {"dp": 1}
    assert e.family == "tuya" and e.device_ip == "192.168.1.226"


def test_dp_entities_bool_via_dp_types():
    dev = _device(attrs={"dp_types": {"1": "bool"}})
    ents = tv.dp_entities(dev, {"1": 1})  # int value but bool type
    assert ents[0].entity_type is EntityType.SWITCH
    assert ents[0].state is True


def test_dp_entities_int_is_sensor():
    ents = tv.dp_entities(_device(), {"2": 42})
    assert len(ents) == 1
    e = ents[0]
    assert e.key == "sensor:2"
    assert e.entity_type is EntityType.SENSOR
    assert e.state == 42
    assert e.writable is False
    assert e.state_class == "measurement"


def test_dp_entities_writable_int_gets_number_too():
    dev = _device(attrs={"writable_dps": [2]})
    ents = tv.dp_entities(dev, {"2": 50})
    keys = {e.key: e for e in ents}
    assert set(keys) == {"sensor:2", "number:2"}
    assert keys["number:2"].entity_type is EntityType.NUMBER
    assert keys["number:2"].writable is True
    assert keys["number:2"].state == 50


def test_dp_entities_enum_with_options_is_select():
    dev = _device(attrs={"dp_options": {"5": ["eco", "comfort", "auto"]}})
    ents = tv.dp_entities(dev, {"5": "eco"})
    assert len(ents) == 1
    e = ents[0]
    assert e.key == "select:5"
    assert e.entity_type is EntityType.SELECT
    assert e.state == "eco"
    assert e.writable is True
    assert e.attributes["options"] == ["eco", "comfort", "auto"]


def test_dp_entities_plain_string_is_sensor():
    ents = tv.dp_entities(_device(), {"7": "fault_code_3"})
    assert ents[0].key == "sensor:7"
    assert ents[0].entity_type is EntityType.SENSOR
    assert ents[0].state == "fault_code_3"


def test_dp_entities_skips_non_numeric_and_raw():
    ents = tv.dp_entities(_device(), {"abc": 1, "": 2, "9": {"raw": 1}})
    assert ents == []


def test_dp_entities_scale_and_name_hints():
    dev = _device(
        attrs={"dp_scale": {"3": 10}, "dp_names": {"3": "Temperature"}}
    )
    ents = tv.dp_entities(dev, {"3": 235})
    e = ents[0]
    assert e.state == 23.5
    assert e.unit == "°C"
    assert e.device_class == "temperature"
    assert e.name == "Temperature"


def test_dp_entities_unit_override():
    dev = _device(attrs={"dp_units": {"4": "%"}, "dp_names": {"4": "Humidity"}})
    ents = tv.dp_entities(dev, {"4": 61})
    assert ents[0].unit == "%"


def test_dp_entities_default_label_from_ip():
    dev = OpenHomeDevice(ip="192.168.1.227", family="tuya", attrs={})
    ents = tv.dp_entities(dev, {"1": True})
    assert ents[0].name == "Tuya 227 DP1"


# --- command conversion ----------------------------------------------------------------


def test_convert_command_switch():
    assert tv.convert_command("switch:1", True) == (1, True)
    assert tv.convert_command("switch:1", "on") == (1, True)
    assert tv.convert_command("switch:1", "AN") == (1, True)
    assert tv.convert_command("switch:1", "1") == (1, True)
    assert tv.convert_command("switch:1", "off") == (1, False)
    assert tv.convert_command("switch:1", 0) == (1, False)


def test_convert_command_number():
    assert tv.convert_command("number:2", "23.5") == (2, 23.5)
    assert tv.convert_command("number:2", 40) == (2, 40.0)


def test_convert_command_select():
    assert tv.convert_command("select:5", "1") == (5, 1)  # numeric enum
    assert tv.convert_command("select:5", "auto") == (5, "auto")


def test_convert_command_rejects_other_keys():
    for key in ("sensor:1", "switch:abc", "climate:2", "binary_sensor:1"):
        with pytest.raises(ValueError):
            tv.convert_command(key, 1)


# --- connection construction ---------------------------------------------------------


def test_connection_requires_local_key():
    dev = OpenHomeDevice(ip="192.168.1.228", family="tuya", attrs={})
    with pytest.raises(tv.TuyaError):
        tv.TuyaConnection(dev)


def test_connection_rejects_bad_iv():
    dev = _device(attrs={"tuya_iv": "zz"})
    with pytest.raises(tv.TuyaError):
        tv.TuyaConnection(dev)
    dev2 = _device(attrs={"tuya_iv": "0011223344556677"})  # 8 bytes only
    with pytest.raises(tv.TuyaError):
        tv.TuyaConnection(dev2)


def test_connection_rejects_short_raw_key():
    dev = _device(
        attrs={"tuya_key_derivation": "raw", "local_key": "short"}
    )
    with pytest.raises(tv.TuyaError):
        tv.TuyaConnection(dev)


def test_connection_device_id_aliases():
    for alias in ("device_id", "tuya_device_id", "gwId"):
        dev = OpenHomeDevice(
            ip="192.168.1.226", family="tuya",
            attrs={alias: DEVICE_ID, "local_key": LOCAL_KEY},
        )
        conn = tv.TuyaConnection(dev)
        assert conn.device_id == DEVICE_ID


# --- probe ------------------------------------------------------------------------------


async def test_probe_unreachable_returns_false(monkeypatch):
    async def fail(ip, port, timeout):
        raise OSError("no route to host")

    monkeypatch.setattr(tv, "tcp_open", fail)
    drv = tv.TuyaDriver()
    dev = OpenHomeDevice(ip="192.168.1.228", family="tuya", local=False)
    assert await drv.probe(None, dev) is False  # must never raise


async def test_probe_open_port(monkeypatch):
    monkeypatch.setattr(tv, "tcp_open", make_fake_open(FakeTuyaDevice()))
    drv = tv.TuyaDriver()
    dev = OpenHomeDevice(ip="192.168.1.226", family="tuya", attrs={})
    assert await drv.probe(None, dev) is True
    assert dev.attrs["tuya_port"] == tv.TUYA_TCP_PORT == 6668
    assert dev.attrs["tuya_version"] == "3.3"
    # port open but no local_key -> the driver flags key extraction as needed
    assert dev.attrs["tuya_key_required"] is True


async def test_probe_keeps_existing_key(monkeypatch):
    monkeypatch.setattr(tv, "tcp_open", make_fake_open(FakeTuyaDevice()))
    drv = tv.TuyaDriver()
    dev = _device()
    assert await drv.probe(None, dev) is True
    assert "tuya_key_required" not in dev.attrs


# --- async_update -------------------------------------------------------------------------


async def test_update_without_key_returns_empty():
    drv = tv.TuyaDriver()
    dev = OpenHomeDevice(ip="192.168.1.228", family="tuya", local=False)
    assert await drv.async_update(dev) == []


async def test_update_connection_error_returns_empty(monkeypatch):
    async def fail(ip, port, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(tv, "tcp_open", fail)
    drv = tv.TuyaDriver()
    assert await drv.async_update(_device()) == []


async def test_update_device_closes_connection(monkeypatch):
    async def dead_open(ip, port, timeout):
        return _DeadReader(), _DeadWriter()

    monkeypatch.setattr(tv, "tcp_open", dead_open)
    drv = tv.TuyaDriver()
    assert await drv.async_update(_device()) == []


async def test_update_33_end_to_end(monkeypatch):
    pytest.importorskip("cryptography")
    fake = FakeTuyaDevice(version="3.3", dps={"1": True, "2": 42})
    monkeypatch.setattr(tv, "tcp_open", make_fake_open(fake))
    drv = tv.TuyaDriver()
    ents = await drv.async_update(_device())
    by_key = {e.key: e for e in ents}
    assert set(by_key) == {"switch:1", "sensor:2"}
    assert by_key["switch:1"].state is True
    assert by_key["switch:1"].writable is True
    assert by_key["sensor:2"].state == 42


async def test_update_34_end_to_end_with_negotiation(monkeypatch):
    pytest.importorskip("cryptography")
    fake = FakeTuyaDevice(
        version="3.4", dps={"1": True, "4": 235}
    )
    monkeypatch.setattr(tv, "tcp_open", make_fake_open(fake))
    drv = tv.TuyaDriver()
    dev = _device(
        attrs={
            "tuya_version": "3.4",
            "dp_scale": {"4": 10},
            "dp_names": {"4": "Temperature"},
        }
    )
    ents = await drv.async_update(dev)
    by_key = {e.key: e for e in ents}
    assert set(by_key) == {"switch:1", "sensor:4"}
    assert by_key["switch:1"].state is True
    assert by_key["sensor:4"].state == 23.5
    assert by_key["sensor:4"].unit == "°C"
    # the handshake really happened on the device side
    assert fake.session_key is not None
    assert fake.client_nonce is not None


async def test_update_34_uses_injected_nonce():
    pytest.importorskip("cryptography")
    fake = FakeTuyaDevice(version="3.4", dps={"1": True})

    async def fake_open(ip, port, timeout):
        return _FakeReader(fake), _FakeWriter(fake)

    conn = tv.TuyaConnection(
        _device(attrs={"tuya_version": "3.4"}),
        open_fn=fake_open, nonce=CLIENT_NONCE, timeout=2.0,
    )
    dps = await conn.query_dps()
    assert dps == {"1": True}
    assert conn.codec._negotiated is True
    assert fake.client_nonce == CLIENT_NONCE
    # device and client derived the same session key
    expect = tv.derive_session_key(
        CLIENT_NONCE, REMOTE_NONCE, LOCAL_KEY.encode(), "3.4"
    )
    assert fake.session_key == expect == conn.codec.aes_key


# --- async_command -------------------------------------------------------------------------


async def test_command_switch_and_number(monkeypatch):
    pytest.importorskip("cryptography")
    fake = FakeTuyaDevice(version="3.3", dps={"1": True, "2": 20})
    monkeypatch.setattr(tv, "tcp_open", make_fake_open(fake))
    drv = tv.TuyaDriver()
    dev = _device()
    await drv.async_command(dev, "switch:1", False)
    assert fake.last_set == {"1": False}
    await drv.async_command(dev, "number:2", 23.5)
    assert fake.last_set == {"2": 23.5}
    # the emulated device state changed -> next poll reflects it
    ents = await drv.async_update(dev)
    by_key = {e.key: e for e in ents}
    assert by_key["switch:1"].state is False


async def test_command_select_string(monkeypatch):
    pytest.importorskip("cryptography")
    fake = FakeTuyaDevice(version="3.3", dps={"5": "eco"})
    monkeypatch.setattr(tv, "tcp_open", make_fake_open(fake))
    drv = tv.TuyaDriver()
    await drv.async_command(_device(), "select:5", "auto")
    assert fake.last_set == {"5": "auto"}


async def test_command_invalid_key_raises():
    drv = tv.TuyaDriver()
    with pytest.raises(ValueError):
        await drv.async_command(_device(), "sensor:1", 1)


async def test_command_without_key_raises():
    drv = tv.TuyaDriver()
    dev = OpenHomeDevice(ip="192.168.1.228", family="tuya", attrs={})
    with pytest.raises(tv.TuyaError):
        await drv.async_command(dev, "switch:1", True)


async def test_close_drops_cached_connection(monkeypatch):
    pytest.importorskip("cryptography")
    fake = FakeTuyaDevice(dps={"1": True})
    monkeypatch.setattr(tv, "tcp_open", make_fake_open(fake))
    drv = tv.TuyaDriver()
    dev = _device()
    await drv.async_update(dev)
    assert dev.ip in drv._conns
    conn = drv._conns[dev.ip]
    await drv.async_close(dev)
    assert dev.ip not in drv._conns
    assert conn.connected is False


# --- key-extraction script -------------------------------------------------------------------


def test_script_selftest(script, capsys):
    assert script.main(["--selftest"]) == 0
    assert "selftest OK" in capsys.readouterr().out


def test_script_signature_fixed_vector(script):
    sig = script.build_signature(
        "key123", "secret456", "tok789", 1700000000000,
        "GET", "", "v1.0/token?grant_type=1",
    )
    assert sig == (
        "F89477F91C996F6D72807C00CD19CFA79EFE20B30829F53017FF4267958B0560"
    )
    assert len(sig) == 64 and sig == sig.upper()


def test_script_signature_varies(script):
    base = dict(api_key="k", api_secret="s", token="t", t_ms=1)
    a = script.build_signature(action="GET", path="v1.0/x", **base)
    b = script.build_signature(action="POST", path="v1.0/x", **base)
    c = script.build_signature(action="GET", path="v1.0/y", **base)
    d = script.build_signature(action="GET", path="v1.0/x", **{**base, "body": '{"a":1}'})
    assert len({a, b, c, d}) == 4


def test_script_parse_device(script):
    row = script.parse_device({
        "id": "abc123", "local_key": "k9k9k9k9k9k9k9k9",
        "name": "  Plug  ", "mac": "AA:BB:CC:DD:EE:FF",
        "category": "ckmgyl", "product_name": "Smart Plug", "online": True,
    })
    assert row["device_id"] == "abc123"
    assert row["local_key"] == "k9k9k9k9k9k9k9k9"
    assert row["name"] == "Plug"
    assert row["mac"] == "aa:bb:cc:dd:ee:ff"
    assert row["online"] is True
    # "key" fallback when "local_key" is missing
    row2 = script.parse_device({"id": "x", "key": "fallbackkey12345"})
    assert row2["local_key"] == "fallbackkey12345"


def test_script_mask_key(script):
    assert script.mask_key("0123456789abcdef") == "0**************f"
    assert script.mask_key("ab") == "**"
    assert script.mask_key("") == ""


def test_script_match_by_mac(script):
    devices = [
        script.parse_device({"id": "a", "mac": "AA:BB:CC:DD:EE:01"}),
        script.parse_device({"id": "b", "mac": "aa:bb:cc:dd:ee:02"}),
        script.parse_device({"id": "c", "mac": ""}),
    ]
    matched = script.match_by_mac(devices, ["AA:BB:CC:DD:EE:01", "nope"])
    assert set(matched) == {"aa:bb:cc:dd:ee:01"}


def test_script_build_inventory_snippet(script):
    row = script.parse_device({
        "id": "abc123", "local_key": "k9k9k9k9k9k9k9k9",
        "name": "Plug", "mac": "aa:bb:cc:dd:ee:ff",
    })
    snippet = script.build_inventory_snippet([row])
    assert snippet.startswith("#")  # SECRET warning header
    assert 'device_id: "abc123"' in snippet
    assert 'local_key: "k9k9k9k9k9k9k9k9"' in snippet
    # devices without a key are skipped
    incomplete = script.parse_device({"id": "z", "name": "NoKey"})
    assert "abc123" not in script.build_inventory_snippet([incomplete])


def test_script_hint_mode_without_credentials(script, monkeypatch, capsys):
    monkeypatch.delenv("TUYA_ACCESS_KEY", raising=False)
    monkeypatch.delenv("TUYA_SECRET", raising=False)
    assert script.main([]) == 0
    out = capsys.readouterr().out
    assert "tuya_local" in out
    assert "TUYA_ACCESS_KEY" in out


def test_script_regions(script):
    client = script.TuyaCloudClient("k", "s")  # default region
    assert client.host == "openapi.tuyaeu.com"
    assert script.REGIONS["eu"] == "openapi.tuyaeu.com"


def test_script_invalid_region(script):
    with pytest.raises(ValueError):
        script.TuyaCloudClient("k", "s", region="mars")


def test_script_derive_aes_key(script):
    assert script.derive_aes_key("d", "0123456789abcdef", "md5") == \
        hashlib.md5(b"d0123456789abcdef").digest()
    assert script.derive_aes_key("d", "0123456789abcdef", "raw") == \
        b"0123456789abcdef"
    with pytest.raises(ValueError):
        script.derive_aes_key("d", "k", "bogus")


def test_script_no_hardcoded_credentials(script_src):
    """Credentials may only come from the environment — never literals."""
    import re

    pattern = re.compile(
        r"(?i)(access_key|secret|token|local_key|api_key)\s*=\s*"
        r"[\"'][A-Za-z0-9+/]{16,}[\"']"
    )
    assert not pattern.search(script_src)
    assert "TUYA_ACCESS_KEY" in script_src
    assert "TUYA_SECRET" in script_src
    assert "os.environ.get" in script_src
