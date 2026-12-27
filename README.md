# Live control of the AnyTone AT-778UV / Retevis RT95 over the mic bus

You can tune an **AnyTone AT-778UV** from a PC or a Raspberry Pi over its
microphone port, using an ordinary programming cable, the same one CHIRP uses. In
normal operation, with no programming mode and no handshake, one short frame sets
the frequency, offset, bandwidth, tones, squelch, volume or power. The radio does
not reboot and the display does not change while you use it. It is useful for
FM-satellite Doppler tracking and for headless or remote operation of a cheap
mobile. The same radio is also sold as the **Retevis RT95**, **CRT Micron UV**,
**Midland DBR2500** and **Yedro YC-M04VUS**.

Here's a seven-byte frame that sets one parameter, used here to set the frequency,
acknowledged in about 130 ms:

```
44 00 44 60 06 25 06   ->   06      tune to 446.00625 MHz
```

This works because the radio has an **undocumented command set** on pin 8 of the
RJ45 socket, the line the hand mic and the programming cable already use. I wanted
to see how far that port could drive the radio, and this repository is the journal
of that research. I mapped it by reverse-engineering the LCD-processor firmware and
built an operator console to prove it on a real radio. The published CHIRP driver
uses five commands; the dispatcher has twenty-two. Ten of them cover frequency,
offset, bandwidth, receive and transmit tone, tone squelch, squelch, volume, power
and VOX.

## What works today

Over an ordinary programming cable you can read the radio's state and set its
frequency, offset, bandwidth, tones, squelch, volume and power, live, in VFO mode.
No extra hardware is needed; the open-drain wiring in `docs/02` only matters if you
build your own interface.

There is no finished CAT bridge yet, so nothing here drops straight into WSJT-X,
Winlink or VARA. One is buildable from this, with the memory-mode caveat below, and
it is something I may put together, probably reusing the Python library to save time.
The bus carries no transmit audio and no PTT either; those stay on your existing
interface, with PTT on the discrete pin 2.

## What it does not do

The caveat on that bridge is the memory-mode race. In memory mode the same
frequency command overwrites the stored channel, and nothing on this bus can stop an
operator switching between VFO and memory mode in the gap between a controller
reading the mode and writing the value. I had a first go at a backend and set it
aside, partly because the code was not up to standard, but mainly because I do not
believe that race can ever be completely closed. It can be mitigated in practice, so
long as you agree to keep hands off the radio while the software is driving it:
leave it in VFO, and do not change mode on the front panel. The full reasoning is in
[`docs/06-limits-and-the-race.md`](docs/06-limits-and-the-race.md).

Other things are not on this bus at all: it has no PTT and no signal meter, and
cannot address a memory slot directly. Eleven more dispatcher commands sit behind an
undocumented factory-mode gate; what they are is in
[`docs/05-the-gate.md`](docs/05-the-gate.md).

## The proof of concept

To drive the radio and prove this on real hardware, I wrote a small Python library
for the bus in [`console/`](console/). `at778/radio.py` carries the transport, the
frames and codecs, and the memory-mode guard, and it is the reusable part: the piece
a bridge or a Hamlib-type service would build on. On top of it sits a
thrown-together REST server and a web console (credit to Claude for producing quite a
nice looking interface), shown below. Those are there to demonstrate control over the
bus, not as production software.

![The web console, tuned and reading live state back from an AT-778UV](media/clean-light.png)

*The web console driving a radio over the mic bus. It polls read-only, marks a value
as commanded until a poll reads it back, and refuses a frequency write unless the
radio is in VFO.*

## Is it safe?

The console should not harm your radio. It polls read-only, its guard refuses a
frequency write unless the radio is in VFO, and it only ever sends the live `D`
command, keypress frames (the status poll, the A/B toggle and the programmable
keys) and block reads. It never writes the codeplug or enters any special mode.

The probe in [`harness/`](harness/) is for research and can harm the radio, so it
keeps the dangerous actions behind explicit flags: `--allow-write` for codeplug
writes, `--allow-program` for `PROGRAM` and `FALTORY`, and `--allow-align` for the
calibration pushes. Before using it, read your calibration tables out and keep them,
because they are specific to your radio and cannot be recovered. Never send the
strings `FALTORY` (it enters a factory mode cleared only by pulling DC power) or
`NEWEROM` (it reads as a codeplug erase).

## Read in order

If you only want to use the radio, go to [`console/`](console/) and
[`docs/06-limits-and-the-race.md`](docs/06-limits-and-the-race.md). Documents 1 to
5 are for rebuilding the protocol.

| # | document | what |
|---|---|---|
| 1 | [`docs/01-overview.md`](docs/01-overview.md) | the radio, its two processors, why the LCD CPU owns the protocol |
| 2 | [`docs/02-frame-structure.md`](docs/02-frame-structure.md) | the frames in both directions, and the status poll |
| 3 | [`docs/03-control-surface.md`](docs/03-control-surface.md) | the command and its ten sub-commands, the whole exposed surface |
| 4 | [`docs/04-methodology.md`](docs/04-methodology.md) | how the firmware was decompiled, and the test harness |
| 5 | [`docs/05-the-gate.md`](docs/05-the-gate.md) | the factory-mode gate, the byte that checks it, and the map behind it |
| 6 | [`docs/06-limits-and-the-race.md`](docs/06-limits-and-the-race.md) | what is not exposed, and the memory-mode race |
|   | [`docs/instruction-set.md`](docs/instruction-set.md) | reference: dispatcher, sub-commands, frame formats, addresses |

