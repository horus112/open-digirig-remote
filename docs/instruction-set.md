# Instruction set reference

What to work from when writing a driver. All addresses are from the AnyTone
AT-778UV LCD image V1.14 (SHA-256 `cb5bda0e79df54cb…`), the image the disassembly
was read from. The Retevis RT95 V1.41 is a different build: its dispatcher is at
different addresses and is not mapped here.

## The dispatcher

`0x08014E04`, matching on the first byte. The interrupt handler at `0x08015B00`
fixes the frame length from that same byte before the dispatcher runs.

| byte | ASCII | length | arm | gated | function |
|---|---|---|---|---|---|
| `0x02` | | 1 | `0x080155DE` | no | identify |
| `0x41` | `A` | 7 | `0x080157E8` | no | inject keypad key |
| `0x44` | `D` | 7 | `0x08015114` | no | set live parameter |
| `0x45` | `E` | 3 | `0x080157C2` | no | reinitialise (`END`) |
| `0x46` | `F` | 7 | `0x08014F58` | no | enter factory mode (`FALTORY`) |
| `0x50` | `P` | 7 | `0x08014E9A` | no | enter PC mode (`PROGRAM`) |
| `0x52` | `R` | 4 | `0x08015614` | no | block read |
| `0x57` | `W` | 22 | `0x080156CC` | no | block write |
| `0x42` | `B` | 14 | `0x08015544` | yes | 12-byte payload, RF opcode `0xA7` |
| `0x43` | `C` | 34 | `0x08015048` | yes | write live record |
| `0x47` | `G` | 3 | `0x0801476E` | yes | read calibration, 31 sub-commands |
| `0x48` | `H` | 14 | `0x08015544` | yes | as `B`, RF opcode `0xA8` |
| `0x4A` | `J` | 14 | `0x08015544` | yes | as `B`, RF opcode `0xA9` |
| `0x4B` | `K` | 14 | `0x08015544` | yes | as `B`, RF opcode `0xAA` |
| `0x54` | `T` | 5 | `0x08014AEE` | yes | write and save calibration |
| `0x59` | `Y` | 3 | `0x08015004` | yes | reads as serial PTT (inferred, never keyed) |
| `0x64` | `d` | 5 | `0x08014906` | yes | write calibration, no save |
| `0x82` | | 3 | `0x080150A0` | yes | read live record |
| `0xA4` | | variable | `0x080155A6` | yes | variable-length payload |
| `0x01` | | 0x408 | | mode 2 | firmware update bridge |
| `0x18` | | 1 | | mode 2 | firmware update bridge |
| `0x5A` | `Z` | | `0x08014F6A` | dead | arm exists; the ISR rejects the byte |

**Length** is the on-wire frame length in bytes, fixed per command from the
firmware's length table. It includes the trailing `06` where the command carries
one: `D` (7) and `W` (22) each end in `06`, while `A`, `R` and the word commands do
not. For the exact bytes of each command, see the Frame formats section below.

The gate is a single byte at `0x200002E1`. Entering factory mode sets it, `FALTORY`
is what enters factory mode, and only removing DC power clears it. Tying the byte
to FALTORY's write is inferred from the disassembly.

## The D sub-commands

Frame `44 <sub> <d0> <d1> <d2> <d3> 06`. Jump table at `0x08015120`, ten entries,
`05 40 6e 99 ec eb ea e9 e8 b1`, target = `0x08015120 + 2 x byte`. Entries 4 to 9
resolve to one-instruction branches, not to handlers.

`rec` is the live record at `*(0x2000023C)`, 32 bytes, CHIRP's `MEM_FORMAT`
layout. `v` is `d0`.

| sub | handler | writes |
|---|---|---|
| 0 | `0x0801512A` | `rec[0..3] = d0..d3`, frequency, BCD, x10 Hz |
| 1 | `0x080151A0` | `rec[4..7] = d0..d3`, offset; forces `rec[9]` bits 1-0 = 2 |
| 2 | `0x080151FC` | `rec[0x0A]` bits 3-2 = `v`, bandwidth |
| 3 | `0x08015252` | `rec[0x0B]` bits 3-2 = `v`, RX tone type; `v==1` also `rec[0x0C] = d1`, `rec[0x14] = 1`; `v==2` also `rec[0x0E]` u16 = `((d1&1)<<9) \| ((d3&1)<<8) \| d2`, `rec[0x14] = 1`; else `rec[0x14] = 0` |
| 4 | `0x0801538A` | `rec[0x0B]` bits 1-0 = `v`, TX tone; `rec[0x0D]` / `rec[0x10]` u16 built as above |
| 5 | `0x08015440` | `rec[0x14] = v`, whole byte, tone squelch |
| 6 | `0x0801544C` | settings`[4]` = `v` (codeplug `0x3204`), squelch level; pushes RF `0x8D` |
| 7 | `0x0801545C` | settings`[6]` = `v` (codeplug `0x3206`), volume, `0` sets mute; pushes RF `0x8D` |
| 8 | `0x080154BA` | `rec[9]` bits 3-2 = `v`, TX power |
| 9 | `0x080154F0` | settings`[0x1C]`/`[0x1D]`, level = `v-1`, VOX; pushes RF `0x8D` |
| >=10 | `0x0801519E` | no effect |

