# Familie: Meross (Smart Plugs, Türöffner) — lokales MQTT

**Treiber:** `custom_components/openhome/drivers/meross.py` (`MerossDriver`)
**Familien-ID:** `meross` · **Ansteuerung:** rein lokal (MQTT Port 1883 auf dem Gerät selbst), nach einmaliger Key-Extraktion keine Cloud nötig.

## Geräteliste (11 Geräte aus dem Netzwerk-Audit)

Alle Geräte wurden im Audit nur mit Port 80 gesehen (antwortet mit 404 — das ist der Meross-Cloud-Gateway und für die lokale Steuerung **irrelevant**). Der lokale MQTT-Broker auf Port 1883 war nicht im Audit-Scan, die Geräte antworten aber laut Herstellerprotokoll dort.

| IP | MAC | Hinweise |
|---|---|---|
| 192.168.1.19 | `c4:e7:ae:19:7c:0b` | bekannter Gerätetyp s. u. |
| 192.168.1.74 | `c4:e7:ae:19:83:c7` | bekannter Gerätetyp s. u. |
| 192.168.1.88 | `c4:e7:ae:19:87:cb` | bekannter Gerätetyp s. u. |
| 192.168.1.100 | `48:e1:e9:83:97:11` | bekannter Gerätetyp s. u. |
| 192.168.1.101 | `48:e1:e9:83:7a:5d` | bekannter Gerätetyp s. u. |
| 192.168.1.104 | `c4:e7:ae:19:91:7d` | bekannter Gerätetyp s. u. |
| 192.168.1.105 | `c4:e7:ae:19:83:65` | bekannter Gerätetyp s. u. |
| 192.168.1.106 | `c4:e7:ae:19:95:ab` | bekannter Gerätetyp s. u. |
| 192.168.1.107 | `c4:e7:ae:19:83:cb` | bekannter Gerätetyp s. u. |
| 192.168.1.108 | `c4:e7:ae:19:83:7f` | bekannter Gerätetyp s. u. |
| 192.168.1.110 | `48:e1:e9:00:34:31` | bekannter Gerätetyp s. u. |

Bekannte Gerätetypen aus dem Bestand (das Audit ordnet sie nicht den einzelnen IPs zu): **Büro-Ventilator, Bibliothek-Stehlampe, Heizraum-Lüfter, Küche-Radio** — daneben typische Smart Plugs (Steckdosen) und ggf. Garagen-/Torantriebe von Meross.

## Einmalige Key-Extraktion (wichtig!)

Meross-Geräte sprechen ein eigenes MQTT-Protokoll, bei dem pro Gerät ein **lokaler Schlüssel (`local_key`)** nötig ist. Dieser Schlüssel wird einmalig aus der Meross-Cloud extrahiert:

1. Gerät einmalig korrekt in die **Meross-App** (bzw. HA-HACS-Integration `meross_lan`) einrichten — sie holt den Key aus der Cloud.
2. Den `local_key` aus der Integrations-Konfiguration/dem Gerätedatensatz auslesen (bei `meross_lan` z. B. über den Service *dump device info* bzw. den Config-Entry-Daten).
3. Den Key in OpenHome pro Gerät hinterlegen: `device.attrs["local_key"] = "<schlüssel>"`.

**Danach ist keine Cloud mehr nötig** — Polling und Schalten laufen ausschließlich im LAN. Die Cloud wird nur für die Extraktion (und Firmware-OTA) gebraucht.

Optionale attrs:

| Attribut | Bedeutung |
|---|---|
| `local_key` | lokaler Schlüssel (Pflicht für Auth + Verschlüsselung) |
| `encrypt` | `True` erzwingt AES-verschlüsselte Payloads (neuere Firmware braucht das oft) |
| `device_id` | explizite Geräte-ID für Topics/clientId (sonst aus der MAC abgeleitet) |
| `topics` | Override der Topics, z. B. `{"control": "...", "state": "..."}` |

## Koexistence mit HACS „meross_lan"

Die bestehende HA-Community-Integration **`meross_lan`** (HACS) kann und darf weiter existieren — beide Integrationen nutzen dasselbe lokale Protokoll. **Aber:**

