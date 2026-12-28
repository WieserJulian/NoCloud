# Familie: Infrastruktur (Synology / UniFi / APC / TP-Link / FRITZ!Box) — rein lokal

**Treiber:** `custom_components/openhome/drivers/infra.py` (`InfraDriver`)
**Familien-ID:** `infra` · **Ansteuerung:** rein lokal (LAN 192.168.1.0/24), keine Cloud.

Ein Treiber für die ganze Familie; der konkrete **Subtype** wird pro Gerät ermittelt —
erst per explizitem Override `attrs["infra_subtype"]`, dann per Vendor-/Model-/Name-Keyword
und zuletzt per offenen Ports. Gültige Subtypes: `synology`, `unifi`, `apc`, `tplink`,
`fritzbox` (plus `blnet`, das bewusst **nicht** unterstützt wird — s. u.).

## Geräteliste (aus dem Netzwerk-Audit)

### Synology DSM NAS — 192.168.1.7 / .8 / .9

| IP | MAC | Hinweise |
|---|---|---|
| 192.168.1.7 | `90:09:d0:2a:d8:38` | „FJW-NAS“, Ports 21, 53, 80, 139, 443, 445, 554, **5000, 5001** |
| 192.168.1.8 | `90:09:d0:2a:d8:3a` | wie .7 |
| 192.168.1.9 | `90:09:d0:2a:d8:3b` | wie .7 |

Das Audit führt alle drei IPs als „FJW-NAS“ — möglicherweise drei physikalische Geräte
oder ein NAS mit mehreren IPs (Multi-NIC/Link Aggregation). Bei Inbetriebnahme klären;
technisch reicht derselbe DSM-Zugang für alle drei. ⚠️ Zusätzlich offen: FTP (21),
NetBIOS (139/445), RTSP (554) — vom Treiber **nicht** angesprochen, aber Härtungs-Kandidaten.

### UniFi (APs/Switches) — 192.168.1.238 – .248

| IP | MAC |
|---|---|
| 192.168.1.238 | `1c:6a:1b:70:11:be` |
| 192.168.1.239 | `1c:6a:1b:70:00:cf` |
| 192.168.1.240 | `74:ac:b9:20:3a:29` |
| 192.168.1.241 | `24:5a:4c:20:9a:cf` |
| 192.168.1.242 | `24:5a:4c:20:9c:3d` (im Scan keine offenen Ports gefunden) |
| 192.168.1.244 | `78:8a:20:d3:f9:70` |
| 192.168.1.245 | `78:8a:20:d3:f3:0d` |
| 192.168.1.246 | `f0:9f:c2:7c:d0:13` |
| 192.168.1.247 | `b4:fb:e4:f3:aa:bd` |
| 192.168.1.248 | `18:e8:29:90:69:83` |

**.243 wurde nie beobachtet** (Audit-Hinweis) — sollte das Gerät später auftauchen,
erwischt es die Vendor-/Port-Heuristik automatisch. Alle Geräte bieten nur **SSH (22,
dropbear)** — es gibt keine lokale Web-UI und keine lokale API auf dem Gerät selbst
(Stats laufen über den Controller, s. u.).

### APC USV — 192.168.1.230

| IP | MAC | Hinweise |
|---|---|---|
| 192.168.1.230 | `28:29:86:4f:ca:d1` | APC USV-Management-Karte, Ports 22 + **443** (kein 80 → Statusseite über HTTPS) |

### TP-Link „Web Switch“ (Smart Plug, Firmware ~2015) — 192.168.1.250 / .251 / .253

| IP | MAC | Hinweise |
|---|---|---|
| 192.168.1.250 | `64:66:b3:8e:26:9e` | Ports 22, **23**, 80, 443 |
| 192.168.1.251 | `b0:be:76:e2:ce:8e` | Port 80 |
| 192.168.1.253 | `e4:c3:2a:9a:c9:2a` | Ports 22, **23**, 80, 443 |

⚠️ **Sicherheit:** Auf .250 und .253 ist **Telnet (23)** offen — alte, ungehärtete
Firmware. Der Treiber benutzt Telnet nicht (nur UDP 9999), aber **Ersetzung oder
Härtung der Geräte wird dringend empfohlen**.

### FRITZ!Box 4040 — 192.168.1.254

| IP | MAC | Hinweise |
|---|---|---|
| 192.168.1.254 | `2c:3a:fd:1a:79:57` | Ports 53, 80, 443, **49000, 49443** (UPnP) |

### BL-NET — 192.168.1.151: bewusst NICHT diesem Treiber zugeordnet

UVR1611-CAN-Bootloader (Technische Alternative), Port 80. Das Gerät bleibt bei der
bestehenden **`ta_blnet`**-Integration. Der Infra-Treiber erkennt es (Keywords
„bl-net“/„uvr1611“/„technische alternative“) und lehnt es explizit ab:
`probe() = False` plus Hinweis in `attrs["openhome_note"]`. **Bitte .151 nicht als
OpenHome-Gerät anlegen.**

