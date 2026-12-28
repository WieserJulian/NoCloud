# openhome — Plan: Status & Todos

Stand: 28.12.2026 · Projekt: `/home/wiju/dev/HomeAssistant/openhome`

Hub-artige Home-Assistant-Custom-Integration, die die beim Netzwerk-Audit
(`netzwerk-audit.md`, 108 Geräte in 192.168.1.0/24) gefundenen Geräte
**vollständig lokal** verwaltet — nur die truly lokal steuerbaren werden
gesteuert, Cloud-only-Geräte sind dokumentiert (`docs/EXCLUSIONS.md`).

---

## ✅ Status: fertig (v0.1.0)

### Kern (Pure Logic, ohne HA-Import testbar)
| Datei | Inhalt |
|---|---|
| `const.py` / `models.py` | API-Vertrag: Familien-Registry, `OpenHomeDevice`, `OpenHomeEntity`, `EntityType` |
| `registry.py` | lädt `inventory.yaml` (Listen- + Wrapper-Format), Ignore-Liste, Live-State-Merging |
| `discovery.py` | reine asyncio TCP-Port-Scans pro Familie, nie werfend |
| `coordinator.py` | `HubEngine`: Poll-Zyklus, In-Place-Mutation, Unavailable-Markierung, Fehler-Isolation pro Gerät |
| `api.py` | `OpenHomeHub`-Fassade: Queries, Command-Dispatch, Listener-Fanout |

### HA-Einbindung
- `__init__.py` (Setup/Unload, `scan_now`-Service, `openhome_updated`-Event), `config_flow.py` (User- + Options-Flow), 8 Entity-Plattformen (`sensor`/`switch`/`binary_sensor`/`climate`/`number`/`select`/`button`/`camera`) + `entity.py`-Basis, `strings.json` + `translations/de.json`, `services.yaml`, `manifest.json` (Requirements: aiohttp, paho-mqtt, cryptography)

### Familiendreiber (7)
| Driver | Geräte | Protokoll | Tests |
|---|---|---|---|
| `shelly.py` | 11 | RPC/HTTP, Gen1-Fallback, Gen3-Auth optional, Momentary | 39 |
| `meross.py` | 11 | lokales MQTT (1883), AES-128-CBC-Option, Key einmalig extrahieren | 56 |
| `tuya.py` | 13 lokal (+5 cloud-only) | TCP 6668, v3.3/3.4 + Session-Key-Verhandlung | 90 |
| `camera_rtsp.py` | 7 | RTSP + Snapshot (Dahua/Tapo), `.131`-ONVIF-Bug umgangen | 29 |
| `energy.py` | 4 | Fronius Solar-API; KEBA Best-Effort + opt. Modbus | 46 |
| `climate.py` | 4 | Luxtronik Modbus (schreibbar), Dyson/Miele/Climax read-only | 55 |
| `infra.py` | 18 | Synology DSM, UniFi, APC, TP-Link (XOR-Protokoll korrigiert), FRITZ!Box | 73 |

### Inventory & Doku
- `devices/inventory.yaml`: 108 Geräte, deterministisch aus `/tmp/netaudit/devices_final.json` via `scripts/build_inventory.py` (71 lokal / 37 cloud-only)
- `README.md`, `docs/EXCLUSIONS.md`, `docs/families/*.md` (7 Familien, Deutsch)
- `scripts/tuya_key_extract.py` (einmalige Local-Key-Extraktion), `scripts/deploy_to_ha.sh`

### Entdeckung & Übernahme (28.12.2026)
- `fingerprint.py` — Banner-Fingerprinting unbekannte Hosts (read-only HTTP-GET, Signatur-Tabelle, timeout-begrenzt, nie werfend, stdlib-only)
- `adoption.py` — reine Hilfsfunktionen: Gerät bauen/übernehmen/ablehnen, Kandidaten-Delta
- `HubEngine`: `pending_adoptions`, `rejected_ips`, Rate-Limit pro Sitzung (je Host einmal)
- Services `openhome.adopt_device` / `openhome.reject_device` — persistiert in der Config-Entry (`adopted_devices`/`rejected_ips`), überlebt Neustarts + Integration-Updates
- Event `openhome_unknown_devices` + Diagnose-Sensor `sensor.openhome_pending_adoptions`
- Doku: `docs/ENTDECKUNG.md` + README-Abschnitt; Version 0.2.0

