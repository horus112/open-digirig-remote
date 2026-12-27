# Systemarchitektur: Universelle Digi-Rig- & Remote-Steuerung (RT95 / AT-778UV + Hamlib / Digirig / AIOC / VOX)

Dieses Dokument beschreibt die Architektur der Remote-Steuerung (`remote/`) – ursprünglich entwickelt für ein **Retevis RT95 / AnyTone AT-778UV** am Raspberry Pi und ausgebaut zu einer **universellen, plattformunabhängigen Digi-Rig- & Remote-Software** mit frei konfigurierbaren Geräteprofilen, bidirektionalem WebRTC-Audio, Echtzeit-RX/TX-DSP, geräte-adaptiver Web-Oberfläche (inkl. virtuellem VFO-Tuning-Rad) und eingebautem **`rigctld`-TCP-Proxy** für WSJT-X, Direwolf, FLDIGI & Winlink.

Die bestehende Protokollbibliothek (`console/at778/radio.py`), das Forschungs-Harness (`harness/`) und die Protokolldokumentation (`docs/01`–`06`) bleiben unverändert erhalten und bilden weiterhin das Fundament für das `rt95_micbus`-Backend.

---

## 1. Hardware-Architektur & Firmware-Rahmenbedingungen

### 1.1 1-Kabel-RJ45-Interface am Raspberry Pi

> **Detaillierte Hardware-Dokumentation:** Vollständiger Schaltplan, kreuzungsfreies 5×7-cm-Lochrasterlayout, Stückliste (BOM) und Inbetriebnahme-Checkliste befinden sich in [`docs/HARDWARE.md`](HARDWARE.md).

```mermaid
flowchart LR
    subgraph RPi["Raspberry Pi"]
        APP["FastAPI + WebRTC + HAL"]
        USB_SER["USB-Programmierkabel (/dev/ttyUSBx)"]
        GPIO17["GPIO 17 (Pin 11) Active-High"]
        GPIO27["GPIO 27 (Pin 13) Active-High"]
        GPIO22["GPIO 22 (Pin 15) Active-High"]
        USB_AUD["USB-Soundkarte (z.B. CM108)"]
    end

    subgraph ISO["Galvanische Trennung"]
        OPTO["Optokoppler PC847 / PC817"]
        TRAFO_TX["1:1 Audio-Uebertrager TX"]
        TRAFO_RX["1:1 Audio-Uebertrager RX + DC-Block"]
    end

    subgraph RIG["Retevis RT95 / AT-778UV (RJ45)"]
        PIN1["Pin 1: GND"]
        PIN2["Pin 2: PTT (Active-Low)"]
        PIN34["Pin 3/4: MIC / TX Audio"]
        PIN5["Pin 5: RX Audio + UP (Active-Low)"]
        PIN6["Pin 6: DOWN (Active-Low)"]
        PIN8["Pin 8: DATA (9600 Baud Open-Drain)"]
    end

    APP --> USB_SER --> PIN8
    USB_SER --- PIN1
    APP --> GPIO17 --> OPTO --> PIN2
    APP --> GPIO27 --> OPTO --> PIN5
    APP --> GPIO22 --> OPTO --> PIN6
    APP <--> USB_AUD
    USB_AUD --> TRAFO_TX --> PIN34
    PIN5 --> TRAFO_RX --> USB_AUD
```

### 1.2 GPIO-Belegung & Timing

| Funktion | Raspberry Pi GPIO (BCM) | Header-Pin | Logik am Pi | Kopplung | Logik am RT95 (RJ45) | Verhalten |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **PTT** | `GPIO 17` | Pin 11 | Active-High (`1` = TX) | Optokoppler PC847/PC817 | Active-Low (Pin 2) | Dauerpegel, abgesichert durch PTT-Watchdog; Boot/Idle-Default zwingend `LOW` |
| **UP** | `GPIO 27` | Pin 13 | Active-High (`1` = gedrückt) | Optokoppler PC847/PC817 | Active-Low (Pin 5) | Impuls `100–150 ms` (konfigurierbar, Default `120 ms`), gegen PTT verriegelt |
| **DOWN** | `GPIO 22` | Pin 15 | Active-High (`1` = gedrückt) | Optokoppler PC847/PC817 | Active-Low (Pin 6) | Impuls `100–150 ms` (konfigurierbar, Default `120 ms`), gegen PTT verriegelt |

> **Hardware-Hinweis zu Pin 5 (UP + RX Audio):** Da RJ45 Pin 5 sowohl das UP-Signal (Active-Low über Optokoppler) als auch das RX-Audio (über DC-Block-Kondensator) führt, zieht ein UP-Impuls den Pegel kurzzeitig auf GND. Ein kurzer Klick/Einbruch im RX-Audio während des 120-ms-Impulses ist physikalisch bedingt und normal.

### 1.3 Berücksichtigte RT95 / AT-778UV Firmware- & Protokollgrenzen

Aus der Analyse von `console/at778/radio.py` und `docs/03` / `docs/06` ergeben sich folgende Design-Vorgaben:

1. **Permanenter VFO-Modus:** Schreibbefehle (`0x44` / `'D'`) im Memory-Modus überschreiben stillschweigend gespeicherte Kanäle im Codeplug. Der `Radio`-Treiber verweigert Record-Writes außerhalb von VFO (`MemoryModeError`). Das Gerät bleibt daher dauerhaft im **VFO-Modus**; alle Relais- und Kanallisten werden vollständig in unserer Web-App (SQLite) verwaltet.
2. **Kein S-Meter & kein TX-Readback über den Mic-Bus:**
   - **TX-Status:** Wird autoritativ vom Backend über den GPIO-Zustand (`GPIO 17`) und den PTT-Watchdog verwaltet.
   - **S-Meter-Ersatz:** Live-Audio-Pegelmeter (RMS / Peak in dBFS) aus dem RX-Audio-Stream der USB-Soundkarte, ergänzt um das `cos_a` / `cos_b` (Carrier Detect / Squelch-Open) Bit aus dem Mic-Bus-Statusframe (`ST`).
3. **Duplex-/Offset-Einschränkung (`0x44` Sub-Command 1):**
   - `radio.set_offset(hz)` setzt die Ablage, **erzwingt in der Firmware jedoch immer negative Ablage (`-`)**. Simplex oder positive Ablage (`+`) sind per `0x44` nicht direkt setzbar.
   - **Strategie in v1 (bewusst ohne Software-Split):**
     - **Simplex (`offset = 0`):** `set_offset(0)` → effektiv `TX = RX - 0 = RX` (funktioniert nativ ohne Verzögerung und ohne zusätzliche EEPROM-Schreibvorgänge).
     - **Negative Relaisablage (`-`, Standard auf 2m/70cm in Europa):** `set_offset(offset_hz)` nativ im Gerät (z. B. `-600 kHz` / `-7.6 MHz`).
     - **Positive Ablage (`+`) / Software-Split:** In v1 **nicht unterstützt** (wird von API/HAL abgelehnt), um unnötige EEPROM-Schreibzyklen bei jedem PTT-Vorgang zu vermeiden.
