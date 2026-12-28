#!/usr/bin/env python3
"""Extract Tuya device IDs + local keys for the OpenHome integration.

Why this exists
---------------
OpenHome controls Tuya devices fully locally via TCP port 6668. That
requires two per-device secrets that are NOT advertised on the LAN:

* ``device_id``  — 16-20 char device id (also called gwId)
* ``local_key``  — 16 char AES key

Both come from your Tuya cloud account (the account used in the Smart
Life / Tuya app — for this household: the account behind
``fjwieser@aon.at``; an API access is required, see below).

Two routes
----------
1. ``--mode api`` (this script): query the Tuya IoT Platform API.
   Create a cloud project at https://iot.tuya.com, enable "Cloud
   Project" API access for it and note down *AccessKey ID/Secret* (the
   API credentials). NEVER hardcode them — export them as environment
   variables instead::

       export TUYA_ACCESS_KEY="your-access-key-id"
       export TUYA_SECRET="your-access-key-secret"
       python3 scripts/tuya_key_extract.py --region eu

   The local keys are secrets: by default they are MASKED in the output.
   Use ``--reveal`` to print them or ``--out FILE`` to write a ready-made
   YAML snippet (keep that file OUT of the repo / out of git!).

2. ``--mode hint`` (default when no credentials are set): print
   instructions for the HACS integration `tuya_local
   <https://github.com/blackapps38/tuya_local>`_, which can also extract
   device ids + local keys from the cloud account via its setup flow.

The signature algorithm mirrors ``jasonacox/tinytuya``'s ``Cloud.py``
(HMAC-SHA256 over ``key + token + t + action + sha256(body) + headers +
path``). Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request

# --- constants ---------------------------------------------------------------

REGIONS = {
    "eu": "openapi.tuyaeu.com",       # Central Europe (default for .at)
    "eu-w": "openapi-weaz.tuyaeu.com",  # Western Europe
    "us": "openapi.tuyaus.com",       # Western America
    "us-e": "openapi-ueaz.tuyaus.com",  # Eastern America
    "in": "openapi.tuyain.com",       # India
    "cn": "openapi.tuyacn.com",       # China
}

ENV_ACCESS_KEY = "TUYA_ACCESS_KEY"
ENV_SECRET = "TUYA_SECRET"


# --- helpers (offline testable, stdlib only) ----------------------------------


def derive_aes_key(device_id: str, local_key: str, derivation: str = "md5") -> bytes:
    """Derive AES key material — same semantics as the driver.

    * ``md5`` (legacy firmware): ``md5(device_id + local_key)``
    * ``raw`` (newer firmware): the 16-char local key itself
    """
    if derivation == "md5":
        return hashlib.md5(f"{device_id}{local_key}".encode("utf-8")).digest()
    if derivation == "raw":
        return local_key.encode("latin-1")
    raise ValueError(f"unknown derivation {derivation!r}")


def build_signature(
    api_key: str,
    api_secret: str,
    token: str,
    t_ms: int,
    action: str,
    body: str = "",
    path: str = "",
    sign_header_values: dict | None = None,
) -> str:
    """Tuya Open API signature (new algorithm, post 2021-06-30).

    ``HMAC-SHA256(secret, key + token + t + action + "\\n" +
    sha256(body) + "\\n" + signed-headers + "\\n" + "/" + path)``
    returned as uppercase hex. Mirrors tinytuya ``Cloud.py``.
    """
    payload = api_key + (token or "") + str(t_ms)
    payload += action + "\n"
    payload += hashlib.sha256(body.encode("utf-8")).hexdigest() + "\n"
    headers_block = "".join(
        f"{k}:{v}\n" for k, v in sorted((sign_header_values or {}).items())
    )
    payload += headers_block + "\n"
    payload += "/" + path.lstrip("/")
    return hmac.new(
        api_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest().upper()


def parse_device(row: dict) -> dict:
    """Normalise one device row from ``/v1.0/users/{uid}/devices``."""
    return {
        "device_id": row.get("id", ""),
        "local_key": row.get("local_key", "") or row.get("key", ""),
        "name": (row.get("name") or "").strip(),
        "mac": (row.get("mac") or "").strip().lower(),
        "category": row.get("category", ""),
        "product_name": row.get("product_name", ""),
        "online": bool(row.get("online", False)),
    }


def mask_key(local_key: str) -> str:
    """Mask a secret key for terminal output (keep first/last char)."""
    if len(local_key) <= 4:
        return "*" * len(local_key)
    return local_key[0] + "*" * (len(local_key) - 2) + local_key[-1]


def match_by_mac(devices: list[dict], macs: list[str]) -> dict[str, dict]:
    """Map lower-cased MAC addresses to device dicts."""
    wanted = {m.strip().lower() for m in macs if m.strip()}
    return {d["mac"]: d for d in devices if d["mac"] in wanted}


def build_inventory_snippet(devices: list[dict]) -> str:
    """Render devices as an openhome inventory ``attrs`` YAML fragment."""
    lines = ["# Tuya local credentials for openhome (SECRET — do not commit!)"]
    for d in devices:
        if not d["device_id"] or not d["local_key"]:
            continue
        name = d["name"] or d["device_id"]
        lines.append(f"- device_id: \"{d['device_id']}\"")
        lines.append(f"  local_key: \"{d['local_key']}\"")
        lines.append(f"  tuya_version: \"3.3\"   # TODO: verify per device")
        lines.append(f"  # {name} ({d['mac']})")
    return "\n".join(lines) + "\n"


# --- cloud client (stdlib urllib) ---------------------------------------------


class TuyaCloudError(RuntimeError):
    pass


class TuyaCloudClient:
    """Minimal Tuya IoT Platform API client (GET requests only)."""

    def __init__(self, api_key: str, api_secret: str, region: str = "eu",
                 timeout: float = 15.0):
        if region not in REGIONS:
            raise ValueError(f"region must be one of {sorted(REGIONS)}")
        self.api_key = api_key
        self.api_secret = api_secret
        self.host = REGIONS[region]
        self.timeout = timeout
        self.token: str | None = None
        self.uid: str | None = None

    def _request(self, path: str, action: str = "GET",
                 body: str = "") -> dict:
        t_ms = int(time.time() * 1000)
        sign_headers = {"Content-type": "application/json"} if body else None
        sign = build_signature(
            self.api_key, self.api_secret, self.token or "", t_ms,
            action, body, path, sign_headers,
        )
        headers = {
            "client_id": self.api_key,
            "sign": sign,
            "t": str(t_ms),
            "sign_method": "HMAC-SHA256",
        }
        if sign_headers:
            headers["Signature-Headers"] = ":".join(sign_headers)
            headers.update(sign_headers)
        if self.token:
            headers["access_token"] = self.token
        url = f"https://{self.host}/{path.lstrip('/')}"
        req = urllib.request.Request(
            url, data=body.encode("utf-8") if body else None,
            headers=headers, method=action,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                return json.loads(err.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                raise TuyaCloudError(f"HTTP {err.code} for {path}") from err
        except urllib.error.URLError as err:
            raise TuyaCloudError(f"network error for {path}: {err}") from err

    def get_token(self) -> str:
        resp = self._request("v1.0/token?grant_type=1")
        if not resp.get("success"):
            raise TuyaCloudError(
                f"token request failed: {resp.get('code')} {resp.get('msg')}"
            )
        result = resp.get("result") or {}
        self.token = result.get("access_token", "")
        self.uid = result.get("uid") or None
        if not self.token:
            raise TuyaCloudError("token response has no access_token")
        return self.token

    def get_uid(self, device_id: str) -> str:
        """Resolve the account uid via any known device id."""
        resp = self._request(f"v1.0/devices/{device_id}")
        if not resp.get("success"):
            raise TuyaCloudError(
                f"device lookup failed: {resp.get('code')} {resp.get('msg')}"
            )
        self.uid = (resp.get("result") or {}).get("uid", "")
        if not self.uid:
            raise TuyaCloudError("device response has no uid")
        return self.uid

    def list_devices(self) -> list[dict]:
        if not self.uid:
            raise TuyaCloudError("uid unknown — pass --device-id first")
        resp = self._request(f"v1.0/users/{self.uid}/devices")
        if not resp.get("success"):
            raise TuyaCloudError(
                f"device list failed: {resp.get('code')} {resp.get('msg')}"
            )
        return [parse_device(row) for row in resp.get("result") or []]

    def get_dp_schema(self, device_id: str) -> dict:
        """DP specification (types/names) — optional enrichment."""
        resp = self._request(f"v1.1/devices/{device_id}/specifications")
        if not resp.get("success"):
            raise TuyaCloudError(
                f"specifications failed: {resp.get('code')} {resp.get('msg')}"
            )
        return resp.get("result") or {}


# --- CLI ----------------------------------------------------------------------

HACS_HINT = """\
No API credentials found (env {ak} / {sk} not set).