### Universelle Digi-Rig- & Remote-Steuerung (`remote/`)

Dieses Repository wurde zu einer **universellen, plattformunabhängigen Digi-Rig- und Remote-Software** (`remote/`) ausgebaut (Raspberry Pi, Linux-Desktop & Windows) – für das **Retevis RT95 / AT-778UV** ebenso wie für beliebige Transceiver über **Hamlib (`rigctld`)**, **Digirig Mobile**, **AIOC / CM108**, **SignaLink USB / VOX** oder Handfunkgeräte ohne CAT:

- **Modulare 4-Subsystem-HAL & Geräteprofile (SQLite):** Frei konfigurierbare Profile (`CAT`, `PTT`, `COS`, `Audio` inkl. Kanalwahl `mono`/`left`/`right`), 7 eingebaute Geräte-Presets, Hardware-Probe (`/api/hardware/probe`) sowie direkte Selbsttests (**CAT-Check** & sicherer **200-ms-PTT-Kurztest**).
- **Sicherheitskritischer OS-PTT-Watchdog & Live-Profilwechsel:** Unabhängiger Monitor-Thread (`time.monotonic()`), Single-Owner-TX-Lock, Heartbeat, TOT, Not-Aus und hartes WebRTC-TX-Audio-Gate über atomare Proxys (`SwappablePttProxy`).
- **Eingebauter `rigctld`-TCP-Proxy (`--rigctld-enable`):** Multi-Client-Hamlib-NET-Server (inkl. `+`-Extended-Response-Protokoll) für gleichzeitigen Betrieb von **WSJT-X, Direwolf, FLDIGI & Winlink/VARA** zusammen mit der Web-UI – ohne Port- oder PTT-Konflikte.
- **Bidirektionales WebRTC-Audio, Echtzeit-DSP & Einpegel-Tool:** Opus 48 kHz, modulare RX-/TX-DSP-Kette (Bandpass, De-Clicker, Auto-Notch, Spektral-NR, 3-Band-EQ, AGC, Soft Gate, TX-Kompressor & Soft-Limiter), **2-s-Auto-Optimieren** mit Rückgängig, 60-FPS-VU-Meter + Mini-Oszilloskop, 5-s-Mic-Check und 10-s-TX-Sinus-Generator.
- **Geräte-adaptives Web-UI (Desktop & Smartphone):** Virtuelles SVG-**VFO-Tuning-Rad**, dynamischer Mode-Umschalter aus `capabilities.modes`, kompakte **Audio+PTT**-Ansicht für Profile ohne CAT, Relais-/Kanaldatenbank (JSON & CHIRP-CSV) und optionales lokales HTTPS (`--https-self-signed`).

| Dokument | Inhalt |
|---|---|
| [`docs/HARDWARE.md`](docs/HARDWARE.md) | RT95-Schaltplan, kreuzungsfreies 5×7-cm-Lochrasterlayout, RJ45-/GPIO-Belegung, Stückliste (BOM) & Inbetriebnahme |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Systemarchitektur, 4-Subsystem-HAL, Geräteprofile & Presets, PTT-Watchdog, `rigctld`-Proxy, DSP & WebRTC-Pipeline |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Raspberry-Pi- & Desktop-Setup, PipeWire/WASAPI Audio-Sharing, `rigctld`-Proxy für WSJT-X/Direwolf, CM108/AIOC-`udev` & HTTPS |

## In this repo

- [`harness/`](harness/): the probe used to drive and observe the bus.
- [`console/`](console/): a Python library for the mic bus, with a quick server and
  web console on top to demonstrate it; its README has the details.
- [`media/`](media/): diagrams and console screenshots.

## Not included, deliberately

The OEM firmware images are **not** published; I publish the findings, not the
binaries. No part of this requires or distributes them.

## Prior art and credits

This research builds on other people's work, CHIRP above all. The full list of
sources and prior art is in [`docs/credits.md`](docs/credits.md).

## About this repo

This repo captures and curates my research on the radio. The bench work is mine;
the firmware was analysed with Claude Code ([`docs/04-methodology.md`](docs/04-methodology.md)),
and much of the writing here was synthesised from my notes with the same tool, to
give it structure.

The work is ongoing. The protocol is understood, and a working proof of concept
controls the radio over the mic bus. There is more to do: the eleven gated
commands, direct control of the RF processor, and the open questions in
[`docs/06-limits-and-the-race.md`](docs/06-limits-and-the-race.md).

---

*Tested on an AT-778UV. The firmware addresses in this write-up are from the
AT-778UV V1.14 LCD image. The RT95 and the other names in the family are the same
Qixiang hardware and should take the same commands, but they run a different
firmware build with different addresses, which was not verified here.*