- **Nicht dasselbe Gerät parallel von beiden Integrationen schalten/ steuern.** Mehrere MQTT-Clients sind zwar möglich, aber Doppel-Steuerung führt zu verwirrendem Zustandschaos und kann Geräte-Watchdogs stören.
- Empfohlene Aufteilung: entweder `meross_lan` behält die Geräte und OpenHome read-only/pollt nur, **oder** OpenHome übernimmt die Geräte und `meross_lan` wird für diese Geräte deaktiviert/entfernt.
- Der `local_key` muss in beiden Integrationen konsistent sein (derselbe Key schadet nicht; unterschiedliche Keys nach Cloud-Reset schon).

## Protokoll (Kurzfassung)

- **Broker:** MQTT auf dem Gerät selbst, **Port 1883**. Port 80 ist nur Cloud-Gateway/Pairing (liefert 404) und wird nicht verwendet.
- **Auth:** clientId aus der Geräte-ID (MAC-basiert), Username/Password = `local_key`.
- **Topics:** `appliance/<id>.control` (Anfragen/Befehle) und `appliance/<id>.state` (Antworten/Pushes des Geräts); `<id>` = `device_id`-Attr, sonst MAC ohne Separatoren.
- **Nachricht:** JSON `{"header": {...}, "payload": {...}}` mit Header-Feldern `namespace: "appliance"`, `messageid` (zufällig), `payloadVersion: 1`, `method`, `from` (MAC), `timestamp`.
- **Status/Zustand:** Meross-Feldnamen im `plug`-Payload, z. B. `{"plug": {"togglex": [{"channel": 0, "onoff": 1}]}}`.
- **Verschlüsselung:** neuere Firmware verlangt AES-128-CBC (`payload.encrypt` + Base64; Schlüssel = MD5(`local_key`), zufälliger 16-Byte-IV vor dem Ciphertext, PKCS7-Padding). Fällt auf unverschlüsselt zurück, wenn nicht konfiguriert.

Der Treiber ist **stateless** (eine kurze MQTT-Sitzung pro Anfrage) — parallele Updates verschiedener Geräte sind sicher.

## Entities

| Key | Typ | Beschreibung |
|---|---|---|
| `switch:0` (bzw. `switch:<n>`) | `switch` (schreibbar) | Steckdose/Kanal ein/aus (`togglex.onoff`) |
| `power:0` | `sensor` (W) | Leistung, wenn das Gerät Metering liefert |
| `voltage:0` | `sensor` (V) | Spannung |
| `current:0` | `sensor` (A) | Strom |
| `energy:0` | `sensor` (kWh) | Energiezähler (`total_increasing`) |
| `garage:<n>` | `binary_sensor` | Garagen-/Torstatus (`open`/`opening` → an) |

Messwerte werden **1:1** durchgereicht (ohne Skalierung) — falls eine Firmware z. B. in 0.1-W-Einheiten reportet, ist die Skalierung im Treiber (`_collect_meters`) anzupassen.

## Limits

- **Polling statt Push:** Der Treiber fragt bei jedem Update einmal per MQTT ab; echte Push-Events (ständig offene Verbindung) sind nicht implementiert.
- **Kein Cloud-Zugriff** nach der Key-Extraktion nötig — aber OTA-Firmware-Updates laufen weiterhin über die Meross-Cloud/App.
- **Garagen-Tore** werden nur als Status-Binary-Sensor dargestellt (Schalten ist am Gerät selbst über den Taster möglich); Befehle sind im Treiber nicht implementiert.
- Geräte, die den lokalen MQTT-Broker aus irgendwelchen Gründen nicht öffnen (sehr alte Firmware, Spezialgeräte), fallen auf `probe() = False` zurück und werden als offline markiert.

## Abhängigkeiten

`paho-mqtt` (MQTT-Client) und `cryptography` (AES) werden **lazy** im Treiber importiert und sind beides bereits Home-Assistant-Core-Abhängigkeiten — für den reinen Test-Betrieb (offline, gemockt) wird keins von beiden benötigt. Fehlt `paho-mqtt` in einer Fremd-Umgebung, gibt der Treiber eine klare Fehlermeldung mit `pip install paho-mqtt` aus.