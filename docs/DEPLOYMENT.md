# Deployment, Audio-Sharing, `rigctld` & HTTPS-Setup (Universal Digi-Rig / RT95 Remote)

Diese Anleitung beschreibt die Einrichtung auf einem **Raspberry Pi** (Raspberry Pi OS Bookworm / Debian 12+, 64-Bit empfohlen) sowie auf **Windows- und Linux-Desktops** inklusive **WebRTC (`aiortc`/`av`)**, **USB-Audio (`sounddevice`/PortAudio)**, **GPIO (`gpiod`/`lgpio`)**, **CM108/AIOC-HID**, **Audio-Sharing mit WSJT-X/Direwolf/FLDIGI**, eingebautem **`rigctld`-Proxy** und **HTTPS** für den Browser-Mikrofonzugriff (`getUserMedia`).

> **Voraussetzung (Hardware):** Schaltplan, Lochraster-Bestückungsplan, RJ45-/GPIO-Belegung und Stückliste für das 1-Kabel-RJ45-Interface sind in [`docs/HARDWARE.md`](HARDWARE.md) dokumentiert. Die Software-Architektur findet sich in [`docs/ARCHITECTURE.md`](ARCHITECTURE.md).

---

## 1. Systempakete auf Debian / Raspberry Pi OS

Für `aiortc`, PyAV (`av`), `sounddevice` (PortAudio/ALSA) und Raspberry Pi GPIO (`gpiod`/`lgpio`) müssen vor der Python-Installation folgende Systembibliotheken installiert werden:

```bash
sudo apt update
sudo apt install -y \
    python3-venv python3-dev pkg-config build-essential \
    portaudio19-dev libasound2-dev alsa-utils \
    libopus-dev libvpx-dev \
    libavformat-dev libavcodec-dev libavdevice-dev \
    libavutil-dev libswscale-dev libswresample-dev \
    libgpiod-dev gpiod liblgpio-dev
```

> **Hinweis zu `av` / `aiortc`:** Auf 64-Bit Raspberry Pi OS (`aarch64`) stehen für `av` und `cryptography` in der Regel vorgefertigte Wheels bereit. Falls `pip` doch lokal kompiliert, sorgen die oben genannten `libav*-dev`-, `libopus-dev`- und `libvpx-dev`-Pakete für einen sauberen Build.

---

## 2. Benutzerrechte & stabile Gerätenamen (`udev` / ALSA)

### 2.1 Gruppen für Seriell, Audio & GPIO

```bash
sudo usermod -aG dialout,audio,gpio "$USER"
# Danach einmal ab- und wieder anmelden (oder neu starten).
```

### 2.2 USB-Programmierkabel (stabiler Symlink `/dev/rt95-cat`)

Vendor- und Product-ID des Programmierkabels ermitteln:

```bash
lsusb
udevadm info -a -n /dev/ttyUSB0 | grep -E "idVendor|idProduct|serial" | head -n 6
```

Beispiel-Regel unter `/etc/udev/rules.d/99-rt95-cat.rules` (IDs an eigenes Kabel anpassen, z. B. CH340 `1a86:7523` oder FTDI `0403:6001`):

```udev
SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="7523", SYMLINK+="rt95-cat", GROUP="dialout", MODE="0660"
```

Regeln neu laden:

```bash
sudo udevadm control --reload-rules && sudo udevadm trigger
ls -l /dev/rt95-cat
```

### 2.3 USB-Soundkarte (z. B. C-Media CM108) finden & einpegeln

```bash
arecord -l
aplay -l
alsamixer   # F6 -> USB Audio Device wählen; Auto-Gain (AGC) am Mic-Eingang aus!
```

In `.env` kann entweder der Geräteindex oder ein eindeutiger Namens-Teilstring eingetragen werden (Groß-/Kleinschreibung egal):

```env
AUDIO_INPUT_DEVICE=USB PnP Sound Device
AUDIO_OUTPUT_DEVICE=USB PnP Sound Device
```

---

## 3. Python-Umgebung & Installation

```bash
git clone <dein-repo-url> /opt/rt95-remote
cd /opt/rt95-remote
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip

# Auf dem Raspberry Pi (inkl. GPIO- und WebRTC/Audio-Extras):
pip install -e ".[pi,audio]"
```

Konfiguration anlegen:

```bash
cp .env.example .env
nano .env
```

