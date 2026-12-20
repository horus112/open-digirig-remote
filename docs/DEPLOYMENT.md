# Raspberry Pi Deployment & HTTPS-Setup (RT95 / AT-778UV Remote)

Diese Anleitung beschreibt die Einrichtung auf einem **Raspberry Pi** (Raspberry Pi OS Bookworm / Debian 12+, 64-Bit empfohlen) inklusive aller benötigten Systempakete für **WebRTC (`aiortc`/`av`)**, **USB-Audio (`sounddevice`/PortAudio)**, **GPIO (`gpiod`/`lgpio`)** sowie **HTTPS** für den Browser-Mikrofonzugriff (`getUserMedia`).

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