4. **EEPROM-/Codeplug-Schutz (Write-Throttling):**
   - Jeder `D`-Befehl schreibt in den Codeplug. Das Backend übernimmt die bestehende Begrenzung (`WRITE_INTERVAL = 0.5 s`) und entprellt schnelle UI-Eingaben (z. B. Lautstärke-/Squelch-Regler) über eine priorisierte Schreib-Queue.
5. **Bekannter Squelch-Hinweis & Volume-Mute:**
   - `console/README.md` erwähnt ein Problem mit Squelch im alten Prototyp-Server (vermutlich Zusammenspiel Slot A/B `SET_SQUELCH` vs. `SET_SQUELCH_B` oder Refresh). Dies wird im HAL gegen echte Hardware sauber verifiziert.
   - `radio.py` beschränkt `set_volume` auf `1..36`, während die Firmware `0` als Mute unterstützt; für echtes Audio-Mute im Browser steht zusätzlich Client-seitiges/Audio-Pipeline-Mute zur Verfügung.
6. **Synchroner, einzelner Bus-Master (`pyserial`):**
   - `at778.radio.Bus` ist blockierend (`timeout = 0.6 s`, bis zu 4 Retries). In einer `asyncio`-Anwendung (FastAPI + WebRTC + PTT-Watchdog) darf der serielle Bus **niemals** den Event-Loop blockieren. Alle Bus-Zugriffe laufen isoliert in einem dedizierten Worker-Thread (`SerialWorker`).

---

## 2. Geplante Ordnerstruktur

Der neue Anwendungscode lebt sauber getrennt im Verzeichnis `remote/` (oder als installierbares Paket mit `pyproject.toml`), sodass `console/`, `harness/` und `docs/` unberührt bleiben und `console/at778/radio.py` direkt wiederverwendet wird.

```text
at778uv-rt95-mic-bus/
├── console/                      # [BESTAND - unverändert] Original-Lib (at778/radio.py) & PoC
├── harness/                      # [BESTAND - unverändert] Bus-Logger & Prober
├── docs/
│   ├── 01-overview.md ...        # [BESTAND - unverändert] Protokoll-Doku
│   └── ARCHITECTURE.md           # [NEU] Dieses Architektur-Dokument
├── media/                        # [BESTAND - unverändert]
├── pyproject.toml                # [NEU] Abhängigkeiten, pytest/ruff-Konfiguration, Entry-Points
├── .env.example                  # [NEU] Beispiel-Konfiguration (Ports, GPIO, MOCK_HARDWARE, Audio)
├── remote/                       # [NEU] Hauptpaket der Remote-Steuerung
│   ├── __init__.py
│   ├── config.py                 # Pydantic-Settings (Env-Vars + Defaults)
│   ├── main.py                   # FastAPI App-Factory, Lifespan, Signal-Handler, Uvicorn-Start
│   ├── hal/                      # Hardware Abstraction Layer
│   │   ├── __init__.py
│   │   ├── interfaces.py         # Abstrakte Basisklassen / Protocols (RadioHAL, GpioHAL, AudioHAL)
│   │   ├── factory.py            # Erzeugt Real- oder Mock-Implementierungen (MOCK_HARDWARE)
│   │   ├── radio_real.py         # Wrapper um console/at778/radio.py + dedizierter SerialWorker-Thread
│   │   ├── radio_mock.py         # Vollständige In-Memory-Simulation eines RT95/AT-778UV
│   │   ├── gpio_real.py          # Raspberry Pi GPIO (gpiod / gpiozero) mit Fail-Safe-Init
│   │   ├── gpio_mock.py          # In-Memory GPIO-Simulator mit Event-Logging & Timing-Prüfung
│   │   ├── audio_real.py         # ALSA/PipeWire Capture & Playback (sounddevice/PyAudio) + Pegelmesser
│   │   └── audio_mock.py         # Synthetischer RX-Testton/Rauschen + TX-Loopback/Pegel-Mock
│   ├── core/                     # Geschäftslogik & Sicherheit
│   │   ├── __init__.py
│   │   ├── state.py              # Zentraler Thread-/Async-sicherer RadioState + Event-Broadcast
│   │   ├── watchdog.py           # Kritischer PTT-Watchdog (Heartbeat, TOT, Disconnect, Exit)
│   │   ├── poller.py             # Gestufter Hintergrund-Poller (Status/COS, Live-State, Record)
│   │   └── audio_webrtc.py       # aiortc PeerConnection-Manager, RX/TX MediaTracks, PTT-Audio-Gate
│   ├── storage/                  # Persistente Kanal- & Relaisverwaltung
│   │   ├── __init__.py
│   │   ├── database.py           # SQLite-Anbindung (aiosqlite / sqlite3) & Schema-Migration
│   │   ├── models.py             # Pydantic-Modelle für Kanäle, Gruppen, Import/Export
│   │   └── repository.py         # CRUD-Operationen, CSV/CHIRP- & JSON-Import/Export
│   ├── api/                      # FastAPI Router
│   │   ├── __init__.py
│   │   ├── rest.py               # REST-Endpoints (/api/v1/health, /state, /channels, /config)
│   │   ├── webrtc.py             # WebRTC Signaling (/api/v1/webrtc/offer, /ice, /hangup)
│   │   └── ws.py                 # WebSocket-Endpoint (/ws/control) + Connection-Manager
│   └── web/                      # Frontend (statische Assets, ausgeliefert von FastAPI)
│       ├── index.html            # Responsive Single-Page-App (Desktop & Smartphone)
│       ├── css/
│       │   └── styles.css        # Mobile-First Design, Dark/Light Mode, Touch-PTT
│       └── js/
│           ├── app.js            # Initialisierung, Capabilities & UI-State-Binding
│           ├── ws-client.js      # WebSocket-Client mit Auto-Reconnect & PTT-Heartbeat
│           ├── webrtc-client.js  # WebRTC Audio-Session, Mikrofon-Handling, Lautstärke
│           ├── meter.js          # Live-RX-Pegelanzeige (Canvas/CSS) + COS-Indikator
│           ├── vfo_dial.js       # Schwebendes, skalier-, minimier- & andockbares SVG-VFO-Rad
│           ├── waterfall.js      # Dual-Mode HF-Panadapter/Wasserfall (Opt-in Tap-to-Tune) & AF-Wasserfall
│           ├── layout_editor.js  # Dashboard-Layout-Bearbeitungsmodus (Desktop & Mobile)
│           ├── calibration.js    # Audio/Pegel-Modal (VU-Meter, Oszilloskop, DSP, Mic-Check, Testton)
│           ├── profiles.js       # Geräteprofile-Modal (22 Presets, Probe, CAT-/PTT-Tests)
│           └── channels.js       # Relais-/Kanalverwaltung, Suche, Filter, Import/Export
├── tests/                        # Automatisierte Testsuite (läuft komplett mit MOCK_HARDWARE=true)
│   ├── conftest.py
│   ├── test_hal_mock.py
│   ├── test_watchdog.py          # Kritische Tests für alle PTT-Abschaltpfade
│   ├── test_api_ws.py
│   ├── test_channels_db.py
│   └── test_webrtc_audio.py
└── deploy/                       # Raspberry Pi Deployment-Dateien
    ├── rt95-remote.service       # systemd-Unit (inkl. sauberem SIGTERM-Handling)
    └── udev-rules.example        # Stabile Symlinks (/dev/rt95-cat) für das USB-Programmierkabel
```

