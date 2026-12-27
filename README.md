# Open DigiRig Remote

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)

**Open DigiRig Remote** is a universal, open-source remote transceiver control and bidirectional WebRTC audio server for amateur radio operators. Designed to run on a **Raspberry Pi**, **Linux desktop**, or **Windows PC**, it turns almost any HF, VHF, or UHF transceiver—from Icom SDRs with native CI-V spectrum scope to Yaesu, Kenwood, Xiegu, Elecraft, QRP Labs, Retevis RT95/AT-778UV, and no-CAT handhelds—into a modern, responsive web-controlled station for desktop and mobile browsers (including iOS Safari & Android).

Repository: <https://github.com/horus112/open-digirig-remote>

---

## Key Features

### Modular 4-Subsystem HAL & Device Profiles
- **Pluggable Hardware Abstraction Layer:** Independently configure **CAT**, **PTT**, **COS/Squelch**, and **Audio** per transceiver profile stored in SQLite (`device_profiles`), switchable live without restarting the server:
  - **CAT Backends:** `icom_civ` (native Icom CI-V via `pyserial`), `hamlib` (`rigctld` TCP), `rt95_micbus` (Retevis RT95 / AnyTone AT-778UV mic bus), and `none` (audio + PTT only).
  - **PTT Backends:** `cat`, `serial_rts`, `serial_dtr` (Digirig Mobile / USB-Serial), `cm108_hid` (AIOC / CM108 USB-HID GPIO), `rpi_gpio` (Raspberry Pi optocoupler), `vox` (SignaLink USB / audio-triggered VOX), and `mock`.
  - **COS / Squelch Backends:** `cat_poll`, `audio_level` (software squelch with hysteresis), `serial_cts`, `rpi_gpio`, and `none`.
  - **Audio Routing:** Persistent device selection by stable name, `mono` / `left` / `right` channel selection, configurable sample rate, and per-profile default gains & DSP mode.
- **22 Built-In Presets in 6 Categories:** Ready-to-use templates grouped in the Web-UI (`<optgroup>`) with German/IARU Region 1 band limits, modes, Hamlib model IDs / CI-V addresses, and capability flags:
  - **Icom (CI-V & Hamlib):** IC-7300 (Direct CI-V `0x94` & Hamlib `3073`), IC-705 (CI-V `0xA4`), IC-9700 (CI-V `0xA2`), IC-7100 (`3070`)
  - **Yaesu:** FT-991A (`1035`), FT-710 (`1049`), FTDX10 (`1042`), FT-891 (`1036`), FT-817 / FT-818 (`1020`)
  - **Xiegu:** G90 (`3088`), X6100 (`3087`)
  - **Kenwood:** TS-590S / SG (`2037`), TS-890S (`2041`)
  - **QRP / Digimodes:** QRP Labs QDX / QMX (`2014`), Elecraft KX2 / KX3 (`2029`)
  - **Interfaces & VHF/UHF:** Retevis RT95 / AT-778UV, Digirig Mobile, Direct-USB Yaesu/Kenwood, SignaLink USB / VOX, AIOC / CM108, No-CAT Handheld
- **Hardware Probe & Built-In Self-Tests:** Automatic discovery of serial ports (`/dev/serial/by-id/*`, `COM*`), audio devices, and drivers (`GET /api/hardware/probe`), plus one-click **CAT connection test** and safe **200 ms PTT pulse test** inside the profile modal.

### Native Icom CI-V Driver & Live HF Panadapter (`0x27`)
- **Direct CI-V Control (`icom_civ`):** Talks directly over `pyserial` (default `115200` baud, configurable CI-V address e.g. `0x94` for IC-7300, `0xA4` for IC-705, `0xA2` for IC-9700) with zero external `rigctld` required.
- **475-Bin RF Panadapter & HF Waterfall:** Reassembles Icom `0x27 0x00` 11-segment spectrum scope packets into 475-bin frames throttled to 10–15 FPS over WebSocket (`spectrum.frame`), with live VFO cursor, scaled RX passband highlight, Span selector (`±25 kHz` to `±250 kHz`), and Ref-Level control (`-20` to `+20 dB`).
- **Click-to-Tune (Mouse & Touch):** Click or tap anywhere on the RF panadapter or waterfall to jump directly to that frequency, snapped cleanly to the active VFO step size.
- **Universal AF Audio Waterfall (0 % Server Load):** For all transceivers without RF spectrum scope (and selectable as an `AF-Audio` tab on Icom rigs), a browser-side `0–3.5 kHz` Web Audio API `AnalyserNode` waterfall renders live audio with RX passband markers and Auto-Gain.

