# Icom IC-7300 Setup Guide (Single-Cable USB + Native CI-V Waterfall)

This guide walks you through connecting an **Icom IC-7300** directly to **Open DigiRig Remote** on a Raspberry Pi, Linux PC, or Windows PC using **one single USB cable**—with full CAT control, bidirectional 48 kHz WebRTC audio, real-time RX/TX DSP, built-in `rigctld` sharing for WSJT-X/FLDIGI/Winlink, and the live **475-bin HF panadapter & waterfall** (no external `rigctld` required).

> **Note:** The same workflow applies to the **Icom IC-705** (default CI-V address `A4h`) and **Icom IC-9700** (default CI-V address `A2h`).

---

## 1. Hardware Requirements

- **1× USB-A to USB-B cable** (preferably shielded, with clip-on ferrites on both ends to prevent RF feedback into USB on HF).
- **No external soundcard or Digi-Rig interface required:** The IC-7300 has a built-in **Silicon Labs CP210x USB-to-UART bridge** (CI-V CAT & Spectrum Scope) and a built-in **Burr-Brown / TI USB Audio CODEC** (RX/TX audio).
- **Drivers:**
  - **Linux / Raspberry Pi OS:** Built into the kernel (`cp210x` + `snd-usb-audio`). Your serial port appears as `/dev/ttyUSB0` or reliably under `/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_...`.
  - **Windows:** Install the official **Icom IC-7300 USB Driver** (or Silicon Labs CP210x VCP driver) *before* plugging in the radio. Confirm the assigned `COMx` port in Device Manager (`Ports (COM & LPT)` → *Silicon Labs CP210x USB to UART Bridge*).

---

## 2. IC-7300 Menu Settings (`MENU → SET → Connectors`)

Open **`MENU` → `SET` → `Connectors`** on the IC-7300 front panel and verify every setting below:

### 2.1 CI-V Settings (`SET → Connectors → CI-V`)

| IC-7300 Menu Item | Recommended Value | Why / Driver Behavior (`remote/hal/icom_civ.py`) |
|---|---|---|
| **CI-V Baud Rate** | `115200` *(or `Auto`)* | Only applies to the rear 3.5 mm `[REMOTE]` jack when unlinked; setting `115200` keeps both ports aligned. |
| **CI-V Address** | `94h` | Factory default (`0x94`). Matches the `Icom IC-7300 (Direkt CI-V + HF-Wasserfall)` preset. |
| **CI-V Transceive** | **`ON`** | **Recommended.** The native `icom_civ` reader thread explicitly listens for unsolicited `0x00` (frequency) and `0x01` (mode) broadcast frames (`to_addr=0x00`), so turning the physical VFO knob on the IC-7300 updates the Web UI immediately. *(If set to `OFF`, CAT polling and `0x27` scope output still work, but front-panel knob changes sync on the next poll instead of instantaneously.)* |
| **CI-V USB→REMOTE Transceive Address** | `00h` | Default. |
| **CI-V Output (for ANT)** | `OFF` | Default unless driving an external CI-V antenna switch. |
| **CI-V USB Port** | **`Unlink from [REMOTE]`** | **Critical for the HF waterfall.** Linking USB to `[REMOTE]` caps USB speed at `19200` baud, which disables IC-7300 `0x27 0x00` high-speed Spectrum Scope data output. |
| **CI-V USB Baud Rate** | **`115200`** | **Required** for smooth 10–12 FPS, 11-segment (`475-bin`) HF spectrum & waterfall streaming. |
| **CI-V USB Echo Back** | **`OFF`** | **Recommended.** Although `IcomCivCatBackend` safely filters echoed frames originating from its own controller address (`0xE0`), turning Echo Back `OFF` avoids unnecessary half-duplex serial bus traffic alongside the 115200-baud scope stream. |

### 2.2 Audio & PTT Settings (`SET → Connectors`)

