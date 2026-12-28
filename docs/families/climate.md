# Gerätefamilie: Klima (Wärmepumpe, Lüfter, Klimageräte)

Diese Beschreibung gehört zur `climate`-Familie des **openhome**-Hub-Projekts.
Der Treiber (`custom_components/openhome/drivers/climate.py`) behandelt die
gesamte Familie mit **einer** Driver-Klasse und erkennt den konkreten
Geräte-Typ automatisch pro Gerät.

## Sub-Typ-Erkennung

Der Treiber erkennt den Sub-Typ in dieser Reihenfolge:

1. Explizites Attribut `climate_subtype` (`luxtronik`, `dyson`, `miele`, `climax`)
2. Modell-/Name-Text (z. B. „luxtronik", „Dyson", „Miele", „Climax")
3. Hersteller-Attribut `vendor`
4. Offene Ports (502 → Luxtronik, 1883 → Dyson)
5. IP-Hinweis-Tabelle aus dem Netzwerk-Audit (letzter Ausweg):
   `.150` → Luxtronik, `.48` → Dyson, `.49` → Miele, `.153` → Climax

Erkenntnis ist erfolgreich, wird das Attribut `climate_subtype` am Gerät
gespeichert.

## Optionale Abhängigkeiten (manifest.json)

Zwei Sub-Typen nutzen Pip-Pakete, die **nicht** auf Top-Level importiert
werden (lazy Import in den Methoden):

- `paho-mqtt` — nur für Dyson (lokales MQTT)
- `aiohttp` — nur für Miele/Climax (HTTP)

Wer diese Sub-Typen nutzen will, muss die Pakete in `manifest.json`
`requirements` eintragen. Fehlen sie, meldet der Treiber einen klaren
Fehler bzw. bleibt das Gerät `unavailable` — die Integration lädt trotzdem.

### 1. Luxtronik-Wärmepumpe (Standard-IP `.150`)

- **Protokoll:** Modbus TCP (Port 502, Unit-ID 1), reiner Stdlib-Client
  (FC3/FC4 lesen, FC16 schreiben, `struct`-Frames — kein externes Paket).
- **Kern-Register** (immer abgefragt, öffentliche Community-Dokumentation
  heatpump24 / luxtronik2mqtt, 16-Bit-Werte):

  | Entity | Register | Bedeutung | Skalierung |
  |--------|----------|-----------|------------|
  | `sensor:outdoor_temp` | 0 | Außentemperatur | 0,1 °C, vorzeichenbehaftet |
  | `sensor:inlet_temp` | 1 | Sole-/Eintrittstemperatur | 0,1 °C, vorzh.|
  | `sensor:outlet_temp` | 2 | Auslass-/Vorlauftemperatur | 0,1 °C, vorzh. |
  | `sensor:condenser_temp` | 3 | Verflüssigertemperatur | 0,1 °C, vorzh. |
  | `sensor:pressure` | 4 | Druck | 0,1 bar, unsigniert |
  | `sensor:evap_temp` | 5 | Verdampfungstemperatur | 0,1 °C, vorzh. |
  | `sensor:compressor_freq` | 6 | Kompressor-Frequenz | 0,1 Hz |
  | `sensor:compressor_hours` | 7 | Betriebsstunden | 1 h |

- **Climate-Entity `climate:main`:** ohne konfiguriertes Modus-Register
  bleibt der Zustand `None` und die Entity erhält ein `mode_note`-Attribut
  als Hinweis (kein Fehler).
- **Optionale Register (firmwareabhängig, opt-in):** über das Attribut
  `luxtronik_registers` (ein **dict**, keine Liste) werden Registernummern
  zugeordnet:

  ```json
  {
    "dhw_temp": 40,
    "set_temp": 41,
    "mode": 42,
    "fault": 43,
    "write_mode": 42,
    "write_set_temp": 41
  }
  ```

  Nur konfigurierte Register werden gelesen; nicht lesbare Register
  (Modbus-Exception) werden toleriert und übersprungen. Daraus entstehen
  zusätzlich `sensor:dhw_temp`, `number:set_temp`, `binary_sensor:fault`
  und der Modus-Zustand von `climate:main`.
