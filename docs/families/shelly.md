# Familie „shelly" — Shelly-Geräte (lokale HTTP-API)

Driver: `custom_components/openhome/drivers/shelly.py` (`DRIVER = ShellyDriver`)

OpenHome steuert alle Shelly-Geräte **vollständig lokal** über die HTTP-API
auf Port 80 — keine Shelly-Cloud, kein Internetzugriff nötig. Die
Shelly-Cloud ist auf allen Geräten nur *optional* (laut Netzwerk-Audit).

## Geräteliste (laut Netzwerk-Audit, Subnetz 192.168.1.0/24)

| IP | Modell | MAC | Firmware | Generation | Anmerkung |
|----|--------|-----|----------|------------|-----------|
| 192.168.1.165 | Shelly Pro 4PM | `2c:bc:bb:b1:54:ec` | 2.2.2 | Gen3 | Energiezähler, 4 Kanäle |
| 192.168.1.166 | Shelly Plus 1PM | `fc:e8:c0:fc:eb:18` | 1.7.6 | Gen2 | u. a. PV-Überschussregelung |
| 192.168.1.167 | Shelly Plus 1PM | `1c:69:20:07:d3:f0` | 1.7.6 | Gen2 | |
| 192.168.1.168 | Shelly Plus 1PM | `78:ee:4c:d0:b8:a8` | 1.7.6 | Gen2 | |
| 192.168.1.169 | Shelly Plus 1PM | `78:ee:4c:c4:d4:a8` | 1.7.6 | Gen2 | |
| 192.168.1.170 | Shelly Plus 1PM | `78:ee:4c:c7:20:dc` | 1.7.6 | Gen2 | |
| 192.168.1.171 | Shelly Plus 1PM | `34:5f:45:20:a0:68` | 1.7.6 | Gen2 | |
| 192.168.1.172 | Shelly Plus 1PM | `78:ee:4c:c6:a9:74` | 1.7.6 | Gen2 | |
| 192.168.1.173 | Shelly Plus 1PM | `78:ee:4c:c9:45:14` | 1.7.6 | Gen2 | |
| 192.168.1.174 | Shelly 1 Mini G3 | `48:f6:ee:88:d4:a8` | 2.2.2 | Gen3 | RPC mit Auth möglich |
| 192.168.1.176 | Shelly 1 Mini G3 | `48:f6:ee:87:d7:c8` | 2.2.2 | Gen3 | RPC mit Auth möglich |

Insgesamt **11 Geräte**: 1× Pro 4PM, 8× Plus 1PM, 2× Shelly 1 Mini G3.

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

1. Familie `shelly` in der OpenHome-Konfiguration aktivieren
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
cd /home/wiju/dev/HomeAssistant/openhome
python3 -m pytest tests/test_shelly.py -q
```