| IC-7300 Menu Item | Recommended Value | Notes |
|---|---|---|
| **DATA MOD** | **`USB`** | Routes USB Audio CODEC TX into the radio in `DATA-U` / `DATA-L` (`USB-D` / `LSB-D`) modes for FT8, JS8Call, Winlink/VARA, and digimodes. |
| **DATA OFF MOD** | **`MIC,USB`** *(or `USB`)* | **Important for SSB/FM/AM Voice over WebRTC!** When operating in regular `USB`/`LSB`/`FM` voice modes (not `DATA-U`), the IC-7300 reads TX audio from `DATA OFF MOD`. Choose `MIC,USB` if you want both your front-panel hand mic and remote WebRTC voice to work, or `USB` for dedicated remote operation (prevents open room audio from the hand mic during remote TX). |
| **USB MOD Level** | `35 % – 50 %` | Good starting point for clean TX modulation without ALC overshoot (fine-tuned in Section 4). |
| **USB AF Output Level** *(or `AF/SQL → USB AF Level`)* | `40 % – 50 %` | Sets the RX audio level fed into the USB Audio CODEC (independent of the front-panel AF speaker knob). |
| **ACC/USB Output Select** | `AF` | Outputs demodulated RX audio (not IF). |
| **ACC/USB AF SQL** | `OFF (Open)` | Recommended for digimodes and continuous WebRTC RX monitoring. |
| **USB SEND** | **`OFF`** | **Important.** PTT is controlled over CI-V (`0x1C 0x00`). Leaving `USB SEND` on `DTR` or `RTS` can cause accidental TX keying when Windows/Linux opens or probes the COM port. |
| **USB Keying (CW)** | **`OFF`** | Prevents stray DTR/RTS keying on port open. |
| **USB Keying (RTTY)** | **`OFF`** | Prevents stray DTR/RTS keying on port open. |

> **Tip (Voice vs. Digimodes on the IC-7300):**
> - In **`USB` / `LSB` / `FM`** (`DATA OFF`), the IC-7300 uses `DATA OFF MOD` (`MIC,USB` or `USB`).
> - In **`DATA-U` / `DATA-L`**, the IC-7300 uses `DATA MOD` (`USB`) and automatically bypasses the internal mic compressor/EQ for clean linear digimodes.

---

## 3. Profile Setup in Open DigiRig Remote

1. Start Open DigiRig Remote in production mode (without `--mock`) with local HTTPS (required for browser mic access on smartphones/LAN) and the built-in `rigctld` proxy:

   ```bash
   python -m remote.main --https-self-signed --rigctld-enable --host 0.0.0.0 --port 8080
   ```

2. Open the Web UI (`https://<host-ip>:8080/`) and click **⚙️ Geräteprofile** in the top bar.
3. Click **+ Neues Profil**, then open the **Vorlage laden…** dropdown under **Icom (CI-V & Hamlib)** and select:
   - **`Icom IC-7300 (Direkt CI-V + HF-Wasserfall)`**
4. Assign your local hardware interfaces (click **🔄 Hardware scannen** if you just plugged in the USB cable):
   - **CAT-Treiber:** `icom_civ`
   - **Serial-Port:** Select your Silicon Labs CP210x port (`COMx` on Windows, or `/dev/serial/by-id/usb-Silicon_Labs_...` / `/dev/ttyUSB0` on Linux/Raspberry Pi)
   - **CI-V Baudrate:** `115200`
   - **CI-V Adresse:** `0x94`
   - **PTT-Treiber:** `cat` (uses CI-V `0x1C 0x00`, guarded by the OS-level PTT watchdog)
   - **COS-Treiber:** `cat_poll`
   - **Audio In (RX) & Audio Out (TX):** Select **`USB Audio CODEC`** (Windows: *Mikrofon (USB Audio CODEC)* / *Lautsprecher (USB Audio CODEC)*; Linux/Pi: *USB Audio CODEC*)
5. Click **Speichern**, then click **Aktivieren** on the new IC-7300 profile.
   - As soon as the profile activates, `IcomCivCatBackend` automatically sends `0x27 0x10 0x01` (Scope ON) and `0x27 0x11 0x01` (Scope Data Output ON), and the **475-bin HF Panadapter & Waterfall** will start streaming live!
6. Run both built-in hardware self-tests right inside the **⚙️ Geräteprofile** modal:
   - **🔌 CAT testen:** Verifies live CI-V communication and displays round-trip latency in milliseconds (typically `10–40 ms`).
   - **🔴 PTT-Kurztest (200 ms):** Triggers a safe, watchdog-controlled 200 ms TX pulse (verify the IC-7300 TX LED flashes briefly and returns cleanly to RX).

---

## 4. Audio Leveling (RX & TX ALC Calibration)

Proper audio leveling ensures clean SSB speech and zero splatter on FT8/JS8Call/VarAC. Connect a **dummy load** (or pick a clear frequency at low RF power) before calibrating TX.

### 4.1 RX Level (Transceiver → Browser)
1. Open **🎚️ Audio / Pegel** in the top bar.
2. Tune to an active band or noise floor and watch the **RX-Eingangspegel** VU meter.
3. Adjust the IC-7300's **`USB AF Level`** (`40–50 %`) and/or the **RX-Gain** slider in Open DigiRig Remote until normal speech/signals sit comfortably in the **green zone (`-24 dBFS` to `-6 dBFS`)** and never trigger the red **CLIP** indicator.
4. For voice operation, keep the **`Sprache`** audio profile active (you can click **✨ Auto-Optimieren (2 s)** during a noisy QSO to tune the RX bandpass, spectral NR, EQ, and gate automatically). For FT8/WSJT-X/Winlink, switch to **`Digimodes`** (automatically enforces a bit-exact DSP bypass).

