# NoCloud

**Lokale Hub-Integration für Home Assistant** — steuert die IoT-Geräte im
LAN `192.168.1.0/24` **vollständig lokal**, ohne Hersteller-Cloud.

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
![HA](https://img.shields.io/badge/Home%20Assistant-%E2%89%A52025.1.0-blue)
![iot_class](https://img.shields.io/badge/iot__class-local__polling-green)

---

## Was ist NoCloud?

**NoCloud** ist eine **Hub-artige Custom-Integration** für Home
Assistant mit einer klaren Grundregel:

> **Nur Geräte, die wahr lokal steuerbar sind, werden angesteuert.**

Die Integration nutzt die Domain `openhome_local` und ist damit ein
**Zusatz** zur Home-Assistant-Installation: Sie ersetzt **nicht** die in HA
Core eingebaute `openhome`-Integration — beide können koexistieren.

Cloud-pflichtige Geräte (Amazon Echo, Dreame, SMARTFOX, …) werden **bewusst
nicht** von NoCloud steuerbar gemacht — sie finden sich in
[`docs/EXCLUSIONS.md`](docs/EXCLUSIONS.md) mit Begründung.

Die Integration wurde aus einem echten Netzwerk-Audit der
`192.168.1.0/24` abgeleitet (108 Geräte, Stand 26.12.2026): Ping-Sweep,
ARP-Tabelle, TCP-Scan, OUI-/rDNS-/mDNS-Auswertung und gezielte
Protokoll-Sonden.

## Architektur

```
Discovery  (Subnet-Scan, HTTP-Fingerprinting, Family-Probing)
        │   Setup-Sweep: sofort bei jedem Setup/Neustart
        ▼
Registry  (gefundene + übernommene Geräte, optionale Inventar-Datei,
           Dedup über IP)
        │
        ▼
Familiendreiber  (drivers/: shelly, meross, tuya, camera_rtsp, energy,
                  climate, infra — je ein BaseDriver-Modul)
        │
        ▼
HA-Entities  (generische Plattformen: switch, sensor, binary_sensor,
              climate, camera, number, select, button)
```

1. **Discovery** — scannt das konfigurierte Subnet (Default
   `192.168.1.0/24`). Ein **Setup-Sweep** startet sofort bei jedem
   Setup/Neustart (non-blocking): unbekannte Hosts werden per
   HTTP-Fingerprinting identifiziert — Geräte mit **hoher** Erkennungs-
   Sicherheit werden automatisch übernommen (abschaltbar), unsichere
   Treffer bleiben als Kandidaten offen
   (siehe [„Entdeckung & Übernahme“](#entdeckung--übernahme)).
2. **Registry** — vereinigt gefundene, übernommene und (optional)
   inventar-verwaltete Geräte (Dedup über IP/MAC), verwaltet die
   aktivierten Familien und den Scan-Intervall (Default 60 s) und
   ignorierte IPs.
3. **Inventar-Datei (optional)** — NoCloud braucht **keine**
   Inventar-Datei: die Discovery findet die Geräte live. Wer nonetheless
   ein Basis-Inventar pflegen will, legt `inventory.yaml` in
   `<config>/openhome_local/` ab (Vorlage: `devices/inventory.example.yaml`,
   fiktive Geräte). Ein echtes Inventar wird aus einem Netzwerk-Audit
   generiert (`scripts/build_inventory.py`) und bleibt lokal.
4. **Familiendreiber** (`custom_components/openhome_local/drivers/`) — pro Familie
   ein Modul mit einer `BaseDriver`-Subklasse
   (`probe` / `async_update` / `async_command` / `async_close`). Die
   Treiber-Registry lädt sie lazy und fehler tolerant — fehlt ein Modul,
   startet der Rest trotzdem.
5. **Generische HA-Entity-Plattformen** — die Driver liefern
   `OpenHomeEntity`-Punkte (stabile Keys), die der Hub als
   `switch`, `sensor`, `binary_sensor`, `climate`, `camera`, `number`,
   `select` und `button` in Home Assistant rendert.

### Konfigurations-Keys (Config-Flow „NoCloud“)

| Key | Bedeutung | Default |
|---|---|---|
| `subnet` | zu durchsuchendes Netz | `192.168.1.0/24` |
| `enabled_families` | aktive Familien (Ids aus `const.FAMILIES`) | alle local-fähigen |
| `scan_interval` | Poll-Intervall in Sekunden | `60` |
| `ignored_ips` | übersehene IPs (Audit-Hosts u. a.) | leer |
| `auto_adopt` | hoch konfidente Treffer automatisch übernehmen | `true` |

## Entdeckung & Übernahme

Die Integration findet Geräte **on the fly**: bei jedem Setup/Neustart
startet ein Setup-Sweep, der das Subnet scannt und unbekannte Hosts per
Banner-Fingerprinting identifiziert.

- **Hohe Sicherheit** (z. B. „shelly“-Banner, offener Port 6668): das Gerät
  wird **automatisch übernommen** und in der Config-Entry persistiert —
  abschaltbar über die Option `auto_adopt`.
- **Niedrige/keine Sicherheit**: der Host bleibt **Kandidat** in der
  Pending-Liste — die Entscheidung liegt dann beim User.

- **Kandidaten sichtbar via:** Sensor „Ausstehende Geräte“
  (`sensor.ausstehende_geraete`; Anzahl + Attribut-Liste) und Event
  `openhome_local_unknown_devices`
- **Übernehmen:** `openhome_local.adopt_device` (IP + Familie, optional Name und
  Attribute wie Zugangsdaten) — persistiert in der Config-Entry, überlebt
  Neustarts und Integrations-Updates
- **Ablehnen:** `openhome_local.reject_device` (IP) — wird nie wieder
  gefingerprintet oder vorgeschlagen

Signatur-Tabelle, Beispiele und Grenzen:
[`docs/ENTDECKUNG.md`](docs/ENTDECKUNG.md).

## Installation

**Variante A — HACS (empfohlen):**
Dieses Repo als benutzerdefinierte Repository in HACS eintragen
(Kategorie *Integration*, Repository `WieserJulian/NoCloud`) und installieren.

**Variante B — manuell:**
Den Ordner `custom_components/openhome_local` aus diesem Repo nach
`<config>/custom_components/openhome_local` kopieren, sodass die Struktur
`<config>/custom_components/openhome_local/manifest.json` ergibt.

**Danach in beiden Fällen:**

1. Home Assistant **neu starten** (REBOOT).
2. *Einstellungen → Geräte & Dienste → Integration hinzufügen* →
   **„NoCloud“** einrichten.
3. Subnet, Familien und Scan-Intervall prüfen; die Entities erscheinen
   automatisch, sobald die Treiber die Geräte erreicht haben.

> **Namensänderung ab v0.2.2:** Das Produkt heißt in der Home-Assistant-UI
> jetzt **„NoCloud“**. Die technische Domain bleibt `openhome_local`
> (seit v0.2.1). Für die Namensänderung ist keine Migration nötig —
> bestehende Config-Entries funktionieren unverändert; nur der bisherige
> Titel bleibt bis zum erneuten Einrichten bestehen.

> **Repository umbenannt ab v0.2.3:** Das GitHub-Repository heißt jetzt
> `WieserJulian/NoCloud` (zuvor `WieserJulian/OpenHome`). GitHub leitet
> die alte URL weiter; sollte ein Tool den Redirect nicht folgen, in
> HACS einfach die Repository-URL auf `WieserJulian/NoCloud` ändern.

> **Migration ab v0.2.1 (Domain-Wechsel):** Frühere Versionen verwendeten die
> Domain `openhome` und haben damit die in HA Core eingebaute `openhome`-
> Integration verdrängt. Ab v0.2.1 heißt die Domain `openhome_local` — die
> Integration ist ein Zusatz und ersetzt nichts. Vorhandene Installationen
> einmalig bereinigen: die alte Config-Entry („OpenHome (Local)“ mit Domain
> `openhome`) entfernen und die Integration neu einrichten. Übernommene/
> abgelehnte Geräte gehen dabei verloren (der Setup-Sweep findet sie danach
> erneut).

> Eine Inventar-Datei ist **nicht nötig**: der Setup-Sweep findet die
> Geräte beim ersten Setup live und übernimmt hoch konfidente Treffer
> automatisch (Details: [„Entdeckung & Übernahme“](#entdeckung--übernahme)).

> Für Meross und Tuya ist zusätzlich eine **einmalige Key-Extraktion**
> nötig — siehe Abschnitt [„Einmalige Key-Extraktion“](#einmalige-key-extraktion).

## Geräteüberblick

Stand des Audits: **108 Geräte**, davon **71 lokal steuerbar**.

| Familie | Anzahl | Protokoll (lokal) | local? |
|---|---:|---|---|
| `shelly` | 11 | Lokale HTTP-API (Gen1/2/3) | ✅ ja |
| `meross` | 11 | Lokales MQTT (nach Key-Extraktion) | ✅ ja |
| `tuya` | 18 (13 lokal) | Lokales TCP-Protokoll auf Port 6668 + Local-Key | ✅ ja (5 Geräte nur Cloud, s. u.) |
| `camera` | 7 | RTSP (554) / ONVIF / Snapshot | ✅ ja |
| `energy` | 4 | Fronius Solar-API / Modbus / REST (KEBA) | ✅ ja |
| `climate` | 4 | Modbus / MQTT / lokale HTTP-API | ✅ ja |
| `infra` | 18 | Synology DSM, UniFi SSH, APC Web, TP-Link Web-Switch, FRITZ!Box | ✅ ja |
| `echo` | 10 | — (Alexa-Cloud zwingend) | ❌ nein |
| `smarttv` | 2 | — (Cloud-Dienste) | ❌ nein |
| `dreame` | 1 | — (nur Dreame-Cloud) | ❌ nein |
| `orbit` | 1 | — (nur Orbit-Cloud) | ❌ nein |
| `dreo` | 2 | — (nur DREO-Cloud) | ❌ nein |
| `broadlink` | 1 | — (nur eCloud) | ❌ nein |
| `smartfox` | 1 | — (Cloud-Endpunkt bestätigt) | ❌ nein |
| `unknown_esp` | 3 | — (Identität unklar) | ❌ nein |
| *(ohne Familie)* | 14 | 3× eigene Integrationen (lokal), 11× nicht zugeordnet | ◐ gemischt |

Details zu den ausgeschlossenen Cloud-Geräten:
[`docs/EXCLUSIONS.md`](docs/EXCLUSIONS.md). Das Basis-Inventar selbst wird
nicht mit ausgeliefert — es ist optional und bleibt lokal (s. o.).

## Einmalige Key-Extraktion

Zwei Familien brauchen einmalig Schlüssel aus dem jeweiligen
Hersteller-Konto. **Diese Schlüssel gehören ausschließlich in die
Konfigurationsdaten von NoCloud — niemals in `inventory.yaml`,
Git oder Logs.**

### Meross (11 Geräte)

Meross-Geräte sprechen nach der einmaligen Key-Extraktion vollständig lokal
(MQTT). Vorgehen:

1. Lokalen Schlüssel (`local key`) pro Gerät aus dem Meross-Konto ziehen —
   z. B. mit der HACS-Integration **meross_lan** (aus dem
   `meross_cloud`-Ökosystem) oder direkt über die Meross-API.
2. Schlüssel in der Konfiguration von NoCloud hinterlegen; danach
   steuert die Integration
   die Geräte direkt per lokalem MQTT — die Meross-Cloud ist nur noch für
   Firmware-Updates relevant und kann per Firewall/DNS blockiert werden.

### Tuya (12 von 17 Geräten mit Port 6668, plus 1 ESP-Gerät)

Neuere Tuya-Firmware exponiert das **Lokale-Netzwerk-Protokoll auf TCP
6668**. Voraussetzung pro Gerät ist der **Local-Key**:

1. Local-Keys einmalig aus dem Tuya-Cloud-Konto extrahieren — z. B. mit der
   HACS-Integration **tuya_local** (Nachfolger von LocalTuya) oder über die
   Tuya-IoT-Platform-API.
2. Keys in der Konfiguration von NoCloud hinterlegen; der `tuya`-Treiber
   spricht die Geräte danach lokal (verschlüsselter Handshake auf 6668).
3. Optional: Tuya-Cloud-Domains per DNS-Sinkhole/VLAN blocken — die Geräte
   bleiben lokal funktionsfähig und verlieren nur OTA-Updates.

Ein Teil der Tuya-Geräte mit älterer Firmware exponiert Port 6668 nicht
(5 von 17 im Audit-Netz) und ist cloud-pflichtig — ein Firmware-Update
via Smart-Life-App könnte die lokale API jedoch öffnen.

## Nicht lokal steuerbar

Alle Geräte, die NoCloud **nicht** steuert (Cloud-zwingend, Identität unklar
oder eigener Integration überlassen), sind vollständig mit Begründung in
**[`docs/EXCLUSIONS.md`](docs/EXCLUSIONS.md)** dokumentiert: 10× Echo,
Smart-TV/Fire TV, Dreame, Orbit, DREO, BroadLink, SMARTFOX, unbekannte
ESP-Geräte, 5× Tuya-Cloud-only, ein Smartphone sowie BL-NET/Samsung-AC/WINET
(eigene Integrationen `ta_blnet` / `samsung_ac_local` / `winet`).

## Entwicklung & Tests

```bash
# Tests (benötigt pytest; PyYAML optional — sonst Skip der Inventory-Tests)
cd NoCloud
python3 -m pytest tests -q

# inventory.yaml aus dem Audit-JSON neu erzeugen
python3 scripts/build_inventory.py                       # Default: /tmp/netaudit/devices_final.json
python3 scripts/build_inventory.py pfad/zu/audit.json -o devices/inventory.yaml
```

Konventionen:

- Code und Docstrings **englisch**, Doku **deutsch**.
- Treiber-Module dürfen **kein `homeassistant` auf Modulebene** importieren
  (laden auch ohne HA), optionale Pakete lazy innerhalb der Methoden.
- Neue Familie = Eintrag in `const.FAMILIES` + Modul in `drivers/` +
  Mapping-Regel in `scripts/build_inventory.py`.
- Keine Secrets im Repo: keine Passwörter, Keys oder Konten in Doku,
  Inventar oder Tests (dafür gibt es einen [Test](tests/test_inventory.py)).

## Limitationen

- **Kein festes Inventar nötig**: die Discovery findet Geräte live
  (Setup-Sweep). Wer ein Inventar aus einem eigenen Audit generiert,
  sollte es als Snapshot verstehen — DHCP-Adressen können sich ändern,
  Discovery und `probe()` gleichen das laufend aus.
- **Keine Cloud-Steuerung** — by design. Geräte, die ohne Cloud nicht
  funktionieren, bleiben außen vor (siehe `docs/EXCLUSIONS.md`).
- **Tuya:** 5 von 17 Geräten sind cloud-pflichtig (kein Port 6668);
  lokaler Betrieb der übrigen setzt einen einmalig extrahierten Local-Key
  voraus.
- **Meross:** ohne einmalige Key-Extraktion keine lokale Ansteuerung.
- **BL-NET, Samsung-Klimagerät, WiNET-Ofen** werden von ihren bestehenden
  Integrationen (`ta_blnet`, `samsung_ac_local`, `winet`) betreut und
  sind in der Inventory mit Familie `""` als „nicht durch NoCloud
  gesteuert“ markiert.
- **Unbekannte ESP-Geräte** sind nicht zugeordnet und werden erst nach
  Klärung der Identität betrachtet.
- **Auto-Adopt**: nur Treffer mit *hoher* Erkennungs-Sicherheit werden
  automatisch übernommen (per Option `auto_adopt` abschaltbar); unsichere
  Hosts bleiben Kandidaten (`openhome_local.adopt_device` /
  `openhome_local.reject_device`). Übernommene und abgelehnte Geräte lassen
  sich aktuell nicht wieder entfernen (weder per Service noch UI) —
  Workaround: Integration entfernen und neu einrichten. Details:
  [`docs/ENTDECKUNG.md`](docs/ENTDECKUNG.md).
- Einzelne Treiber/Punkte können read-only sein (z. B. reine Sensorik);
  `async_command` wirft dann `NotImplementedError`.

---

*Lizenziert wie im Repository angegeben. Audit-Grundlage: ein
Netzwerk-Audit der `192.168.1.0/24` (26.12.2026).*