# Changelog

All notable changes to **Open DigiRig Remote** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.1] - 2026-12-29

Safety-critical PTT reliability patch release plus Icom IC-7300 single-cable setup documentation.

### Fixed (Safety-Critical)
- **Icom CI-V Automatic Reconnect & Fail-Safe PTT-OFF (`remote/hal/icom_civ.py`):** Automatically detects broken/reset USB serial handles (e.g. Windows `ClearCommError` / `PermissionError 13` caused by RF-in-the-shack during TX), closes the dead handle, and reconnects every `0.4 s`. `set_cat_ptt(False)` now retries `0x1C 0x00 0x00` up to 3× and arms an automatic reconnect fail-safe that immediately sends `PTT OFF` twice (and re-enables the 475-bin HF spectrum scope) as soon as the COM port returns.
- **No Stray DTR/RTS Pulse on Reconnect (`remote/hal/icom_civ.py`):** Explicitly pre-clears `dtr=False` and `rts=False` prior to `Serial.open()` so reconnecting CP210x never pulses hardware lines.
- **Visible CAT PTT-OFF Error Logging (`remote/hal/backends.py`):** `CatPttBackend.set_ptt(False)` now logs a warning on failure instead of silently suppressing exceptions.
- **Hardened Mobile/Desktop Touch PTT Release (`remote/web/js/app.js`):** Added global `window` listeners (`pointerup`, `pointercancel`, `touchend`, `touchcancel`) plus an automatic 300 ms `ptt.release` safety retry so iOS Safari or sliding off the PTT button cannot leave heartbeats running.
- **Regression Test (`tests/test_icom_civ.py`):** Added `test_icom_civ_auto_reconnects_and_sends_ptt_off_after_serial_drop` simulating a mid-TX `ClearCommError` drop and verifying immediate unkeying on reconnect.

### Added
- **Icom IC-7300 Setup Guide (`docs/rigs/icom-ic7300.md`):** Step-by-step single-cable USB setup covering exact IC-7300 CI-V and audio menu settings (`CI-V USB Port = Unlink from [REMOTE]`, `115200` baud, `CI-V Transceive = ON`, `CI-V USB Echo Back = OFF`, `DATA MOD`, `DATA OFF MOD`, `USB SEND = OFF`), ALC/RX audio leveling, `rigctld` sharing with WSJT-X/FLDIGI, and troubleshooting (linked in `README.md`).
- **Project Funding Configuration (`.github/FUNDING.yml`, `README.md`):** Added GitHub Sponsor configuration (`ko_fi: horus112`) and Ko-fi support link/badge.

### Changed
- Synchronized package and FastAPI version metadata (`pyproject.toml`, `remote/__init__.py`) to `1.0.1`.
- Added `website/` to `.gitignore`.

---

## [1.0.0] - 2026-12-27

Initial public release of **Open DigiRig Remote** — a universal, browser-based Digi-Rig and remote transceiver control platform for Raspberry Pi, Linux, and Windows under GNU GPLv3.

### Added

#### Modular Hardware Abstraction Layer (HAL) & Device Profiles
- **4-Subsystem HAL:** Independently configurable **CAT** (`icom_civ`, `hamlib`, `rt95_micbus`, `none`), **PTT** (`rpi_gpio`, `cat`, `serial_rts`, `serial_dtr`, `cm108_hid`, `vox`, `mock`), **COS/Squelch** (`cat_poll`, `rpi_gpio`, `serial_cts`, `audio_level`, `none`), and **Audio** (`mono`, `left`, `right` channel routing with stable device-name matching).
- **22 Categorized Device Presets (6 Categories):** Ready-to-use profiles for Icom (`IC-7300`, `IC-705`, `IC-9700`, `IC-7100`), Yaesu (`FT-991A`, `FT-710`, `FTDX10`, `FT-891`, `FT-817/818`), Xiegu (`G90`, `X6100`), Kenwood (`TS-590S/SG`, `TS-890S`), QRP/Digimodes (`QDX/QMX`, `KX2/KX3`), and Interfaces/VHF-UHF (`Digirig Mobile`, `SignaLink USB / VOX`, `AIOC / CM108`, `Retevis RT95 / AT-778UV`, and non-CAT handhelds).
- **SQLite Profile Management, Live Probing & Self-Tests:** CRUD API (`/api/profiles`), live hardware probing (`/api/hardware/probe`), atomic live profile switching with automatic rollback, safe standby startup when hardware is offline, plus read-only CAT latency checks and watchdog-guarded 200 ms PTT pulse self-tests.

