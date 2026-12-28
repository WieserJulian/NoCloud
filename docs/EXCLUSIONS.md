# Ausgeschlossen: Cloud-only & nicht durch OpenHome (Local) gesteuerte Geräte

*Stand: Netzwerk-Audit 192.168.1.0/24 vom 26.12.2026 (108 Geräte).*

**Prinzip von OpenHome (Local):** Nur Geräte, die **wahr lokal steuerbar** sind, werden
angesteuert. Geräte, die zwingend eine Hersteller-Cloud benötigen (oder deren
Identität unklar ist), werden in `devices/inventory.yaml` mit `local: false`
und Begründung geführt — **steuerungstechnisch fassen sie OpenHome (Local) nicht an**.
Dieses Dokument ist die vollständige Liste dieser Geräte (ohne die
gerät-spezifischen Adressdaten — die stehen nur in der lokalen Inventory).

Legende: `local: false` in der Inventory bedeutet „von OpenHome (Local) nicht
gesteuert“. Der Grund steht jeweils im Feld `cloud_only_reason` bzw. in den
`notes` der Inventory.

---

## Übersicht

| Gruppe | Anzahl | Grund |
|---|---|---|
| Amazon Echo | 10 | Alexa-Cloud zwingend, Mikrofon-Gerät |
| Smart-TV / Fire TV | 2 | Cloud-Dienste (Alexa/Mirroring/Android) |
| Dreame | 1 | nur Dreame-Cloud |
| Orbit | 1 | nur Orbit-Cloud |
| DREO | 2 | nur DREO-Cloud |
| BroadLink | 1 | nur BroadLink-eCloud |
| SMARTFOX | 1 | Cloud-Endpunkt im Firmware-JS bestätigt |
| Unbekannte ESP-Geräte | 3 | Identität unklar |
| Tuya cloud-only (ältere FW) | 5 | kein lokaler Port 6668 |
| Smartphone | 1 | privates Endgerät, keine Integration |
| Eigene Integrationen (lokal) | 3 | werden von OpenHome (Local) nicht gesteuert |
| Sonstige, nicht zugeordnet | 10 | keine passende Familie / prüfen |

---

## 1. Amazon Echo (Familie `echo`, 10 Geräte)

Alexa-Cloud ist zwingend; es handelt sich um Mikrofon-Geräte mit
Dauerlausch-Funktion. Ein lokaler Betrieb ohne Amazon-Konto ist nicht
vorgesehen. Alle 10 Geräte zeigten im Audit Port 8888 offen; bei einem
Gerät war Spotify-Connect (mDNS) aktiv, eines war zur Scan-Zeit
offline/gefiltert.

**Datenschutz-Hinweis aus dem Audit:** 10× Mikrofon-Geräte mit Cloud —
bewusst entscheiden, ggf. eigenes VLAN.

## 2. Smart-TV & Fire TV (Familie `smarttv`, 2 Geräte)

Ein Samsung Smart-TV mit den Ports 7000/8080/9999 für Casting sowie ein
Amazon Fire TV/Android-Gerät mit Amazon-/Android-Diensten. Zwar
existieren lokale Casting-Ports, aber die Geräte sind auf
Cloud-Dienste (Alexa/Mirroring/Android) angewiesen — OpenHome (Local) steuert sie
nicht.

## 3. Dreame (Familie `dreame`, 1 Gerät)

Dreame-Saugroboter: nur Dreame-App/Cloud, keine lokalen Ports.

## 4. Orbit (Familie `orbit`, 1 Gerät)

Orbit-Bewässerungssteuerung: nur Orbit-App/Cloud, keine lokalen Ports.

## 5. DREO (Familie `dreo`, 2 Geräte)

Zwei DREO-Smart-Geräte (OUI „Part II Research“ = DREO): keine offenen
Ports, nur DREO-Cloud.

## 6. BroadLink (Familie `broadlink`, 1 Gerät)

BroadLink-Gerät (Universal-Fernbedienung): nur BroadLink-eCloud, keine
lokalen Ports.

## 7. SMARTFOX (Familie `smartfox`, 1 Gerät)

SMARTFOX-Energiemanagement: Cloud-Endpunkt `my.smartfox.at` im
Client-JavaScript der Weboberfläche **bestätigt**; ohne Cloud nur
eingeschränkter Funktionsumfang.