### HF / All-Mode CAT Control & Adaptive Web-UI
- **Capability-Driven Interface:** Vanilla HTML/CSS/ES-Module frontend (no Node/npm build step) that adapts automatically to the active transceiver profile—showing full HF controls on all-mode rigs while keeping VHF/FM and no-CAT setups (`Audio + PTT` status card) clean and uncluttered.
- **Virtual SVG VFO Tuning Dial & Dynamic Band Bar:** Haptic circular mouse/touch tuning knob (`10 Hz` to `25 kHz` steps) with CAT write throttling and band-limit clamping, plus auto-generated band buttons (`160m`–`4m`, `2m`, `70cm`, `23cm`) with automatic mode selection (`LSB` / `USB` / `FM`).
- **ATU, RX-Filter & Extended CAT Controls:**
  - **Antenna Tuner (ATU):** Toggle (`ATU ON/OFF`), watchdog-guarded `TUNE` trigger, and live color-coded **TX SWR** readout.
  - **RX Passband Filter:** Mode-aware quick presets (`FIL1` / `FIL2` / `FIL3`) for SSB, DATA, CW, AM, and FM synced visually onto the waterfall.
  - **Transceiver Controls:** Debounced RF-Power slider (`5–100 %`), `PRE`, `ATT`, `NB`, `NR`, VFO `A↔B`, `A=B`, `SPLIT`, plus repeater offset & CTCSS/DCS on FM rigs.
- **Channel & Repeater Manager:** SQLite-backed searchable memory list with favorites, 1-click VFO tune, and JSON / CHIRP-CSV import & export.

### Safety-Critical OS PTT Watchdog & Built-In `rigctld` Proxy
- **Independent PTT Watchdog Thread (`time.monotonic()`):**
  - Enforces single-owner TX locking, periodic client heartbeats (1000 ms interval / 2500 ms timeout), configurable hard Time-Out Timer (default 180 s), and automatic hardware PTT release on WebSocket disconnect, `atexit`, `SIGINT`/`SIGTERM`, or Emergency Stop (`NOT-AUS`).
  - **Fail-Safe Profile Switching:** Switching device profiles forces PTT hard OFF, tears down the old hardware, and swaps backends atomically through permanent `SwappablePttProxy` / `SwappableAudioProxy` wrappers.
- **Built-In `rigctld` TCP Proxy (`--rigctld-enable`):**
  - Multi-client Hamlib NET `rigctld`-compatible TCP server (default `127.0.0.1:4532`, including `+` Extended Response Protocol) so **WSJT-X**, **Direwolf**, **FLDIGI**, **JS8Call**, and **Winlink/VARA** share CAT and PTT seamlessly alongside the Web-UI—all routed through the central PTT Watchdog with zero serial port conflicts.

### Bidirectional WebRTC Audio, Real-Time DSP & Calibration Tool
- **Low-Latency WebRTC Audio (`aiortc`):** Bidirectional 48 kHz Opus audio with a strict server-side **PTT Audio Gate** (TX audio is hard-muted whenever the watchdog is not `TX_ACTIVE`).
- **Modular RX & TX DSP Chain (Pure NumPy):**
  - **RX:** Bandpass/CTCSS high-pass filter, De-Clicker, Auto-Notch (ANF), Spectral Noise Reduction (with optional RNNoise fallback), 3-band speech EQ, RX AGC, and Soft Noise Gate.
  - **TX:** 150 Hz high-pass, speech compressor, presence boost, and toggleable `-1 dBFS` Soft-Limiter.
  - **A/B Bypass & Automatic Digimodes Bypass:** Instant DSP A/B comparison, persistent `Sprache` / `Digimodes` profiles (`audio_settings.json`), and guaranteed bit-exact DSP bypass in `Digimodes` mode.
  - **2-Second Auto-Optimize:** Analyzes 2 seconds of pre-DSP RX audio (SNR, noise floor, spectral tilt, narrowband tones) and applies conservative RX-DSP + gain settings with 1-click Undo.
