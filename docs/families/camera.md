# Familie: IP-Kameras (Dahua/Tapo) — RTSP/Snapshot

**Treiber:** `custom_components/openhome_local/drivers/camera_rtsp.py` (`CameraRtspDriver`)
**Familien-ID:** `camera` · **Ansteuerung:** rein lokal (RTSP Port 554 + HTTP-Snapshot), keine Cloud nötig.

## Gerätebestand (7 Kameras)

5× Dahua-IP-Kameras und 2× TP-Link Tapo-Kameras. Port-Bild laut Audit:
Die Dahua-Geräte mit HTTP-Basis haben 80, 443, 554, 5000 offen; eine
Dahua-Kamera nur 554/5000 (**kein HTTP-Port offen** → Snapshot via HTTP
nicht möglich, nur RTSP). Tapo-Kameras: 443, 554; Kamera-Account nötig
(Tapo-App).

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
- Der Treiber probt den Snapshot-Endpunkt nur bei Dahua-Kameras und nur, wenn HTTP (Port 80) laut Inventar offen ist. Bei der Dahua-Kamera ohne HTTP-Port (nur 554/5000) schlägt der Snapshot-Check erwartungsgemäß fehl, RTSP funktioniert trotzdem.

## Credentials (wichtig!)

- Zugangsdaten kommen **ausschließlich** aus `device.attrs` (`rtsp_user` / `rtsp_pass`, z. B. per `adopt_device`-Service hinterlegt) oder aus der Treiber-Konfiguration (Konstruktor-Argumente `rtsp_user`/`rtsp_pass`). **Niemals hardcoden, keine echten Secrets ins Repo.**
- **Dahua:** eigene Kamera-Accounts (oft `admin` + individuelles Passwort; moderne Firmware kennt keine globalen Default-Passwörter mehr — im Zweifel das Kamera-Web-UI prüfen).
- **Tapo:** Es wird ein eigener **Kamera-Account** benötigt, den man in der Tapo-App unter *Erweiterte Funktionen → Kamera-Account (RTSP)* anlegt. Ohne diesen Account lehnt RTSP die Verbindung ab.
- Die RTSP-URL in den Entity-Attributes ist **credential-frei**
  (`rtsp://<ip>:554/<pfad>`) — Credentials dürfen niemals ins Frontend, die
  API oder den Recorder gelangen. Die vollständige URL mit Zugangsdaten
  baut der Treiber bedarfsgerecht nur für die Stream-Quelle der
  Camera-Entity selbst (`build_internal_rtsp_url`) — weder gespeichert
  noch geloggt.

## Hinweis: ONVIF-Timeout bei einer Dahua-Kamera

Eine der Dahua-Kameras hat eine **defekte ONVIF-Implementierung**: In Home Assistant tritt sie in `setup_retry` mit Timeouts auf (siehe `netzwerk-audit.md`, § „Mittel“/„Empfehlungen“). Für diese Kamera gilt:

- **RTSP-URL + Snapshot-Endpunkt statt ONVIF** verwenden (genau das liefert dieser Treiber als Entity-Attributes).
- Der Treiber markiert die betroffene Kamera in `device.attrs` mit `onvif_broken=True` (Konstante `ONVIF_BROKEN_IPS` in `camera_rtsp.py`; die Konstante wird **leer** ausgeliefert — echte Geräte-IPs sind benutzerspezifisch. Die betroffene IP in der eigenen Installation eintragen).
- Langfristig: Kamera neu konfigurieren bzw. Firmware aktualisieren, dann ist auch ONVIF wieder möglich.

## Live-Bilder: Camera-Entity von OpenHome (Local) und Alternativen

Der Treiber liefert eine echte **Camera-Entity** (`camera:main`): die
Die `camera`-Plattform von OpenHome (Local) setzt deren Stream-Quelle beim Setup per
bedarfsgerecht gebauter, vollständiger RTSP-URL (mit Credentials) — die
Credentials bleiben dabei aus Attributes/Recorder fern. Für besondere
Fälle bleiben lokale Alternativen:

1. **go2rtc-Integration:** da die URL in den Entity-Attributes
   credential-frei ist, muss die go2rtc-Konfiguration die vollständige URL
   selbst zusammensetzen: `rtsp://<user>:<pass>@<ip>:554/<pfad>` (Pfad je
   Marke — siehe oben; Zugangsdaten aus `rtsp_user`/`rtsp_pass`). go2rtc
   transkodiert lokal (WebRTC/MSE) und stellt das Feed in HA bereit.
2. **Generische `camera`-Plattform** (`generic.camera` o. ä.) direkt mit
   der selbst zusammengesetzten RTSP-URL betreiben — ohne Cloud.
3. **ONVIF-Integration** für die Dahua-Kameras — **außer der Kamera mit
   defektem ONVIF** (dort wie oben beschrieben auf RTSP/Snapshot
   ausweichen).

## Sicherheit (aus dem Netzwerk-Audit)

- Dahua: Self-signed Zertifikate, **bekannte Schwachstellen** — Firmware aktuell halten; SDK-Port 37777 war im Tiefenscan offen.
- Tapo: Zertifikate „TPRI-DEVICE“ mit Gültigkeit bis 2070 (ungewöhnlich, aber harmlos für lokalen Betrieb).
- Alle Kameras sind cloud-*optional*; dieses Integrationssegment nutzt ausschließlich lokalen Verkehr.

## Abhängigkeiten

Keine zusätzlichen Pip-Pakete nötig. Der optionale Snapshot-Check nutzt `aiohttp` (lazy import, in Home Assistant Core enthalten).