Wichtige Werte für den Produktivbetrieb auf dem Pi:

```env
MOCK_HARDWARE=false
SERIAL_PORT=/dev/rt95-cat
GPIO_CHIP=/dev/gpiochip0
GPIO_PTT_PIN=17
GPIO_UP_PIN=27
GPIO_DOWN_PIN=22
AUDIO_INPUT_DEVICE=USB
AUDIO_OUTPUT_DEVICE=USB
AUTH_TOKEN=<starkes-geheimes-token>
```

> **Entwicklung am Windows-/macOS-PC:** Dort wird **ohne** `pi`-Extras installiert:
> `pip install -e ".[dev,audio]"` mit `MOCK_HARDWARE=true`.

---

## 4. HTTPS aktivieren (zwingend für Smartphone-Mikrofon / `getUserMedia`)

Moderne Browser (Chrome, Safari iOS, Firefox) blockieren den Mikrofonzugriff (`navigator.mediaDevices.getUserMedia()`) auf unsicheren `http://`-Seiten (Ausnahme ist ausschließlich `http://localhost`). Für den Zugriff vom Smartphone oder einem anderen PC im LAN/VPN muss der Server per **HTTPS / WSS** erreichbar sein.

### Option A: Caddy (empfohlen – minimaler Aufwand)

Installation:

```bash
sudo apt install -y caddy
```

`/etc/caddy/Caddyfile` (für lokales LAN mit selbstverwalteter interner CA):

```caddyfile
rt95.local {
    tls internal
    reverse_proxy 127.0.0.1:8080
}
```

Caddy neu laden (`sudo systemctl reload caddy`). Das lokale Root-Zertifikat (`/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`) kann einmalig auf Smartphone/PC importiert werden – oder man bestätigt im Browser die Zertifikatswarnung.

> Falls der Raspberry Pi über eine öffentliche Domain erreichbar ist, einfach `tls internal` entfernen – Caddy holt automatisch ein Let's-Encrypt-Zertifikat.

### Option B: Nginx + selbstsigniertes Zertifikat

Zertifikat erzeugen (365 Tage gültig, SAN für lokale IP anpassen):

```bash
sudo mkdir -p /etc/nginx/certs
sudo openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
    -keyout /etc/nginx/certs/rt95.key \
    -out /etc/nginx/certs/rt95.crt \
    -subj "/CN=rt95.local" \
    -addext "subjectAltName=DNS:rt95.local,IP:192.168.1.50"
```

Nginx-Site `/etc/nginx/sites-available/rt95-remote`:

```nginx
server {
    listen 443 ssl http2;
    server_name rt95.local;

    ssl_certificate     /etc/nginx/certs/rt95.crt;
    ssl_certificate_key /etc/nginx/certs/rt95.key;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 3600s;
    }
}
```

### Option C: Tailscale (empfohlen für sicheren Fernzugriff von unterwegs)

Mit **Tailscale** lässt sich ohne Port-Forwarding ein gültiges Let's-Encrypt-Zertifikat direkt auf dem Pi aktivieren:

```bash
sudo tailscale serve --bg https / http://127.0.0.1:8080
```

Danach ist die Web-UI unter `https://<pi-hostname>.<tailnet>.ts.net` mit gültigem Zertifikat (ohne Warnmeldung auf iOS/Android) erreichbar und `getUserMedia()` funktioniert sofort.

---

## 5. Hinweis zu WebRTC-Ports & Firewall

- Das WebRTC-Signaling läuft über HTTPS (`POST /api/v1/webrtc/offer`), die eigentlichen RTP-Audiodaten laufen über **UDP** (ephemere Ports).
- Im lokalen LAN oder über WireGuard/Tailscale funktioniert direktes Host-ICE ohne STUN/TURN (`WEBRTC_ICE_SERVERS=` leer lassen).
- Falls eine Host-Firewall (`ufw`) auf dem Pi aktiv ist, UDP-Traffic im LAN/VPN-Subnetz zulassen.

> **Schnelles lokales HTTPS ohne Reverse-Proxy:** Alternativ zu Caddy/Nginx kann der Server direkt mit `--https-self-signed` gestartet werden. Dabei wird automatisch ein gecachtes selbstsigniertes SAN-Zertifikat (`data/certs/selfsigned.crt`) inkl. `localhost` und lokaler LAN-IP erzeugt.

