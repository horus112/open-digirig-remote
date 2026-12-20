# Hardware-Aufbau: 1-Kabel-RJ45-Interface für Retevis RT95 / AnyTone AT-778UV

Dieses Dokument beschreibt den kompletten Hardware-Aufbau für die Raspberry-Pi-Remote-Steuerung (CAT-Mic-Bus + PTT/UP/DOWN-GPIO + galvanisch getrenntes RX/TX-Audio) über ein einziges RJ45-Kabel an der Mikrofonbuchse des **Retevis RT95 / AnyTone AT-778UV** – inklusive Parallelbetrieb des Original-USB-Programmierkabels.

---

## 1. Schaltplan & Bestückungslayout

### 1.1 Schaltplan (1-Kabel-RJ45-Lösung + USB-Programmierkabel)

Das Original-USB-Programmierkabel (Mic-Bus `Pin 8 DATA` & `Pin 1 GND`) und die selbstgebaute Interface-Platine (Optokoppler + 1:1-Audioübertrager) werden über einen **passiven 1:1-RJ45-Verteiler** parallel an der Mikrofonbuchse des RT95 betrieben:
- **Buchse A:** Original-USB-Programmierkabel → Raspberry Pi USB (`Pin 1 GND`, `Pin 8 DATA`)
- **Buchse B:** Galvanisch getrennte Interface-Platine (PTT, UP, DOWN, TX-Audio, RX-Audio)

![Schaltplan 1-Kabel-RJ45-Interface für Retevis RT95 / AnyTone AT-778UV](images/rt95_rj45_schaltplan.png)

### 1.2 Kreuzungsfreies Lochraster-Bestückungslayout (5 × 7 cm)

- **Platinenmaß:** `5 × 7 cm` doppelseitige Universal-Lochrasterplatine (`24 × 18` Löcher, Raster `2,54 mm`)
- **Routing:** **0 Kreuzungen** (Ansicht von oben / Bestückungsseite)
- **Galvanische Trennlinie:** Strenge Masse-Trennung zwischen **Pi-GND (Spalte 11)** links und **RT95-GND (Spalte 12)** rechts.

![Lochraster-Bestückungsplan 5x7 cm, kreuzungsfrei, Ansicht von oben](images/rt95_lochraster_layout_v2.png)

---

## 2. RJ45-, GPIO- & Audio-Belegungstabelle

### 2.1 Gesamtsignalpfad (Raspberry Pi ↔ Interface ↔ RT95 RJ45)

| Signal / Funktion | Raspberry Pi / USB-Seite | Kopplung / Schaltung auf Interface-Platine | RT95 RJ45-Pin | Logik / Hinweis |
| :--- | :--- | :--- | :--- | :--- |
| **DATA (Mic-Bus)** | USB-Programmierkabel | Direkt über passiven 1:1-RJ45-Verteiler (**Buchse A**) | **Pin 8** | 9600 Baud Open-Drain (`console/at778/radio.py`) |
| **RT95 GND** | USB-Programmierkabel (Buchse A) | Gemeinsame RT95-Referenzmasse (**Spalte 12** auf Platine) | **Pin 1** | **Nicht** mit Pi-GND (Spalte 11) verbinden! |
| **PTT** | `GPIO 17` (Header Pin 11) | `R1 (330 Ω)` → Optokoppler `PC847` (Kanal 1) | **Pin 2** | Pi Active-High → RT95 Active-Low (Watchdog-gesichert) |
| **TX Audio (MIC)** | USB-Soundkarte Kopfhörer-Out | `T1 (1:1 600 Ω)` → `P1 (10 kΩ)` → `C1 (1 µF)` | **Pin 3 / Pin 4** | Pin 3 = MIC, Pin 4 = MIC GND (galvanisch getrennt) |
| **UP** | `GPIO 27` (Header Pin 13) | `R2 (330 Ω)` → Optokoppler `PC847` (Kanal 2) | **Pin 5** | Pi Active-High → RT95 Active-Low, Impuls `100–150 ms` |
| **RX Audio** | USB-Soundkarte Mic-In | `C3 (1 µF DC-Block)` → `T2 (1:1 600 Ω)` → `C2 (1 µF)` | **Pin 5** | Gemeinsamer Pin mit UP; `C3` trennt Gleichspannung |
| **DOWN** | `GPIO 22` (Header Pin 15) | `R3 (330 Ω)` → Optokoppler `PC847` (Kanal 3) | **Pin 6** | Pi Active-High → RT95 Active-Low, Impuls `100–150 ms` |
| **+5 V / +8 V** | *nicht verwendet* | Unbeschaltet (isoliert lassen!) | **Pin 7** | Versorgung des Original-Handmikrofons – nicht kurzschließen! |

