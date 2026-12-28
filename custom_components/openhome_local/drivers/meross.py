"""Meross family driver for OpenHome — pure local MQTT control.

Meross devices (smart plugs, garage door openers, ...) run a small MQTT
broker *on the device itself* (TCP/1883). Once the per-device local key
has been extracted from the Meross cloud **once** (see
``docs/families/meross.md``), the device can be polled and controlled
fully locally — no cloud connection is required anymore.

Protocol sketch (open protocol, documented e.g. by the ``meross_lan``
and ``MerossIot`` projects; this driver follows the OpenHome message
convention):

- MQTT broker on the device, port 1883. Port 80 is only the cloud
  gateway / pairing endpoint and is irrelevant for local control.
- Auth: clientId derived from the device id (MAC based), username and
  password set to the extracted local key.
- Topics: ``appliance/<id>.control`` (requests/commands) and
  ``appliance/<id>.state`` (device answers/pushes). Both can be
  overridden per device via ``device.attrs["topics"]``.
- Message: JSON ``{"header": {...}, "payload": {...}}``. The header
  carries ``namespace`` / ``messageid`` / ``payloadVersion`` / ``method``
  / ``from`` / ``timestamp``.
- Plug state uses Meross field names inside the ``plug`` payload, e.g.
  ``{"plug": {"togglex": [{"channel": 0, "onoff": 1}]}}``.
- Newer firmware requires AES-128-CBC encrypted payloads
  (``payload.encrypt`` + base64, AES key = MD5(local_key), random
  16 byte IV prefixed to the ciphertext). An unencrypted fallback is
  used when encryption is not configured.

Third-party packages (all lazy-imported inside methods, see base driver
docs — do NOT add top-level imports here):

- ``paho-mqtt`` — MQTT client (already a Home Assistant core dependency;
  otherwise ``pip install paho-mqtt``).
- ``cryptography`` — only needed for AES encrypted payloads (already a
  Home Assistant core dependency).

The driver is stateless between polls (one short-lived MQTT session per
exchange), so concurrent updates of different devices are safe.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import socket
import threading
import time
import uuid
from typing import Any, Iterator

from ..models import EntityType, OpenHomeDevice, OpenHomeEntity
from .base import BaseDriver

_LOGGER = logging.getLogger(__name__)

#: MQTT port exposed by Meross devices for local control
MQTT_PORT: int = 1883
#: HTTP port — cloud gateway / pairing only, NOT used for local control
CLOUD_HTTP_PORT: int = 80
#: TCP probe timeout [s]
PROBE_TIMEOUT: float = 1.5
#: default wait for a device answer [s]
DEFAULT_TIMEOUT: float = 5.0
#: wait for a command acknowledgement [s]
COMMAND_TIMEOUT: float = 3.0
#: extra grace time to collect follow-up messages after the first answer
GRACE_PERIOD: float = 0.3

#: metering keys -> entity metadata (values are passed through 1:1)
_METER_KEYS: dict[str, dict[str, str]] = {
    "power": {
        "unit": "W",
        "device_class": "power",
        "state_class": "measurement",
        "icon": "mdi:flash",
    },
    "voltage": {
        "unit": "V",
        "device_class": "voltage",
        "state_class": "measurement",
        "icon": "mdi:sine-wave",
    },
    "current": {
        "unit": "A",
        "device_class": "current",
        "state_class": "measurement",
        "icon": "mdi:current-ac",
    },
    "energy": {
        "unit": "kWh",
        "device_class": "energy",
        "state_class": "total_increasing",
        "icon": "mdi:counter",
    },
}

#: garage door states reported by ``Appliance.GarageDoor.State``
_GARAGE_STATES = frozenset({"open", "closed", "opening", "closing"})
_GARAGE_OPEN = frozenset({"open", "opening"})


def _to_channel(value: Any) -> int:
    """Best-effort conversion of a payload channel field to int."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class MerossDriver(BaseDriver):
    """Control Meross devices over their on-device MQTT broker (LAN)."""

    family: str = "meross"
    friendly_name: str = "Meross"
    local_capable: bool = True

    # --- identifiers / topics ------------------------------------------------

    @staticmethod
    def _device_id(device: OpenHomeDevice) -> str:
        """Device id used in topics and clientId (explicit attr, else MAC)."""
        did = str(device.attrs.get("device_id") or "").strip().lower()
        if did:
            return did
        mac = (device.mac or "").replace(":", "").replace("-", "").lower()
        return mac or device.ip.replace(".", "")

    @classmethod
    def _client_id(cls, device: OpenHomeDevice) -> str:
        """MQTT clientId — device/MAC based (Meross convention)."""
        return cls._device_id(device)

    @classmethod
    def _topics(cls, device: OpenHomeDevice) -> dict[str, str]:
        """Topic names for control (requests) and state (answers)."""
        override = device.attrs.get("topics")
        if isinstance(override, dict):
            did = cls._device_id(device)
            return {
                "control": str(
                    override.get("control") or f"appliance/{did}.control"
                ),
                "state": str(override.get("state") or f"appliance/{did}.state"),
            }
        did = cls._device_id(device)
        return {
            "control": f"appliance/{did}.control",
            "state": f"appliance/{did}.state",
        }

    # --- local key / encryption ----------------------------------------------

    @staticmethod
    def _local_key(device: OpenHomeDevice) -> str:
        """The extracted local key. NEVER log or persist this value."""
        return str(device.attrs.get("local_key") or "").strip()

    @classmethod
    def _encryption_enabled(cls, device: OpenHomeDevice) -> bool:
        """True when the device firmware expects encrypted payloads."""
        return bool(cls._local_key(device)) and bool(
            device.attrs.get("encrypt")
        )

    @staticmethod
    def _import_cipher():
        """Lazy import of ``cryptography`` (HA core dependency)."""
        try:
            from cryptography.hazmat.primitives.ciphers import (
                Cipher,
                algorithms,
                modes,
            )

            return Cipher, algorithms, modes
        except ImportError:  # pragma: no cover - depends on environment
            return None

    @staticmethod
    def _pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
        pad = block_size - (len(data) % block_size)
        return data + bytes([pad]) * pad

    @staticmethod
    def _pkcs7_unpad(data: bytes) -> bytes:
        if not data:
            return data
        pad = data[-1]
        if 1 <= pad <= 16 and len(data) >= pad:
            return data[:-pad]
        return data

    def _encrypt_payload(self, device: OpenHomeDevice, payload: dict) -> dict:
        """AES-128-CBC encrypt *payload* -> ``{"encrypt": "<base64>"}``.

        Meross convention: AES key = MD5(local_key), random 16 byte IV
        prefixed to the ciphertext, PKCS7 padding, whole blob base64.
        Falls back to the unencrypted payload when ``cryptography`` is
        missing (with a warning) so old firmware keeps working.
        """
        if not self._encryption_enabled(device):
            return payload
        crypto = self._import_cipher()
        if crypto is None:
            _LOGGER.warning(
                "Meross %s: encryption requested but 'cryptography' is "
                "missing — sending unencrypted (pip install cryptography)",
                device.ip,
            )
            return payload
        cipher_cls, algorithms, modes = crypto
        try:
            iv = os.urandom(16)
            aes_key = hashlib.md5(self._local_key(device).encode()).digest()
            encryptor = cipher_cls(
                algorithms.AES(aes_key), modes.CBC(iv)
            ).encryptor()
            data = self._pkcs7_pad(json.dumps(payload).encode())
            ciphertext = encryptor.update(data) + encryptor.finalize()
            return {
                "encrypt": base64.b64encode(iv + ciphertext).decode("ascii")
            }
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.warning(
                "Meross %s: encryption failed (%s) — sending unencrypted",
                device.ip,
                err,
            )
            return payload

    def _decrypt_payload(self, device: OpenHomeDevice, blob: str) -> dict | None:
        """Decrypt a base64 ``iv+ciphertext`` blob; None on any failure."""
        crypto = self._import_cipher()
        if crypto is None:
            return None
        cipher_cls, algorithms, modes = crypto
        try:
            raw = base64.b64decode(blob, validate=True)
            if len(raw) < 32 or (len(raw) - 16) % 16 != 0:
                return None
            iv, ciphertext = raw[:16], raw[16:]
            aes_key = hashlib.md5(self._local_key(device).encode()).digest()
            decryptor = cipher_cls(
                algorithms.AES(aes_key), modes.CBC(iv)
            ).decryptor()
            data = decryptor.update(ciphertext) + decryptor.finalize()
            return json.loads(self._pkcs7_unpad(data).decode("utf-8"))
        except Exception as err:
            _LOGGER.debug(
                "Meross %s: could not decrypt payload: %s", device.ip, err
            )
            return None

    def _decode_message(self, device: OpenHomeDevice, message: dict) -> dict:
        """Return *message* with an encrypted payload decrypted in place."""
        payload = message.get("payload")
        blob: str | None = None
        if isinstance(payload, dict) and isinstance(payload.get("encrypt"), str):
            blob = payload["encrypt"]
        elif isinstance(payload, str):
            # some firmwares push the base64 blob directly as payload
            blob = payload
        if blob is None:
            return message
        decoded = self._decrypt_payload(device, blob)
        if decoded is None:
            return message
        message = dict(message)
        message["payload"] = decoded
        return message

    # --- message building ------------------------------------------------------

    @classmethod
    def _build_header(
        cls,
        device: OpenHomeDevice,
        method: str,
        namespace: str = "appliance",
        messageid: str | None = None,
    ) -> dict:
        """Build the Meross-style header (OpenHome field convention)."""
        return {
            "namespace": namespace,
            "messageid": messageid or uuid.uuid4().hex,
            "payloadVersion": 1,
            "method": method,
            "from": device.mac or cls._device_id(device),
            "timestamp": int(time.time()),
        }

    def _build_message(
        self, device: OpenHomeDevice, method: str, payload: dict
    ) -> dict:
        """Full ``{"header": ..., "payload": ...}`` message (encrypted if on)."""
        header = self._build_header(device, method)
        body = self._encrypt_payload(device, payload)
        return {"header": header, "payload": body}

    # --- lazy third-party imports ---------------------------------------------

    @staticmethod
    def _import_paho():
        """Lazy import of ``paho.mqtt.client`` with a clear error message."""
        try:
            import paho.mqtt.client as mqtt
        except ImportError as err:
            raise RuntimeError(
                "The Meross driver needs 'paho-mqtt' — install it with "
                "'pip install paho-mqtt' (it already ships with Home "
                "Assistant core)"
            ) from err
        return mqtt

    @classmethod
    def _new_mqtt_client(cls, mqtt, device: OpenHomeDevice):
        """Create a paho client compatible with paho-mqtt 1.x and 2.x."""
        factory = getattr(mqtt, "CallbackAPIVersion", None)
        if factory is not None:  # paho-mqtt >= 2.0
            client = mqtt.Client(
                factory.CLIENT_V2,
                client_id=cls._client_id(device),
                protocol=mqtt.MQTTv311,
            )
        else:  # paho-mqtt 1.x
            client = mqtt.Client(
                client_id=cls._client_id(device), protocol=mqtt.MQTTv311
            )
        key = cls._local_key(device)
        if key:
            # Meross local brokers authenticate with the device key
            client.username_pw_set(key, key)
        return client

    # --- networking -----------------------------------------------------------

    @staticmethod
    def _tcp_probe(ip: str, port: int, timeout: float = PROBE_TIMEOUT) -> bool:
        """Blocking TCP connect check — never raises."""
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _mqtt_exchange(
        self,
        device: OpenHomeDevice,
        method: str,
        payload: dict,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> list[dict]:
        """One blocking MQTT round trip (runs inside an executor thread).

        Connects to the device broker, publishes the request on the
        control topic, waits for answers on the state topic and returns
        all decoded messages received. Raises ``RuntimeError`` when
        paho-mqtt is missing and connection errors propagate to the
        caller (which degrades gracefully).
        """
        mqtt = self._import_paho()
        topics = self._topics(device)
        message = self._build_message(device, method, payload)

        received: list[dict] = []
        done = threading.Event()

        def on_message(_client, _userdata, msg) -> None:
            try:
                data = json.loads(msg.payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                _LOGGER.debug(
                    "Meross %s: non-JSON message on %s", device.ip, msg.topic
                )
                return
            if not isinstance(data, dict):
                return
            received.append(self._decode_message(device, data))
            done.set()

        def on_connect(client, _userdata, *_args) -> None:
            client.subscribe(topics["state"], qos=0)
            client.publish(topics["control"], json.dumps(message), qos=0)

        client = self._new_mqtt_client(mqtt, device)
        client.on_message = on_message
        client.on_connect = on_connect
        client.connect(device.ip, MQTT_PORT, keepalive=30)
        client.loop_start()
        try:
            if done.wait(timeout):
                # short grace period for follow-up messages (e.g. metering)
                time.sleep(GRACE_PERIOD)
        finally:
            client.loop_stop()
            client.disconnect()
        return received

    def _mqtt_send_command(
        self, device: OpenHomeDevice, payload: dict, timeout: float = COMMAND_TIMEOUT
    ) -> bool:
        """Send a command; True once published without connection errors.

        The device acknowledgement is collected briefly but not required —
        some firmwares ack late or never.
        """
        self._mqtt_exchange(device, "set", payload, timeout)
        return True

    # --- driver contract -------------------------------------------------------

    async def probe(self, hass, device: OpenHomeDevice) -> bool:
        """TCP-probe the device MQTT broker; enrich attrs; never raise."""
        loop = asyncio.get_running_loop()
        try:
            reachable = await loop.run_in_executor(
                None, self._tcp_probe, device.ip, MQTT_PORT
            )
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.debug("Meross probe %s failed: %s", device.ip, err)
            reachable = False

        device.family = device.family or self.family
        device.online = reachable
        ports = list(device.ports or [])
        if reachable and MQTT_PORT not in ports:
            ports.append(MQTT_PORT)
        device.ports = ports
        device.attrs["mqtt_reachable"] = reachable
        device.attrs.setdefault(
            "note",
            f"port {CLOUD_HTTP_PORT} is the Meross cloud gateway "
            "(irrelevant for local control); local control uses MQTT/"
            f"{MQTT_PORT} after one-time key extraction",
        )
        if not reachable:
            _LOGGER.debug(
                "Meross probe: %s did not answer on TCP/%d",
                device.ip,
                MQTT_PORT,
            )
        return reachable

    async def async_update(self, device: OpenHomeDevice) -> list[OpenHomeEntity]:
        """Poll the device once over MQTT; empty list on any error."""
        loop = asyncio.get_running_loop()
        try:
            messages = await loop.run_in_executor(
                None, self._mqtt_exchange, device, "get", {"plug": {}}, DEFAULT_TIMEOUT
            )
        except RuntimeError as err:
            # e.g. paho-mqtt missing — surface once, keep the hub running
            _LOGGER.warning("Meross %s: %s", device.ip, err)
            return []
        except Exception as err:
            _LOGGER.debug("Meross %s: update failed: %s", device.ip, err)
            return []

        if messages:
            device.online = True
        return self._parse_state(device, messages)

    async def async_command(
        self, device: OpenHomeDevice, key: str, value: Any
    ) -> None:
        """Send a switch on/off command (key ``switch:<channel>``)."""
        channel, onoff = self._parse_switch_command(key, value)
        payload = {
            "plug": {"togglex": {"channel": channel, "onoff": 1 if onoff else 0}}
        }
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(
                None, self._mqtt_send_command, device, payload
            )
        except Exception as err:
            raise RuntimeError(
                f"Meross {device.ip}: command '{key}' failed: {err}"
            ) from err

    async def async_close(self, device: OpenHomeDevice) -> None:
        """No-op: the driver is stateless (one MQTT session per exchange)."""
        return None

    # --- command / state parsing ----------------------------------------------

    @staticmethod
    def _parse_switch_command(key: str, value: Any) -> tuple[int, bool]:
        """Translate an entity key/value into ``(channel, onoff)``."""
        if not key.startswith("switch:"):
            raise ValueError(f"Meross driver cannot command key {key!r}")
        try:
            channel = int(key.split(":", 1)[1])
        except ValueError as err:
            raise ValueError(f"invalid switch key {key!r}") from err
        if isinstance(value, bool):
            onoff = value
        elif isinstance(value, (int, float)):
            onoff = bool(value)
        elif isinstance(value, str):
            token = value.strip().lower()
            if token in ("on", "true", "1"):
                onoff = True
            elif token in ("off", "false", "0"):
                onoff = False
            else:
                raise ValueError(f"invalid switch value {value!r}")
        else:
            raise ValueError(f"invalid switch value {value!r}")
        return channel, onoff

    @staticmethod
    def _base_name(device: OpenHomeDevice) -> str:
        return (
            device.name
            or device.model
            or f"Meross {device.ip.rsplit('.', 1)[-1]}"
        ).strip()

    @staticmethod
    def _walk(obj: Any, path: tuple = ()) -> Iterator[tuple[tuple, Any]]:
        """Yield ``(path, node)`` for every node of a nested JSON structure."""
        yield path, obj
        if isinstance(obj, dict):
            for key, val in obj.items():
                yield from MerossDriver._walk(val, path + (str(key),))
        elif isinstance(obj, list):
            for idx, val in enumerate(obj):
                yield from MerossDriver._walk(val, path + (idx,))

    def _parse_state(
        self, device: OpenHomeDevice, messages: list[dict]
    ) -> list[OpenHomeEntity]:
        """Turn decoded MQTT messages into OpenHome entities (stable keys)."""
        out: dict[str, OpenHomeEntity] = {}
        for message in messages:
            payload = message.get("payload")
            if not isinstance(payload, dict):
                continue
            self._collect_switches(device, payload, out)
            self._collect_meters(device, payload, out)
            self._collect_garage(device, payload, out)
        return list(out.values())

    def _collect_switches(
        self,
        device: OpenHomeDevice,
        payload: dict,
        out: dict[str, OpenHomeEntity],
    ) -> None:
        """Find ``togglex``/``onoff``/``switch`` entries -> switch entities."""
        base = self._base_name(device)
        for _path, node in self._walk(payload):
            if not isinstance(node, dict):
                continue
            channel = _to_channel(node.get("channel", 0))
            if "onoff" in node:
                value = node["onoff"]
                if isinstance(value, str):
                    on = value.strip().lower() in ("on", "1", "true")
                else:
                    on = bool(value)
                self._add_switch(out, device, base, channel, on)
                continue
            switch = node.get("switch")
            if isinstance(switch, bool):
                self._add_switch(out, device, base, 0, switch)
            elif isinstance(switch, (int, float)) and not isinstance(switch, bool):
                self._add_switch(out, device, base, 0, bool(switch))
            elif isinstance(switch, str) and switch.strip().lower() in ("on", "off"):
                self._add_switch(
                    out, device, base, 0, switch.strip().lower() == "on"
                )

    def _add_switch(
        self,
        out: dict[str, OpenHomeEntity],
        device: OpenHomeDevice,
        base: str,
        channel: int,
        on: bool,
    ) -> None:
        key = f"switch:{channel}"
        if key in out:
            return
        name = f"{base} Switch" if channel == 0 else f"{base} Switch {channel}"
        out[key] = OpenHomeEntity(
            key=key,
            entity_type=EntityType.SWITCH,
            name=name,
            device_ip=device.ip,
            family=self.family,
            state=on,
            writable=True,
            attributes={"channel": channel},
        )






    def _collect_meters(
        self,
        device: OpenHomeDevice,
        payload: dict,
        out: dict[str, OpenHomeEntity],
    ) -> None:
        """Find numeric power/voltage/current/energy values -> sensors.

        Values are passed through 1:1 (units W/V/A/kWh per device report);
        verify against a real metered plug and adjust scaling here if a
        firmware reports e.g. 0.1 W units.
        """
        base = self._base_name(device)
        for _path, node in self._walk(payload):
            if not isinstance(node, dict):
                continue
            channel = _to_channel(node.get("channel", 0))
            for metric, meta in _METER_KEYS.items():
                value = node.get(metric)
                if isinstance(value, bool) or not isinstance(
                    value, (int, float)
                ):
                    continue
                key = f"{metric}:{channel}"
                if key in out:
                    continue
                suffix = "" if channel == 0 else f" {channel}"
                out[key] = OpenHomeEntity(
                    key=key,
                    entity_type=EntityType.SENSOR,
                    name=f"{base} {metric.capitalize()}{suffix}",
                    device_ip=device.ip,
                    family=self.family,
                    state=value,
                    unit=meta["unit"],
                    icon=meta["icon"],
                    device_class=meta["device_class"],
                    state_class=meta["state_class"],
                    attributes={"channel": channel},
                )

    def _collect_garage(
        self,
        device: OpenHomeDevice,
        payload: dict,
        out: dict[str, OpenHomeEntity],
    ) -> None:
        """Map garage door state (``open``/``closed``/...) to a binary sensor."""
        base = self._base_name(device)
        for _path, node in self._walk(payload):
            if not isinstance(node, dict):
                continue
            state = node.get("state")
            if not isinstance(state, str) or state.lower() not in _GARAGE_STATES:
                continue
            channel = _to_channel(node.get("channel", 0))
            key = f"garage:{channel}"
            if key in out:
                continue
            suffix = "" if channel == 0 else f" {channel}"
            out[key] = OpenHomeEntity(
                key=key,
                entity_type=EntityType.BINARY_SENSOR,
                name=f"{base} Garage Door{suffix}",
                device_ip=device.ip,
                family=self.family,
                state="on" if state.lower() in _GARAGE_OPEN else "off",
                device_class="door",
                attributes={"channel": channel, "raw_state": state.lower()},
            )


DRIVER = MerossDriver