---

## 3. Hardware Abstraction Layer (HAL) & `MOCK_HARDWARE=true`

### 3.1 Abstrakte Schnittstellen (`remote/hal/interfaces.py`)

Der HAL trennt die Hardware-Ansteuerung strikt von FastAPI, Watchdog und WebRTC:

1. **`RadioHAL`:**
   - Kapselt alle Aufrufe an `at778.radio.Radio`.
   - `RadioReal` betreibt einen **einzelnen dedizierten `SerialWorker`-Thread** mit einer priorisierten Queue (Schreibbefehle haben Vorrang vor Polling-Reads; Write-Pacing `>= 0.5 s` für Codeplug-Schreibzugriffe). Dadurch blockieren serielle Timeouts niemals den `asyncio`-Event-Loop.
   - Methoden: `connect()`, `close()`, `identify()`, `get_snapshot()`, `get_status()` (COS/Monitor), `set_frequency(hz)`, `set_offset(hz)`, `set_bandwidth(hz)`, `set_power(level)`, `set_ctcss(tenths, rx)`, `set_dcs(code, rx, invert)`, `set_tone_off(rx)`, `set_squelch(level)`, `set_volume(level)`, `select_slot(slot)`, `set_vfo_mode(vfo)`.
   - `RadioMock`: Simuliert kompletten Zustand (VFO A/B, Frequenzen, Bandgrenzen, CTCSS/DCS, Squelch, Volume, Power, optional simuliertes COS/Signal), prüft exakt dieselben Validierungen (inkl. `MemoryModeError` und `BAND_LIMITS`), optionale konfigurierbare Latenz (`~50 ms`).

2. **`GpioHAL`:**
   - Methoden: `setup()`, `cleanup()`, `set_ptt(active: bool)`, `get_ptt() -> bool`, `pulse_up(duration_ms: int = 120)`, `pulse_down(duration_ms: int = 120)`.
   - **Sicherheitsregel in `GpioReal`:**
     - Nutzt `gpiod` (libgpiod v2, zukunftssicher für Raspberry Pi 4 & Pi 5 / Bookworm+) oder `gpiozero` (mit `lgpio`-Backend).
     - Bei `setup()` werden `GPIO 17`, `27`, `22` sofort als Output mit Initialwert `LOW` (inaktiv) initialisiert.
     - `pulse_up()` / `pulse_down()` sind gegenseitig verriegelt und werden während aktiver PTT abgelehnt.
     - `cleanup()` setzt garantiert alle Pins auf `LOW`, bevor Ressourcen freigegeben werden.
   - `GpioMock`: Trackt Pin-Zustände, Zeitstempel und Impulsdauern im Speicher; bei `UP`/`DOWN` kann optional die Mock-VFO-Frequenz um den eingestellten Step verändert werden, um realistisches UI-Feedback am PC zu erhalten.

3. **`AudioHAL`:**
   - Methoden: `start_rx(callback)`, `stop_rx()`, `write_tx(pcm_frame)`, `list_devices()`, `get_rx_level() -> AudioLevel(rms_db, peak_db, clipping)`.
   - `AudioReal`: Greift über `sounddevice` (PortAudio → ALSA/PipeWire) auf das konfigurierte USB-Audio-Device (z. B. `CM108` / `hw:CARD=Device,DEV=0`) mit `48 kHz`, Mono, 20-ms-Frames (`960 Samples`, Int16) zu – optimal passend zu Opus/WebRTC.
   - `AudioMock`: Generiert leises Komfort-Rauschen + optionalen schaltbaren 1-kHz-Testton (z. B. wenn Mock-COS aktiv ist) für realistische Pegelanzeige und WebRTC-Audio-Tests auf dem Entwickler-PC ohne Soundkarte/Funkgerät.

### 3.2 Konfiguration (`remote/config.py`)

Gesteuert über Umgebungsvariablen / `.env`:
- `MOCK_HARDWARE=true|false` (Default: `false` auf Pi, `true` für lokale Entwicklung)
- `SERIAL_PORT=/dev/ttyUSB0` (bzw. `/dev/rt95-cat` via udev)
- `GPIO_PTT_PIN=17`, `GPIO_UP_PIN=27`, `GPIO_DOWN_PIN=22`, `GPIO_PULSE_MS=120`
- `PTT_HEARTBEAT_INTERVAL_MS=1000`, `PTT_HEARTBEAT_TIMEOUT_MS=2500`, `PTT_MAX_DURATION_S=180`
- `AUDIO_INPUT_DEVICE`, `AUDIO_OUTPUT_DEVICE`, `AUDIO_SAMPLE_RATE=48000`
- `DATABASE_PATH=./data/channels.db`
- `AUTH_TOKEN` (optionales Shared-Secret / PIN für Zugriffsschutz im LAN/VPN)

---

## 4. API- & WebSocket-Spezifikation

### 4.1 REST-API (`/api/v1/...`)

REST dient für Initialzustand, Gesundheitschecks, Kanalverwaltung und WebRTC-Signaling. Echtzeit-Steuerung und PTT laufen über WebSockets.