## Zugangsdaten & Attrs (niemals ins Repo!)

Alle Zugangsdaten werden **laufzeit** aus `device.attrs` gelesen (Inventar/Config-Entry) —
nirgends hartkodiert, nirgends persistiert.

| Attribut | Subtype | Bedeutung |
|---|---|---|
| `infra_subtype` | alle | expliziter Override: `synology`/`unifi`/`apc`/`tplink`/`fritzbox`/`blnet` |
| `dsm_user`, `dsm_pass` (auch `username`/`password`) | synology | DSM-Login — **Pflicht** für Metriken, ohne ihn nur Probe |
| `dsm_base` | synology | optional Base-URL-Override; auto: `http://IP:5000` → `https://IP:5001` |
| `unifi_token` | unifi | Controller-API-Token — **Pflicht** für Stats |
| `unifi_controller` | unifi | optional, Default = Geräte-IP |
| `unifi_site` | unifi | optional, Default `default` |
| `tplink_device_id` | tplink | optional Geräte-ID für den Handshake (Int oder Hex-String) |
| `fritz_user`, `fritz_pass` | fritzbox | optional BasicAuth für die boxware, falls unauthentifizierter Zugriff blockiert ist |

Vom Treiber geschriebene Laufzeit-Attrs (keine Konfiguration): `dsm_version`, `dsm_base` (Cache),
`unifi_open_ports`, `apc_url`, `apc_http`, `tplink_device_id` (Cache), `openhome_note`.

## Protokolle (Kurzfassung)

### Synology DSM (WebAPI, Ports 5000/5001)

- **Login:** `POST /webapi/auth.cgi` (`SYNO.API.Auth`, `login`, `format=sid`) →
  Session-ID (`sid`), pro IP gecacht.
- **Abfragen:** `GET /webapi/query.cgi` mit `SYNO.Core.System` (`info`, `usage`),
  `SYNO.Core.CPUUsage` (`get`), `SYNO.Core.Storage` (`list`); `sid` als Cookie und
  `_sid`-Parameter.
- **Session-Expiry** (Fehlercodes 105, 106, 400–403) → automatischer Re-Login (ein
  Versuch pro Update).
- Antwort-Keys variieren über DSM-Versionen → **tolerantes Parsing** (z. B. CPU:
  `cpu_usage`/`cpu_total`/`total_usage`/`cpu_1min_avg` + Fallback auf beliebige
  `cpu*usage`-Keys; Speicher: `real_usage` bzw. `real_total`−`real_free`; Volumina:
  `total_size`/`used_size` und `totalSize`/`usedSize` etc.).
- Ohne `dsm_user`/`dsm_pass`: keine Metriken (Update liefert leere Liste), Probe
  funktioniert trotzdem (DSM-Marker via `SYNO.API.Info`).

### UniFi (nur via Controller)

- Die Geräte selbst sprechen nur SSH — für Stats wird die **UniFi-Controller-API**
  gefragt: `https://{controller}/proxy/network/v2/api/site/{site}/devices`,
  Fallback `https://{controller}/v2/api/site/{site}/devices`, Header
  `X-Unifi-Token: <token>`.
- Das richtige Gerät wird aus der Controller-Antwort per MAC/IP zugeordnet.
- **Ohne Token → Minimal-Modus:** TCP-Probe (22/443/8443) + Status-Entity
  (`attributes.mode = "probe-only"`), sonst nichts.

### APC USV (HTTP-Scrape)

- Statusseite (`index.htm` bzw. `home.htm`, erst HTTP dann HTTPS; Self-Signed-Zertifikate
  werden akzeptiert) wird per **Regex** gescrapt — kein SNMP, keine zusätzlichen
  pip-Pakete.
- Fallback: reiner TCP-Check (80/443) → Gerät gilt als online, liefert aber keine
  Entities (`attrs["apc_http"] = False`).

### TP-Link „Smart Home Plug“ (UDP 9999, Firmware ~2015)

- **Handshake:** 18 Bytes = 10×`0x00` + Geräte-ID (4 Byte, **Little Endian**) +
  4×`0xFF`. Antwort = 10×`0x00` + Geräte-ID → der Treiber merkt sich die ID und
  schickt danach den eigentlichen Befehl.
- **Befehle:** JSON, verschleiert mit **XOR-Autokey-Cipher** (Anfangsschlüssel `0xAB`;
  beim Verschüsseln wird der *gesendete* Cipher-Byte, beim Entschlüsseln der
  *empfangene* Cipher-Byte zurückgespeist — Verschlüsseln und Entschlüsseln sind
  unterschiedliche Funktionen, aber exakte Inverse). UDP-Modus: **ohne** Längenpräfix
  (der TCP-Modus hat einen 4-Byte-Big-Endian-Präfix — der Parser toleriert beides).
