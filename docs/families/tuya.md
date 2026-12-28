# Familie „tuya" — lokaler Betrieb ohne Cloud

Stand: Audit vom 26.12.2026 (`netzwerk-audit.md`, §8; Rohdaten
`/tmp/netaudit/devices_final.json`). Treiber:
`custom_components/openhome/drivers/tuya.py`, Key-Extraktion:
`scripts/tuya_key_extract.py`.

## Überblick

Von **17 Tuya-Geräten** im LAN 192.168.1.0/24 haben **13 Geräte TCP 6668
offen** — der Port des Tuya-Lokalen-Netzwerk-Protokolls (neuere Firmware
nutzt 6668 statt 6666; 6666/7000 sind bei allen geschlossen). Diese 13
werden von OpenHome **vollständig lokal** angesteuert, sobald Device-ID
und Local-Key im Inventory hinterlegt sind.

### Lokale Geräte (13) — werden von openhome gesteuert

| IP | MAC | Anmerkung |
|----|-----|-----------|
| 192.168.1.12 | `a4:e5:7c:a4:fa:14` | ESP-Gerät (Espressif), 6668 offen → vermutlich Tuya-Gerät mit ESP-Modul; Identität klären |
| 192.168.1.14 | `50:8b:b9:f5:b3:51` | rDNS `euto-v7-mib3oi-gp-25` |
| 192.168.1.26 | `a0:92:08:69:d2:5e` | |
| 192.168.1.30 | `70:89:76:e5:76:f0` | |
| 192.168.1.34 | `c4:82:e1:ce:68:8b` | |
| 192.168.1.39 | `84:e3:42:ab:18:95` | |
| 192.168.1.54 | `d8:c8:0c:52:fe:bf` | alter DHCP-Lease-Name `444201D25DB2-fritz-box` (gehört MAC von .37) |
| 192.168.1.60 | `84:e3:42:ad:af:24` | |
| 192.168.1.65 | `d0:82:eb:d0:1c:db` | rDNS = Device-ID-artige Zeichenkette `45363581cba43bd440c94c0dd4c66c53` |
| 192.168.1.66 | `a8:80:55:22:78:fb` | |
| 192.168.1.75 | `84:e3:42:aa:fa:d4` | |
| 192.168.1.79 | `c4:82:e1:25:24:b8` | |
| 192.168.1.82 | `fc:3c:d7:d9:09:e5` | |

### Cloud-only (5) — bewusst ausgeschlossen (kein Treiber)

| IP | MAC | Grund |
|----|-----|-------|
| 192.168.1.29 | `7c:f6:66:3e:19:e4` | ältere Firmware, kein lokaler Port (6666/6668/7000 geschlossen) |
| 192.168.1.41 | `7c:f6:66:3e:14:e9` | dito |
| 192.168.1.46 | `38:2c:e5:8c:ae:9e` | dito |
| 192.168.1.59 | `84:e3:42:ab:13:04` | dito |
| 192.168.1.62 | `84:e3:42:6c:46:e5` | dito |