| Methode | Pfad | Zweck |
| :--- | :--- | :--- |
| `GET` | `/api/v1/health` | Systemstatus: Hardware-Modus (`real`/`mock`), Serial-Bus-Health, GPIO-Status, PTT-Status, Audio-Status, aktive Clients |
| `GET` | `/api/v1/state` | Vollständiger aktueller Snapshot (Funkgerät-Zustand, PTT-Status, aktiver Kanal, Audio-Geräte) |
| `GET` | `/api/v1/config` | Öffentliche Client-Konfiguration (Watchdog-Heartbeat-Intervall, TOT-Limit, erlaubte Bandgrenzen, CTCSS-Liste) |
| `GET` | `/api/v1/channels` | Liste aller gespeicherten Kanäle/Relais (Filter: `?q=`, `?group=`, `?band=2m\|70cm`) |
| `POST` | `/api/v1/channels` | Neuen Kanal/Relais anlegen |
| `PUT` | `/api/v1/channels/{id}` | Kanal bearbeiten |
| `DELETE` | `/api/v1/channels/{id}` | Kanal löschen |
| `POST` | `/api/v1/channels/{id}/tune` | Kanal atomar auf VFO laden (setzt Frequenz, Offset, Bandbreite, Power, TX/RX-Ton der Reihe nach im VFO-Modus) |
| `POST` | `/api/v1/channels/import` | Import von JSON oder CHIRP-kompatibler CSV-Liste |
| `GET` | `/api/v1/channels/export` | Export der Kanaldatenbank als JSON oder CSV |
| `POST` | `/api/v1/webrtc/offer` | WebRTC SDP-Offer vom Browser entgegennehmen → gibt SDP-Answer + `session_id` zurück |
| `POST` | `/api/v1/webrtc/hangup` | WebRTC-Audio-Session explizit beenden |

#### Datenmodell Kanal / Relais (`Channel`)

```json
{
  "id": 1,
  "name": "DB0XYZ 70cm",
  "group": "Relais Lokal",
  "rx_hz": 438825000,
  "offset_hz": 7600000,
  "duplex": "-",
  "bandwidth_hz": 12500,
  "power": "medium",
  "tx_tone_mode": "ctcss",
  "tx_ctcss_tenths": 1230,
  "tx_dcs_code": null,
  "tx_dcs_invert": false,
  "rx_tone_mode": "off",
  "rx_ctcss_tenths": null,
  "rx_dcs_code": null,
  "rx_dcs_invert": false,
  "notes": "Echolink aktiv",
  "favorite": true,
  "sort_order": 10
}
```

### 4.2 WebSocket-Protokoll (`/ws/control`)

JSON-Nachrichtenformat mit einheitlichem Envelope (`type`, `payload`, optional `req_id` für Request/Response-Zuordnung).

#### Client → Server

| `type` | `payload`-Beispiel | Beschreibung |
| :--- | :--- | :--- |
| `radio.set_freq` | `{"hz": 145500000}` | Setzt VFO-Frequenz (Hz, 10-Hz-Raster, Bandgrenzen-geprüft) |
| `radio.set_offset` | `{"hz": 600000, "duplex": "-"}` | Setzt Ablage (`0` für Simplex, `> 0` mit `"-"` nativ; `"+"` in v1 abgelehnt) |
| `radio.set_bandwidth` | `{"hz": 12500}` | `12500`, `20000` oder `25000` |
| `radio.set_power` | `{"level": "low"}` | `"low"`, `"medium"`, `"high"` |
| `radio.set_squelch` | `{"level": 3}` | `0..9` |
| `radio.set_volume` | `{"level": 15}` | `1..36` |
| `radio.set_tone` | `{"direction": "tx", "mode": "ctcss", "ctcss_tenths": 885}` | `mode`: `"off"`, `"ctcss"`, `"dcs"` (+ `dcs_code`, `invert`) |
| `radio.select_slot` | `{"slot": "A"}` | Wählt VFO-Slot `"A"` oder `"B"` |
| `radio.tune_channel` | `{"channel_id": 1}` | Lädt gespeicherten Kanal in VFO |
| `gpio.pulse` | `{"button": "up"}` | Löst `UP`- oder `DOWN`-Impuls (`GPIO 27`/`22`, 120 ms) aus |
| `ptt.acquire` | `{}` | Fordert TX an (startet Watchdog + setzt `GPIO 17 = HIGH`) |
| `ptt.heartbeat` | `{"seq": 42}` | Muss während TX alle `1000 ms` gesendet werden |
| `ptt.release` | `{}` | Beendet TX sofort (`GPIO 17 = LOW`) |
| `ping` | `{"ts": 1734691200000}` | Verbindungs-/Latenz-Check |

#### Server → Client (Push / Broadcast)

| `type` | `payload`-Beispiel | Frequenz / Auslöser |
| :--- | :--- | :--- |
| `state.full` | Kompletter Radio-, PTT-, Watchdog- & Health-Zustand | Beim Connect und nach größeren Änderungen |
| `state.delta` | Geänderte Felder (`frequency`, `cos_a`, `squelch`, `vfo`, ...) | Event-basiert bei Poller-Änderung oder nach Kommando |
| `ptt.state` | `{"active": true, "owner_client_id": "c-1", "elapsed_s": 12.4, "remaining_s": 167.6, "reason": "manual"}` | Sofort bei jedem PTT-Übergang + 1 Hz während TX |
| `ptt.forced_off` | `{"reason": "heartbeat_timeout" \| "max_tx_timeout" \| "ws_disconnect" \| "bus_error"}` | Kritische Benachrichtigung bei Watchdog-Zwangsabschaltung |
| `audio.level` | `{"rx_rms_db": -38.4, "rx_peak_db": -31.0, "cos_open": true, "tx_rms_db": -18.2}` | ~10–15 Hz (gedrosselt, leichtgewichtig für S-Meter-Ersatz) |
| `cmd.ack` / `cmd.error` | `{"req_id": "...", "ok": false, "code": "MEMORY_MODE", "message": "..."}` | Antwort auf Client-Befehl |
| `pong` | `{"ts": 1734691200000, "server_ts": ...}` | Antwort auf `ping` |

---

## 5. PTT-Watchdog & Fail-Safe-Sicherheitsarchitektur

Die PTT-Steuerung ist **sicherheitskritisch**: Ein hängender Sender kann Endstufe/Netzteil überhitzen oder ein Relais blockieren. Daher gelten strenge, mehrstufige Schutzmechanismen (**Defense in Depth**).

### 5.1 Zustandsautomat des PTT-Watchdogs (`remote/core/watchdog.py`)