Alternative route — HACS integration "tuya_local"
(final successor of LocalTuya):
  1. HACS -> store -> add "tuya_local" (blackapps38/tuya_local), restart HA.
  2. The integration's onboarding asks for your Tuya cloud account
     (email/password or token) and then lists every device WITH its
     device id and local key — copy them from the device info.
  3. Paste the values into the openhome inventory attrs of the matching
     LAN device (see docs/families/tuya.md):

         attrs:
           device_id: "<16-20 char id>"
           local_key: "<16 char key>"
           tuya_version: "3.3"

With API credentials instead, run:
  export {ak}="..." && export {sk}="..."
  python3 {prog} --region eu [--device-id <any-id>] [--out keys.yaml]
"""


def _selftest() -> int:
    """Offline sanity checks of the helper functions (no network)."""
    # key derivation
    assert derive_aes_key("abcdefghijklmno", "0123456789abcdef", "md5") == \
        hashlib.md5(b"abcdefghijklmno0123456789abcdef").digest()
    assert derive_aes_key("x", "0123456789abcdef", "raw") == b"0123456789abcdef"
    # signature: deterministic vector (independent re-computation)
    sig = build_signature("key123", "secret456", "tok789", 1700000000000,
                          "GET", "", "v1.0/token?grant_type=1")
    expect = hmac.new(
        b"secret456",
        (b"key123" + b"tok789" + b"1700000000000" + b"GET\n"
         + hashlib.sha256(b"").hexdigest().encode() + b"\n\n"
         + b"/v1.0/token?grant_type=1"),
        hashlib.sha256,
    ).hexdigest().upper()
    assert sig == expect, "signature mismatch"
    assert len(sig) == 64 and sig == sig.upper()
    # device row parsing / masking / mac matching
    row = parse_device({"id": "abc123", "local_key": "k9k9k9k9k9k9k9k9",
                        "name": "  Plug  ", "mac": "AA:BB:CC:DD:EE:FF"})
    assert row == {"device_id": "abc123", "local_key": "k9k9k9k9k9k9k9k9",
                   "name": "Plug", "mac": "aa:bb:cc:dd:ee:ff",
                   "category": "", "product_name": "", "online": False}
    assert mask_key("0123456789abcdef") == "0**************f"
    assert match_by_mac([row], ["AA:BB:CC:DD:EE:FF"])["aa:bb:cc:dd:ee:ff"] is row
    assert "device_id" in build_inventory_snippet([row])
    print("selftest OK (offline)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extract Tuya device ids + local keys for openhome.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=HACS_HINT.format(
            ak=ENV_ACCESS_KEY, sk=ENV_SECRET, prog=sys.argv[0],
        ),
    )
    parser.add_argument("--mode", choices=("api", "hint"), default=None,
                        help="'api' queries the Tuya IoT Platform API; "
                             "'hint' prints the HACS tuya_local route "
                             "(default when no credentials are set)")
    parser.add_argument("--region", default="eu", choices=sorted(REGIONS),
                        help="Tuya data centre (default: eu — the account "
                             "of this household is Austrian)")
    parser.add_argument("--device-id", default=None,
                        help="any device id of the account; used to "
                             "resolve the uid when the token response "
                             "does not contain one")
    parser.add_argument("--macs", default=None,
                        help="comma-separated MAC list (e.g. from the "
                             "network audit) to match cloud devices "
                             "against LAN devices")
    parser.add_argument("--out", default=None,
                        help="write a YAML attrs snippet with the FULL "
                             "local keys to this file (SECRET — never "
                             "commit it!)")
    parser.add_argument("--reveal", action="store_true",
                        help="print full local keys instead of masking")
    parser.add_argument("--selftest", action="store_true",
                        help="run offline helper self-tests and exit")
    args = parser.parse_args(argv)

    if args.selftest:
        return _selftest()

    api_key = os.environ.get(ENV_ACCESS_KEY, "").strip()
    api_secret = os.environ.get(ENV_SECRET, "").strip()
    mode = args.mode or ("api" if api_key and api_secret else "hint")

    if mode == "hint":
        print(HACS_HINT.format(ak=ENV_ACCESS_KEY, sk=ENV_SECRET,
                               prog=sys.argv[0] or "tuya_key_extract.py"))
        if not api_key:
            return 0
        print("(credentials are set but --mode hint was requested)")
        return 0

    client = TuyaCloudClient(api_key, api_secret, region=args.region)
    try:
        client.get_token()
        if not client.uid and args.device_id:
            client.get_uid(args.device_id)
        devices = client.list_devices()
    except TuyaCloudError as err:
        print(f"error: {err}", file=sys.stderr)
        print("hint: check the credentials, the region (--region) and that "
              "your cloud project has API access enabled.", file=sys.stderr)
        return 1

    mac_map = {}
    if args.macs:
        mac_map = match_by_mac(devices, args.macs.split(","))

    print(f"{len(devices)} device(s) in account (region {args.region}):")
    for d in devices:
        key = d["local_key"] or "<missing>"
        shown = key if args.reveal else mask_key(key)
        ip_hint = ""
        if d["mac"] in mac_map:
            ip_hint = "  [audit MAC match]"
        print(f"  {d['device_id'] or '?':<22} {shown:<20} "
              f"{d['name'] or '(unnamed)':<28} {d['mac']}{ip_hint}")

    incomplete = [d for d in devices if not d["local_key"]]
    if incomplete:
        print(f"\nwarning: {len(incomplete)} device(s) returned no local_key "
              f"— try the HACS 'tuya_local' route for those.", file=sys.stderr)

    if args.out:
        snippet = build_inventory_snippet(
            [d for d in devices if d["local_key"]]
        )
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(snippet)
        print(f"\nwrote {args.out} — CONTAINS SECRETS, keep it out of git!")
    elif not args.reveal:
        print("\n(local keys masked — use --reveal or --out FILE for the "
              "full values)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