### Verifikation (alles grün)
- **500/500 pytest** — komplett offline, kein echter Netzwerkzugriff (430 Basis + 70 Entdeckung/Übernahme)
- `compileall` sauber, alle JSONs validiert
- Smoke: Inventory lädt, Hub mit 7 Treibern konstruierbar, **68 pollbare Geräte**, keine Familie ohne Treiber
- Integrationsschlichter erledigt: Climate-Key-Mapping (`hvac_mode`→`climate:main`), Inventory-Wrapper im Registry, Manifest-Requirements
- Repo initialisiert (28.12.2026): `main`, erster Commit `42d38f9`, CI-Workflow `tests.yml` (compileall + pytest, Python 3.12), `CODEOWNERS`/`requirements_test.txt` angelegt

### Nicht von openhome gesteuert (bewusst)
- `.151` BL-NET → `ta_blnet`, `.125` Samsung AC → `samsung_ac_local`, `.126` WiNET → `winet` (eigene Integrationen)
- 37 Cloud-only-Geräte (Echo ×10, Smart-TV, Fire TV, Dreame, Orbit, DREO ×2, BroadLink, SMARTFOX, ESP ×3, Smartphone, Tuya ohne 6668 ×5)

### Veröffentlichung (28.12.2026)
- GitHub (öffentlich): https://github.com/WieserJulian/OpenHome — MIT-Lizenz (bereits auf GitHub angelegt), Remote `origin` gesetzt
- HACS: `hacs.json`/`manifest.json` auf Version **0.2.0** (Discovery-Übernahme), Tag `v0.2.0`
- Hinweis: Das Repo enthält das echte Inventar (IPs/MACs/Namen der 108 Geräte) — by design, da `devices/inventory.yaml` mit der Integration ausgeliefert wird; keine Secrets enthalten (durch `tests/test_inventory.py` erzwungen)

---

## 📋 Todos

### Vor Inbetriebnahme (muss der User einmalig machen)
- [ ] **Zugangsdaten/Keys als `device.attrs`** pflegen (Niemand hardcodiert sie im Repo):
  - [ ] Shelly Gen3 (`.165` Pro 4PM, `.174`/`.176` Mini G3): `shelly_username`/`shelly_password`
  - [ ] Meross ×11: Local-Keys extrahieren (meross_lan oder Cloud-API) → `local_key`; **Achtung Koexistenz** mit bestehender `meross_lan`-Integration (nicht parallel dasselbe Gerät schalten)
  - [ ] Tuya ×13: Local-Keys via `scripts/tuya_key_extract.py` (Tuya-IoT-API-Credentials als Env-Variablen) oder HACS `tuya_local`
  - [ ] Kameras `.131/.133/.135/.137/.141/.142/.143`: `rtsp_user`/`rtsp_pass`
  - [ ] Synology `.7/.8/.9`: `dsm_user`/`dsm_pass`; UniFi: `unifi_token`; FRITZ!Box `.254`: `fritz_user`/`fritz_pass`
  - [ ] Luxtronik `.150`: `luxtronik_registers` (mode/set_temp-Leseregel + optionale Schreib-Register)
  - [ ] Dyson `.48`: auth nur wenn Credential-Extraktion gelingt — sonst bleibt es read-only/unavailable (ehrlich dokumentiert)
- [ ] **Deployen**: `scripts/deploy_to_ha.sh <HA_CONFIG_DIR> [user@host]` oder als HACS-Repo einbinden → HA-Neustart → „OpenHome (Local)" in der UI einrichten

