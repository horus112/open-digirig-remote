# Console

A small Python library for the mic bus (`at778/`), with a thrown-together REST
server and web console on top to demonstrate control over the serial interface. The
library is the reusable part; the server and UI are a demonstration, not production
software. One known rough edge: squelch does not take effect from the console,
though volume (which shares the same settings-write path) does. The fault is in the
console layer, not the protocol: the `D` squelch command applies live when driven
directly.

It is a Python driver, a small REST service, and two self-contained web pages,
with no dependency beyond `pyserial`.

- `at778/radio.py`: the bus. Transport, frames, codecs, and the memory-mode guard.
- `at778/channels.py`: the 200-channel list and a CSV cache.
- `at778/server.py`: REST, a busy state, tiered pollers, health.
- `at778/static/index.html`: a plain panel at `/`.
- `at778/static/console.html`: the full console at `/console.html`.
- `smoke.py`: the driver suite, against the Hamlib simulator or a real radio.

## Before you start

You need Python 3 and `pyserial` (`pip install pyserial`), and your radio's serial
port. That is the same port CHIRP uses: a `COMx` in Windows Device Manager, or a
`/dev/tty.usbserial-...` on macOS and Linux.

## Quick start

For an owner who just wants to tune the radio from the PC:

1. Plug an ordinary programming cable, the one CHIRP uses, into the radio's mic
   socket.
2. Put the radio in VFO mode. The guard refuses frequency writes in memory mode,
   so VFO is both safer and what the console expects.
3. Run the server against your serial port (`COM5` on Windows,
   `/dev/tty.usbserial-XXXX` on macOS or Linux):
   `python -m at778.server <your-port> 8778`
4. Open `http://127.0.0.1:8778/console.html` and tune.

This controls frequency and the other parameters only. It carries no transmit
audio and no PTT, so it does not replace a soundcard interface for WSJT-X or
Winlink.

## Run

```
python -m at778.server /dev/tty.usbserial-XXXX 8778
# panel   http://127.0.0.1:8778/
# console http://127.0.0.1:8778/console.html
```

Every GET answers from a cache and never touches the bus. Writes go through one
paced queue. The memory-mode guard refuses a frequency write unless the radio is
in VFO, for the reason in `../docs/06-limits-and-the-race.md`.

## What it looks like

The console:

![the console](../media/clean-light.png)

Memory mode, where a frequency write is refused rather than allowed to overwrite a
stored channel:

![memory mode](../media/memory.png)

A bus that has stopped answering, drawn as unknown rather than idle:

![dead bus](../media/deadbus.png)

The console should follow the radio. A write is marked commanded until a poll
reads it back. Starting, answering and not-answering are three distinct states.
When the bus goes quiet, each annunciator dims against its own age rather than the
page pretending the radio is idle.