```mermaid
stateDiagram-v2
    [*] --> IDLE : Init (GPIO 17 = LOW)

    IDLE --> TX_ACTIVE : ptt.acquire (Client-ID gebunden, Radio in VFO, kein UP/DOWN aktiv)
    TX_ACTIVE --> TX_ACTIVE : ptt.heartbeat (nur vom Owner-Client, Reset Heartbeat-Timer)

    TX_ACTIVE --> IDLE : ptt.release (Owner-Client)
    TX_ACTIVE --> LOCKOUT : Heartbeat-Timeout (> 2500 ms) -> GPIO 17 = LOW
    TX_ACTIVE --> LOCKOUT : Max-TX-Timeout / TOT (> 180 s) -> GPIO 17 = LOW
    TX_ACTIVE --> IDLE : WebSocket-Disconnect (Owner) -> GPIO 17 = LOW
    TX_ACTIVE --> LOCKOUT : Unerwarteter Fehler / Shutdown -> GPIO 17 = LOW

    LOCKOUT --> IDLE : Cooldown abgelaufen (z.B. 2 s) & Client bestaetigt Release
```

### 5.2 Verbindliche Schutzmechanismen

1. **Exklusiver TX-Owner (Multi-Client-Schutz):**
   - Maximal **ein** WebSocket-Client darf gleichzeitig PTT halten (`owner_client_id`). Andere verbundene Clients sehen `TX_ACTIVE (belegt)` und können PTT nicht übernehmen, wohl aber per Not-Aus (`ptt.emergency_stop`) abbrechen.
2. **Strenger Heartbeat-Zwang:**
   - Client sendet während gehaltener PTT alle `1000 ms` ein `ptt.heartbeat`.
   - Bleibt ein Heartbeat länger als `PTT_HEARTBEAT_TIMEOUT_MS` (Standard `2500 ms`, d. h. max. 1 verpasstes Paket + Jitter) aus, schaltet der Watchdog `GPIO 17` **sofort** auf `LOW`.
3. **Konfigurierbarer Sendezeitbegrenzer (Time-Out-Timer / TOT):**
   - Standard: `180 s` (`PTT_MAX_DURATION_S`), im Backend hart erzwungen.
   - 15 Sekunden vor Ablauf sendet der Server ein Warn-Flag im `ptt.state` (UI zeigt Countdown/Warnung). Bei `0 s` erfolgt harte Hardware-Abschaltung + kurzer `LOCKOUT`-Cooldown (2 s), damit ein klemmender Client nicht sofort wieder tastet.
4. **Unabhängiger Watchdog-Thread (Event-Loop-Unabhängigkeit):**
   - Neben dem `asyncio`-Check überwacht ein **eigener leichtgewichtiger OS-Thread** (Prüfintervall `100 ms`, nutzt `time.monotonic()`) die letzte Heartbeat-Zeit und die maximale TX-Dauer. Selbst wenn der Python-`asyncio`-Event-Loop einfrieren sollte, zieht dieser Thread `GPIO 17` zuverlässig auf `LOW`.
5. **Sofort-Abschaltung bei Verbindungsabbruch & Prozess-Ende:**
   - WebSocket `finally:`-Block ruft synchron `watchdog.on_client_disconnect(client_id)` → sofortiges `GPIO 17 = LOW`.
   - `atexit.register(emergency_ptt_off)` sowie Signal-Handler für `SIGINT` und `SIGTERM` setzen `GPIO 17` unmittelbar auf `LOW` und räumen GPIO auf.
6. **Hardware- & Software-Verriegelungen:**
   - Während `TX_ACTIVE`: Keine `UP`/`DOWN`-GPIO-Impulse und keine Frequenz-/Codeplug-Schreibbefehle über den seriellen Bus erlaubt (Vermeidung von HF-Einstrahlung/Protokollstörungen beim Senden).
   - **TX-Audio-Gate:** Der WebRTC-TX-Audio-Stream wird erst dann auf den Ausgang der USB-Soundkarte durchgeschaltet, wenn der Watchdog `TX_ACTIVE` meldet; bei Release wird sofort Stille gesendet.
   - **Frontend-UX-Schutz:** Bei Tab-Wechsel (`visibilitychange`), Fenster-Fokusverlust (`blur`) oder Touch-Cancel (`touchcancel`) sendet das Frontend automatisch `ptt.release`.

---

## 6. Bidirektionales WebRTC-Audio-Design

### 6.1 Architekturwahl: `aiortc` (integriert in FastAPI)

Für diese Anwendung wird **`aiortc`** (Python-WebRTC) direkt im Backend integriert, ergänzt um `sounddevice` (PortAudio → ALSA/PipeWire):

- **Warum `aiortc` statt externem MediaMTX-Daemon?**
  - Einheitlicher Prozess, ein einziger Port (HTTPS/WSS hinter Reverse-Proxy wie Caddy/Nginx für Smartphone-Mikrofonzugriff zwingend nötig, da Browser `getUserMedia()` nur in Secure Contexts / HTTPS erlauben).
  - Direkter Zugriff auf die rohen RX-PCM-Frames in Python → präzises **Live-RX-Pegelmeter (RMS/Peak dBFS)** ohne doppelte Soundkarten-Öffnung.
  - Direkte Kopplung des **TX-Audio-Gates** an den PTT-Watchdog (Audio wird nur bei aktiver PTT ausgegeben).
  - Nahtlose Unterstützung von `MOCK_HARDWARE=true` (synthetischer RX-Testton / TX-Loopback komplett ohne ALSA).
- **Audio-Parameter für niedrige Latenz:**
  - Codec: **Opus**, `48 kHz`, Mono, `20 ms` Frame-Größe, `useinbandfec=1`, niedrige Bitrate (~24–32 kbps für klare FM-Sprache, sparsam über Mobilfunk/VPN).
  - Browser-Constraints für TX-Mikrofon: `echoCancellation: true`, `noiseSuppression: true`, `autoGainControl: true` (im UI umschaltbar für reine Sprachqualität / externe Mikros).
- **Fallback-Option:** Durch die saubere Kapselung in `AudioHAL` und `audio_webrtc.py` könnte bei Bedarf (z. B. extrem schwache Pi-Zero-Hardware) später alternativ MediaMTX angebunden werden.

```mermaid
flowchart LR
    subgraph RX["Empfangspfad (RX)"]
        SC_IN["USB-Soundkarte IN (ALSA/PipeWire)"] --> HAL_RX["AudioHAL RX-Ringbuffer (48kHz Mono 20ms)"]
        HAL_RX --> METER["RMS/Peak Pegelberechnung -> WS audio.level"]
        HAL_RX --> RTC_TX["aiortc RX-AudioStreamTrack (Opus)"]
        RTC_TX --> BROWSER_SPK["Browser Audio-Ausgabe"]
    end

    subgraph TX["Sendepfad (TX)"]
        BROWSER_MIC["Browser Mikrofon (getUserMedia)"] --> RTC_RX["aiortc TX-Receiver"]
        RTC_RX --> GATE{"PTT Watchdog TX_ACTIVE?"}
        GATE -- "Ja" --> HAL_TX["AudioHAL TX-Playback"]
        GATE -- "Nein" --> SILENCE["Stille / Verwerfen"]
        HAL_TX --> SC_OUT["USB-Soundkarte OUT -> 1:1 Trafo -> RT95 MIC"]
    end
```

