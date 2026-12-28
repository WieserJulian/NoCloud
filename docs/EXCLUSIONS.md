# Ausgeschlossen: Cloud-only & nicht durch openhome gesteuerte Geräte

*Stand: Netzwerk-Audit 192.168.1.0/24 vom 26.12.2026 (108 Geräte).*

**Prinzip von openhome:** Nur Geräte, die **wahr lokal steuerbar** sind, werden
angesteuert. Geräte, die zwingend eine Hersteller-Cloud benötigen (oder deren
Identität unklar ist), werden in `devices/inventory.yaml` mit `local: false`
und Begründung geführt — **steuerungstechnisch fassen sie openhome nicht an**.
Dieses Dokument ist die vollständige Liste dieser Geräte.

Legende: `local: false` in der Inventory bedeutet „von openhome nicht
gesteuert“. Der Grund steht jeweils im Feld `cloud_only_reason` bzw. in den
`notes` der Inventory.

---

## Übersicht

| Gruppe | Anzahl | Geräte (IP) | Grund |
|---|---|---|---|
| Amazon Echo | 10 | .15 .20 .31 .43 .52 .56 .57 .61 .67 .81 | Alexa-Cloud zwingend, Mikrofon-Gerät |
| Smart-TV / Fire TV | 2 | .16 .37 | Cloud-Dienste (Alexa/Mirroring/Android) |
| Dreame | 1 | .38 | nur Dreame-Cloud |
| Orbit | 1 | .40 | nur Orbit-Cloud |
| DREO | 2 | .63 .85 | nur DREO-Cloud |
| BroadLink | 1 | .154 | nur BroadLink-eCloud |
| SMARTFOX | 1 | .163 | Cloud-Endpunkt im Firmware-JS bestätigt |
| Unbekannte ESP-Geräte | 3 | .23 .47 .156 | Identität unklar |
| Tuya cloud-only (ältere FW) | 5 | .29 .41 .46 .59 .62 | kein lokaler Port 6668 |
| Smartphone | 1 | .70 | privates Endgerät, keine Integration |
| Eigene Integrationen (lokal) | 3 | .125 .126 .151 | werden von openhome nicht gesteuert |
| Sonstige, nicht zugeordnet | 10 | .22 .42 .44 .64 .98 .99 .120 .155 .175 .200 | keine passende Familie / prüfen |

---

## 1. Amazon Echo (Familie `echo`, 10 Geräte)

Alexa-Cloud ist zwingend; es handelt sich um Mikrofon-Geräte mit
Dauerlausch-Funktion. Ein lokaler Betrieb ohne Amazon-Konto ist nicht
vorgesehen.

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.15 | Amazon Echo (Typ unbestimmt) | `48:78:5e:ce:91:72` | Port 8888; Spotify-Connect (mDNS) aktiv |
| 192.168.1.20 | Amazon Echo (Typ unbestimmt) | `b4:b7:42:cc:80:5c` | Port 8888 |
| 192.168.1.31 | Amazon Echo (Typ unbestimmt) | `34:af:b3:0a:38:b9` | Port 8888 |
| 192.168.1.43 | Amazon Echo (Typ unbestimmt) | `74:ec:b2:9c:92:b0` | Port 8888 |
| 192.168.1.52 | Amazon Echo (Typ unbestimmt) | `ec:0d:e4:42:9f:21` | Port 8888 |
| 192.168.1.56 | Amazon Echo (Typ unbestimmt) | `fc:d7:49:3b:3a:83` | Port 8888 |
| 192.168.1.57 | Amazon Echo (Typ unbestimmt) | `88:29:bf:42:7d:1d` | Port 8888 |
| 192.168.1.61 | Amazon Echo (Typ unbestimmt) | `08:7c:39:ba:a5:17` | Port 8888 |
| 192.168.1.67 | Amazon Echo (Typ unbestimmt) | `94:3a:91:27:34:d9` | zur Scan-Zeit offline/gefiltert |
| 192.168.1.81 | Amazon Echo (Typ unbestimmt) | `fc:d7:49:18:64:81` | Port 8888 |