Diese fünf Geräte laufen ausschließlich über die Tuya-Cloud (HA-Integration
„tuya", Konto `fjwieser@aon.at`) und werden in OpenHome nur mit
`local=False` in der Inventory gelistet. Ein Firmware-Update via
Smart-Life-App könnte bei ihnen den Local-Port öffnen — danach wäre eine
Nachrüstung als lokales Gerät möglich. Bis dahin: siehe
`docs/EXCLUSIONS.md`.

## Key-Extraktion (einmalig nötig)

Die Geräte senden auf Port 6668 **keinen Banner** und antworten nicht auf
unverschlüsselte Sonden — sie warten auf einen verschlüsselten Talk mit
dem **Local Key**. Pro Gerät werden zwei Werte aus dem Cloud-Konto
benötigt:

* `device_id` (16–20 Zeichen, auch „gwId" genannt)
* `local_key` (16 Zeichen)

Zwei Wege:

1. **CLI-Skript** `scripts/tuya_key_extract.py` (Tuya-IoT-Platform-API;
   API-Zugang des Kontos `fjwieser@aon.at` nötig — Cloud-Projekt unter
   iot.tuya.com anlegen und dort API-Zugang aktivieren):

   ```bash
   export TUYA_ACCESS_KEY="…"   # niemals hardcoden / niemals committen
   export TUYA_SECRET="…"
   python3 scripts/tuya_key_extract.py --region eu --out /tmp/tuya_keys.yaml
   ```

   Die Credentials kommen **ausschließlich** aus den Umgebungsvariablen
   `TUYA_ACCESS_KEY` / `TUYA_SECRET`. Local-Keys sind Secrets: die
   Ausgabe standardmäßig maskiert, `--reveal`/`--out` für Klartext
   (Ergebnisdatei **nicht** ins Repo legen!). `--selftest` prüft die
   Helper-Funktionen komplett offline.

2. **HACS-Integration „tuya_local"** (Nachfolger von LocalTuya): der
   Onboarding-Assistent extrahiert Device-IDs + Local-Keys direkt aus
   dem Cloud-Konto; Werte aus der Geräte-Info in die Inventory übernehmen.
   `tuya_key_extract.py --mode hint` gibt diese Anleitung aus.

Danach pro Gerät im Inventory (`devices/inventory.yaml`) setzen:

```yaml
attrs:
  device_id: "<16-20 Zeichen>"
  local_key: "<16 Zeichen>"
  tuya_version: "3.3"        # oder "3.4" — s. u.
```

## Protokoll (Tuya Local, TCP 6668)

Kurzfassung (Volltext der Recherche: Modul-Docstring in `tuya.py`):

* **Frame (55AA-Familie, 3.1–3.4):** Preheader `00 00 55 AA`, dann
  Header `>4I` = seqno/cmd/length (je u32, big endian), Payload-Region =
  Retcode (u32, 0 = OK) + Body, Trailer = CRC32 (≤ 3.3, +4 B) bzw.
  HMAC-SHA256 (≥ 3.4, +32 B), Suffix `00 00 AA 55`.
* **Body:** AES über das JSON-Payload. 3.2/3.3: 15-Byte-Versionsheader
  `b"3.3" + 12×0x00` im Klartext vorangestellt (außer bei
  `NO_PROTOCOL_HEADER_CMDS`); 3.4+: Header wird **mitverschlüsselt**,
  Frame-Trailer ist HMAC mit dem Session-Key.
* **Key-Derivation (wählbar via `attrs["tuya_key_derivation"]`):**
  * `md5` (ältere Firmware): `md5(device_id + local_key)`
  * `raw` (neuere Firmware): `local_key` direkt (16 Zeichen)
  * Default aus `attrs["tuya_version"]`: < 3.4 → `md5`, ≥ 3.4 → `raw`.
* **Cipher-Modus** (`attrs["tuya_cipher_mode"]`): `cbc` (Default,
  PKCS#7, Null-IV) oder `ecb` (der von tinytuya/pytuya am Wire genutzte
  Modus). `attrs["tuya_iv"]` (Hex) überschreibt das IV.
* **Handshake:** 3.3 ohne Handshake (direkte DP-Query). 3.4+:
  3-stufiger Session-Key-Handshake (Cmd 3/4/5): Nonces XOR → AES-ECB mit
  rohem Local-Key → Session-Key für alle weiteren Frames.
* **DP-Query:** Cmd `0x0A` (3.3) bzw. `0x10` `DP_QUERY_NEW` (3.4+);
  **Set:** Cmd `0x07` `CONTROL` bzw. `0x0D` `CONTROL_NEW` mit
  `{"dps": {"<dp>": <wert>}}` (ab 3.4 zusätzlich gewrappt in
  `{"protocol":5,"t":…,"data":{"dps":…}}`). JSON **ohne Leerzeichen**.
* **3.5/6699 (AES-GCM): nicht unterstützt** — Frames mit Preheader
  `00 00 66 99` werfen einen klaren `TuyaFrameError`.

## Entities

Minimal gehalten (Schema der DPs kommt nicht aus dem LAN):

* DP `bool` → `switch:<dp>` (writable)
* DP `int/float` → `sensor:<dp>`; wenn als schreibbar bekannt
  (`attrs["writable_dps"]`) zusätzlich `number:<dp>`
* DP `enum` (Options via `attrs["dp_options"]`) → `select:<dp>`
* DP `string` → `sensor:<dp>`; `raw`/Unbekannt → übersprungen
* Unit/Icon heuristisch aus dem DP-Namen (battery/temp/humidity/…),
  überschreibbar via `attrs["dp_units"]`, `attrs["dp_names"]`,
  `attrs["dp_types"]`.
* Skalierung: `attrs["dp_scale"] = {"<dp>": 10}` teilt/multipliziert
  Wert beim Lesen/Schreiben (Tuya „value"-DPs codieren z. B. 23,5 °C als
  235).

`async_command` dispatcht `switch:`/`number:`/`select:`-Keys auf
CONTROL/CONTROL_NEW. `probe()` macht nur einen TCP-6668-Check (+ optional
Handshake-Sniff) und raised nie; `async_update()` liefert bei Fehlern
eine leere Liste.

## Abhängigkeiten / Grenzen

* **`cryptography`** wird lazy importiert (nie auf Modul-Ebene) — der
  Maintainer muss es in `manifest.json` → `requirements` aufnehmen
  (`cryptography>=3.4` oder neuer); sonst meldet der Treiber beim ersten
  Zugriff einen klaren Fehler mit `pip install cryptography`-Hinweis.
* Keine Hintergrund-Heartbeats: der Hub pollt; bei abgebrochener
  Verbindung wird automatisch neu verbunden.
* Zigbee-Subdevices (`cid`) nicht unterstützt.
* DP-Typen/Namen/Options sind ohne Cloud nicht automatisch ermittelbar —
  die DP-Specifications der API (via `tuya_key_extract.py`) liefern
  Angleichungsmaterial (manuell in `attrs` pflegen).
* Exotische DP-Typen (Raw-Strings, Bitmaps) werden übersprungen oder
  als Sensor durchgereicht (TODO im Treiber).

## Test

```bash
cd openhome && python3 -m pytest tests/test_tuya.py -q
```

Offline-Synthetik (keine Netzwerkzugriffe): Frame-Packing/-Unpacking,
AES (CBC/ECB, beide Derivationen), Payload-Builder, Status-Normalisierung,
Session-Key-Mathematik, Entity-Mapping, Probe-Fehlerpfade.
