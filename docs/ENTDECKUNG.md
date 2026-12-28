# Entdeckung & Übernahme (Discovery & Adoption)

OpenHome (Local) findet seine Geräte **on the fly**: ein Setup-Sweep scannt bei
jedem Setup/Neustart das LAN, identifiziert unbekannte Hosts per
Fingerprinting und übernimmt sie — je nach Konfidenz automatisch oder als
Vorschlag. Ein festes Inventar ist **optional** (siehe README). Dieses
Dokument beschreibt, wie das läuft und wie du als User entscheidest.

---

## Ablauf pro Scan-Zyklus

Der **erste** Zyklus startet sofort bei jedem Setup/Neustart
(„Setup-Sweep", non-blocking — das Setup wartet nicht auf den Scan):

1. **Port-Scan** des konfigurierten Subnets (Default `192.168.1.0/24`,
   max. `/20`) auf die Ports der aktivierten Familien — rein **read-only**,
   keine Steuerkommandos, mit Timeout und begrenzter Parallelität.
2. **Bekannte Geräte** (übernommen oder aus dem Inventar): `online`/
   `discovered`-Status und offene Ports werden aktualisiert.
3. **Unbekannte Hosts** mit offenen Ports: **Fingerprinting** (Banner-Grab,
   siehe unten) → bei **hoher** Konfidenz in einer lokal-fähigen Familie:
   **automatische Übernahme** (wenn `auto_adopt` aktiv, s. u.); sonst
   Kandidat in der Pending-Liste.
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

IPs auf der Ignore-Liste (Config-Option `ignored_ips`, Default: leer)
werden übersprungen.

## Fingerprinting

Für unbekannte Hosts macht OpenHome (Local) **ein** HTTP-`GET /` auf den offenen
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

## Automatische Übernahme (Auto-Adopt)

Treffer mit **hoher** Konfidenz in einer lokal-fähigen Familie werden
automatisch übernommen — ohne manuelle Entscheidung:

- **Voraussetzungen:** hohe Konfidenz (Banner-Signatur, siehe Tabelle),
  lokal-fähige Familie, und die IP steht weder auf der Ignore-/
  Ablehnungs-Liste noch wird sie aus dem Inventar verwaltet.
- **Persistenz:** wie bei manueller Übernahme in der Config-Entry
  (`adopted_devices`); geloggt wird nur IP + Familie
  („… as … (auto-adopted, high confidence)“).
- **Abschalten:** Option `auto_adopt = false` im Config-Flow — dann
  bleiben alle unbekannten Hosts (auch hoch konfidente) Kandidaten.
- **Grenze:** übernommene Geräte (manuell **oder** auto) lassen sich
  aktuell **nicht wieder entfernen** — weder per Service noch per UI.
  Workaround: die Integration entfernen und neu einrichten (dabei gehen
  alle Einträge verloren; der Setup-Sweep findet die Geräte danach
  automatisch wieder).

## Kandidaten sichtbar machen

- **Sensor** „Ausstehende Geräte“ (`sensor.ausstehende_geraete`):
  Zustand = Anzahl Kandidaten; Attribute = Liste mit `ip`, `family_hint`,
  `ports`, `evidence`.
- **Event** `openhome_local_unknown_devices` mit Payload `{ips, hints}` — für
  Automationen/Nachrichten nutzbar.
- **Log** (INFO): Discovery-Zusammenfassung mit der Zahl unbekannter Hosts
  und auto-übernommener Geräte (nur IP + Familie).

## Übernahme: `openhome_local.adopt_device`

Ein unbekannter Host wird als verwaltetes Gerät übernommen:

```yaml
action: openhome_local.adopt_device
data:
  ip: "192.168.1.103"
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

## Ablehnung: `openhome_local.reject_device`

```yaml
action: openhome_local.reject_device
data:
  ip: "192.168.1.109"
```

Der Host wandert auf die Ablehnungsliste (`rejected_ips` in der
Config-Entry) und wird **nie wieder** gefingerprintet oder vorgeschlagen.
Rückgängig: eine „Un-Reject"-Funktion gibt es bisher nicht per Service/UI
— Workaround s. o. (Integration entfernen und neu einrichten; die IP
erscheint danach wieder als Kandidat).

## Grundregel & Grenzen

- **Vertrauensentscheidung:** OpenHome (Local) steuert nur truly lokal Steuerbare.
  Cloud-pflichtige Geräte (Echo, Smart-TV, …) bitte **ablehnen** — siehe
  [`EXCLUSIONS.md`](EXCLUSIONS.md).
- Die **Discovery ist die Source of Truth**: übernommene Geräte leben in
  der Config-Entry, nie in einer `inventory.yaml` geschrieben. Wer ein
  optionales Inventar nutzt, verwaltet es getrennt (Dedup über IP).
- Fingerprinting erkennt an Banner/Ports — Geräte ohne Web-Banner bleiben
  „unbekannt“ (ohne Hinweis) und brauchen manuelle Familien-Wahl.
- Pro Sitzung wird jeder Host nur einmal sondiert; nach HA-Neustart können
  Kandidaten erneut auftauchen (es sei denn, adopted/rejected ist
  persistiert — auto-übernommene Geräte sind es).
- DHCP-Adressen können wechseln: ein übernommenes Gerät kann dann unter
  neuer IP als neuer Kandidat auftauchen — erneut übernehmen, den veralteten
  Eintrag bei Bedarf ablehnen (oder statische DHCP-Leases setzen).