---

## 6. Gleichzeitiger Betrieb mit Digimode-Programmen (WSJT-X, Direwolf, FLDIGI, Winlink)

Damit Web-UI (WebRTC-Audio + Steuerung) und externe Digimode-Programme (z. B. WSJT-X, Direwolf, FLDIGI, VARA) **gleichzeitig ohne Port- und Soundkarten-Konflikte** laufen, greifen zwei Mechanismen zusammen:

### 6.1 Eingebauter `rigctld`-TCP-Proxy (`--rigctld-enable`)

Starte den Server mit aktiviertem `rigctld`-Proxy (standardmäßig sicher nur auf `127.0.0.1:4532` gebunden):

```bash
rt95-remote --rigctld-enable --rigctld-host 127.0.0.1 --rigctld-port 4532
```

- Für Zugriff von einem anderen Rechner im lokalen LAN/VPN optional `--rigctld-host 0.0.0.0` setzen (nur in vertrauenswürdigen Netzen/VPN verwenden!).
- **Einstellung in WSJT-X / FLDIGI / Direwolf:**
  - **Transceiver / Rig:** `Hamlib NET rigctl` (Modell-Nr. `2`)
  - **Netzwerk-Server:** `127.0.0.1:4532` (bzw. Pi-IP:4532)
  - **PTT-Methode:** `CAT` (läuft intern automatisch über unseren zentralen `PttWatchdog` auf das konfigurierte `PttBackend` – funktioniert auch bei Profilen mit `cat=none`, z. B. AIOC/CM108 oder SignaLink/VOX!).
- **Sicherheit:** Web-UI und `rigctld`-Clients teilen sich denselben `PttWatchdog` (Single-Owner-TX-Lock, TOT, Not-Aus in der Web-UI bricht sofort auch `rigctld`-TX ab, TCP-Verbindungsabbruch wirft PTT unmittelbar ab).

### 6.2 Audio-Sharing auf Raspberry Pi / Linux (PipeWire)

Ein direkter ALSA-Zugriff (`hw:X,0`) sperrt die USB-Soundkarte exklusiv für einen einzelnen Prozess. Mit **PipeWire** (Standard unter Raspberry Pi OS Bookworm / Debian 12+ / Ubuntu) können `rt95-remote` und WSJT-X/Direwolf/FLDIGI gleichzeitig auf dasselbe USB-Audio-Interface zugreifen:

```bash
# Prüfen, ob PipeWire inkl. ALSA- & PulseAudio-Bridge läuft:
sudo apt install -y pipewire pipewire-alsa pipewire-pulse wireplumber
pactl info | grep "Server Name"
```

- Wähle sowohl im Geräteprofile-Modal (`Audio-Eingang` / `Audio-Ausgang`) als auch in WSJT-X/FLDIGI das PipeWire-/Default- bzw. Pulse-Gerät (nicht `hw:...`) und **48000 Hz** Abtastrate.
- Aktiviere für Digimodes im Web-UI das Audio-Profil **„Digimodes“** (erzwingt 100 % linearen DSP-Bypass und deaktiviert den TX-Soft-Limiter).

### 6.3 Audio-Sharing auf Windows (WASAPI Shared Mode)

Unter Windows können mehrere Anwendungen gleichzeitig auf eine USB-Soundkarte (Digirig, SignaLink, IC-7300 USB Audio, CM108) zugreifen, wenn der **Exklusivmodus** deaktiviert ist:

1. **Systemsteuerung → Sound** (`mmsys.cpl`) öffnen.
2. Sowohl unter **Wiedergabe** (TX) als auch unter **Aufnahme** (RX) das Funkgeräte-Audio-Interface wählen → **Eigenschaften → Erweitert**:
   - Haken bei **„Anwendungen haben alleinige Kontrolle über das Gerät“** entfernen.
   - Standardformat auf **48000 Hz (16 Bit)** stellen (identisch für RX und TX).
3. In Windows-Soundeinstellungen ggf. Audioverbesserungen / AGC für das Interface deaktivieren.

---

## 7. `udev`-Regel für CM108 / AIOC USB-HID PTT (`/dev/hidraw*` ohne Root-Rechte)

