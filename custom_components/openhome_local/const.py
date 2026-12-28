"""Constants for the OpenHome (Local) integration.

OpenHome is a hub-style Home Assistant integration that discovers and manages
*locally controllable* IoT devices on the LAN. Devices that fundamentally
require a vendor cloud (e.g. Amazon Echo, Dreame, SMARTFOX) are listed in the
inventory but flagged ``local=False`` and are NOT controlled by OpenHome — they
are documented in ``docs/EXCLUSIONS.md`` instead.

Family ids used across the codebase:
"""
from __future__ import annotations

from typing import Final

DOMAIN: Final = "openhome_local"

# --- config entry keys ---
CONF_SUBNET: Final = "subnet"                      # e.g. "192.168.1.0/24"
CONF_ENABLED_FAMILIES: Final = "enabled_families"  # list[str] of family ids
CONF_SCAN_INTERVAL: Final = "scan_interval"        # seconds
CONF_IGNORED_IPS: Final = "ignored_ips"            # list[str]
CONF_ADOPTED_DEVICES: Final = "adopted_devices"    # list[dict] user-adopted hosts
CONF_REJECTED_IPS: Final = "rejected_ips"          # list[str] never fingerprinted
CONF_AUTO_ADOPT: Final = "auto_adopt"              # bool: adopt high-confidence hosts

DEFAULT_SUBNET: Final = "192.168.1.0/24"
DEFAULT_SCAN_INTERVAL: Final = 60
DEFAULT_IGNORED_IPS: Final = []  # ships empty - real hosts are
# user-specific; add them via the ignored_ips option
DEFAULT_AUTO_ADOPT: Final = True

# --- bundled inventory (relative to this package dir) ---
INVENTORY_RELPATH: Final = "devices/inventory.yaml"

# --- family registry -------------------------------------------------------
# id -> (friendly name, truly-local-capable?, notes)
# ``local`` False => cloud-only; OpenHome will not try to control it.
FAMILIES: Final[dict[str, dict]] = {
    "shelly": {
        "name": "Shelly",
        "local": True,
        "driver": "shelly",
        "note": "Lokale HTTP-API (Gen1/2/3); keine Cloud noetig.",
    },
    "meross": {
        "name": "Meross",
        "local": True,
        "driver": "meross",
        "note": "Lokales MQTT nach einmaliger Key-Extraktion; danach cloud-frei.",
    },
    "tuya": {
        "name": "Tuya",
        "local": True,
        "driver": "tuya",
        "note": "Lokales Protokoll auf Port 6668 mit Local-Key; 12/17 Geraete.",
    },
    "camera": {
        "name": "IP-Kameras (Dahua/Tapo)",
        "local": True,
        "driver": "camera_rtsp",
        "note": "Lokales RTSP/Snapshot; keine Cloud noetig.",
    },
    "energy": {
        "name": "Energie (Fronius/KEBA)",
        "local": True,
        "driver": "energy",
        "note": "Lokale Solar-API / Modbus / REST.",
    },
    "climate": {
        "name": "Heizung/Klima (Luxtronik/Dyson/Miele/Climax)",
        "local": True,
        "driver": "climate",
        "note": "Lokal via Modbus/MQTT/HTTP; BL-NET/Samsung/WINET nutze bestehende Integrationen.",
    },
    "infra": {
        "name": "Infrastruktur (Synology/UniFi/UPS/TP-Link)",
        "local": True,
        "driver": "infra",
        "note": "Lokale APIs (DSM, UniFi, NUT, Web-Switch).",
    },
}

# Families that are cloud-only and therefore excluded from local control.
CLOUD_ONLY_FAMILIES: Final[dict[str, str]] = {
    "echo": "Amazon Echo — Alexa-Cloud zwingend, Mikrofon-Geraet.",
    "smarttv": "Samsung Smart-TV / Fire TV — Cloud-Dienste (Alexa/Mirroring).",
    "dreame": "Dreame — nur Dreame-Cloud.",
    "orbit": "Orbit Bewaesserung — nur Orbit-Cloud.",
    "dreo": "DREO — nur DREO-Cloud.",
    "broadlink": "BroadLink — nur eCloud.",
    "smartfox": "SMARTFOX — Cloud-Endpunkt im Firmware-JS bestaetigt.",
    "unknown_esp": "Unbekannte ESP-Geraete — Identitaet unklar.",
}

# Families eligible for AUTOMATIC adoption of high-confidence fingerprints:
# locally controllable families only, never cloud-only ones. Hints outside
# this set (or confidence below "high") only become pending candidates.
AUTO_ADOPT_FAMILIES: Final[frozenset] = frozenset(
    family_id
    for family_id, meta in FAMILIES.items()
    if meta.get("local") and family_id not in CLOUD_ONLY_FAMILIES
)

# Event bus
EVENT_OPENHOME_UPDATED: Final = f"{DOMAIN}_updated"
EVENT_OPENHOME_UNKNOWN: Final = f"{DOMAIN}_unknown_devices"