> **Hinweis zur Doppelbelegung von RJ45 Pin 5 (RX Audio + UP):**
> Das RT95 legt das Empfänger-NF-Signal (RX-Audio) und die `UP`-Taste auf denselben Pin 5. Der ungepolte Kondensator `C3 (1 µF)` blockt den Gleichspannungsanteil ab, sodass der Audioübertrager `T2` die `UP`-Tastenerkennung nicht dauerhaft auf Masse zieht. Während eines `UP`-Impulses (`100–150 ms`) wird Pin 5 kurzzeitig auf RT95-GND gezogen – ein kurzes Knacken/Aussetzen im RX-Audio ist dabei physikalisch normal.

### 2.2 Raspberry Pi GPIO-Header-Übersicht

| Funktion | BCM-Nummer | Physischer Header-Pin | `.env`-Parameter | Default |
| :--- | :--- | :--- | :--- | :--- |
| **PTT** | `GPIO 17` | Pin 11 | `GPIO_PTT_PIN` | `17` |
| **UP** | `GPIO 27` | Pin 13 | `GPIO_UP_PIN` | `27` |
| **DOWN** | `GPIO 22` | Pin 15 | `GPIO_DOWN_PIN` | `22` |
| **Pi GND** | `GND` | Pin 9 / Pin 14 (Spalte 11) | – | Kathoden-Masse für `PC847` LEDs |

---

## 3. Stückliste (BOM)

| Menge | Bauteil / Beschreibung | Referenz | Hinweise |
| :---: | :--- | :---: | :--- |
| **1×** | USB-Soundkarte (C-Media `CM108`, z. B. UGREEN / Sabrent) | – | Mit **getrennten** 3,5-mm-Buchsen für Mic-In & Kopfhörer-Out |
| **1×** | Passiver 1:1-RJ45-Verteiler (8P8C parallel / ISDN-Y-Adapter) | – | **Wichtig:** Alle 8 Pins 1:1 parallel – **kein** Ethernet-Splitter! |
| **1×** | Kurzes Cat5e/Cat6-Patchkabel (`0,25–0,5 m`) + Abgriff Buchse B | – | Zweites kurzes Patchkabel (abgeschnitten) oder RJ45-Breakout-Modul |
| **1×** | Optokoppler `PC847` (4-fach, DIP-16) inkl. `DIP-16`-Sockel | `U1` | Alternativ 3× einzelner `PC817` (DIP-4) |
| **3×** | Widerstand `330 Ω` (`1/4 W`, Metallschicht) | `R1, R2, R3` | Vorwiderstände für die 3 Optokoppler-LEDs (~6 mA bei 3,3 V GPIO) |
| **2×** | Audioübertrager `EI-14 600:600 Ω` (1:1) | `T1, T2` | `T1` = TX-Audio, `T2` = RX-Audio (galvanische Trennung) |
| **1×** | Multiturn-Trimmpoti `10 kΩ` linear (`3296W`) | `P1` | Feineinstellung des TX-Modulationspegels |
| **3×** | Keramik-/Folienkondensator `1 µF` ungepolt (`≥ 16 V`, MLCC) | `C1, C2, C3` | DC-Entkopplung: `C1` (TX), `C2` (RX Pi-Seite), `C3` (RX/UP Pin 5) |
| **1×** | Doppelseitige Lochrasterplatine `5 × 7 cm` (`24 × 18` Löcher) | – | Rastermaß `2,54 mm`, passend zum Layout oben |
| **1×** | 3,5-mm-Stereo-Klinkenkabel (halbiert) + Dupont-Kabel / Stiftleisten | – | Für Mic-In, Kopfhörer-Out und Raspberry-Pi-GPIO-Anschluss |
| **3×** | Klappferrite (`5–7 mm`) | – | HF-Entstörung: 1× Patchkabel, 1× USB-Programmierkabel, 1× USB-Soundkarte |

