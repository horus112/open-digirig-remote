# 3. The control surface: command 0x44

Command `0x44` is not gated.

Eleven of the dispatcher's reachable commands read a flag byte at `0x200002E1`
and return early when it is zero. `0x44` never reads it. It takes its sub-command
and acts, in normal operating mode, with no PC mode and no handshake.

The two paths sit side by side in the firmware. `0x42` is gated, `0x44` is not:

```
; 0x42 'B' - gated
8015544:  ldr   r0, [pc, #456]      @ -> 0x200002E1
8015546:  ldrb  r0, [r0, #0]        ; the FALTORY flag
8015548:  cbnz  r0, 0x801554c
801554a:  b.n   0x801591e           ; zero -> return, no reply

; 0x44 'D' - ungated
8015114:  ldr   r0, [pc, #364]      @ -> 0x200011DC
8015116:  ldrb  r0, [r0, #1]        ; straight to the sub-command
8015118:  cmp   r0, #10             ; no flag test anywhere
```

One arm checks the flag and returns. The other never looks at it. The gate itself
is in section 5.

## The frame

Seven bytes, fixed length:

```
44 <sub> <d0> <d1> <d2> <d3> 06
```

The sub-command selects the parameter. The four data bytes mean whatever that
sub-command decides. The trailing `06` is positional rather than a delimiter: the
parser counts bytes and expects it in slot seven.

The first frame confirmed on the air was `44 00 44 60 06 25 06`, which retuned the
test radio to 446.00625 MHz (PMR446 channel 1), where it then received a live
transmission.

A representative exchange on the bus, showing the shared-wire echo and the
acknowledgement timing:

```json
{"type": "rx",   "hex": "535400000000040401000f000006", "t": 581.823142}
{"type": "tx",   "hex": "44004335000006",               "t": 600.679010}
{"type": "echo", "hex": "44004335000006",               "t": 600.681304}
{"type": "rx",   "hex": "06",                           "t": 600.803480}
```

`44 00 43 35 00 00 06` sets 433.500 MHz. The echo returns in 2.3 ms because the
wire is shared. The acknowledgement lands 124 ms later. The status frame above it
is unsolicited, sent on a carrier edge.

## What the frequency write does

Sub-command 0 is four byte copies:

```
801512a:  ldr   r0, [pc, #344]      @ -> 0x200011DC
801512c:  ldrb  r0, [r0, #2]        ; frame byte 2
801512e:  ldr   r1, [pc, #424]      @ -> 0x2000023C
8015130:  ldr   r1, [r1, #0]        ; -> the live record
8015132:  strb  r0, [r1, #0]        ; record byte 0
          ...
```

Frame bytes 2 to 5 go into record bytes 0 to 3, unrolled, no loop. The record is
the same 32-byte layout CHIRP documents for a memory channel. The frequency is BCD
at 10 Hz resolution, which is why 433.500 MHz travels as `43 35 00 00`.

## The ten sub-commands

Every one of these was keyed on hardware.

| sub | parameter | data |
|---|---|---|
| 0 | frequency | `bbcd[4]`, x10 Hz |
| 1 | offset | `bbcd[4]`, and forces a negative shift |
| 2 | bandwidth | 0 = 12.5 kHz, 1 = 20 kHz, 2 = 25 kHz |
| 3 | RX tone | 0 off, 1 CTCSS, 2 DCS |
| 4 | TX tone | as above |
| 5 | tone squelch | whole byte |
| 6 | squelch level | 0-9 |
| 7 | volume | 0-36, and 0 sets a mute bit |
| 8 | TX power | 0 Low, 1 Medium, 2 High |
| 9 | VOX | -P variants only |

The radio does not clamp these values: a squelch of `0xff` for a 0-9 field is
stored as `0xff`, so a driver must clamp before sending.

Sub-command 1 sets a repeater offset but cannot remove one. It forces the duplex
field to negative, and no sub-command writes that field with anything else, so
simplex and positive shift are out of reach from this bus.

## Two things that will bite you

**In memory mode, `0x44` writes the memory channel.** It retargets from the VFO
record to the channel record, writes the codeplug, changes nothing on the display,
and acknowledges as usual. A client retuning in this state walks through the
operator's stored channels and overwrites them one at a time, with no visible
symptom. I overwrote channel 45 this way, then did it twice more trying to restore
it. Read the selected slot first and refuse the write unless the radio is in VFO.
This applies to the record-writing sub-commands (0 to 5 and 8); squelch, volume and
VOX (6, 7, 9) write the settings block and are not at risk. Section 6 covers why
that guard narrows the problem without closing it.

**A short frame poisons the next one.** Send `44 08 02 06` and the parser waits for
three more bytes, which it takes from whatever the host sends next. It recovers
after an idle gap of under 30 seconds, but a client that sends a malformed frame
and retries at once will corrupt the retry too.

## A quirk found by reading, not testing

Every sub-command falls into a shared epilogue that pushes the record to the RF
processor. That epilogue skips the push when the first data byte is 6 or 7:

```
801551e:  ldrb  r0, [r0, #2]     ; the first DATA byte
8015520:  cmp   r0, #7
8015522:  beq.n 0x8015530        ; skip
8015528:  cmp   r0, #6
801552a:  beq.n 0x8015530        ; skip
801552c:  bl    0x80101c4        ; the push
```

The test is on the value, not the sub-command. Most parameters never reach it:
bandwidth, tone type and power only take 0 to 2, and a frequency with a top BCD
pair of 6 or 7 would sit around 60 to 80 MHz, which this radio does not cover.
Squelch and volume do take 6 and 7, but they push their own opcode and never
needed this one.

That leaves tone squelch, written as a whole byte. A value of 6 or 7 should
acknowledge, write the record, and never apply. I have not tested it. If you do,
I would like to know.

## What this adds up to

The `D` command sets ten parameters from one frame shape, ungated, acknowledged in
about 130 ms, which is most of a CAT control surface.

It is not complete. There is no PTT on this bus, because the radio keys on a
discrete pin, and reading a frequency back needs a different command. It is still
enough to tune the radio from software without touching it.

The ten sub-commands and their data formats came out of the firmware first and
were confirmed on the bench afterwards. Nine behaved exactly as the code said. The
tenth was VOX, which acknowledges and does nothing on a radio without it. The
apply quirk came from the firmware alone: probing would not have found it, because
it shows only on a value nobody would try, in the one parameter with no common CAT
equivalent.
