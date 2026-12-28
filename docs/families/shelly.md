# Familie „shelly" — Shelly-Geräte (lokale HTTP-API)

Driver: `custom_components/openhome_local/drivers/shelly.py` (`DRIVER = ShellyDriver`)

OpenHome (Local) steuert alle Shelly-Geräte **vollständig lokal** über die HTTP-API
auf Port 80 — keine Shelly-Cloud, kein Internetzugriff nötig. Die
Shelly-Cloud ist auf allen Geräten nur *optional* (laut Netzwerk-Audit).

## Gerätebestand (laut Netzwerk-Audit, Subnetz 192.168.1.0/24)

Insgesamt **11 Geräte**: 1× Shelly Pro 4PM (Energiezähler, 4 Kanäle),
8× Shelly Plus 1PM (u. a. für PV-Überschussregelung im Einsatz) und
2× Shelly 1 Mini G3. Firmware-Stände im Audit: 1.7.6 (Gen2) bzw. 2.2.2
(Gen3 — dort ist RPC mit Auth möglich).

## Protokoll

Alles läuft über HTTP (Port 80) mit JSON — bewusst kein MQTT/CoAP/Zigbee.

### Status abfragen

- **Gen2/Gen3:** `GET /rpc/Shelly.GetStatus` liefert alle Komponenten
  (`switch:0`, `em:0`, …) inkl. Telemetrie in einem Request.
- **Gen1 (Fallback):** `GET /status` (legacy, `things`-Array). Die RPC-Endpunkte
  funktionieren meist auch auf Gen1-Firmware; der Driver versucht RPC zuerst.

### Relais schalten

- **RPC (Gen1/2/3):** `POST /rpc/Switch.Set` mit Body
  `{"id": <Kanal>, "on": true|false}`
- **Gen1 legacy (Fallback):** `GET /relay/<Kanal>?url=turn=on|off` — der Driver
  nutzt diesen Pfad nur, wenn das Gerät als Gen1 erkannt wurde (oder die
  Generation unbekannt ist) und der RPC-Aufruf fehlschlägt.

### Energie- und Temperaturwerte

`Shelly.GetStatus` bzw. `Switch.GetStatus` liefern pro Kanal u. a.:

- Leistung: `active_power` / `apower` / `power` (W)
- Spannung: `voltage` (V)
- Strom: `current` (A)
- Energiezähler: `total_act_energy` / `aenergy` / `etotal` (**Wh** — der Driver
  rechnet in **kWh** um)
- Temperatur (falls vorhanden/angeschlossen): `temperature` / `temp` (°C)

Der Driver kennt alle bekannten Feldnamen-Varianten der verschiedenen
Firmware-Generationen und parke defensiv (unbekannte Felder werden ignoriert).

### Gen3-Authentifizierung (Pro 4PM, Mini G3)

Shelly Gen3-Geräte können die HTTP-API mit **HTTP-Basic-Auth** schützen
(einstellbar im Webedit unter *Controls → Manager* bzw. per
`Shelly.SetUser`). Der Driver unterstützt das — **Credentials werden nie
im Code gespeichert**, sondern zur Laufzeit aus den Geräte-Attrs gelesen:

```python
device.attrs["shelly_auth"] = {"username": "<BENUTZER>", "password": "<PASSWORT>"}
# alternativ auch:
device.attrs["shelly_username"] = "<BENUTZER>"
device.attrs["shelly_password"] = "<PASSWORT>"
```

Platzhalter oben ersetzen — echte Zugangsdaten gehören **nicht** in Code,
Doku oder Repository.

Verhalten ohne Credentials: Antwortet das Gerät mit HTTP 401/403, markiert
der Driver es als erreichbar mit `attrs["shelly"]["auth_required"] = True`
und loggt einen Hinweis. `probe()` schlägt in diesem Fall **nicht** fehl.

Empfehlung: Auth auf den Shelly-Geräten gar nicht aktivieren
(reines LAN, keine Cloud) oder die Credentials über die Geräte-Konfiguration
im Hub bereitstellen.

## Entities des Drivers

| Schlüssel | Typ | Inhalt |
|-----------|-----|--------|
| `switch:0` … `switch:N` | switch (schreibbar) | Relais Kanal N, Zustand `on`/`off` |
| `power:<Kanal>` | sensor | Leistung, Einheit **W**, `device_class: power` |
| `voltage:<Kanal>` | sensor | Spannung, Einheit **V**, `device_class: voltage` |
| `current:<Kanal>` | sensor | Strom, Einheit **A**, `device_class: current` |
| `energy:<Kanal>` | sensor | Energie, Einheit **kWh** (aus Wh umgerechnet), `device_class: energy` |
| `temperature:<Kanal>` | sensor | Temperatur, Einheit **°C**, `device_class: temperature` |

Alle Sensoren haben `state_class: measurement`. Beim Pro 4PM werden die
Energiezähler-Komponenten (`em:0` …) pro Kanal ebenfalls als
`power`/`voltage`/`current`/`energy`-Sensoren ausgewiesen; verschachtelte
Phasen-Objekte erhalten Schlüssel wie `power:0:a`. Doppelte Werte zwischen
`switch:`-Telemetrie und `em:`-Komponente werden dedupliziert.

## Befehle (`async_command`)

- `switch:N` = `True` / `False` (auch `"on"`/`"off"`) → Relais schalten
- `switch:N` = `"momentary"` → Impuls: ein, dann nach Standardeinstellung
  1 s automatisch aus
- `switch:N` = `"momentary:2.5"` → Impuls mit 2,5 s Einschaltzeit
- Dauer-Override pro Gerät: `device.attrs["shelly"]["momentary_seconds"]`

Ein Timer pro Gerät/Kanal sorgt dafür, dass ein laufender Momentary-Impuls
bei erneutem Schalten oder beim Schließen des Drivers sauber abbricht.

## Einrichtung

1. Familie `shelly` in der Konfiguration von OpenHome (Local) aktivieren
   (`enabled_families` enthält `"shelly"`).
2. Geräte werden über das Netzwerk-Audit-Inventar (Subnetz 192.168.1.0/24)
   gefunden; `probe()` bestätigt Reichbarkeit und reichert das Gerät an
   (Modell, Firmware, MAC, Generation in `device.attrs["shelly"]`).
3. Für Gen3-Geräte mit aktivierter API-Auth: Credentials wie oben über
   `device.attrs` bereitstellen (siehe Auth-Abschnitt).
4. Scan-Intervall: Standard 60 s (`scan_interval`).

### Abhängigkeiten

Der Driver importiert `aiohttp` **lazy** (nur bei tatsächlichem HTTP-Aufruf).
`aiohttp` ist in Home-Assistant-Core bereits enthalten — für den
`manifest.json` `requirements`-Eintrag ist **nichts** nötig. In einer
Standalone-Testumgebung gilt: `pip install aiohttp`.

## Fehlerverhalten

- `probe()` raised nie: nicht erreichbare Geräte liefern `False`.
- `async_update()` gibt bei Timeout/Fehler eine **leere Liste** zurück und
  loggt den Grund — ein defektes Gerät kann den Hub-Scan nicht brechen.
- Timeouts: Probe 3 s, Update 6 s, Kommando 4 s.

## Tests

Offline, ohne echten Netzwerkzugriff (der gesamte HTTP-Vorlauf ist in
`ShellyDriver._request_json` gebündelt und wird in den Tests gemockt):

```bash
cd OpenHome
python3 -m pytest tests/test_shelly.py -q
```