---

## 4. Aufbau- & Inbetriebnahme-Checkliste

Bitte vor dem ersten Einschalten und Senden Schritt für Schritt prüfen:

1. **RJ45-Pinbelegung am Gerät verifizieren (Multimeter):**
   - Vor dem Anschluss der eigenen Platine am ausgesteckten Patchkabel (RJ45-Buchse des RT95) die Pin-Zählrichtung gegen die **Antennenmasse (PL-Buchse)** prüfen:
     - **`Pin 1` → `0 Ω`** (Durchgang zu Gerätemasse)
     - **`Pin 7` → `+5 V` bis `+8 V`** (im eingeschalteten Zustand)
   - So werden spiegelverkehrte RJ45-Steckerbelegungen sicher ausgeschlossen.
2. **Strenge galvanische Trennung kontrollieren:**
   - Auf der Lochrasterplatine mit dem Durchgangsprüfer sicherstellen, dass **keine leitende Verbindung** zwischen **Pi-GND (Spalte 11)** und **RT95-GND (Spalte 12)** besteht.
   - Die Übertrager `T1`/`T2` und der Optokoppler `PC847` bilden eine durchgehende Isolationsbarriere zwischen Raspberry Pi und Transceiver.
3. **HF-Entstörung anbringen:**
   - Die **3 Klappferrite** möglichst nah am Transceiver bzw. Raspberry Pi anbringen (Patchkabel zum RT95, USB-Programmierkabel, USB-Soundkarte), um HF-Einstrahlung in Audio oder USB-Bus bei höheren Sendeleistungen zu vermeiden.
4. **RT95-Geräteeinstellungen vornehmen:**
   - **VFO-Modus:** Gerät dauerhaft im **VFO-Modus** betreiben (siehe [ARCHITECTURE.md](ARCHITECTURE.md) & [06-limits-and-the-race.md](06-limits-and-the-race.md)).
   - **Audio-Ausgabe über Mikrofonbuchse:** Im RT95-Menü die Lautsprecher-Ausgabe auf **`Speaker = Mic`** (oder **`Both`**) stellen, damit das RX-Audiosignal an RJ45 Pin 5 ausgegeben wird.
5. **TX-Pegel (`P1`) sicher einpegeln:**
   - Trimmpoti `P1 (10 kΩ)` vor dem ersten Sendetest auf ca. **10–20 %** (niedriger Pegel) drehen.
   - Erst an einer **Dummy Load** (oder mit niedrigster Leistung `LOW` auf Simplex gegen ein lokales Zweitgerät) testen.
   - In `alsamixer` auf dem Raspberry Pi die **Auto-Gain-Control (AGC)** der USB-Soundkarte deaktivieren und den Kopfhörer-Ausgang auf ca. 50–70 % stellen.
   - Anschließend `P1` langsam erhöhen, bis die FM-Modulation am Zweitgerät klar, laut genug und völlig verzerrungsfrei klingt.
6. **Software-Inbetriebnahme:**
   - Siehe [DEPLOYMENT.md](DEPLOYMENT.md) für `apt`-Pakete, `udev`-Regel (`/dev/rt95-cat`), `systemd`-Service und HTTPS-Einrichtung.
