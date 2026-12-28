# Open DigiRig Remote

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20Project-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/horus112)

**Universal, browser-based Digi-Rig & remote transceiver control** for Raspberry Pi, Linux, and Windows.

Operate almost any amateur radio transceiver from a desktop or smartphone browser—with low-latency WebRTC audio, real-time RX/TX DSP, a built-in multi-client `rigctld` proxy for WSJT-X/FLDIGI/Direwolf, a fail-safe OS-level PTT watchdog, and a native Icom CI-V HF panadapter & waterfall with Click-to-Tune.

---

## Highlights

* **Modular 4-Subsystem HAL & SQLite Profiles:** Independently configure **CAT**, **PTT**, **COS**, and **Audio** (`mono` / `left` / `right` routing) per rig, with live hardware probing (`/api/hardware/probe`) and built-in self-tests (CAT check & safe 200 ms PTT pulse).
* **22 Built-In Device Presets (6 Categories):**
  * **Icom (Native CI-V + HF Scope & Hamlib):** IC-7300, IC-705, IC-9700, IC-7100
  * **Yaesu:** FT-991A, FT-710, FTDX10, FT-891, FT-817 / FT-818
  * **Xiegu:** G90, X6100
  * **Kenwood:** TS-590S/SG, TS-890S
  * **QRP / Digimodes:** QRP Labs QDX / QMX, Elecraft KX2 / KX3
  * **Interfaces & VHF/UHF:** Digirig Mobile, SignaLink USB (VOX), AIOC / CM108 HID, Retevis RT95 / AnyTone AT-778UV, and handhelds without CAT
* **Native Icom CI-V Driver & 475-Bin HF Waterfall:** Direct serial CI-V control (no external `rigctld` required) with live HF panadapter, 475-bin waterfall, span & ref-level controls, and an opt-in **🎯 Tap-to-Tune** toggle with 8 px scroll guard (safe for mobile touchscreens by default). All other rigs automatically get a zero-server-load **AF Audio Waterfall** with passband overlay.
* **Full HF CAT Control:** Device-adaptive controls for **ATU** (on/off + watchdog-guarded Tune), **RX Passband Filters**, **RF Power**, **Preamp / ATT**, **NB / NR**, **VFO A/B / Swap / Copy / Split**, **S-Meter**, and **TX SWR**.
* **Fail-Safe PTT Watchdog:** Dedicated OS-level monitor thread (`time.monotonic()`), single-owner TX lock, client heartbeat, configurable Time-Out Timer (TOT), emergency stop, and a hard WebRTC TX audio gate via atomic proxies (`SwappablePttProxy`).
* **Built-In `rigctld` TCP Proxy (`--rigctld-enable`):** Multi-client Hamlib NET server (including extended `+` response protocol) so **WSJT-X, FLDIGI, Direwolf, and Winlink/VARA** share the radio seamlessly alongside the Web UI without port or PTT conflicts.
* **WebRTC Audio & Real-Time DSP:** 48 kHz Opus bidirectional audio, modular RX/TX DSP chain (Bandpass, De-Clicker, Auto-Notch, Spectral NR, 3-Band EQ, AGC, Soft Gate, TX Compressor & Soft Limiter), 2-second Auto-Optimize with undo, 60-FPS VU meter + mini oscilloscope, 5 s mic check, and 10 s TX test tone generator.
* **Device-Adaptive Web UI (Desktop & Mobile):**
  * **Floating, Resizable SVG VFO Tuning Dial:** Translucent bottom-left overlay (`220 px` desktop / `180 px` mobile) with `−`/`+` step sizing (`140–360 px`), corner drag resize (`⤢`), one-tap minimize (`▾` → `🎛️ VFO` pill), optional dashboard docking (`📌`), mouse/touch rotation & scroll wheel, and separate Desktop/Mobile persistence.
  * **Customizable Dashboard Layout (`✏️ Layout`):** Reorder widgets via drag-and-drop (`⠿`), mobile-friendly `▲`/`▼` buttons, or column swap (`⇄`), hide/show individual cards (`👁️`), and reset anytime (`↺ Standard`), persisted separately for desktop and mobile.
  * Dynamic band & mode selectors, compact *Audio + PTT* view for non-CAT rigs, repeater/channel database (JSON & CHIRP CSV import), and optional local HTTPS (`--https-self-signed`).

---

## Feature Demos

### Live 475-Bin HF Panadapter, Waterfall & Opt-In `🎯 Tap-to-Tune`
![Live HF Panadapter, Waterfall and Opt-In Tap-to-Tune demo](media/gifs/hf-waterfall-tap-to-tune.gif)