### Erste echte Tests (nach Deploy, im LAN)
- [ ] Discovery-Smoke: Subnetz-Scan findet die inventarisierten hosts (Ports-Match vs. Audit)
- [ ] Pro Familie 1 Gerät gegen echte Hardware verifizieren (probe → update → command): Shelly `.166`, Meross `.19`, Tuya `.14`, Dahua `.133`, Fronius `.160`, Luxtronik `.150`, Synology `.7`
- [ ] Shelly Gen3-Auth-Verhalten an `.165` prüfen (401-Pfad vs. creds)
- [ ] Tuya-Handshake an echtem Gerät: v3.3 vs. v3.4 / Session-Key-Pfad, DP-Mapping gegen reale DP-Typen justieren
- [ ] KEBA `.161/.162`: echten Status-Endpoint finden (`keba_endpoints` attrs nachschärfen); Schreib-Endpoint nur setzen wenn verifiziert
- [ ] UniFi `.238–.248`: Token-Flow + Geraete-Stats gegen echten Controller testen
- [ ] Entity-Namen/Icons/Units im UI durchgehen, fehlende `device_class`/`state_class` nachziehen

### Code-Qualität / Features (offen)
- [x] Git-Init + erster Commit (Branch `main` wie Nachbarprojekte; Commit `42d38f9`; `.gitignore`, `.github/CODEOWNERS` → `@WieserJulian`, `requirements_test.txt`; lokale Agent-Config `.opencode/`/`opencode.jsonc` ignoriert)
- [ ] mDNS/SSDP-Discovery ergänzen (aktuell TCP-Scan + HTTP-Fingerprinting; mDNS/SSDP weiterhin offen, z.B. Shelly/FRITZ!Box advertise)
- [ ] Entity-Lebenszyklus: aktuell werden entfallene Entities nie entfernt (bewusst, stabile IDs) — optional „entfernen nach N Zyklen offline"
- [ ] Tuya: DP-Typ-Abdeckung für exotische Typen (enum-Bereiche, Text-Felder) erweitern
- [ ] Climate: Dyson-MQTT mit extrahierten Credentials + Miele-Auth-Flowvertiefung (falls lokal möglich)
- [ ]infra: APC via SNMP (statt HTTP-Scrape) falls NUT-Karte es erlaubt; TP-Link nur falls Protokoll-Firmware alt genug
- [ ] HA-Tests mit `pytest-homeassistant-custom-component` (echte Integration-Tests für config_flow/platforms — aktuell nur Pure-Logic getestet)
- [x] CI (GitHub Actions: compileall + pytest) analog zu den Nachbarprojekten (`.github/workflows/tests.yml`, Python 3.12, `PYTHONPATH=. pytest`)
- [ ] README um real getestete Status-Spalte ergänzen (nach LAN-Verifikation)

### Backlog (Ideen)
- [ ] Szenen/Automation-Helper: `openhome_updated`-Event für Automationsnutzen ausbauen
- [ ] Diagnostics-Support (`homeassistant.helpers.diagnostic`) für Bugreports
- [ ] Inventory-Neugenerierung als Service/Automatin (Audit ist Momentaufnahme)
- [ ] Energy: Fronius-Ohmpilot-Modus (`.158`) falls Modell bestätigt — EVU-Preise/Tarife optional

---

## Dateien-Übersicht (Ownership-Register)

- **Kern (Main-Agent):** `const.py`, `models.py`, `registry.py`, `discovery.py`, `fingerprint.py`, `adoption.py`, `coordinator.py`, `api.py`, `__init__.py`, `config_flow.py`, `entity.py`, 8 Plattformen, `strings.json`, `translations/`, `services.yaml`, `manifest.json`, `hacs.json`, `docs/ENTDECKUNG.md`, `tests/conftest.py`, `tests/test_{registry,discovery,coordinator,api,fingerprint,adoption,discovery_adoption}.py`, `scripts/deploy_to_ha.sh`
- **Familien-Agenten:** je `drivers/<familie>.py`, `docs/families/<familie>.md`, `tests/test_<familie>.py` (tuya zusätzlich `scripts/tuya_key_extract.py`)
- **Inventory-Agent:** `scripts/build_inventory.py`, `devices/inventory.yaml`, `README.md`, `docs/EXCLUSIONS.md`, `tests/test_inventory.py`