All arms converge on `0x0801551A`, which calls the apply at `0x080101C4`, RF
opcode `0x89`, the record, **unless `d0` is 6 or 7**, in which case it is skipped.
The test is on the data byte, not the sub-command index.

The 32-byte record: frequency `bbcd[4]` at 0, offset `bbcd[4]` at 4, the flag bytes
from 9 to `0x14` (the table above gives the bits), a 5-byte name at `0x19`, and a
custom-CTCSS `u16`. The full bitfield layout is CHIRP's `MEM_FORMAT`, which the
getters need as a companion.

## Gated commands, as far as read

These eleven arms exist in the dispatcher but return nothing until the factory-mode
flag at `0x200002E1` is set (section 5), so none was ever keyed. The table records
what each arm reads as in the disassembly and leaves the payload breakdown for
later. It maps what is there; it does not decode how to drive it. The payload breakdown
will land here once the arms are characterised statically.

| byte | ASCII | handler | reads as | payload |
|---|---|---|---|---|
| `0x42` | `B` | `0x08015544` | 12 bytes to the RF processor, opcode `0xA7` | not decoded |
| `0x43` | `C` | `0x08015048` | write the live channel record | not decoded |
| `0x47` | `G` | `0x0801476E` | read calibration, 31 sub-commands | sub-commands not decoded |
| `0x48` | `H` | `0x08015544` | as `B`, RF opcode `0xA8` | not decoded |
| `0x4A` | `J` | `0x08015544` | as `B`, RF opcode `0xA9` | not decoded |
| `0x4B` | `K` | `0x08015544` | as `B`, RF opcode `0xAA` | not decoded |
| `0x54` | `T` | `0x08014AEE` | write and save calibration | not decoded |
| `0x59` | `Y` | `0x08015004` | serial PTT (inferred) | not decoded |
| `0x64` | `d` | `0x08014906` | write calibration, no save | not decoded |
| `0x82` | | `0x080150A0` | read the whole live record in one frame | response format not decoded |
| `0xA4` | | `0x080155A6` | variable-length payload | not decoded |

The `B`/`H`/`J`/`K` relay is the one route to the RF processor directly:
`0x08015544` copies twelve payload bytes to `0x20000C6A` and forwards them over the
inter-CPU link as opcodes `0xA7` to `0xAA`. `G`, `T` and `d` index a calibration
struct, and `0x82` returns the live record, which would make a cleaner
frequency read-back than the block read. Decoding these from the firmware, without a
radio, is the first future-work step (section 5).

## Frame formats

**Status, radio to host**, 14 bytes, event-driven:

```
53 54 CA CB MN 00 04 04 SL 00 0f 00 AG 06
      |  |  |           |           |
      |  |  |           |           byte 12  audio unmute gate, the OR of the carrier bits (bytes 2 and 3)
      |  |  |           byte 8      selected slot, 0 = A, 1 = B
      |  |  byte 4      monitor
      |  byte 3         carrier, B slot
      byte 2            carrier, A slot
```

**Keypress, host to radio**, 7 bytes. The frame fires at byte 7; an eighth byte is
parsed as a new frame.

```
41 00 01 00 <key> 00 00
```

Byte 2 is `01` for a press and `00` for a release, byte 3 is `01` for a held
auto-repeat, and byte 4 is the key code. Send press-only: the radio counts a
release frame as a second press. The live codes are the ten digits plus nine
entries, and any code not listed repeats the previous key rather than acting.

| key | code | press frame | function |
|---|---|---|---|
| `0`-`9` | `30`-`39` | `41 00 01 00 3X 00 00` | digit entry in VFO, channel step in memory |
| PA | `41` (`A`) | `41 00 01 00 41 00 00` | programmable key, binding at `0x3214` |
| PB | `42` (`B`) | `41 00 01 00 42 00 00` | programmable key, binding at `0x3215` |
| PC | `43` (`C`) | `41 00 01 00 43 00 00` | programmable key, binding at `0x3216` |
| PD | `44` (`D`) | `41 00 01 00 44 00 00` | programmable key, binding at `0x3217` |
| `*` | `2a` | `41 00 01 00 2a 00 00` | no effect on the operating screen |
| `#` | `23` | `41 00 01 00 23 00 00` | no effect on the operating screen |
| A/B | `2f` (`/`) | `41 00 01 00 2f 00 00` | toggle the selected VFO |
| poll | `52` (`R`) | `41 00 01 00 52 00 00` | draws an `ST` frame, posts no key event |
| `O` | `4f` | `41 00 01 00 4f 00 00` | acts only when the UI is in state `0x11` |