### Floating, Resizable, Minimizable & Dockable VFO Tuning Dial
![Floating and resizable VFO Tuning Dial demo](media/gifs/vfo-floating-dial.gif)

### Customizable Dashboard Layout Edit Mode (`✏️ Layout`)
![Customizable dashboard layout edit mode demo](media/gifs/layout-edit-mode.gif)

---

## Screenshots

| Desktop — Icom IC-7300 (CI-V HF Scope, CAT & Floating VFO Dial) | Mobile — Responsive Layout & Floating VFO Dial |
| :---: | :---: |
| ![Desktop UI with 475-bin HF Panadapter, Waterfall, ATU, RX Filter and Floating VFO Dial](media/screenshots/ic7300-desktop-waterfall.png) | ![Mobile UI with Floating Virtual SVG VFO Dial, Band & Mode Selector](media/screenshots/mobile-vfo-dial.png) |

| Device Profiles — 22 Categorized Presets & Hardware Self-Tests | Audio / Pegel — VU Meter, Persistent Gains & Real-Time DSP |
| :---: | :---: |
| ![Device Profiles modal with categorized presets and CAT/PTT self-tests](media/screenshots/device-profiles.png) | ![Audio calibration and real-time RX/TX DSP modal](media/screenshots/audio-dsp-calibration.png) |

---

## Quick Start

### 1. Clone & Install

```bash
git clone https://github.com/horus112/open-digirig-remote.git
cd open-digirig-remote
python3 -m venv .venv
source .venv/bin/activate   # Windows: .\.venv\Scripts\Activate.ps1
pip install -e ".[audio,dev]"

# On Raspberry Pi (adds gpiod / gpiozero / lgpio for GPIO PTT/COS):
pip install -e ".[audio,pi]"
```

### 2. Test Without Hardware (`--mock`)

```bash
# Local HTTP (http://localhost:8080)
python -m remote.main --mock --rigctld-enable

# Local HTTPS with auto-generated self-signed SAN certificate (for LAN IP / iOS Safari mic access)
python -m remote.main --mock --https-self-signed --rigctld-enable --host 0.0.0.0 --port 8080
```

Open the Web UI, go to **⚙️ Geräteprofile → + Neues Profil → Vorlage laden…**, and pick **Icom IC-7300 (Direkt CI-V + HF-Wasserfall)** to try the live simulated 475-bin HF panadapter, waterfall, and Click-to-Tune right away.

### 3. Production Operation (Real Hardware)

```bash
cp .env.example .env
# Set MOCK_HARDWARE=false and configure AUTH_TOKEN in .env
python -m remote.main --https-self-signed --rigctld-enable --host 0.0.0.0 --port 8080
```

Then configure your transceiver profile in **⚙️ Geräteprofile** (serial port, audio devices, driver preset) and optionally point **WSJT-X**, **Direwolf**, or **FLDIGI** at `Hamlib NET rigctl` on `127.0.0.1:4532`.

### 4. Tests & Linting

```bash
ruff check remote tests
pytest -v
```

---

## Documentation

| Document | Contents |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | System architecture, 4-subsystem HAL, fail-safe proxies, PTT watchdog, `rigctld` proxy, DSP & WebRTC pipeline |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Raspberry Pi & desktop setup, PipeWire/WASAPI audio sharing, `rigctld` integration, CM108/AIOC `udev` rules, systemd & HTTPS |
| [`docs/rigs/icom-ic7300.md`](docs/rigs/icom-ic7300.md) | Step-by-step **Icom IC-7300** single-cable USB setup (exact CI-V/audio menu settings, 475-bin HF waterfall, ALC leveling & `rigctld` sharing) |
| [`docs/HARDWARE.md`](docs/HARDWARE.md) | Galvanically isolated 1-cable RJ45 interface schematic, perfboard layout, BOM & commissioning guide for Retevis RT95 / AT-778UV |
| [`deploy/`](deploy/) | Ready-to-use `systemd` service unit (`rt95-remote.service`) and `udev` rules (`99-rt95-cat.rules`) |

---

## License

Licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see [`LICENSE`](LICENSE) for details.

## Support

If you find **Open DigiRig Remote** useful, you can [support the project on Ko-fi](https://ko-fi.com/horus112).

---

## Origin & Credits

**Open DigiRig Remote** builds upon the original reverse-engineering research and live mic-bus protocol library for the **AnyTone AT-778UV / Retevis RT95** created by **muurk** (MIT-licensed original work). The original low-level library, serial probe, and protocol documentation remain preserved in [`console/`](console/), [`harness/`](harness/), and [`docs/01-overview.md`](docs/01-overview.md)–[`docs/06-limits-and-the-race.md`](docs/06-limits-and-the-race.md).
