#!/usr/bin/env python3
"""Build devices/inventory.yaml for the OpenHome (Local) integration.

Reads the network-audit export (default: /tmp/netaudit/devices_final.json)
and maps every device to an OpenHome family according to the vendor/model
rules documented in README.md. Cloud-only or unidentifiable devices are kept
in the inventory with ``local: false`` plus a reason; they are documented in
docs/EXCLUSIONS.md and are NOT controlled by OpenHome.

Usage:
    python3 scripts/build_inventory.py [SOURCE_JSON] [-o OUTPUT_YAML]

The output is deterministic: devices are sorted by numeric IP.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # .../openhome
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from custom_components.openhome_local import const  # noqa: E402
except Exception:  # pragma: no cover - fall back to minimal constants
    const = None

DEFAULT_SUBNET = "192.168.1.0/24"
DEFAULT_SOURCE = Path("/tmp/netaudit/devices_final.json")
DEFAULT_OUTPUT = ROOT / "devices" / "inventory.yaml"

# Fallbacks (only used if const.py is not importable); keep in sync manually.
FAMILY_IDS = [
    "shelly", "meross", "tuya", "camera", "energy", "climate", "infra",
]
CLOUD_ONLY_REASONS = {
    "echo": "Amazon Echo — Alexa-Cloud zwingend, Mikrofon-Geraet.",
    "smarttv": "Samsung Smart-TV / Fire TV — Cloud-Dienste (Alexa/Mirroring).",
    "dreame": "Dreame — nur Dreame-Cloud.",
    "orbit": "Orbit Bewaesserung — nur Orbit-Cloud.",
    "dreo": "DREO — nur DREO-Cloud.",
    "broadlink": "BroadLink — nur eCloud.",
    "smartfox": "SMARTFOX — Cloud-Endpunkt im Firmware-JS bestaetigt.",
    "unknown_esp": "Unbekannte ESP-Geraete — Identitaet unklar.",
}

TUYA_NO_LOCAL_REASON = "kein lokaler Port 6668 — nur Tuya-Cloud"
UNASSIGNED_REASON = "unzugeordnet/pruefen"

# Devices owned by existing dedicated integrations (NOT controlled by openhome_local).
OWN_INTEGRATION = {
    "bl-net": ("ta_blnet", "BL-NET"),
    "samsung ac": ("samsung_ac_local", "Samsung-Klimageraet"),
    "winet": ("winet", "WiNET"),
}


def _cloud_reason(family: str) -> str:
    if const is not None and family in const.CLOUD_ONLY_FAMILIES:
        return const.CLOUD_ONLY_FAMILIES[family]
    return CLOUD_ONLY_REASONS.get(family, "")


def _known_families() -> set[str]:
    if const is not None:
        return set(const.FAMILIES) | set(const.CLOUD_ONLY_FAMILIES)
    return set(FAMILY_IDS) | set(CLOUD_ONLY_REASONS)


def classify(dev: dict) -> dict:
    """Map one audit record to an inventory entry (OpenHomeDevice schema).

    Returns a dict with keys: family, local, cloud_only_reason, notes.
    """
    vendor = (dev.get("vendor") or "").lower()
    model = (dev.get("model") or "").lower()
    name = (dev.get("name") or "").lower()
    hay = f"{vendor} {model} {name}"
    ports = dev.get("ports") or []
    has_tuya_local_port = 6668 in ports

    # --- 1) Devices owned by existing dedicated integrations ---------------
    if "bl-net" in hay or "uvr1611" in hay:
        return _entry(dev, "", True, "",
                      "Bestehende eigene Integration: ta_blnet — "
                      "wird von openhome_local NICHT gesteuert.")
    if "winet" in hay:
        return _entry(dev, "", True, "",
                      "Bestehende eigene Integration: winet — "
                      "wird von openhome_local NICHT gesteuert. Aktuell offline.")
    if "samsung" in hay and ("klimager" in hay or "ar50f" in hay):
        return _entry(dev, "", True, "",
                      "Bestehende eigene Integration: samsung_ac_local — "
                      "wird von openhome_local NICHT gesteuert.")

    # --- 2) Cloud-only families (documented, NOT controlled) ---------------
    if "echo" in model and "amazon" in hay:
        return _entry(dev, "echo", False, _cloud_reason("echo"), "")
    if "smart-tv" in model or "fire tv" in model:
        return _entry(dev, "smarttv", False, _cloud_reason("smarttv"), "")
    if "dreame" in hay:
        return _entry(dev, "dreame", False, _cloud_reason("dreame"), "")
    if "orbit" in hay:
        return _entry(dev, "orbit", False, _cloud_reason("orbit"), "")
    if "dreo" in hay:
        return _entry(dev, "dreo", False, _cloud_reason("dreo"), "")
    if "broadlink" in hay:
        return _entry(dev, "broadlink", False, _cloud_reason("broadlink"), "")
    if "smartfox" in hay:
        return _entry(dev, "smartfox", False, _cloud_reason("smartfox"), "")

    # --- 3) Shelly (vendor is Espressif, so check BEFORE the ESP rule) -----
    if "shelly" in hay:
        return _entry(dev, "shelly", True, "", "")

    # --- 3b) Meross (local MQTT after one-time key extraction) -------------
    if "meross" in hay:
        return _entry(dev, "meross", True, "", "")

    # --- 4) Tuya: local protocol on port 6668, else cloud-only -------------
    if "tuya" in hay:
        if has_tuya_local_port:
            return _entry(dev, "tuya", True, "",
                          "Lokales Protokoll (TCP 6668) — Local-Key noetig.")
        return _entry(dev, "tuya", False, TUYA_NO_LOCAL_REASON,
                      "Aeltere Firmware; FW-Update koennte lokale API oeffnen.")

    # --- 5) ESP devices: Tuya module when 6668 is open, else unknown -------
    if "espressif" in hay or "esp" in model:
        if has_tuya_local_port:
            return _entry(dev, "tuya", True, "",
                          "Port 6668 offen — vermutlich Tuya-Geraet "
                          "mit ESP-Modul.")
        return _entry(dev, "unknown_esp", False, _cloud_reason("unknown_esp"),
                      "Identitaet klaeren (ESPHome? Fremdgeraet?).")

    # --- 6) Cameras (Dahua/Tapo) -------------------------------------------
    if any(k in hay for k in ("dahua", "tapo", "kamera", "camera")):
        return _entry(dev, "camera", True, "", "")

    # --- 7) Energy (Fronius/KEBA) ------------------------------------------
    if "fronius" in hay or "keba" in hay:
        return _entry(dev, "energy", True, "", "")

    # --- 8) Climate (Luxtronik/Dyson/Miele/Climax) -------------------------
    if any(k in hay for k in ("luxtronik", "dyson", "miele", "climax")):
        return _entry(dev, "climate", True, "", "")

    # --- 9) Infrastructure --------------------------------------------------
    if any(k in hay for k in ("synology", "ubiquiti", "unifi", "fritz", "avm")):
        return _entry(dev, "infra", True, "", "")
    if "apc" in vendor:
        return _entry(dev, "infra", True, "", "")
    if "tp-link" in hay or "tp link" in hay:
        if "switch" in model or "plug" in model:
            return _entry(dev, "infra", True, "", "")
        # Unidentified TP-Link device (e.g. offline) -> unassigned below.

    # --- 10) Fallback: unassigned -------------------------------------------
    note = ""
    if "smartphone" in model:
        note = "Privates Endgeraet (randomized MAC) — keine Integration."
    elif "drucker" in (dev.get("cat") or "").lower() or "hp " in vendor:
        note = "Drucker — lokaler Druck moeglich, nicht Teil von openhome_local."
    elif "internetradio" in model:
        note = "Internetradio — braucht Streaming-Dienste (Cloud)."
    elif "offline" in model:
        note = "Offline — Identitaet unklar."
    return _entry(dev, "", False, UNASSIGNED_REASON, note)


def _entry(dev: dict, family: str, local: bool, reason: str, note: str) -> dict:
    """Assemble one inventory record from an audit record + classification."""
    return {
        "ip": dev["ip"],
        "mac": dev.get("mac", ""),
        "family": family,
        "model": dev.get("model", ""),
        "name": dev.get("name", ""),
        "area": "",  # filled in by the user / HA areas
        "ports": list(dev.get("ports") or []),
        "local": local,
        "cloud_only_reason": reason,
        "notes": note,
    }


def ip_sort_key(ip: str) -> tuple:
    """Sort key for deterministic IP ordering (numeric, not lexicographic)."""
    try:
        return tuple(int(p) for p in ip.split("."))
    except ValueError:
        return (999, 999, 999, 999)


def dump_yaml(devices: list[dict], source: str) -> str:
    """Serialize the inventory to YAML. Uses PyYAML when available."""
    meta = {
        "generated_by": "scripts/build_inventory.py",
        "source": source,
        "subnet": DEFAULT_SUBNET,
        "device_count": len(devices),
    }
    try:
        import yaml  # type: ignore
    except ImportError:
        return _dump_yaml_manual(meta, devices)
    header = (
        "# OpenHome (Local) device inventory — generated, do not edit by hand.\n"
        "# Regenerate with: python3 scripts/build_inventory.py\n"
        "# Schema: custom_components/openhome_local/models.py::OpenHomeDevice\n"
    )
    body = yaml.safe_dump(
        {"meta": meta, "devices": devices},
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=100,
    )
    return header + body


def _q(s: str) -> str:
    """Quote a scalar for the manual YAML fallback emitter."""
    if s == "":
        return '""'
    needs = any(c in s for c in ':#{}[],&*!|>\'"%@`') or s != s.strip()
    if needs:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _dump_yaml_manual(meta: dict, devices: list[dict]) -> str:
    """Minimal YAML emitter used when PyYAML is not installed."""
    lines = [
        "# OpenHome (Local) device inventory — generated, do not edit by hand.",
        "# Regenerate with: python3 scripts/build_inventory.py",
        "# Schema: custom_components/openhome_local/models.py::OpenHomeDevice",
        "meta:",
    ]
    for k, v in meta.items():
        lines.append(f"  {k}: {_q(str(v))}" if isinstance(v, str) else f"  {k}: {v}")
    lines.append("devices:")
    for dev in devices:
        lines.append(f"  - ip: {_q(dev['ip'])}")
        lines.append(f"    mac: {_q(dev['mac'])}")
        lines.append(f"    family: {_q(dev['family'])}")
        lines.append(f"    model: {_q(dev['model'])}")
        lines.append(f"    name: {_q(dev['name'])}")
        lines.append('    area: ""')
        ports = dev["ports"]
        lines.append("    ports: [" + ", ".join(str(p) for p in ports) + "]"
                     if ports else "    ports: []")
        lines.append(f"    local: {'true' if dev['local'] else 'false'}")
        lines.append(f"    cloud_only_reason: {_q(dev['cloud_only_reason'])}")
        lines.append(f"    notes: {_q(dev['notes'])}")
    return "\n".join(lines) + "\n"


def print_summary(devices: list[dict]) -> None:
    """Print per-family counts and the local vs cloud-only split."""
    families = sorted({d["family"] for d in devices})
    # Stable display order: known local families first, then cloud-only,
    # then unassigned ("").
    order = [f for f in FAMILY_IDS if f in families]
    order += [f for f in families if f not in order]
    print("Devices per family:")
    for fam in order:
        subset = [d for d in devices if d["family"] == fam]
        loc = sum(1 for d in subset if d["local"])
        label = fam if fam else "(ohne Familie)"
        print(f"  {label:<14} {len(subset):>3}  ({loc} local, {len(subset) - loc} cloud-only/offen)")
    total = len(devices)
    local = sum(1 for d in devices if d["local"])
    print(f"Total: {total} devices | local: {local} | "
          f"cloud-only/unassigned: {total - local}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", nargs="?", default=str(DEFAULT_SOURCE),
                        help=f"Audit JSON to read (default: {DEFAULT_SOURCE})")
    parser.add_argument("-o", "--output", default=str(DEFAULT_OUTPUT),
                        help=f"Inventory YAML to write (default: {DEFAULT_OUTPUT})")
    args = parser.parse_args(argv)

    source = Path(args.source)
    if not source.is_file():
        print(f"Error: audit JSON not found: {source}", file=sys.stderr)
        print("Run the network audit first or pass an explicit source path.",
              file=sys.stderr)
        return 1

    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Error: cannot read/parse {source}: {exc}", file=sys.stderr)
        return 1

    if not isinstance(raw, list) or not raw:
        print(f"Error: {source} does not contain a non-empty device list.",
              file=sys.stderr)
        return 1

    known = _known_families()
    devices = []
    for dev in raw:
        if "ip" not in dev:
            print(f"Warning: skipping record without 'ip': {dev!r}",
                  file=sys.stderr)
            continue
        entry = classify(dev)
        if entry["family"] not in known | {""}:
            print(f"Warning: unknown family {entry['family']!r} "
                  f"for {entry['ip']}", file=sys.stderr)
        if not entry["local"] and not entry["cloud_only_reason"]:
            # Defensive: schema requires a reason whenever local is False.
            entry["cloud_only_reason"] = UNASSIGNED_REASON
        devices.append(entry)

    devices.sort(key=lambda d: ip_sort_key(d["ip"]))

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(dump_yaml(devices, str(source)), encoding="utf-8")

    print(f"Inventory written to {output} ({len(devices)} devices)")
    print()
    print_summary(devices)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())