- Befehle im Treiber: `system.get_sysinfo`, `system.set_relay_state` (einziger
  **schreibbarer** Punkt), `emeter.get_realtime` (nur HS110-artige Firmware).
- Das Protokoll hat **keine Authentifizierung** (so für diese Generation typisch) —
  die plugs sind nur im LAN erreichbar und sollten dort auch bleiben.

### FRITZ!Box (AVM boxware/UPnP)

- **Probe:** TCP 49000/80 + UPnP-Beschreibung `http://IP:49000/rootDevice.xml` → Model.
- **WAN-IP:** best effort aus `http://IP/homeoffice/connection.lua` (unauthentifiziert;
  bei Blockade Wiederholung mit BasicAuth, falls `fritz_user`/`fritz_pass` gesetzt sind).
- Ist die WAN-IP nicht verfügbar, fällt `internet_online` auf reine Erreichbarkeit
  zurück (Entity-Attribut `info: "wan_ip_nicht_verfuegbar"`).

## Entities

| Key | Typ | Subtype | Beschreibung |
|---|---|---|---|
| `sensor:cpu_load` | sensor (%) | synology | CPU-Auslastung |
| `sensor:memory` | sensor (%) | synology | Speichernutzung |
| `sensor:volume_used` | sensor (%) | synology | Volumenbelegung (höchstes Volumen; Attribut `volumes` = Liste aller) |
| `sensor:uptime` | sensor (d) | synology, unifi, apc | Laufzeit in Tagen |
| `binary_sensor:system_healthy` | binary_sensor | synology | an, solange CPU < 90 %, Speicher < 95 %, Volumina < 95 % |
| `binary_sensor:status` | binary_sensor | unifi | online laut Controller (bzw. Probe-Only-Modus) |
| `sensor:battery_charge` | sensor (%) | apc | Batterieladung |
| `binary_sensor:on_battery` | binary_sensor | apc | Akkubetrieb (Attribut `status` = Rohtext der Karte) |
| `switch:plug` | switch (**schreibbar**) | tplink | Steckdose ein/aus; Attribute `model`, `alias`, `firmware` |
| `sensor:power` | sensor (W) | tplink | Verbrauch via `emeter.get_realtime` (nur HS110) |
| `sensor:wan_ip` | sensor | fritzbox | WAN-IP-Adresse |
| `binary_sensor:internet_online` | binary_sensor | fritzbox | Internet via WAN-IP (Fallback: Erreichbarkeit) |

**Schreibbar ist ausschließlich `switch:plug` (TP-Link).** Alle anderen Subtypes sind
read-only; `async_command` wirft für sie `NotImplementedError`, unbekannte Keys `KeyError`.

## Limits & Hinweise

- **TP-Link-Firmware ~2015:** Telnet (23) auf .250/.253 offen → **ersetzen/härten**
  (der Treiber nutzt es nicht). Geräte ohne Energy-Metering (HS100) liefern kein
  `sensor:power`. Das UDP-Protokoll hat keine Verschlüsselung und keine
  Authentifizierung — die Plugs sollten nur im vertrauenswürdigen LAN betrieben werden.
- **UniFi:** nur SSH am Gerät → ohne Controller-Token nur Reichbarkeit/Status.
  `.243` wurde nie beobachtet. Stats hängen am Controller-API-Token (bei Ablauf neu
  erzeugen).
- **APC:** HTTP-Scrape hängt am Markup der Statusseite; ein Firmware-Update der Karte
  kann die Regexe brechen. Kein SNMP (bewusst, dafür keine Zusatz-Abhängigkeiten).
- **FRITZ!Box:** neuere boxware kann einen Login für `connection.lua` verlangen —
  ggf. `fritz_user`/`fritz_pass` pflegen; sonst bleibt die WAN-IP unbekannt (Fallback:
  Erreichbarkeit, s. o.).
- **Synology:** .7/.8/.9 laut Audit alle „FJW-NAS“ — ggf. ein NAS mit mehreren IPs;
  bei Inbetriebnahme klären. DSM-Antwort-Keys variieren je nach Version (tolerantes
  Parsing ist bewusst).
- **BL-NET (.151):** gehört bewusst **nicht** hierher — bleibt bei der bestehenden
  `ta_blnet`-Integration (s. o.).
- **Vertragsverhalten:** `probe()` wirft nie (bei Fehlern `False`); `async_update()` liefert bei
  Fehlern eine leere Liste. HTTPS-Verbindungen zu LAN-Geräten akzeptieren
  Self-Signed-Zertifikate.

## Abhängigkeiten

`aiohttp` wird **lazy** in den HTTP-Helfern importiert (Bestandteil des Home-Assistant-Cores).
TCP/UDP nutzt nur die Standardbibliothek (`socket`, `asyncio`, `struct`) — das Modul
lädt damit auch in einer reinen Python-Umgebung, und die Offline-Unit-Tests
(`tests/test_infra.py`) benötigen kein Netzwerk und keine Third-Party-Pakete.