- **Audio Calibration Modal:** 60 FPS RX VU meter with 1.5 s peak-hold, clickable CLIP indicator, live mini-oscilloscope, local 5-second browser **Mic-Check** (strictly zero-RF), and 10-second fail-safe TX sine calibration generator (`1000 Hz` / `1500 Hz`).

---

## Quick Start

### 1. Installation

```bash
git clone https://github.com/horus112/open-digirig-remote.git
cd open-digirig-remote

python3 -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

# Core + WebRTC audio + development tools:
pip install -e ".[audio,dev]"

# On Raspberry Pi (adds gpiod / gpiozero / lgpio for GPIO PTT/COS):
pip install -e ".[audio,pi]"
```

> For required Debian / Raspberry Pi OS system libraries (`portaudio19-dev`, `libopus-dev`, `libavformat-dev`, etc.) and PipeWire / WASAPI audio sharing, see [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

### 2. Hardware-Free Test Mode (`--mock`)

Test the full Web-UI, animated 475-bin Icom CI-V HF Panadapter & Click-to-Tune, DSP chain, WebRTC audio, and built-in `rigctld` proxy on any PC without connected radio hardware:

```bash
# Local HTTP (http://localhost:8080)
python -m remote.main --mock --rigctld-enable

# Local HTTPS with auto-generated self-signed SAN cert (required for mic access over LAN IP / iOS Safari)
python -m remote.main --mock --https-self-signed --rigctld-enable --host 0.0.0.0 --port 8080
```

Then open `https://<your-lan-ip>:8080/` (or `http://localhost:8080/`), open **⚙️ Geräteprofile → + Neues Profil → Vorlage laden…**, and try **Icom IC-7300 (Direkt CI-V + HF-Wasserfall)** to see the live simulated HF spectrum and Click-to-Tune immediately.

### 3. Production Operation (Real Hardware)

1. Copy the example configuration and adjust settings (especially `AUTH_TOKEN` if reachable beyond localhost):
   ```bash
   cp .env.example .env
   ```
2. Set `MOCK_HARDWARE=false` in `.env` (or pass CLI flags) and start the server:
   ```bash
   python -m remote.main --https-self-signed --rigctld-enable --host 0.0.0.0 --port 8080
   ```
3. Open the Web-UI, go to **⚙️ Geräteprofile**, load your transceiver preset, select your detected serial port and USB audio devices from the hardware probe dropdowns, save, and activate the profile.
4. Optional: Point **WSJT-X**, **Direwolf**, or **FLDIGI** at `Hamlib NET rigctl` on `127.0.0.1:4532` to run digimodes concurrently with the Web-UI.

### 4. Running Tests & Linting

```bash
ruff check remote tests
pytest -v
```

---

## Documentation

| Document | Contents |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | System architecture, 4-subsystem HAL, fail-safe proxies, PTT Watchdog, `rigctld` proxy, DSP & WebRTC pipeline |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Raspberry Pi & desktop setup, PipeWire/WASAPI audio sharing, `rigctld` integration, CM108/AIOC `udev` rules, systemd & HTTPS |
| [`docs/HARDWARE.md`](docs/HARDWARE.md) | Galvanically isolated 1-cable RJ45 interface schematic, perfboard layout, BOM & commissioning guide for Retevis RT95 / AT-778UV |
| [`deploy/`](deploy/) | Ready-to-use `systemd` service unit (`rt95-remote.service`) and `udev` rules (`99-rt95-cat.rules`) |

---

## License

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see [`LICENSE`](LICENSE) for the full text.

---

## Origin & Credits

**Open DigiRig Remote** builds upon the original reverse-engineering research and live mic-bus protocol library for the **AnyTone AT-778UV / Retevis RT95** created by **muurk** (MIT-licensed original work). The original low-level protocol library, research harness, and firmware documentation remain preserved in:

- [`console/`](console/) — original `at778` mic-bus Python library and proof-of-concept console
- [`harness/`](harness/) — serial research probe
- [`docs/01-overview.md`](docs/01-overview.md) through [`docs/06-limits-and-the-race.md`](docs/06-limits-and-the-race.md), [`docs/instruction-set.md`](docs/instruction-set.md), and [`docs/credits.md`](docs/credits.md)