#### Native Icom CI-V Driver, HF Panadapter & Waterfall
- **Native `icom_civ` CAT Backend:** Direct serial CI-V control (115200 baud, configurable address such as `0x94`/`0xA4`/`0xA2`) without requiring an external `rigctld` process, including a full `MockIcomCivCatBackend` simulator for `--mock` testing.
- **475-Bin HF Panadapter & Waterfall:** Real-time `0x27 0x00` 11-segment spectrum assembly (10–15 FPS), configurable span (`±25 kHz` to `±250 kHz`), reference level (`-20` to `+20 dB`), VFO passband overlay, and an **opt-in `🎯 Tap-to-Tune` toggle** (off by default) with an 8 px touch scroll guard.
- **Zero-Server-Load AF Audio Waterfall:** Automatic browser-side `0–3.5 kHz` audio waterfall via Web Audio API `AnalyserNode` (with passband overlay and auto-gain) for all transceivers without native RF scope output.
- **Full HF CAT Controls:** Device-adaptive controls for ATU (on/off + watchdog-guarded Tune), RX passband filter presets, RF Power slider, Preamp/ATT, NB/NR, VFO A/B Swap/Copy/Split, S-Meter, and TX SWR.

#### WebRTC Audio, Real-Time DSP & Calibration
- **Bidirectional 48 kHz Opus WebRTC Audio (`aiortc`):** Low-latency browser-to-transceiver audio with persistent per-profile RX/TX gain controls, `Sprache` & `Digimodes` presets, and a hard server-side PTT TX audio gate.
- **Modular NumPy RX/TX DSP Chain:** Real-time voice bandpass/CTCSS filter, de-clicker, auto-notch (ANF), spectral noise reduction (with optional RNNoise hook), 3-band EQ, RX AGC, soft noise gate, TX HPF, TX compressor, presence boost, `tanh` soft limiter, instant A/B bypass, automatic `Digimodes` bypass, and **2-second Auto-Optimize** with one-click undo.
- **Built-In Audio / Level Calibration Tool:** 60-FPS dBFS VU meter with peak hold & clip indicator, live mini oscilloscope, local 5-second browser mic check (with iOS Safari compatibility and secure-context warning), and a 10-second TX sine test tone generator (tone-only or tone + PTT with countdown & fail-safe stop).
- **Local HTTPS Support (`--https-self-signed`):** Automatic locally cached self-signed SAN certificate (`localhost`, `127.0.0.1`, LAN IPs) for mobile browser microphone access.

#### Safety-Critical PTT Watchdog & Built-In `rigctld` Proxy
- **Fail-Safe OS-Level PTT Watchdog:** Dedicated OS monitor thread (`time.monotonic()`), single-owner TX lock, mandatory client heartbeat (`1000 ms` / `2500 ms` timeout), configurable Time-Out Timer (TOT, default `180 s`), immediate hardware drop on disconnect/`SIGINT`/`SIGTERM`/`atexit`, and global emergency stop (`NOT-AUS`) via atomic `SwappablePttProxy`.
- **Built-In Multi-Client `rigctld` TCP Proxy (`--rigctld-enable`):** Hamlib `NET rigctl`-compatible server (including extended `+` response protocol) allowing **WSJT-X, FLDIGI, Direwolf, and Winlink/VARA** to share CAT and watchdog-protected PTT alongside the Web UI without port conflicts.

#### Device-Adaptive Web UI (Desktop & Mobile)
- **Floating, Resizable SVG VFO Tuning Dial:** Translucent bottom-left overlay (`220 px` desktop / `180 px` mobile) with `−`/`+` step sizing (`140–360 px`), corner drag resize (`⤢`), one-tap minimize (`▾` → `🎛️ VFO` pill), optional dashboard docking (`📌`), dynamic pointer rotation & scroll wheel, band-limit clamping, and separate Desktop/Mobile persistence.
- **Customizable Dashboard Layout Edit Mode (`✏️ Layout`):** Drag-and-drop reordering (`⠿`), touch-friendly `▲`/`▼` buttons, column swapping (`⇄`), card show/hide (`👁️`), and `↺ Standard` reset — stored independently for Desktop and Mobile.
- **Repeater & Channel Database:** Searchable SQLite channel/repeater list with favorites, one-click VFO tune, and JSON / CHIRP CSV import & export.
- **Deployment & Hardware Documentation:** Systemd service unit, `udev` rules, PipeWire/WASAPI audio-sharing guides, RT95/AT-778UV 1-cable RJ45 interface schematic & perfboard layout (`docs/HARDWARE.md`), screenshots, and animated feature GIFs.