Für den `cm108_hid`-PTT-Treiber (C-Media CM108/CM108AH/CM119 sowie **AIOC – All-in-One-Cable**) benötigt der Benutzer Lese-/Schreibrechte auf `/dev/hidraw*` sowie das Python-Paket `hidapi` (`pip install hidapi` + `sudo apt install -y libhidapi-hidraw0 libhidapi-dev`).

Erstelle `/etc/udev/rules.d/99-cm108-aioc-hid.rules`:

```udev
# C-Media CM108 / CM108AH / CM119 USB Audio HID GPIO (AllStarLink / Digirig / CM108)
KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0d8c", ATTRS{idProduct}=="000c", GROUP="plugdev", MODE="0660", TAG+="uaccess"
KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0d8c", ATTRS{idProduct}=="0012", GROUP="plugdev", MODE="0660", TAG+="uaccess"
KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0d8c", ATTRS{idProduct}=="013c", GROUP="plugdev", MODE="0660", TAG+="uaccess"

# AIOC (All-In-One-Cable, STM32 USB-Audio + CM108-kompatibles HID)
KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1209", ATTRS{idProduct}=="7388", GROUP="plugdev", MODE="0660", TAG+="uaccess"
```

Regeln aktivieren & Benutzer zur Gruppe `plugdev` hinzufügen:

```bash
sudo usermod -aG plugdev "$USER"
sudo udevadm control --reload-rules && sudo udevadm trigger
```

Danach USB-Interface kurz ab- und wieder anstecken und im Web-UI unter **„⚙️ Geräteprofile → 🔴 PTT-Kurztest (200 ms)“** testen.

---

## 8. Direkte Icom CI-V Einrichtung (IC-7300 / IC-705 / IC-9700 mit HF-Panadapter)

Mit dem nativen `icom_civ`-Treiber ist **kein externes `rigctld`** nötig – CAT, PTT, ATU, RX-Filter und das echte 475-Bin-HF-Spektrum (`0x27`) laufen über das einzelne USB-Kabel des Transceivers:

1. **Transceiver-Menü (Beispiel IC-7300 unter `SET → Connectors → CI-V`):**
   - `CI-V Baud Rate`: **`115200`** (für flüssigen 10–15-FPS-Wasserfall erforderlich)
   - `CI-V Address`: Standard `94h` (`0x94` beim IC-7300, `0xA4` beim IC-705, `0xA2` beim IC-9700)
   - `CI-V USB Port`: **`Unlink from [REMOTE]`**
   - `CI-V USB Baud Rate`: **`115200`**
   - `CI-V USB Echo Back`: `ON` (wird vom Treiber sauber herausgefiltert)
   - `DATA MOD`: **`USB`** (und für Sprache `MOD Input` je nach Betrieb `USB` / `MIC,USB`)
2. **Geräteprofil im Web-UI anlegen:**
   - **⚙️ Geräteprofile → + Neues Profil → Vorlage laden… → Icom (CI-V & Hamlib) → Icom IC-7300 (Direkt CI-V + HF-Wasserfall)**.
   - Unter **Serial-Port** den erkannten Port wählen (z. B. `COM5` unter Windows *Silicon Labs CP210x* bzw. `/dev/serial/by-id/usb-Silicon_Labs_CP2102...` unter Linux/Pi).
   - Unter **Audio-Eingang / Audio-Ausgang** das `USB Audio CODEC`-Interface wählen, **Profil speichern** und **Aktivieren**.
   - Mit **🔌 CAT testen** sofort Latenz, Frequenz & Mode prüfen.
3. **Sicheres Startverhalten auf Windows / Desktop (Safe-Standby):**
   - Ist beim Serverstart im Echtbetrieb (`MOCK_HARDWARE=false`) der gespeicherte Serial-Port noch nicht angeschlossen (Funkgerät aus) oder kein Raspberry-Pi-GPIO (`gpiod`) vorhanden, startet der Server automatisch im sicheren Standby (No-CAT / VOX), statt abzubrechen. Die Web-UI bleibt sofort erreichbar, sodass der Port direkt in **⚙️ Geräteprofile** ausgewählt werden kann.
4. **Touchscreen-Schutz im HF-Wasserfall:**
   - Im HF-Panadapter/Wasserfall ist **🎯 Tap-to-Tune** standardmäßig **deaktiviert** (plus 8-px-Scroll-Schutz bei aktivem Schalter), sodass beim Scrollen auf Smartphone/Tablet keine versehentlichen Frequenzsprünge passieren.