---

## 7. 4-Phasen-Umsetzungsplan

Jede Phase endet mit einem lauffähigen, getesteten Meilenstein (vollständig lokal am PC unter `MOCK_HARDWARE=true` verifizierbar).

### Phase 1: HAL + Mock-Modus & Projekt-Grundgerüst
- **Ziele:**
  - `pyproject.toml` (mit strikter Plattform-Trennung: Raspberry-Pi-spezifische Pakete wie `gpiod`/`lgpio` ausschließlich unter `[project.optional-dependencies] pi = [...]`, damit lokale Entwicklung & `pytest` unter Windows/PC im Mock-Modus sauber durchlaufen) und `.env.example` anlegen (ohne bestehenden Code in `console/` zu ändern).
  - Abstrakte HAL-Interfaces (`RadioHAL`, `GpioHAL`, `AudioHAL`) und Factory (`MOCK_HARDWARE=true|false`) implementieren.
  - `RadioReal` (sauberer Wrapper um `console/at778/radio.py` mit dediziertem, nicht-blockierendem `SerialWorker`-Thread und Write-Throttling) sowie `RadioMock` (inkl. Bandgrenzen & VFO-Guard) umsetzen.
  - `GpioReal` (`gpiod`/`gpiozero`, Fail-Safe `LOW`-Init, UP/DOWN-Impuls, PTT-Verriegelung) und `GpioMock` umsetzen.
  - `AudioMock` (synthetische 48-kHz-Frames + RMS/dBFS-Pegelmessung) sowie Basis-Schnittstelle für `AudioReal` vorbereiten.
- **Abnahme / Tests:** `pytest tests/test_hal_mock.py` (vollständige Unit-Tests aller HAL-Komponenten, Fehlerfälle wie `MemoryModeError`, Pin-Verriegelung und Impuls-Timings).

### Phase 2: FastAPI-Backend, WebSocket-Hub, PTT-Watchdog & Kanal-Speicher
- **Ziele:**
  - Kritischen `PttWatchdog` implementieren (Heartbeat 1000 ms, Timeout 2500 ms, TOT 180 s, unabhängiger OS-Watchdog-Thread, `atexit`/`SIGINT`/`SIGTERM`, Lockout-Cooldown, Single-Owner-TX-Lock).
  - Gestuften Hintergrund-Poller (`Poller` für `status`/COS und VFO-Record) und zentralen `RadioState` mit Delta-Broadcast umsetzen.
  - SQLite-Datenbank (`remote/storage/`) für Kanäle/Relais inkl. CRUD, Suche und JSON/CHIRP-CSV-Import/Export bauen.
  - FastAPI REST-Endpoints (`/api/v1/...`) und WebSocket-Endpoint (`/ws/control`) mit optionalem Auth-Token integrieren.
- **Abnahme / Tests:** `pytest tests/test_watchdog.py tests/test_api_ws.py tests/test_channels_db.py` (insbesondere harte Tests für alle Watchdog-Abschaltpfade: fehlender Heartbeat, Disconnect, TOT-Ablauf, paralleler zweiter Client).

### Phase 3: Bidirektionales WebRTC-Audio & Live-Pegelmeter
- **Ziele:**
  - `AudioReal` (ALSA/PipeWire über `sounddevice`, robuste Device-Auswahl, Underrun-/Overrun-Handling) fertigstellen.
  - `aiortc`-Signaling (`/api/v1/webrtc/offer`, `/hangup`), RX-`AudioStreamTrack` (inkl. echtem RMS/Peak-dBFS-Meter über WebSocket `audio.level`) und TX-Audio-Empfänger mit **hartem PTT-Audio-Gate** implementieren.
  - Unterstützung für sowohl `MOCK_HARDWARE=true` (Testton/Rauschen + Loopback am PC) als auch echte USB-Soundkarte am Raspberry Pi.
  - Dokumentation für HTTPS-Setup (Caddy/Nginx oder selbstsigniertes Zertifikat) am Raspberry Pi, da Browser für Mikrofonzugriff (`getUserMedia`) HTTPS voraussetzen.
- **Abnahme / Tests:** `pytest tests/test_webrtc_audio.py` + interaktiver Loopback-Audio-Test im Browser unter `MOCK_HARDWARE=true`.

### Phase 4: Responsive Web-UI (Desktop & Smartphone) & Kanalverwaltung
- **Ziele:**
  - Moderne, responsive Web-Oberfläche (`remote/web/`) ohne schwere Build-Pipeline (Vanilla JS ES-Modules + modernes CSS, direkt über FastAPI ausgeliefert):
    - **Transceiver-Panel:** Große Frequenzanzeige mit Direkt-Eingabe & Schritt-Buttons, UP/DOWN-Hardware-Impuls-Buttons, Offset/Duplex-Steuerung, CTCSS/DCS (TX & RX), Leistung (Low/Mid/High), Bandbreite (12.5/20/25 kHz), Squelch & Lautstärke (entprellt).
    - **RX-Pegelanzeige (S-Meter-Ersatz):** Flüssiges Live-dBFS-Meter kombiniert mit COS-Carrier-Indikator.
    - **Sicherer PTT-Button:** Touch-optimiert (Hold-to-Talk + optionaler gesicherter Toggle mit sichtbarem TOT-Countdown), Maus- und Leertasten-Steuerung, automatischer Release bei `blur`/`visibilitychange`/`touchcancel`, klare visuelle Zustände (Idle / TX aktiv / Belegt / Watchdog-Lockout).
    - **Relais- & Kanalverwaltung:** Durchsuchbare/filterbare Liste, Favoriten, 1-Klick-Tune in den VFO, Anlegen/Bearbeiten/Löschen, Import/Export (JSON & CHIRP-CSV).
    - **Audio-Controls:** Connect/Disconnect WebRTC, Browser-Ausgabelautstärke, Mikrofon-Auswahl, RX-Mute, Latenz-/Verbindungsindikator.
  - Deployment-Vorlagen (`deploy/rt95-remote.service`, `udev`-Regeln) für den Produktivbetrieb auf dem Raspberry Pi.
