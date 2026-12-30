# NoCloud (Domain `openhome_local`) — Plan: Status & Todos

Stand: 30.12.2026 (v0.2.4 — Config-Flow-Fix: Setup-Absenden scheiterte an „value should be a string")

Hub-artige Home-Assistant-Custom-Integration, die die beim Netzwerk-Audit
(108 Geräte in 192.168.1.0/24, 26.12.2026) gefundenen Geräte
**vollständig lokal** verwaltet — nur die truly lokal steuerbaren werden
gesteuert, Cloud-only-Geräte sind dokumentiert (`docs/EXCLUSIONS.md`).

---

## ✅ Status: fertig (v0.2.4 — Config-Flow-Fix + Release)

### Kern (Pure Logic, ohne HA-Import testbar)
| Datei | Inhalt |
|---|---|
| `const.py` / `models.py` | API-Vertrag: Familien-Registry, `OpenHomeDevice`, `OpenHomeEntity`, `EntityType` |
| `registry.py` | lädt `inventory.yaml` (Listen- + Wrapper-Format), Ignore-Liste, Live-State-Merging |
| `discovery.py` | reine asyncio TCP-Port-Scans pro Familie, nie werfend |
| `coordinator.py` | `HubEngine`: Poll-Zyklus, In-Place-Mutation, Unavailable-Markierung, Fehler-Isolation pro Gerät |
| `api.py` | `OpenHomeHub`-Fassade: Queries, Command-Dispatch, Listener-Fanout |

### HA-Einbindung
- `__init__.py` (Setup/Unload, `scan_now`-Service, `openhome_local_updated`-Event), `config_flow.py` (User- + Options-Flow), 8 Entity-Plattformen (`sensor`/`switch`/`binary_sensor`/`climate`/`number`/`select`/`button`/`camera`) + `entity.py`-Basis, `strings.json` + `translations/de.json`, `services.yaml`, `manifest.json` (Requirements: aiohttp, paho-mqtt, cryptography)

### Familiendreiber (7)
| Driver | Geräte | Protokoll | Tests |
|---|---|---|---|
| `shelly.py` | 11 | RPC/HTTP, Gen1-Fallback, Gen3-Auth optional, Momentary | 39 |
| `meross.py` | 11 | lokales MQTT (1883), AES-128-CBC-Option, Key einmalig extrahieren | 56 |
| `tuya.py` | 13 lokal (+5 cloud-only) | TCP 6668, v3.3/3.4 + Session-Key-Verhandlung | 90 |
| `camera_rtsp.py` | 7 | RTSP + Snapshot (Dahua/Tapo), credential-freie Entity-URLs (vollständige URL nur intern, bedarfsgerecht), Snapshot mit Basic-Auth-Header, ONVIF-Bug-Marker | 55 (+17 Entity-Tests) |
| `energy.py` | 4 | Fronius Solar-API; KEBA Best-Effort + opt. Modbus | 46 |
| `climate.py` | 4 | Luxtronik Modbus (schreibbar), Dyson/Miele/Climax read-only | 55 |
| `infra.py` | 18 | Synology DSM, UniFi, APC, TP-Link (XOR-Protokoll korrigiert), FRITZ!Box | 73 |

### Inventory & Doku
- `devices/inventory.yaml`: 108 Geräte, deterministisch aus `/tmp/netaudit/devices_final.json` via `scripts/build_inventory.py` (71 lokal / 37 cloud-only)
- `README.md`, `docs/EXCLUSIONS.md`, `docs/families/*.md` (7 Familien, Deutsch)
- `scripts/tuya_key_extract.py` (einmalige Local-Key-Extraktion), `scripts/deploy_to_ha.sh`

### Entdeckung & Übernahme + Setup-Sweep (28.12.2026)
- `fingerprint.py` — Banner-Fingerprinting unbekannte Hosts (read-only HTTP-GET, Signatur-Tabelle, timeout-begrenzt, nie werfend, stdlib-only)
- `adoption.py` — reine Hilfsfunktionen: Gerät bauen/übernehmen/ablehnen, Kandidaten-Delta, `adopt_guard` (Ignore-/Reject-/Inventar-IPs)
- `HubEngine`: `pending_adoptions`, `rejected_ips`, Rate-Limit pro Sitzung (je Host einmal); **Setup-Sweep**: erster Scan-Zyklus startet sofort bei jedem Setup/Neustart (non-blocking)
- **Auto-Adopt**: hoch konfidente Treffer lokal-fähiger Familien werden automatisch übernommen (Option `auto_adopt`, Default `true`); unsichere bleiben Kandidaten
- Services `openhome_local.adopt_device` / `openhome_local.reject_device` — persistiert in der Config-Entry (`adopted_devices`/`rejected_ips`), überlebt Neustarts + Integration-Updates
- Event `openhome_local_unknown_devices` + Diagnose-Sensor „Ausstehende Geräte" (`sensor.ausstehende_geraete`, Translations-Key `pending_adoptions`)
- Doku: `docs/ENTDECKUNG.md` + README-Abschnitt (umgeschrieben: Inventar optional, Setup-Sweep, Auto-Adopt); Version 0.2.0
- Limitation (dokumentiert): ein auto-übernommenes Gerät lässt sich nicht per `reject_device` entfernen (Config-Entry-Eintrag manuell löschen)

### Verifikation (alles grün)
- **651/651 pytest** — komplett offline, kein echter Netzwerkzugriff (v0.1.0: 500; + Setup-Sweep/Review-Fixes: 565; + Camera-Fixes H1/H2/M1: 596; + B4/B5-Härtung: 624; + Config-Flow-Regressionstests: 651)
- `compileall` sauber, alle JSONs validiert (strings.json ≡ translations/de.json, Key-Sets identisch)
- Smoke: Inventory lädt, Hub mit 7 Treibern konstruierbar, **68 pollbare Geräte**, keine Familie ohne Treiber
- Integrationsschlichter erledigt: Climate-Key-Mapping (`hvac_mode`→`climate:main`), Inventory-Wrapper im Registry, Manifest-Requirements
- Repo initialisiert (28.12.2026): `main`, erster Commit `42d38f9`, CI-Workflow `tests.yml` (compileall + pytest, Python 3.12), `CODEOWNERS`/`requirements_test.txt` angelegt

### Nicht von NoCloud gesteuert (bewusst)
- BL-NET → `ta_blnet`, Samsung AC → `samsung_ac_local`, WiNET-Ofen → `winet` (eigene Integrationen)
- 37 Cloud-only-Geräte (Echo ×10, Smart-TV, Fire TV, Dreame, Orbit, DREO ×2, BroadLink, SMARTFOX, ESP ×3, Smartphone, Tuya ohne 6668 ×5)

### Veröffentlichung (28.12.2026)
- GitHub (öffentlich): https://github.com/WieserJulian/NoCloud — MIT-Lizenz (bereits auf GitHub angelegt), Remote `origin` gesetzt; Repository umbenannt `OpenHome` → `NoCloud` (29.12.2026, v0.2.3)
- HACS: `hacs.json`/`manifest.json` auf Version **0.2.0** (Discovery-Übernahme + Setup-Sweep), Tag `v0.2.0`
- **Inventar bleibt lokal**: das echte `devices/inventory.yaml` (IPs/MACs/Namen) wird per `.gitignore` aus dem Repo ausgeschlossen und nie committet; ausgeliefert wird nur `devices/inventory.example.yaml` (fiktive Geräte), das `tests/test_inventory.py` validiert. Die Integration findet Geräte ohne Inventar-Datei per Setup-Sweep (+ Übernahme-Services).
- **Privacy-Sweep (abgeschlossen)**: keine echten IPs/MACs/Gerätenamen/Personal-Emails mehr in Docs, Tests, Code-Kommentaren, Skripten oder README (auch Kurzform-IPs eliminiert); `ONVIF_BROKEN_IPS`, `_IP_HINTS` und `DEFAULT_IGNORED_IPS` werden **leer** ausgeliefert (Mechanismus bleibt, User pflegt lokale Werte); Test-Fixtures auf fiktive Slots gemappt
- **RTSP-Credentials maskiert** (Security-Entscheidung des Users): Entity-Attributes enthalten nur `rtsp://<ip>:554/<pfad>`; vollständige URL nur intern (`stream_source()`, bedarfsgerecht); Snapshot-Endpoint nutzt Basic-Auth-Header (nie URL-Creds); Reviewer-Highs H1 (`async_set_stream_source` existiert nicht → `stream_source()`-Override + STREAM-Flag) und H2 (`Camera.__init__` lief nie → expliziter Aufruf) behoben, 17 neue Entity-Tests mit HA-Stubs
- **Frontend-Strings (fertig)**: `auto_adopt` (Config- + Options-Flow) und Sensor-Name „Ausstehende Geräte" in `strings.json` + `translations/de.json`; Key-Sets verifiziert identisch
- **README/ENTDECKUNG umgeschrieben (fertig)**: Inventar optional, Setup-Sweep, Auto-Adopt-Flow, neue Config-Keys, Limitationen (Auto-Adopt-Rückbau), api.py-Log-Meldung generalisiert
- **Härtung B4/B5 (fertig)**: IP-Validierung (`ipaddress.ip_address`) in `build_adopted_device`/`parse_device`, Adopt-Handler fängt `ValueError` ab; Attrs-JSON-Safety (`_assert_json_safe`: rekursiv, Fehler nennt nur Typ-Name + Pfad, nie Wert-Inhalt); +27 Tests (Adoption 55, Registry 17, Services 13)
- **Test-Fixtures final sanitisiert**: restliche echte IPs in `tests/` auf freie Slots gemappt (177–182, 204/205), `test_discovery.py` nutzt fiktives `10.42.0.0/24`; Kurzform-Leaks eliminiert
- **Release (durchgeführt)**: `devices/inventory.yaml` per `git rm --cached` + History-Rewrite (`filter-branch` über `b1b9b23..HEAD`) entfernt und alle unpushed Commits auf GitHub-noreply umauthorisiert; frischer Klon verifiziert (pytest grün, kein Inventar im Klon); Push `main` + Tag `v0.2.0`

### v0.2.1: Domain-Wechsel `openhome` → `openhome_local` (28.12.2026)
- **Urache**: HA Core bringt seit 2022.6 eine eigene eingebaute `openhome`-Integration mit; unsere Custom-Integration verdrängte sie (HA-Warnung „This replaces the built-in openhome integration")
- **Fix**: Domain `openhome_local` — die Integration ist jetzt ein **Zusatz** und koexistiert mit der eingebauten `openhome`-Integration; Produktname bleibt „OpenHome (Local)"
- **Umfang**: Ordner `custom_components/openhome_local/`, `manifest.json` (Domain/Logger/Version), `const.py` (DOMAIN; Events leiten sich automatisch ab), Service-/Event-Namen (`openhome_local.scan_now`/`adopt_device`/`reject_device`, `openhome_local_updated`, `openhome_local_unknown_devices`), Config-Pfad `<config>/openhome_local/`, Attr-Key `openhome_local_note`, Skripte, Tests, Doku
- **Versions-Bump**: `manifest.json` + `hacs.json` auf **0.2.1**, Tag `v0.2.1`
- **Migration (dokumentiert in README)**: bestehende Installationen mit alter Domain `openhome` haben verwaiste Config-Entries → Integration entfernen und neu einrichten (übernommene/abgelehnte Geräte gehen verloren, Setup-Sweep findet sie erneut)

### Marken-Entscheidung: Display-Name „NoCloud" ab v0.2.2 (28.12.2026)
- **Verfahren**: LLM-Council (5 Berater parallel → anonymisierte Peer-Reviews → Chairman-Synthese) zuerst zur Frage „MyOwnCloud", dann zweiter Kandidat „NoCloud" (User-Vorschlag mitten im Council).
- **„MyOwnCloud": abgelehnt, nicht wieder aufgreifen** — Ethos-Widerspruch (Anti-Cloud-Produkt), Name mehrfach live vergeben (myowncloud.tech, onmyowncloud.com, de.myowncloud), ownCloud-Trademark-Policy verbietet das Mark explizit in Produktnamen.
- **Council-Befund zu „NoCloud"**: als *Name* schwach — generische Negations-Sprache (GitHub-Topic `nocloud`, `#NoCloud`-Hashtag in der HA-Community), nicht ownable; Kollision mit cloud-init-NoCloud-Datasource. Als *Keyword* (local-first, no cloud) stark. Die Kollisions des Bestandsteils „OpenHome" (openhome.org = UPnP-Audio-Standard, openhome.com = AI-Voice-SDK) wiegt nicht: andere Zielgruppe, keine Trademark-Verflechtung.
- **User-Entscheid (Override der Council-Empfehlung „kein Rebrand")**: Der Display-Name wird zu **„NoCloud"** — bewusst auf der günstigsten, umkehrbaren Schicht (nur Beschriftung, keine Struktur).
- **Umfang v0.2.2 (nur Display-Ebene)**: `manifest.json` + `hacs.json` (Name), Config-Flow-UI-Strings (`strings.json` + `translations/de.json`, Key-Sets unverändert), Config-Entry-Titel (`config_flow.py`), Default-Gerätename bei Übernahme („NoCloud <familie> <oktett>"), Log-Meldungen, Code-Doku-Strings, deutsche Prospekt-Doku (README + `docs/`), Skripte, `inventory.example.yaml`.
- **Technische Identitäten bleiben unverändert**: Domain `openhome_local`, Ordner `custom_components/openhome_local/`, Klassenamen (`OpenHomeDevice`, `OpenHomeHub`, …), Logger, Service-/Event-Namen, Repo-Name WieserJulian/OpenHome (später, ab v0.2.3, umbenannt in `WieserJulian/NoCloud`). **Keine Migration nötig** — bestehende Config-Entries funktionieren unverändert; nur der alte Entry-Titel bleibt bis zum erneuten Einrichten bestehen.
- **Entscheidungsregel (aus dem Council, beibehalten)**: nur umbenennen bei Beweis eines Schadens (Trademark-Einwand, echte Nutzerverwirrung), nie aus Präferenz; Domain niemals aus Kosmetikgründen ändern; vor jedem Rename Kandidat und Bestand mit gleicher Strenge prüfen.
- **Nächster Hebel bleibt Discoverability**: Keywords (local-first, no cloud, #NoCloud) in Repo-Beschreibung/HACS-Tags nutzen; Validierung mit 1–2 echten HA-Community-Nutzern.

### v0.2.2: Rebrand „NoCloud" — Umsetzung & Release (28.12.2026)
- **Umsetzung** (nur Display-Ebene, ~53 Dateien): Main-Agent (`manifest.json`/`hacs.json` Name + Version 0.2.2, `strings.json`/`translations/de.json` je 4 UI-Strings), Backend-Agent (39 Dateien: Code-Doku-Strings, Log-Meldungen, Config-Entry-Titel, Default-Gerätename, Tests, Skripte, `inventory.example.yaml`), Doku-Agent (9 Dateien: README + `docs/`, inkl. neuer README-Notiz „Namensänderung ab v0.2.2"; `docs/families/infra.md` blieb unverändert — keine Produktname-Vorkommen)
- **Verifikation (alles grün, eigenständig geprüft)**: 624/624 pytest (~3 s, offline), `compileall` sauber, `bash -n` deploy-Skript OK, JSON-Validierung (Key-Sets strings ≡ de identisch, Versionen konsistent 0.2.2, Domain `openhome_local`, Logger intact), Privacy-Scan (53 geänderte Dateien gegen 108 echte IPs + 106 MACs → 0 Treffer), Sweep: kein eigenständiges „OpenHome" mehr in Code/Tests/Skripten/Docs außer Klassennamen, Schema-Referenzen, Repo-URLs, `cd OpenHome`-Blöcken
- **Review**: Reviewer-Agent (statisch, ohne Shell) über den kompletten Diff → **Freigabe nach zwei MINOR-Fixes** (beide README): historischer Entry-Titel in der v0.2.1-Migrations-Notiz wiederhergestellt („OpenHome (Local)"), irreführende Formulierung in der v0.2.2-Notiz korrigiert (alter Titel bleibt bis zum erneuten Einrichten bestehen — HA färbt bestehende Entries nicht um). Identitäten, JSON, Tests, Privacy: alles unbeanstandet
- **Release (durchgeführt)**: Commit `e6aa554` (53 Dateien, +160/−137) + annotierter Tag `v0.2.2` + Push `main` + Tag auf GitHub; Review-Fixes (README-Notizen + Quote-Konsistenz) sind im Release-Commit enthalten; `devices/inventory.yaml` bleibt gitignored und unberührt

### v0.2.3: GitHub-Repository umbenannt `OpenHome` → `NoCloud` (29.12.2026)
- **Urache**: User hat das GitHub-Repository auf `WieserJulian/NoCloud` umbenannt — der Repo-Name zieht dem seit v0.2.2 gültigen Display-Namen nach. Domain `openhome_local` bleibt unverändert (Entscheidungsregel: Domain niemals aus Kosmetikgründen ändern).
- **Vorbefund**: User hatte `hacs.json` (documentation-URL) direkt auf GitHub gepflegt (Commit `a6bbdcb`); lokal per Fast-Forward übernommen, Remote `origin` auf die neue URL umgestellt.
- **Umfang**: `manifest.json` + `hacs.json` (documentation-URL, Versions-Bump 0.2.2 → 0.2.3), README (HACS-Anleitung, neue Rename-Notiz, `cd NoCloud` im Dev-Block), `docs/families/tuya.md` + `docs/families/shelly.md` (`cd NoCloud`)
- **Kompatibilität**: GitHub leitet die alte URL weiter (Redirect); bestehende Klone/Installationen funktionieren unverändert.
- **Verifikation**: 624/624 pytest, `compileall`, JSON-Validierung (Versionen konsistent 0.2.3), Privacy-Scan, Sweep (keine lebenden Alt-Namen-Referenzen mehr)
- **GitHub-Metadaten**: Beschreibung + Topics gesetzt (local-first/no-cloud-Keywords, Council-Empfehlung); GitHub-Release `v0.2.3` mit Notizen angelegt
- **Release**: Commit + annotierter Tag `v0.2.3` + Push `main` + Tag

### v0.2.4: Config-Flow-Fix — Absenden scheiterte an „value should be a string" (30.12.2026)
- **Symptom**: Das Absenden des Einrichtungs-Formulars scheiterte an einem Validierungsfehler („value should be a string") — im UI zunächst dem Familien-Feld (Mehrfachauswahl) zugeschrieben.
- **Ursache (bestätigt, mit Empirie)**: voluptuous validiert den `default` eines Feldes gegen dessen Validator, wenn der Key beim Absenden fehlt. Das Feld `ignored_ips` ist als Textfeld (`cv.string`) definiert, hatte aber einen **Listen**-Default — `DEFAULT_IGNORED_IPS = []` im User-Flow, die gespeicherte `list[str]` im Options-Flow. `cv.string` wirft für Listen exakt „value should be a string"; HA ordnet den Fehler per `error.path` dem Feld zu. Reproduziert mit echtem voluptuous 0.15.2 (isoliertes venv): Key weglassen + Listen-Default → genau dieser Fehler; String-Default → bestanden. `cv.multi_select` kann diese Meldung nie erzeugen (nur „Not a list" / „<wert> is not a valid option") — das Familien-Feld war unbeschadet (Zurechnung im UI ein Missverständnis).
- **Fix** (`config_flow.py`): neuer Helper `_ignored_ips_default()` normalisiert `None`/`str`/Iterable auf einen kommagetrennten **String** als Formular-Default; gespeichert wird weiterhin `list[str]` (`DEFAULT_IGNORED_IPS` unverändert, Consumer unberührt). Bestehende Entries funktionieren unverändert — **keine Migration**.
- **Tests**: neue Datei `tests/test_config_flow.py` — 27 Offline-Regressionstests mit funktionalen HA/voluptuous-Stubs (Schema-Default-Validierung, Options-Flow-Plumbing, User-/Options-Flow-Tests); Suite jetzt **651/651**.
- **Versions-Bump**: `manifest.json` + `hacs.json` auf **0.2.4**; `manifest.json` ergänzt um `homeassistant`-Mindestversion **2025.1.0** (konsistent zu README-Badge + `hacs.json`).
- **Release**: Commit + annotierter Tag `v0.2.4` + Push `main` + Tag; GitHub-Release mit deutschen Notizen.

---

## 📋 Todos

### Vor Inbetriebnahme (muss der User einmalig machen)
- [ ] **Zugangsdaten/Keys als `device.attrs`** pflegen (Niemand hardcodiert sie im Repo):
  - [ ] Shelly Gen3 (1× Pro 4PM, 2× Mini G3): `shelly_username`/`shelly_password`
  - [ ] Meross ×11: Local-Keys extrahieren (meross_lan oder Cloud-API) → `local_key`; **Achtung Koexistenz** mit bestehender `meross_lan`-Integration (nicht parallel dasselbe Gerät schalten)
  - [ ] Tuya ×13: Local-Keys via `scripts/tuya_key_extract.py` (Tuya-IoT-API-Credentials als Env-Variablen) oder HACS `tuya_local`
  - [ ] Kameras (7 Stück): `rtsp_user`/`rtsp_pass`
  - [ ] Synology (3 NAS): `dsm_user`/`dsm_pass`; UniFi: `unifi_token`; FRITZ!Box: `fritz_user`/`fritz_pass`
  - [ ] Luxtronik: `luxtronik_registers` (mode/set_temp-Leseregel + optionale Schreib-Register)
  - [ ] Dyson: auth nur wenn Credential-Extraktion gelingt — sonst bleibt es read-only/unavailable (ehrlich dokumentiert)
- [ ] **Deployen**: `scripts/deploy_to_ha.sh <HA_CONFIG_DIR> [user@host]` oder als HACS-Repo einbinden → HA-Neustart → „NoCloud" in der UI einrichten

### Erste echte Tests (nach Deploy, im LAN)
- [ ] Discovery-Smoke: Subnetz-Scan findet die inventarisierten hosts (Ports-Match vs. Audit)
- [ ] Pro Familie 1 Gerät gegen echte Hardware verifizieren (probe → update → command): je 1× Shelly, Meross, Tuya, Dahua, Fronius, Luxtronik, Synology
- [ ] Shelly Gen3-Auth-Verhalten an einem Gen3-Gerät prüfen (401-Pfad vs. creds)
- [ ] Tuya-Handshake an echtem Gerät: v3.3 vs. v3.4 / Session-Key-Pfad, DP-Mapping gegen reale DP-Typen justieren
- [ ] KEBA (2 Wallboxen): echten Status-Endpoint finden (`keba_endpoints` attrs nachschärfen); Schreib-Endpoint nur setzen wenn verifiziert
- [ ] UniFi-Geräte: Token-Flow + Geraete-Stats gegen echten Controller testen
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
- [ ] **Un-Adopt/Un-Reject**: Service oder Options-Flow-Feld zum Entfernen übernommener/abgelehner Geräte (aktuell nur „Integration löschen + neu einrichten"; v0.2.0 dokumentiert als Limitation)
- [ ] Szenen/Automation-Helper: `openhome_local_updated`-Event für Automationsnutzen ausbauen
- [ ] Diagnostics-Support (`homeassistant.helpers.diagnostic`) für Bugreports
- [ ] Inventory-Neugenerierung als Service/Automatin (Audit ist Momentaufnahme)
- [ ] Energy: Fronius-Ohmpilot-Modus (älteres Fronius-Modell) falls bestätigt — EVU-Preise/Tarife optional

---

## Dateien-Übersicht (Ownership-Register)

- **Kern (Main-Agent):** `const.py`, `models.py`, `registry.py`, `discovery.py`, `fingerprint.py`, `adoption.py`, `coordinator.py`, `api.py`, `__init__.py`, `config_flow.py`, `entity.py`, 8 Plattformen, `strings.json`, `translations/`, `services.yaml`, `manifest.json`, `hacs.json`, `docs/ENTDECKUNG.md`, `tests/conftest.py`, `tests/test_{registry,discovery,coordinator,api,fingerprint,adoption,discovery_adoption}.py`, `scripts/deploy_to_ha.sh`
- **Familien-Agenten:** je `drivers/<familie>.py`, `docs/families/<familie>.md`, `tests/test_<familie>.py` (tuya zusätzlich `scripts/tuya_key_extract.py`)
- **Inventory-Agent:** `scripts/build_inventory.py`, `devices/inventory.yaml`, `README.md`, `docs/EXCLUSIONS.md`, `tests/test_inventory.py`