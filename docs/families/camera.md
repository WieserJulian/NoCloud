# Familie: IP-Kameras (Dahua/Tapo) — RTSP/Snapshot

**Treiber:** `custom_components/openhome/drivers/camera_rtsp.py` (`CameraRtspDriver`)
**Familien-ID:** `camera` · **Ansteuerung:** rein lokal (RTSP Port 554 + HTTP-Snapshot), keine Cloud nötig.

## Geräteliste (7 Kameras)

| IP | Modell | Vendor | Offene Ports | Hinweise |
|---|---|---|---|---|
| 192.168.1.131 | Dahua-IP-Kamera | Zhejiang Dahua | 80, 443, 554, 5000 | „CAM Terasse“ — **ONVIF defekt** (siehe unten) |
| 192.168.1.133 | Dahua-IP-Kamera | Zhejiang Dahua | 554, 5000 | **kein HTTP-Port offen** → Snapshot via HTTP nicht möglich, nur RTSP |
| 192.168.1.135 | Dahua-IP-Kamera | Zhejiang Dahua | 80, 443, 554, 5000 | |
| 192.168.1.137 | Dahua-IP-Kamera | Zhejiang Dahua | 80, 443, 554, 5000 | |
| 192.168.1.141 | Dahua-IP-Kamera | Zhejiang Dahua | 80, 443, 554, 5000 | |
| 192.168.1.142 | TP-Link Tapo-Kamera | TP-Link Systems | 443, 554 | Kamera-Account nötig (Tapo-App) |
| 192.168.1.143 | TP-Link Tapo-Kamera | TP-Link Systems | 443, 554 | Kamera-Account nötig (Tapo-App) |

## Protokoll

### RTSP (Port 554)

- **Dahua (Hauptstream):**
  `rtsp://<user>:<pass>@<ip>:554/cam/realmonitor?channel=1&subtype=0`
  (`subtype=1` = Substream, falls nötig)
- **Tapo:**
  `rtsp://<user>:<pass>@<ip>:554/stream1`

### Snapshots (HTTP, nur Dahua)

- `http://<ip>/cgi-bin/snapshot.cgi` (Basic-Auth; manche Firmware akzeptiert auch `/snap.jpg`).
- **Tapo hat keinen offiziellen HTTP-Snapshot-Endpunkt** — der RTSP-Stream reicht.
- Der Treiber probt den Snapshot-Endpunkt nur bei Dahua-Kameras und nur, wenn HTTP (Port 80) laut Inventar offen ist. Bei `.133` (nur 554/5000) schlägt der Snapshot-Check erwartungsgemäß fehl, RTSP funktioniert trotzdem.

## Credentials (wichtig!)

- Zugangsdaten kommen **ausschließlich** aus `device.attrs` (`rtsp_user` / `rtsp_pass`, z. B. aus dem Inventar) oder aus der Treiber-Konfiguration (Konstruktor-Argumente `rtsp_user`/`rtsp_pass`). **Niemals hardcoden, keine echten Secrets ins Repo.**
- **Dahua:** eigene Kamera-Accounts (oft `admin` + individuelles Passwort; moderne Firmware kennt keine globalen Default-Passwörter mehr — im Zweifel das Kamera-Web-UI prüfen).
- **Tapo:** Es wird ein eigener **Kamera-Account** benötigt, den man in der Tapo-App unter *Erweiterte Funktionen → Kamera-Account (RTSP)* anlegt. Ohne diesen Account lehnt RTSP die Verbindung ab.
- Die RTSP-URL in den Entity-Attributes enthält die Credentials im Klartext (das ist beabsichtigt, damit HA/go2rtc die URL direkt nutzen kann) — Zugriff auf die HA-Konfiguration entsprechend schützen.

## Hinweis: `.131` („CAM Terasse“) — ONVIF-Timeout

Die Kamera auf `.131` hat eine **defekte ONVIF-Implementierung**: In Home Assistant tritt sie in `setup_retry` mit Timeouts auf (siehe `netzwerk-audit.md`, § „Mittel“/„Empfehlungen“). Für diese Kamera gilt:

- **RTSP-URL + Snapshot-Endpunkt statt ONVIF** verwenden (genau das liefert dieser Treiber als Entity-Attributes).
- Der Treiber markiert `.131` in `device.attrs` mit `onvif_broken=True` (Konstante `ONVIF_BROKEN_IPS` in `camera_rtsp.py`).
- Langfristig: Kamera neu konfigurieren bzw. Firmware aktualisieren, dann ist auch ONVIF wieder möglich.

## Alternative: HA-eigene camera-Integrationen

Dieser Treiber liefert nur die **Meta-Daten** (RTSP-/Snapshot-URLs als Entity-Attributes). Wer in HA echte Live-Bilder will, hat diese lokalen Alternativen:

1. **Generische `camera`-Plattform** (`generic.camera` / `camera` mit `platform: rtsp_to_hls` o. ä.) direkt mit der RTSP-URL betreiben — ohne Cloud.
2. **go2rtc-Integration:** RTSP-URLs eintragen, go2rtc transkodiert lokal (WebRTC/MSE) und stellt das Feed in HA bereit.
3. **ONVIF-Integration** für die Dahua-Kameras — **außer `.131`** (dort wie oben beschrieben auf RTSP/Snapshot ausweichen).

Die OpenHome-Entity (`camera:main`, read-only, State `None`) dient dabei als zentrale, lokal gepflegte Quelle für die URLs.

## Sicherheit (aus dem Netzwerk-Audit)

- Dahua: Self-signed Zertifikate, **bekannte Schwachstellen** — Firmware aktuell halten; SDK-Port 37777 war im Tiefenscan offen.
- Tapo: Zertifikate „TPRI-DEVICE“ mit Gültigkeit bis 2070 (ungewöhnlich, aber harmlos für lokalen Betrieb).
- Alle Kameras sind cloud-*optional*; dieses Integrationssegment nutzt ausschließlich lokalen Verkehr.

## Abhängigkeiten

Keine zusätzlichen Pip-Pakete nötig. Der optionale Snapshot-Check nutzt `aiohttp` (lazy import, in Home Assistant Core enthalten).