- **Schreibbefehle (nur Luxtronik, nur mit `write_mode`/`write_set_temp`):**
  - `climate:main` → Modus (`off`, `heat`, `dhw`, `cool`, `auto`) via FC16
  - `number:set_temp` → Solltemperatur 5–60 °C (Wertebereich wird geprüft)
- **Weitere Attribute:** `modbus_port` (Default 502), `modbus_unit`
  (Default 1).
- **Limits:** Die Register-Adressen sind firmwareabhängig — vor dem
  Aktivieren der optionalen Register in der Web-Oberfläche der Wärmepumpe
  verifizieren. Der Standardpfad ist **read-only**; schreibende Register
  können die Anlage direkt beeinflussen.

### 2. Dyson Lüfter/Purifier (Standard-IP `.48`)

- **Protokoll:** MQTT (Port 1883, `dyson_port` überschreibbar), paho-mqtt
  (lazy import, v1/v2-API wird toleriert).
- **Ehrlicher Befund aus dem Netzwerk-Audit:** Ein **unauthentifizierter**
  (leer) MQTT-CONNECT wird vom Dyson-Broker **abgelehnt** — Dyson Geräte
  benötigen die proprietary Geräte-Authentifizierung. Volle lokale
  Ansteuerung ist daher **nur mit extrahierten Credentials** möglich.
- **Konfiguration über Attribute:**
  - `dyson_username` / `dyson_password` (Pflicht — ohne sie bleibt das Gerät
    `unavailable`)
  - `dyson_serial` (Seriennummer, z. B. `AB12-KW-DE`; Fallback: MAC-Adresse)
- **Themen (Defaults):** `{serial}/state`, `{serial}/status`; überschreibbar
  über `dyson_topics` (Liste).
- **Verhalten ohne Credentials:** Eine einzelne `unavailable`
  Climate-Entity mit `dyson_auth=True` und Hinweistext wird erzeugt — der
  Treiber scheitert still, ohne die Integration zu blockieren.
- **Auswertung:** JSON-Payloads werden abgeflacht (Tiefe ≤ 3); Temperatur-
  und Lüfter-/Filter-/Störungsfelder werden zu Sensoren, ein `mode`-String
  zur Climate-Entity. Gibt der Broker nichts Wiedererkennbares, entsteht
  ein `dyson:status`-Online-Sensor.
- **Limits:** **Schreibbefehle sind nicht implementiert** (`async_command`
  wirft `NotImplementedError`) — Dyson-Steuerung erfolgt über die Dyson-App.
  Das Topic-Layout variiert je nach Firmwaregeneration.

### 3. Miele (Standard-IP `.49`)

- **Protokoll:** HTTP(S) `/api` (aiohttp, lazy import).
- **TLS:** Miele nutzt oft **Self-Signed-Zertifikate** → der Treiber
  deaktiviert die Zertifikatsprüfung bewusst (`verify=False`) und probiert
  beim Probe erst `https://`, dann `http://`.
- **Konfiguration:** Die Base-URL wird beim Probe als `miele_base`
  gespeichert (überschreibbar); `miele_status_path` (Default `/state`)
  bestimmt den abzufragenden Status-Pfad unter der API-Basis.
- **Auswertung:** Das JSON-Antwortdokument wird auf **read-only Sensoren**
  (max. 15, Tiefe ≤ 3) abgeflacht, z. B. Programmphase, Zieltemperatur.
- **Limits:** Die Miele@home-Lokale API ist nicht öffentlich dokumentiert;
  Pfade/Felder können je nach Modell abweichen. **Schreibbefehle werden
  bewusst nicht unterstützt** (`NotImplementedError`) — Bedienung nur über
  die Miele-App.

### 4. Climax Klimageräte (Standard-IP `.153`)

- **Protokoll:** HTTP-Weboberfläche (MQX-Panel) mit **Basic-Auth**; HTTP
  läuft über denselben lazy-aiohttp-Seam wie Miele.
- **Konfiguration:** `climax_username` / `climax_password` Attribute.
  **Keine echten Zugangsdaten im Code oder in dieser Doku** — die Credentials
  werden ausschließlich über die openhome-Konfiguration eingegeben.