- **Abnahme / Tests:** End-to-End-Funktionstest am Desktop & Smartphone (Responsive Layout, Touch-PTT, Kanalwechsel, Audio-Stream, Watchdog-Abbruch bei Netzwerkverlust).

---

## 8. Universelle Digi-Rig-Architektur (Ausbaustufe: Modulare HAL, CI-V-Spektrum, Profile & `rigctld`-Proxy)

Über die 4 Basis-Phasen hinaus wurde das System zu einer vollständig hardware-agnostischen Digi-Rig-Plattform erweitert (Raspberry Pi, Linux-Desktop, Windows):

### 8.1 Modulare 4-Subsystem-HAL (`remote/hal/backends.py`, `icom_civ.py`, `factory.py`, `probe.py`)

| Subsystem | Abstrakte Basis | Implementierte Treiber | Hinweise |
| :--- | :--- | :--- | :--- |
| **CAT** | `CatBackend` | `icom_civ` (nativer Icom CI-V via `pyserial`), `hamlib` (`rigctld` TCP), `rt95_micbus`, `none` | `icom_civ` (115200 Bd, CI-V `0x94`/`0xA4`/`0xA2`) parst `0x27 0x00` 11-Segment-Spektrum-Frames (475 Bins, 10–15 FPS) inkl. `MockIcomCivCatBackend`; `rt95_micbus` nutzt weiterhin `console/at778/radio.py` + `SerialWorker`; `none` ermöglicht reinen Audio+PTT-Betrieb ohne CAT |
| **PTT** | `PttBackend` | `rpi_gpio`, `cat`, `serial_rts`, `serial_dtr`, `cm108_hid`, `vox`, `mock` | Alle Treiber starten & schließen fail-safe auf AUS; `vox` trackt den logischen PTT-Zustand für Watchdog & TX-Audio-Gate ohne Hardware-Pin |
| **COS / Squelch** | `CosBackend` | `cat_poll`, `rpi_gpio`, `serial_cts`, `audio_level`, `none` | `audio_level` bietet Software-Squelch (RMS dBFS + 3 dB Hysterese) |
| **Audio** | `AudioHAL` (`AudioReal`, `AudioMock`, `AudioOpenWebRx`) | Kanalwahl `mono`, `left`, `right`; stabile Namens-Auflösung vor Index | `AudioOpenWebRx` nutzt IMA-ADPCM + Catmull-Rom-Resampler + 200-ms-Jitter-Buffer & 20-ms-Pacer |

### 8.2 Zentrale Fail-Safe-Proxys, Live-Profilwechsel & Safe-Standby-Start

```mermaid
flowchart LR
    WD["PttWatchdog (OS-Thread)"] --> PROXY_PTT["SwappablePttProxy"]
    RTC["WebRtcAudioManager (Hard PTT Gate + DSP)"] --> PROXY_AUD["SwappableAudioProxy"]
    RIG["RigctldServer (TCP Proxy)"] --> SVC["TransceiverService"]
    WS["Web-UI (WebSocket + REST)"] --> SVC
    SVC --> WD
    PROXY_PTT --> ACTIVE_PTT["Aktives PttBackend (GPIO / CAT / RTS / DTR / CM108 / VOX / Mock)"]
    PROXY_AUD --> ACTIVE_AUD["Aktives AudioHAL (AudioReal / Mock / OpenWebRx)"]
```

- **Atomarer, ausfallsicherer Profilwechsel (`POST /api/profiles/{id}/activate`) & Live-Update (`PUT /api/profiles/{id}`):**
  1. `calibration.stop(force=True)` + `watchdog.emergency_stop(reason="profile_switch")` → PTT sofort hart AUS.
  2. Spektrum-Callback & RX-Capture stoppen, TX-Stille flushen und altes `HardwareBundle` sauber abbauen (`close()`).
  3. Neues Profil initialisieren (`create_hardware_for_profile` + `setup()`); bei Fehler automatischer Rollback auf das vorherige Profil (PTT bleibt sicher AUS).
  4. Atomarer Swap in `SwappablePttProxy` und `SwappableAudioProxy`, Übernahme der profilspezifischen Audio-/DSP-Defaults (`rx_gain_db`, `tx_gain_db`, `voice`/`digimodes`), WebSocket-Broadcast (`profile.activated` + `state.full`).
  5. Änderungen am aktuell aktiven Profil über `PUT /api/profiles/{id}` werden sofort live in HAL & WebSocket synchronisiert (inkl. automatischem Hardware-Reload bei geänderten Treibern/Ports).
- **Safe-Standby-Start (`remote/main.py`):** Schlägt im Echtbetrieb (`MOCK_HARDWARE=false`) beim Booten ein konfigurierter Serial-Port oder RPi-GPIO fehl (z. B. Funkgerät noch aus oder Windows-PC ohne `gpiod`), startet der Server sicher im Standby (`NoneCatBackend` + `VoxPttBackend`), damit die Web-UI jederzeit erreichbar bleibt und Ports direkt unter **⚙️ Geräteprofile** gewählt werden können.

### 8.3 Geräteprofile, 22 kategorisierte Presets, Hardware-Probe & Selbsttests

- **SQLite (`device_profiles`, Schema v2 in `remote/storage/database.py` & `profiles.py`):** Persistente Profile inkl. vollständigem `capabilities`-Block:
  - Basis: `vfo_tune`, `band_limits`, `modes`, `s_meter`, `ctcss`, `power_control`, `up_down_gpio`, `offset`, `bandwidth`, `volume_control`, `squelch_control`, `dual_vfo`
  - HF / Allmode & Spektrum: `atu`, `rx_filter`, `rf_power_slider`, `preamp_att`, `nb_nr`, `split`, `swr_meter`, `rf_spectrum` (alle Default `false` für RT95 & No-CAT-Profile).
- **22 eingebaute Geräte-Presets in 6 Kategorien (`GET /api/profiles/presets`, `remote/storage/presets.py`):**
  - **Icom (CI-V & Hamlib):** IC-7300 (Direkt CI-V `0x94` & Hamlib `3073`), IC-705 (CI-V `0xA4`), IC-9700 (CI-V `0xA2`), IC-7100 (`3070`)
  - **Yaesu:** FT-991A (`1035`), FT-710 (`1049`), FTDX10 (`1042`), FT-891 (`1036`), FT-817 / FT-818 (`1020`)
  - **Xiegu:** G90 (`3088`), X6100 (`3087`)
  - **Kenwood:** TS-590S / SG (`2037`), TS-890S (`2041`)
  - **QRP / Digimodes:** QRP Labs QDX / QMX (`2014`), Elecraft KX2 / KX3 (`2029`)
  - **Interfaces & UKW:** Retevis RT95 / AT-778UV, Digirig Mobile, Direct-USB Yaesu/Kenwood, SignaLink USB / VOX, AIOC / CM108, Handfunkgerät ohne CAT