### 4.2 TX Level & ALC (Browser / Software → Transceiver)
1. Set the IC-7300 meter display to **`ALC`** (or multi-meter view showing `Po`, `ALC`, and `SWR`).
2. In Open DigiRig Remote, open **🎚️ Audio / Pegel → TX-Einpegel-Generator**:
   - Select **`1000 Hz`** sine tone.
   - Start safely at **`-20 dBFS`**.
   - Click **`Testton + PTT (10 s)`** (auto-stops safely after 10 seconds, or click **Stopp** / **NOT-AUS** anytime).
3. Adjust the IC-7300 **`USB MOD Level`** (`SET → Connectors`) and/or the **`TX-Gain`** slider in Open DigiRig Remote while watching the IC-7300's **ALC bar**:
   - **Digimodes (`DATA-U` / `DATA-L`, FT8, Winlink):** Target **just barely moving the ALC needle (0–10 % of the ALC scale)** — clean linear output with zero IMD distortion.
   - **SSB Voice (`USB` / `LSB`):** Target peaks comfortably inside the **ALC green zone (~30–50 % of the ALC zone)** without slamming past the right edge of the ALC range. Leave **TX Soft-Limiter** enabled in the `Sprache` profile to protect against sudden voice peaks.
4. Optional: Run the **🎙️ Mic-Check (5 s)** (local browser loopback, PTT stays locked OFF) to hear your own microphone quality before going on air.

---

## 5. Sharing the IC-7300 with WSJT-X, FLDIGI & Winlink (`rigctld` Proxy)

Because only one application can open `COMx` / `/dev/ttyUSB0` at a time, **never point WSJT-X directly at the IC-7300's COM port** while Open DigiRig Remote is running. Instead:

1. Start Open DigiRig Remote with **`--rigctld-enable`** (default bind `127.0.0.1:4532`).
2. In **WSJT-X** (*Settings → Radio*), **FLDIGI**, **Direwolf**, or **VarAC**:
   - **Rig:** `Hamlib NET rigctl`
   - **Network Server:** `127.0.0.1:4532`
   - **PTT Method:** `CAT`
3. For audio sharing with WSJT-X/FLDIGI on the same host (PipeWire on Linux/Raspberry Pi, WASAPI Shared Mode on Windows with Exclusive Mode disabled), see [`docs/DEPLOYMENT.md`](../DEPLOYMENT.md).

---

## 6. Troubleshooting

| Symptom | Most Likely Cause | Fix |
|---|---|---|
| **CAT works, but no HF Waterfall appears** | `CI-V USB Port` is still linked to `[REMOTE]` or baud rate is `< 115200`. | On the IC-7300: `SET → Connectors → CI-V → CI-V USB Port = Unlink from [REMOTE]` and `CI-V USB Baud Rate = 115200`. Re-activate the profile in **⚙️ Geräteprofile**. |
| **PTT keys the IC-7300, but 0 W output / no TX audio** | Wrong modulation input selected on the IC-7300 for the active mode. | Set `DATA MOD = USB` (for `DATA-U`/`DATA-L`) **and** `DATA OFF MOD = MIC,USB` or `USB` (for `USB`/`LSB`/`FM` voice). Also check OS mixer volume for *Lautsprecher (USB Audio CODEC)* and verify you are not muted in the browser. |
| **IC-7300 keys TX immediately when starting the server or plugging in USB** | `USB SEND` is set to `DTR` or `RTS`. | Set `SET → Connectors → USB SEND = OFF`, `USB Keying (CW) = OFF`, and `USB Keying (RTTY) = OFF`. |
| **Serial port `Access Denied` / `PermissionError` when opening WSJT-X** | WSJT-X and Open DigiRig Remote are competing for the same COM / `/dev/ttyUSB0` port. | Let Open DigiRig Remote own the serial port and point WSJT-X to **`Hamlib NET rigctl`** at `127.0.0.1:4532` (`--rigctld-enable`). On Linux, also ensure your user is in the `dialout` group (`sudo usermod -aG dialout $USER`). |
| **Browser blocks microphone on smartphone / LAN IP** | Mobile browsers (especially iOS Safari) require HTTPS (`Secure Context`) for `getUserMedia()`. | Start the server with `--https-self-signed` and open `https://<lan-ip>:8080/`. |
| **Audio drops or USB disconnects during TX** | Common-mode RF on the USB cable. | Add clip-on ferrites (Mix 31/43) to both ends of the USB cable, lower RF power to verify, and check station grounding/balun. |