- **Verhalten ohne Credentials:** `unavailable` Climate-Entity mit
  Hinweistext („Credentials via configuration").
- **Ablauf:** Der Treiber probiert (nach dem Probe gespeichert als
  `climax_base`) die Pfade `/status.htm`, `/status` und `/` (überschreibbar
  über `climax_status_paths`) mit Basic-Auth und parst Temperatur- und
  Modus-Wörter per Regex (`sensor:climax-temperature`, `climate:main`);
  gibt es nichts Wiedererkennbares, entsteht ein `sensor:climax-status`-
  Online-Sensor mit Seitenvorschau.
- **Limits:** read-only; das Panel hat keine offene API, das Regex-Parsing
  kann bei Firmware-Updates brechen.

## Bestehende Integrationen (nur Doku, kein Treiber-Code)

Folgende Klima-verwandte Geräte im Netzwerk nutzen **existierende**
Home-Assistant-Integrationen und sind bewusst **nicht** Teil dieses Treibers:

| Gerät | Standard-IP | Bestehende Integration |
|-------|-------------|------------------------|
| BL-NET Thermostat | `.151` | `ta_blnet` (benutzerdefinierte Integration) |
| Samsung Klimagerät | `.125` | `samsung_ac_local` (benutzerdefinierte Integration) |
| WiNET Ofen | `.126` | `winet` (Offline-Modus, keine Cloud) |

Diese Geräte werden vom openhome-climate-Treiber **nicht** angenommen:
ohne Sub-Typ-Erkennung meldet `probe()` einfach `False` und es werden keine
Entities erzeugt. Die genannten Integrationen laufen unabhängig weiter.

## Konfigurationsübersicht (Attribute)

| Attribut | Typ | Bedeutung |
|----------|-----|-----------|
| `climate_subtype` | str | Erzwungener Sub-Typ (`luxtronik`/`dyson`/`miele`/`climax`) |
| `modbus_port` / `modbus_unit` | int | Luxtronik Modbus TCP (Default 502 / 1) |
| `luxtronik_registers` | dict | Optionale Register: `dhw_temp`, `set_temp`, `mode`, `fault`, `write_mode`, `write_set_temp` → Registernummer |
| `dyson_port` | int | Dyson MQTT-Port (Default 1883) |
| `dyson_serial` | str | Dyson-Seriennummer (Fallback: MAC) |
| `dyson_username` / `dyson_password` | str | Dyson-Broker-Credentials (Pflicht für lokale Ansteuerung) |
| `dyson_topics` | list[str] | MQTT-Themen überschreiben (Default `{serial}/state`, `{serial}/status`) |
| `miele_base` | str | Miele API-Basis-URL (vom Probe gesetzt, überschreibbar) |
| `miele_status_path` | str | Miele Statuspfad (Default `/state`) |
| `climax_base` | str | Climax Basis-URL (vom Probe gesetzt, überschreibbar) |
| `climax_username` / `climax_password` | str | Climax Basic-Auth (nur via Konfiguration) |
| `climax_status_paths` | list[str] | Climax Pfad-Kandidaten (Default `/status.htm`, `/status`, `/`) |

## Sicherheitshinweise

- **Keine Zugangsdaten im Repository.** Alle Credentials werden über die
  openhome-Konfiguration (Attribute/Secrets) eingegeben; in Code und Doku
  stehen ausschließlich Platzhalter.
- Dyson- und Climax-Zugriffe erfordern nutzerseitig hinterlegte Credentials;
  ohne diese erzeugen die Entities `unavailable` statt Fehler.
- Miele/Climax laufen bewusst ohne Zertifikatsprüfung (LAN-Geräte mit
  Self-Signed-TLS) — nur im heimischen Netz verwenden.
- Der Luxtronik-Schreibpfad ist opt-in (`write_mode`/`write_set_temp`);
  die Standardkonfiguration ist read-only.
- `probe()` wirft niemals eine Exception, `async_update()` gibt bei Fehlern
  eine leere Liste zurück — ein einzelne Gerät kann die Hub-Integration
  nie blockieren.