## 8. Unbekannte ESP-Geräte (Familie `unknown_esp`, 3 Geräte)

Espressif-Chips ohne identifizierbare Funktion — erst zuordnen, dann
entscheiden (ggf. neu flashen). Zwei hatten keine offenen Ports; bei einem
antwortete Port 8080 nur mit `400 Bad Request` — eigenes
(nicht-HTTP-)Protokoll.

**Abgrenzung:** Ein Espressif-Gerät mit **Port 6668** offen wird laut Audit
vermutlich als Tuya-Gerät mit ESP-Modul gewertet — es gehört daher zur
Familie `tuya` (lokal) und **nicht** hierher.

## 9. Tuya cloud-only (Familie `tuya`, `local: false`, 5 Geräte)

**Begründung:** Auch im Tiefenscan kein lokaler Port (6666/6668/7000
geschlossen) → ältere Firmware. Diese 5 der 17 Tuya-Geräte laufen
ausschließlich über die Tuya-Cloud. Die übrigen 12 Tuya-Geräte mit offenem
Port 6668 werden lokal angesteuert (siehe README, Abschnitt
„Einmalige Key-Extraktion“).

**Mögliche Verbesserung:** Ein Firmware-Update via Smart-Life-App könnte die
lokale API öffnen — danach wären diese Geräte lokal ansteuerbar (der
Inventory-Eintrag würde auf `local: true` wechseln).

## 10. Smartphone (1 Gerät)

Ein privates Endgerät mit randomisierter MAC („Private Address“,
iOS/Android) — kein Integrations-Kandidat.

## 11. Geräte eigener Integrationen (lokal, aber NICHT durch OpenHome (Local))

Diese Geräte sind lokal steuerbar, werden aber von bestehenden,
spezialisierten Integrationen betreut — OpenHome (Local) lässt sie bewusst in Ruhe
(Familie `""`, `local: true`, die eigene Integration ist in den `notes`
vermerkt):

| Gerät | Bestehende Integration |
|---|---|
| BL-NET Bootloader (Technische Alternative, UVR1611-CAN) | `ta_blnet` (CAN-Bus) |
| Samsung Klimagerät | `samsung_ac_local` (lokales OCF/DTLS, Port 49154) |
| WiNET-Ofen | `winet` |

## 12. Sonstige Geräte ohne Familie (nicht zugeordnet)

Technisch meist lokal, aber keiner Familie von OpenHome (Local) zugeordnet — in der
Inventory mit `local: false`, Grund „unzugeordnet/pruefen“ geführt. Im
Einzelnen: eine Debian-Server-VM (keine IoT-Funktion), ein Industrie-Gerät
mit Hi-Link-HLK-RM08K-WiFi-Zusatzmodul (zuordnen), ein Fanvil-VoIP-Telefon
bzw. Gateway (SIP-Telefonie lokal — eigene Zuständigkeit), ein
Internetradio mit Frontier-Silicon-Module (braucht Streaming-Dienste,
cloud-abhängig), zwei Drucker (HP LaserJet M476dw bzw. HP OfficeJet Pro
9720e — lokaler Druck möglich, kein Bedarf an OpenHome (Local)), ein offline
TP-Link-Gerät (alle Ports geschlossen — Identität klären), ein
MOBILE-ALERTS-Gateway V1.50.00 (GSM/SMS-Gateway, Web-UI lokal —
IP-Konflikt prüfen), ein IBM-Rackserver (System x) mit IMM
(Server-Management, keine IoT-Funktion) sowie die Home-Assistant-Instanz
selbst (VM).

---

## Was diese Liste ändern könnte

- **Tuya cloud-only (5 Geräte):** Firmware-Update → ggf. lokaler Port 6668.
- **Unbekannte ESP-Geräte (3):** Identität klären; wenn sie sich als
  ESPHome/Tasmota flashen lassen, wären sie als lokale Geräte integrierbar.
- **Das offline TP-Link-Gerät:** wieder erreichbar machen und identifizieren.

*Quelle: `devices_final.json` aus dem Netzwerk-Audit (`/tmp/netaudit`) sowie
`netzwerk-audit.md`. Regenerierbar via `python3 scripts/build_inventory.py`.*