There is no VFO/MEM key code; VFO/MEM is a function a P-key can be bound to at
`0x3214`-`0x3217`.

**Parameter set, host to radio**, 7 bytes, acknowledged with `06`:

```
44 <sub> <d0> <d1> <d2> <d3> 06
```

**Block read, host to radio**, 4 bytes. Length must be `0x10`:

```
52 <addr_hi> <addr_lo> 10
```

Reply, 22 bytes:

```
57 <addr_hi> <addr_lo> 10 <16 data bytes> <sum8> 06
```

**Block write, host to radio**, 22 bytes, same shape as the read reply,
acknowledged with `06`.

Checksum is an 8-bit sum over the address, length and data, excluding the leading
command byte.

**Acknowledgement.** A write or set replies `06` on success and `0x0A` (NAK) on
rejection. A malformed or short frame draws no reply at all, so a client tells a
reject (`0x0A`) from a timeout (silence).

**Identify reply.** The identify (`02`) reply is `'I' (0x49) + model[7] + band[1] +
version[6] + 06`. The band byte selects the tuning range: `00` = 144-148 /
430-440 MHz, `01` = 136-174 / 400-490, `02` = 144-146 / 430-440.

## CTCSS codes

Written as a radio-specific index, not a frequency and not the standard-list index.
Index 0 is 62.5 Hz, which is not in the standard CTCSS list, so the radio's indices
1 to 50 are the standard tones 67.0 to 254.1 shifted up by one. A driver that
reuses a standard CTCSS list index is off by one across the whole range, so ship a
private table. Index `0x33` selects the custom-CTCSS `u16` in the record. Index into
`rec[0x0C]` for receive and `rec[0x0D]` for transmit.

```
 0 =  62.5    1 =  67.0    2 =  69.3    3 =  71.9    4 =  74.4    5 =  77.0
 6 =  79.7    7 =  82.5    8 =  85.4    9 =  88.5   10 =  91.5   11 =  94.8
12 =  97.4   13 = 100.0   14 = 103.5   15 = 107.2   16 = 110.9   17 = 114.8
18 = 118.8   19 = 123.0   20 = 127.3   21 = 131.8   22 = 136.5   23 = 141.3
24 = 146.2   25 = 151.4   26 = 156.7   27 = 159.8   28 = 162.2   29 = 165.5
30 = 167.9   31 = 171.3   32 = 173.8   33 = 177.3   34 = 179.9   35 = 183.5
36 = 186.2   37 = 189.9   38 = 192.8   39 = 196.6   40 = 199.5   41 = 203.5
42 = 206.5   43 = 210.7   44 = 218.1   45 = 225.7   46 = 229.1   47 = 233.6
48 = 241.8   49 = 250.3   50 = 254.1
```

## DCS codes

For DCS (sub 3 or 4 with `v == 2`), the stored `u16` is
`((d1 & 1) << 9) | ((d3 & 1) << 8) | d2`: bit 9 (`d1` bit 0) is the polarity
(`0` normal, `1` inverted), and bits 0 to 8 are the DCS code, with `d2` the low byte
and `d3` bit 0 the high bit. The nine code bits carry the DCS number itself, with
the three printed digits (`023` to `754`) read as octal, which is the usual DCS
convention.

## Codeplug addresses

16-bit addresses. Bit 15 is ignored, so `0x0000`-`0x7FFF` is the whole space and
everything above `0x8000` is a mirror.

| address | contents |
|---|---|
| `0x0000`-`0x18FF` | 200 channel records, 32 bytes each |
| `0x1900`-`0x191F` | stored VFO A record |
| `0x1920`-`0x193F` | stored VFO B record |
| `0x3204` | squelch level |
| `0x3206` | volume |
| `0x3214`-`0x3217` | PA to PD key assignments |
| `0x3260` | memory channel number, slot A, zero-based |
| `0x3261` | bit 0: slot A mode. **1 = VFO, 0 = memory** |
| `0x3267` | memory channel number, slot B |
| `0x3268` | bit 0: slot B mode; bit 2: scan active |
| `0x3B00` | board version string |
| `0x3B30` | manufacture date, ASCII |
| `0x3CC0`-`0x3FFF` | **calibration tables. Do not write. Back these up.** |

The live copies are in the LCD processor's SRAM, not here: records at `0x20000BB4`
and `0x20000BD6`, settings at `0x20000B80`. Writing the codeplug does not change
what the radio is doing until it reinitialises.

**Reading frequency back in memory mode.** `0x1900`/`0x1920` are the VFO copies. In
memory mode the radio runs from the selected channel record, not the VFO, so a
`get_freq` that reads `0x1900` unconditionally returns the wrong value. Resolve the
mode first (`0x3261`/`0x3268` bit 0); in memory mode read the channel record at
`number x 32`, with the number from `0x3260`/`0x3267`.
