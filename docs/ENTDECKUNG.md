# Entdeckung & Übernahme (Discovery & Adoption)

openhome findet nicht nur die Geräte aus dem festen Inventar
(`devices/inventory.yaml`, 108 Geräte aus dem Netzwerk-Audit), sondern
erkennt auch **neue, unbekannte Hosts** im LAN und bietet an, sie zu
übernehmen. Dieses Dokument beschreibt, wie das läuft und wie du als User
entscheidest.

---

## Ablauf pro Scan-Zyklus

1. **Port-Scan** des konfigurierten Subnets (Default `192.168.1.0/24`,
   max. `/20`) auf die Ports der aktivierten Familien — rein **read-only**,
   keine Steuerkommandos, mit Timeout und begrenzter Parallelität.
2. **Bekannte Geräte** (aus dem Inventar): `online`/`discovered`-Status und
   offene Ports werden aktualisiert.
3. **Unbekannte Hosts** mit offenen Ports: **Fingerprinting** (Banner-Grab,
   siehe unten) → landen als **Kandidaten** in der „Pending“-Liste.
4. **Polling** der aktivierten Familien über die Familiendreiber.

Ein Fund wird **pro Sitzung nur einmal** gefingerprintet — unbekannte Hosts
werden nicht dauernd neu sondiert.

## Gescannte Ports pro Familie

| Familie | Ports |
|---|---|
| `shelly` | 80, 443 |
| `meross` | 1883, 80 |
| `tuya` | 6668 |
| `camera` | 554, 80 |
| `energy` | 80, 443, 502 |
| `climate` | 502, 1883, 80, 443 |
| `infra` | 23, 80, 443, 5000, 5001 |

IPs auf der Ignore-Liste (Config-Option `ignored_ips`) werden übersprungen.

## Fingerprinting

Für unbekannte Hosts macht openhome **ein** HTTP-`GET /` auf den offenen
Web-Ports (80/443, Timeout 2 s, max. ~8 KB Antwort, Parallelität begrenzt)
und gleicht den Banner mit einer Signatur-Tabelle ab:

| Signal (Banner, case-insensitive) | Familie | Konfidenz |
|---|---|---|
| „shelly“ | `shelly` | hoch |
| Port 6668 offen | `tuya` | hoch (6668 ist Tuya-spezifisch) |
| „meross“ | `meross` | hoch |
| „dahua“ / „tapo“ / „luwia“ / „avtech“ | `camera` | hoch |
| „fronius“ / „solar_api“ / „keba“ | `energy` | hoch |
| „luxtronik“ / „dyson“ / „miele“ | `climate` | hoch |
| „synology“ / „dsm“ | `infra` | hoch |
| „ubiquiti“ / „unifi“ | `infra` | hoch |
| „avm“ / „fritz!“ | `infra` | hoch |
| „american power“ / „apc“ | `infra` | hoch |
| „tp-link“ | `infra` | hoch |

Reine Port-Heuristiken ohne Treffer im Banner: Port 554 → `camera`
(mittel), Port 1883 → Hinweis auf `meross` (niedrig). Ohne jedes Signal
bleibt der Kandidat ohne Familien-Hinweis — dann entscheidest du manuell.

Das Fingerprinting wirft **nie** Fehler (schlug es fehl, gibt es nur einen
niedrig konfidenten Kandidaten mit Port-Liste) und sendet **nichts** außer
dem einen GET.

## Kandidaten sichtbar machen

- **Sensor** `sensor.openhome_pending_adoptions`: Zustand = Anzahl
  Kandidaten; Attribute = Liste mit `ip`, `family_hint`, `ports`,
  `evidence`.
- **Event** `openhome_unknown_devices` mit Payload `{ips, hints}` — für
  Automationen/Nachrichten nutzbar.
- **Log** (INFO): „Discovery: N unbekannte Host(s) …“ mit IPs und Hinweisen.

## Übernahme: `openhome.adopt_device`

Ein unbekannter Host wird als verwaltetes Gerät übernommen:

```yaml
action: openhome.adopt_device
data:
  ip: "192.168.1.166"
  family: shelly          # Pflicht: eine der 7 Familien
  name: "Balkon Steckdose"   # optional
  attrs:                    # optional — z. B. Zugangsdaten
    shelly_username: ""
    shelly_password: ""
```

Verhalten:

- Das Gerät landet in der Registry und wird **in der Config-Entry persistiert**
  (`adopted_devices`) — überlebt Neustarts **und** Integrations-Updates
  (im Gegensatz zu Dateien in `custom_components/`).
- Im nächsten Poll-Zyklus wird es angesteuert, **sofern** die Familie
  aktiviert ist und `local` ist.
- **Ohne Zugangsdaten** degradiert der Treiber ehrlich auf „unavailable“ —
  es gibt keinen unsicheren Fallback.
- **Attribute werden niemals geloggt** (nur IP und Familie).

## Ablehnung: `openhome.reject_device`

```yaml
action: openhome.reject_device
data:
  ip: "192.168.1.99"
```

Der Host wandert auf die Ablehnungsliste (`rejected_ips` in der
Config-Entry) und wird **nie wieder** gefingerprintet oder vorgeschlagen. Rückgängig:
Eintrag in der Config-Entry (Einstellungen → OpenHome → Optionen) entfernen.

## Grundregel & Grenzen

- **Vertrauensentscheidung:** openhome steuert nur truly lokal Steuerbare.
  Cloud-pflichtige Geräte (Echo, Smart-TV, …) bitte **ablehnen** — siehe
  [`EXCLUSIONS.md`](EXCLUSIONS.md).
- Das **Inventar bleibt die Source of Truth** für die ursprünglichen
  108 Geräte; übernommene Geräte sind eine **Ergänzung** (Config-Entry),
  sie werden *nicht* in `inventory.yaml` geschrieben.
- Fingerprinting erkennt an Banner/Ports — Geräte ohne Web-Banner bleiben
  „unbekannt“ (ohne Hinweis) und brauchen manuelle Familien-Wahl.
- Pro Sitzung wird jeder Host nur einmal sondiert; nach HA-Neustart können
  Kandidaten erneut auftauchen (es sei denn, adopted/rejected ist persistiert).
- DHCP-Adressen können wechseln: ein übernommenes Gerät kann dann unter
  neuer IP als neuer Kandidat auftauchen — erneut übernehmen, den veralteten
  Eintrag bei Bedarf ablehnen (oder statische DHCP-Leases setzen).