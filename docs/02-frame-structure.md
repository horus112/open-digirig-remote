# 2. Frame structure

Pin 8 of the RJ45 microphone socket is a single-wire, half-duplex UART at
9600 8N1, 3.3 V TTL, idle high. The hand microphone's keypad and the programming
cable share that one line, which is what makes this work: a client on pin 8 uses
the same channel the keypad already uses.

| pin | function | notes |
|---|---|---|
| 1 | ground | |
| 2 | PTT | discrete, pull to ground to key |
| 3 | microphone audio | |
| 4 | disputed, probably speaker | the manual says microphone ground; measure it |
| 5 | up | discrete, label not verified |
| 6 | down | discrete, label not verified |
| 7 | +5 V | microphone power, do not draw from it |
| 8 | **serial data** | the subject of this write-up |

The pinout comes from the manufacturer's manual for this radio and its larger
sibling. Measure it before wiring anything. RJ45 numbering diagrams are
unreliable, the two manuals disagree about pin 4, and pins 5 and 6 were never
put on a meter here. Pins 1 and 8 are the two to be confident about, and they are
the two this work needs. PTT stays on its own discrete line on pin 2, so a serial
client on pin 8 and a PTT interface on pin 2 never contend.

## The wire echoes everything

Every byte the host sends comes back on the same wire. Two transmitters share
one conductor, so the radio's receiver hears the host's transmission the way any
listener would, and the host's receiver hears its own. A client has to strip its
own transmission out of the receive stream before it can see a reply. CHIRP's
driver does this, and so does everything written here.

Both ends can also talk at once, and sometimes do. The radio sends a status frame
when something happens rather than when the line is free, so a frame can begin
arriving in the middle of a host transmission. The result is a frame with its
leading bytes destroyed and its tail intact. Under continuous polling this
affected about 2.6 per cent of exchanges, and every one recovered by discarding
the damaged frame and retrying.

To transmit, never drive pin 8 high. The radio's pull-up sets the idle state. Use
an open-drain stage, with the host pulling the line low for a zero and releasing
it for a one, which is how the hand microphone drives the same wire. For capture
alone none of that is needed: a resistor from pin 8 to a logic input and a common
ground watches the whole conversation and cannot affect the radio, because it
never transmits. A standard programming cable already handles the half-duplex
line, and is all the control path here needs; the open-drain stage matters only
for a home-built interface.

## Host to radio: a family of short commands

Each command the host sends is led by an ASCII byte and, for most, closed by a
`06` terminator. Five are enough to cover everything in this write-up:

| lead | ASCII | shape | purpose |
|---|---|---|---|
| `0x02` | | `02` | identify; returns model, band and version |
| `0x52` | `R` | `52 <addr16> <len>` | read a 16-byte codeplug block |
| `0x57` | `W` | `57 <addr16> <len> <data> <sum8> 06` | write a block |
| `0x44` | `D` | `44 <sub> <payload> 06` | set one live parameter (section 3) |
| `0x41` | `A` | `41 00 01 00 <keycode> 00 00` | inject one keypress |

`0x44` is the command that gives live control, and section 3 is about it alone.
The block read and write map and edit the codeplug; the keypress frame drives the
radio's own UI, including digit entry for a frequency. The checksum on a block
write is an 8-bit sum over the address, length and data.

A block read returns its data in a `W`-shaped reply, so the reply to
`52 19 00 10` is `57 19 00 10 <16 bytes> <sum8> 06`. That symmetry has a trap in
it: any stray `0x52` in a byte stream is read as the start of a three-byte
address-and-length, and any stray `E` can start `END` and reinitialise the radio.
A client must never put loose ASCII on the wire.

## Radio to host: the status frame

The radio sends one frame, and only when something happens. It is 14 bytes, fixed
length, with no length field because it never varies. Nothing is periodic. An idle
radio with a cable in the socket sent nothing for 57 seconds and would have
carried on that way. There is no keepalive and no handshake, so a passive listener
receives everything the radio says without transmitting a byte.

```
53 54 CA CB MN 00 04 04 SL 00 0f 00 AG 06
```

| byte | meaning |
|---|---|
| 0-1 | `53 54`, which is `ST` |
| 2 | carrier on the A slot |
| 3 | carrier on the B slot |
| 4 | monitor, or the speaker otherwise forced open |
| 6-7 | constant `04 04`; meaning unknown |
| 8 | the selected slot: `0` is A, `1` is B |
| 10 | microphone key backlight level |
| 12 | audio unmute gate; the OR of the two carrier bits (bytes 2 and 3) |
| 13 | `06` |

Bytes 5, 9 and 11 were zero in every frame captured. Byte 3 is the B slot's
carrier, not transmit. It read as a transmit flag until a signal was put on the
second slot and the wrong bit moved.

The frame does not carry frequency, channel, transmit state or signal strength.
Five preset changes on the front panel and a turn of the tuning knob produced no
traffic at all. The radio never announces where it is tuned, and its larger
sibling behaves the same way, so this reads as a design decision.

Signal strength is also missing, even though the radio has the number. The RF
processor sends RSSI to the LCD processor in byte 7 of its own status opcode, and
the LCD processor draws it as the front-panel bar graph. The value
crosses the internal link several times a second and is never placed in the frame
that leaves the radio. This is the ceiling on a keypad-style client: it can enter
a frequency but can never read one back from the volunteered status traffic, and cannot confirm that what it sent took
effect.

## The poll

Sending the key code for `R` produces a status frame and nothing else: no key
event, no change on the display, about 31 ms against a floor of 22.9 ms at this
baud. It is the only command that asks the radio how it is doing without changing
anything, and it is the one to build a client's state tracking around. It returns
carrier, monitor and selected slot on demand for the cost of eight bytes.

## Two rules for a parser

**Resync on the header, do not trust alignment.** The first frame after power-on
arrived as 13 bytes with the leading `53` missing, because the line was still
settling as the radio booted. A parser that assumes each frame starts where the
last ended stays one byte out for the rest of the session. Match `53 54`, count
14, check the trailing `06`.

**Expect collisions.** A status frame can land in the middle of a host
transmission. Validate every frame on header, length and trailing `06`, discard
anything that fails, resynchronise on the next header, and retry. Roughly one
exchange in forty needs this under continuous polling, and every one recovers.

Power-on emits two frames rather than one, byte 12 going `00` then `01` about two
thirds of a second later as the audio path comes up. `END` produces the same
pair, which is the clearest sign that `END` reinitialises the radio rather than
leaving a mode.