- **Hardware-Probe (`GET /api/hardware/probe`):** Listet `/dev/serial/by-id/*` bzw. Windows `COM*`, Audio-In/Out-Geräte und verfügbare Treiber (inkl. `icom_civ`; meldet `rpi_gpio` auf Desktop-PCs sauber als nicht verfügbar).
- **Sichere Selbsttests:** `POST /api/profiles/active/test/cat` (lesender Latenz-Check, `skipped` bei `cat=none`) und `POST /api/profiles/active/test/ptt` (Watchdog-gesteuerter Kurzimpuls `50..500 ms`, `409 Conflict` bei aktivem TX, `skipped` im `vox`-Modus).

### 8.4 Eingebauter `rigctld`-TCP-Proxy (`remote/rigctld/server.py`)

- Asynchroner Multi-Client-TCP-Server (`--rigctld-enable`, Default `127.0.0.1:4532`), kompatibel mit Hamlib `NET rigctl` (WSJT-X, Direwolf, FLDIGI, Winlink/VARA) inkl. Extended-Response-Protokoll (`+`-Präfix) – funktioniert transparent über alle aktiven CAT-Backends (`icom_civ`, `hamlib`, `rt95_micbus`, `none`).
- Jede TCP-Verbindung erhält eine eigene Owner-ID (`rigctld:<ip>:<port>`). `T 1` / `T 0` laufen ausschließlich über den zentralen `PttWatchdog` (gegenseitiger TX-Lock mit Web-UI, Hintergrund-Heartbeat, TOT-Schutz, sofortige Zwangsabschaltung bei TCP-Abbruch oder Web-UI-Not-Aus).
- Status-Abfrage über `GET /api/status` / `GET /api/v1/status` sowie Live-Events `rigctld.status` in der Web-UI.

### 8.5 Audio-DSP, HF-Panadapter & Geräte-adaptives Web-UI

- **RX- & TX-DSP (`remote/core/audio_dsp.py`, `audio_optimizer.py`):** Reine NumPy-Pipeline (dynamischer Sprach-Bandpass, De-Clicker, Auto-Notch, Spektral-NR/RNNoise-Fallback, 3-Band-EQ, RX-AGC, Soft Noise Gate; TX-HPF, Kompressor, Präsenz, `tanh` Soft-Limiter), verzögerungsfreier A/B-Bypass, automatischer Digimodes-Bypass sowie 2-s-**Auto-Optimieren** (`POST /api/audio/auto-optimize`) mit 1-Klick-Rückgängig.
- **Dual-Mode Spektrum & Wasserfall (`remote/web/js/waterfall.js`):**
  - **HF-Scope (`capabilities.rf_spectrum == true`):** Live 475-Bin-HF-Panadapter + Wasserfall aus `spectrum.frame` (Base64 `Uint8Array`), Span-Auswahl (`±25k`–`±250k`), Ref-Level (`-20..+20 dB`), VFO-Marker + maßstäbliche `passband_hz`-Filterbreite sowie expliziter **Opt-in `🎯 Tap-to-Tune`-Schalter** (Standard AUS, 8-px-Scroll-Schutz gegen versehentliches Verstimmen auf Touchscreens).
  - **AF-Audio (alle Geräte / per Tab umschaltbar):** Browser-seitiger `0–3.5 kHz`-Audio-Wasserfall per Web Audio API `AnalyserNode` (0 % Server-Last) mit RX-Filtermarkierung & Auto-Gain.
- **Adaptives Frontend (`remote/web/js/vfo_dial.js`, `layout_editor.js`, `profiles.js`, `calibration.js`, `app.js`):**
  - **Schwebendes, größenverstellbares SVG-VFO-Tuning-Rad (`vfo_dial.js`):** Standardmäßig als halbtransparentes Overlay unten links (`position: fixed; left: 16px; bottom: 16px; z-index: 400`, Standard `220 px` Desktop / `180 px` Mobile) mit dynamischem Bottom-Padding am `<main>`-Container. Stufenweise (`−`/`+`, `140–360 px` in `20 px`-Schritten via `--vfo-dial-size`) und stufenlose (`⤢`-Eckgriff) Skalierung, Minimieren (`▾` → kompakte `🎛️ VFO`-Pill) sowie optionales Andocken ins Dashboard-Layout (`📌`). Maus-/Touch-Drag (`touch-action: none`, dynamisches `getBoundingClientRect()`), Mausrad, Schrittweiten `10 Hz..25 kHz`, Bandgrenzen-Clamping, `100 ms` Write-Throttling und getrennte `localStorage`-Persistenz (`odr_vfo_float_desktop_v1` / `odr_vfo_float_mobile_v1`).
  - **Konfigurierbarer Layout-Bearbeitungsmodus (`layout_editor.js`):** Topbar-Toggle `✏️ Layout` (`✅ Fertig` + `↺ Standard`) zum freien Umsortieren (HTML5 Drag-and-Drop `⠿`, Touch-freundliche `▲`/`▼`-Buttons, Spaltenwechsel `⇄`) und Ein-/Ausblenden (`👁️`) aller Dashboard-Kacheln (`data-widget-id`). Getrennte Persistenz für Desktop und Mobile (`odr_layout_desktop_v1` / `odr_layout_mobile_v1`, Breakpoint `768 px`), automatisches Anhängen neuer Widgets und volle Kompatibilität mit schwebendem VFO-Rad sowie Profil-Capabilities.
  - Dynamische **Bandwahl-Leiste** (`160m`–`4m`, `2m`/`70cm`/`23cm` mit automatischer Mode-Wahl `LSB`/`USB`/`FM`) und **Mode-Leiste** (`radio.set_mode`).
  - **HF / CAT-Steuerleiste** (nur bei aktiven HF-Capabilities): **ATU** (`ATU: EIN/AUS`, Watchdog-geschütztes `⚡ TUNE`, farbcodiertes TX-`SWR`), mode-abhängige **RX-Filter-Presets** (`FIL1`/`FIL2`/`FIL3` via `radio.set_passband`), entprellter **RF-Power-Slider** (`5–100 %`), `PRE`/`ATT`, `NB`/`NR`, `A↔B`/`A=B`/`SPLIT`.
  - Kompakte **Audio+PTT-Statuskarte** für Profile ohne CAT sowie grafisches **Audio / Pegel**-Modal (60-FPS-VU-Meter, Mini-Oszilloskop, 5-s-Mic-Check, 10-s-TX-Sinus-Generator).