**Datenschutz-Hinweis aus dem Audit:** 10× Mikrofon-Geräte mit Cloud —
bewusst entscheiden, ggf. eigenes VLAN.

## 2. Smart-TV & Fire TV (Familie `smarttv`, 2 Geräte)

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.16 | Samsung Smart-TV | `b0:99:d7:d3:1a:b0` | Ports 7000/8080/9999 für Casting; Alexa/Mirroring-Dienste |
| 192.168.1.37 | Amazon Fire TV / Android-Gerät | `44:42:01:d2:5d:b2` | Amazon-/Android-Dienste; rDNS „Android-2-fritz-box“ |

Zwar existieren lokale Casting-Ports, aber die Geräte sind auf
Cloud-Dienste angewiesen — openhome steuert sie nicht.

## 3. Dreame (Familie `dreame`, 1 Gerät)

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.38 | Dreame Saugroboter | `00:ae:f7:49:26:21` | nur Dreame-App/Cloud; keine lokalen Ports |

## 4. Orbit (Familie `orbit`, 1 Gerät)

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.40 | Orbit-Bewässerungssteuerung | `44:67:55:21:f1:ee` | nur Orbit-App/Cloud; keine lokalen Ports |

## 5. DREO (Familie `dreo`, 2 Geräte)

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.63 | DREO-Smart-Gerät | `00:1c:c2:9e:d5:a5` | OUI „Part II Research“ = DREO; keine offenen Ports |
| 192.168.1.85 | DREO-Smart-Gerät | `00:1c:c2:99:c2:2e` | ebenso; nur DREO-Cloud |

## 6. BroadLink (Familie `broadlink`, 1 Gerät)

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.154 | BroadLink-Gerät (Universal-Fernbedienung) | `a0:43:b0:32:d8:cd` | nur BroadLink-eCloud; keine lokalen Ports |

## 7. SMARTFOX (Familie `smartfox`, 1 Gerät)

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.163 | SMARTFOX Energiemanagement | `54:10:ec:a9:ea:68` | Cloud-Endpunkt `my.smartfox.at` im Client-JavaScript der Weboberfläche **bestätigt**; ohne Cloud nur eingeschränkter Funktionsumfang |

## 8. Unbekannte ESP-Geräte (Familie `unknown_esp`, 3 Geräte)

Espressif-Chips ohne identifizierbare Funktion — erst zuordnen, dann
entscheiden (ggf. neu flashen):

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.23 | Unbekannt (Espressif/ESP) | `20:43:a8:81:df:4c` | keine offenen Ports |
| 192.168.1.47 | Unbekannt (Espressif/ESP) | `ec:c9:ff:6b:bc:e8` | keine offenen Ports |
| 192.168.1.156 | Unbekannt (ESP, Port 8080) | `60:01:94:42:b9:fd` | Port 8080 antwortet nur mit `400 Bad Request` — eigenes (nicht-HTTP-)Protokoll |

**Abgrenzung:** `192.168.1.12` (Espressif) hat **Port 6668** offen und wird
laut Audit vermutlich als Tuya-Gerät mit ESP-Modul gewertet — es gehört
daher zur Familie `tuya` (lokal) und **nicht** hierher.

## 9. Tuya cloud-only (Familie `tuya`, `local: false`, 5 Geräte)

| IP | Modell | MAC |
|---|---|---|
| 192.168.1.29 | Tuya-Smart-Gerät (Modell unbestimmt) | `7c:f6:66:3e:19:e4` |
| 192.168.1.41 | Tuya-Smart-Gerät (Modell unbestimmt) | `7c:f6:66:3e:14:e9` |
| 192.168.1.46 | Tuya-Smart-Gerät (Modell unbestimmt) | `38:2c:e5:8c:ae:9e` |
| 192.168.1.59 | Tuya-Smart-Gerät (Modell unbestimmt) | `84:e3:42:ab:13:04` |
| 192.168.1.62 | Tuya-Smart-Gerät (Modell unbestimmt) | `84:e3:42:6c:46:e5` |

