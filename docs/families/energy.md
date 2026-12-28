# Familie „energy" — Fronius Solar + KEBA Wallbox (lokales HTTP)

Driver: `custom_components/openhome/drivers/energy.py` (`DRIVER = EnergyDriver`)

OpenHome steuert alle Geräte dieser Familie **vollständig lokal** über HTTP im
LAN — keine Vendor-Cloud nötig. Der Untertyp (Fronius vs. KEBA) wird per
`attrs["subtype"]`/`attrs["brand"]` oder Model-/Name-Text erkannt.

## Geräteliste (laut Netzwerk-Audit, Subnetz 192.168.1.0/24)

| IP | Modell | MAC | Ports | Anmerkung |
|----|--------|-----|-------|-----------|
| 192.168.1.158 | Fronius (älterer Symo-Wechselrichter oder Ohmpilot) | `00:03:ac:5e:a0:3d` | 80 | altes Solar-Web-UI; evtl. ohne `/api/heartbeat` |
| 192.168.1.160 | Fronius Symo GEN24 100 Plus (Hybrid) | `00:03:ac:3f:a3:65` | 80, 443, 5000 | mDNS „Fronius Symo GEN24 100 Plus-33102173", nginx |
| 192.168.1.161 | KEBA KeContact P30 Wallbox | `00:60:b5:46:2c:e5` | 80 | lwIP, Typ unklar — Best-Effort |
| 192.168.1.162 | KEBA KeContact P30 Wallbox | `00:60:b5:36:79:d3` | 80 | FW v3.10.61 |

Bei KEBA ist **weder 502 (Modbus) noch 443** offen — lokale Anbindung
primär über HTTP auf Port 80.

## Fronius Solar API (HTTP, JSON — öffentlich dokumentiert)

- **Probe/Heartbeat:** `GET /api/heartbeat` → `{"Success": true, ...}`.
  Ältere Firmware kennt den Pfad nicht; dann dient
  `GET /solar_api/v1/GetPowerFlowRealtimeData.fcgi` als Reachability-Check.
- **Leistung:** `GetPowerFlowRealtimeData.fcgi` → `Body.Data.Site`:
  - `P` — PV-Gesamtleistung (W) → Sensor `pv_power`
  - `Meter` — Netzleistung (W, negativ = Einspeisung) → Sensor `grid_power`
  - `Load` — Hausverbrauch (W) → Sensor `load_power`
- **Ertrag/Zähler:** `GetInverterRealtimeData.fcgi?Scope=Device&DataSection=Common`
  → `Body.Data` (pro Kanal) → `EnergyCounter` (gesamt) und
  `TotalDailyEnergy` (heute), Einträge mit `Value`/`Unit`.
  Rohwerte in **Wh** rechnet der Driver in **kWh** um; fehlende Felder
  werden übersprungen, nichts wird erfunden.
  → Sensoren `pv_energy_total` / `pv_energy_today`
  (device_class `energy`, state_class `total_increasing`).

Alle Leistungssensoren: device_class `power`, state_class `measurement`, Unit `W`.

## KEBA KeContact P30 (Best-Effort)

Für die P30 gibt es **keine verlässliche öffentliche lokale API-Doku**.
Der Driver arbeitet deshalb defensiv:

- **Probe:** TCP 80 + `GET /` — jede HTTP-Antwort zählt als erreichbar.
- **Update:** Versuch über konfigurierbare Endpoints
  `attrs["keba_endpoints"]` (Liste von Pfaden, Default:
  `["/api/externalCharging", "/status", "/data/status.htm"]`).
  JSON-Antworten werden sensibel gemappt (Ladestatus, Strom, Leistung,
  Max-Strom — Schlüsselvarianten werden case-/underscore-insensitiv
  gesucht); alles andere wird ignoriert.
- **Garantie:** Das Gerät wirft nie — wenn nichts Parsebares kommt, bleibt
  es über den Probe online, `async_update` gibt `[]` zurück.

### Entities (nur bei echten Werten)

| Key | Typ | Bedingung |
|-----|-----|-----------|
| `sensor:charging_power` | Sensor (W) | Endpoint liefert Leistungswert |
| `sensor:current` | Sensor (A) | Endpoint liefert Stromwert |
| `switch:charging_enabled` | Switch (schreibbar) | Endpoint liefert Ladestatus |
| `number:max_current` | Number (A, schreibbar) | Endpoint liefert Max-Strom; min/max/step aus `attrs["keba_max_current_limits"]` (Default 6/32/1) |

### Schreiben (opt-in)

Schreibbefehle brauchen einen konfigurierten Pfad
`attrs["keba_command_path"]` (GET mit Query-Params `enable=0/1` bzw.
`maxcurrent=<A>`). Ohne Konfiguration wirft `async_command`
`NotImplementedError` — es wird nichts raten. Fronius ist reiner Lesezugriff.

### Modbus-Option (stdlib, optional)

Wenn später Port 502 aktiviert wird, kann der Modbus-TCP-Client
(FC 3/4, nur `struct`/`asyncio`, keine externen Pakete) über
`attrs["modbus_enabled"] = true` eingeschaltet werden. Registerbelegung über
`attrs["modbus_registers"]` (Liste von `{key, function, start, count, scale}`);
Default ist die übliche KEBA-Schreibweise (Input-Register 300er-Block —
**vor Aktivierung am Handbuch der Gerät Firmware verifizieren**).
Fehlerhafte Register werden einzeln übersprungen.

## Limits & Hinweise

- **Abhängigkeit:** `aiohttp` wird lazy importiert (in HA Core enthalten).
  Fehlt es, meldet der Driver klar `pip install aiohttp` und gilt als
  nicht erreichbar. Für Standalone-Nutzung in `manifest.json`
  unter `requirements` ergänzen.
- HTTP-Timeout für Updates: ~5 s; Probe-Timeout: 3 s.
- Fronius-Sensoren erscheinen nur, wenn das Gerät die Felder liefert
  (ältere Firmware kann `Load`/`Meter` weglassen).
- KEBA-Werte sind Best-Effort: ohne verwertbare JSON-Antwort bleibt die
  Familie an diesem Gerät leer (kein Error, kein Retry-Sturm).
- Keine Zugangsdaten im Code; credentials gehören in `device.attrs`
  (bzw. Inventory), nie in Doku oder Repository.