**Begründung:** Auch im Tiefenscan kein lokaler Port (6666/6668/7000
geschlossen) → ältere Firmware. Diese 5 der 17 Tuya-Geräte laufen
ausschließlich über die Tuya-Cloud. Die übrigen 12 Tuya-Geräte mit offenem
Port 6668 werden lokal angesteuert (siehe README, Abschnitt
„Einmalige Key-Extraktion“).

**Mögliche Verbesserung:** Ein Firmware-Update via Smart-Life-App könnte die
lokale API öffnen — danach wären diese Geräte lokal ansteuerbar (der
Inventory-Eintrag würde auf `local: true` wechseln).

## 10. Smartphone (1 Gerät)

| IP | Modell | MAC | Anmerkung |
|---|---|---|---|
| 192.168.1.70 | Smartphone (randomisiertes MAC) | `ee:71:1f:e4:61:80` | Private Address (iOS/Android) — privates Endgerät, keine Integration |

## 11. Geräte eigener Integrationen (lokal, aber NICHT durch openhome)

Diese Geräte sind lokal steuerbar, werden aber von bestehenden,
spezialisierten Integrationen betreut — openhome lässt sie bewusst in Ruhe
(Familie `""`, `local: true`, die eigene Integration ist in den `notes`
vermerkt):

| IP | Modell | MAC | Bestehende Integration |
|---|---|---|---|
| 192.168.1.151 | BL-NET Bootloader (Technische Alternative, UVR1611-CAN) | `02:50:c2:5c:60:00` | `ta_blnet` (CAN-Bus) |
| 192.168.1.125 | Samsung Klimagerät AR50F24C1AHNEU | `28:6b:b4:1d:a2:72` | `samsung_ac_local` (lokales OCF/DTLS, Port 49154) |
| 192.168.1.126 | WiNET-Ofen | *(kein MAC — offline)* | `winet` |

## 12. Sonstige Geräte ohne Familie (nicht zugeordnet)

Technisch meist lokal, aber keiner openhome-Familie zugeordnet — in der
Inventory mit `local: false`, Grund „unzugeordnet/pruefen“ geführt:

| IP | Modell | Anmerkung |
|---|---|---|
| 192.168.1.22 | FJW-Debian (VM) | Server-VM, keine IoT-Funktion |
| 192.168.1.42 | Equitech-Gerät mit Hi-Link HLK-RM08K | Industrie-Gerät mit WiFi-Zusatzmodul — zuordnen |
| 192.168.1.44 | Fanvil VoIP-Telefon/Gateway | SIP-Telefonie lokal — eigene Zuständigkeit |
| 192.168.1.64 | Internetradio (Frontier-Silicon-Module) | braucht Streaming-Dienste (Cloud-abhängig) |
| 192.168.1.98 | HP LaserJet M476dw (MFP) | Drucker — lokaler Druck möglich, kein openhome-Bedarf |
| 192.168.1.99 | HP OfficeJet Pro 9720e | Drucker — ebenso |
| 192.168.1.120 | TP-Link-Gerät (OFFLINE) | alle Ports geschlossen — Identität klären |
| 192.168.1.155 | MOBILE-ALERTS Gateway V1.50.00 | GSM/SMS-Gateway, Web-UI lokal — IP-Konflikt prüfen |
| 192.168.1.175 | IBM Rackserver (System x) mit IMM | Server-Management, keine IoT-Funktion |
| 192.168.1.200 | Home Assistant „Bach 4“ (VM) | die HA-Instanz selbst |

---

## Was diese Liste ändern könnte

- **Tuya (.29/.41/.46/.59/.62):** Firmware-Update → ggf. lokaler Port 6668.
- **ESP-Geräte (.23/.47/.156):** Identität klären; wenn sie sich als
  ESPHome/Tasmota flashen lassen, wären sie als lokale Geräte integrierbar.
- **.120 (TP-Link offline):** wieder erreichbar machen und identifizieren.

*Quelle: `devices_final.json` aus dem Netzwerk-Audit (`/tmp/netaudit`) sowie
`netzwerk-audit.md`. Regenerierbar via `python3 scripts/build_inventory.py`.*