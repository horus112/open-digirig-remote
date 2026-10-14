# 5. The gate

The dispatcher has 22 command arms, of which only five are referenced by CHIRP.

The dispatcher sits at `0x08014E04`. It matches on the first byte of the frame,
runs a compare tree, and jumps. Before it sees anything, the USART1 interrupt
handler has already fixed the frame length: it reads the first byte, picks a
length from a fixed table, and counts that many bytes in. So the first byte
chooses both the command and its length, and a byte not in the table resets the
counter.

## The command map

| byte | ASCII | length | what it does | gated |
|---|---|---|---|---|
| `0x02` | | 1 | identify | no |
| `0x41` | `A` | 7 | inject a keypad key | no |
| `0x44` | `D` | 7 | **set a live parameter** | **no** |
| `0x45` | `E` | 3 | reinitialise (`END`) | no |
| `0x46` | `F` | 7 | enter factory mode (`FALTORY`) | no |
| `0x50` | `P` | 7 | enter PC mode (`PROGRAM`) | no |
| `0x52` | `R` | 4 | block read | no |
| `0x57` | `W` | 22 | block write | no |
| `0x42` | `B` | 14 | 12-byte payload to the RF processor | yes |
| `0x43` | `C` | 34 | write the live record | yes |
| `0x47` | `G` | 3 | read calibration (31 sub-commands) | yes |
| `0x48` | `H` | 14 | as `B`, different RF opcode | yes |
| `0x4A` | `J` | 14 | as `B` | yes |
| `0x4B` | `K` | 14 | as `B` | yes |
| `0x54` | `T` | 5 | write and save calibration | yes |
| `0x59` | `Y` | 3 | serial PTT (inferred) | yes |
| `0x64` | `d` | 5 | write calibration, no save | yes |
| `0x82` | | 3 | read the live record | yes |
| `0xA4` | | variable | variable-length payload | yes |
| `0x01` | | 0x408 | firmware update bridge | mode 2 only |
| `0x18` | | 1 | firmware update bridge | mode 2 only |
| `0x5A` | `Z` | n/a | arm exists, unreachable | dead |

Eight commands are ungated. Eleven test a flag first. CHIRP's driver uses
`PROGRAM`, `0x02`, `R`, `W` and `END`, and its author's note on the one region he
could not place reads "something that looks a bit like a bitfield, but I don't
know what it is yet." There was nothing hidden to inherit; none of it is
documented in CHIRP or the OEM tool.

```mermaid
graph LR
    RX["frame arrives<br/>first byte sets length"] --> D{"dispatcher<br/>0x08014E04"}
    D --> U["ungated<br/>02 · A · D · E · F · P · R · W"]
    D --> G{"0x200002E1<br/>set by FALTORY?"}
    G -->|"no"| X["return, no reply"]
    G -->|"yes"| GA["B · C · G · H · J · K<br/>T · Y · d · 0x82 · 0xA4"]
    U --> ACK["06"]
    GA --> ACK
```

## The gate is one byte

Eleven arms begin by reading a byte at `0x200002E1` and returning early when it is
zero. Nothing is sent back, so to the host the command does not exist.

That byte is set when the radio enters factory mode, which the `FALTORY` command
triggers (seven bytes, ungated, spelled that way in the vendor's firmware). The
arms test `0x200002E1`; tying that byte to FALTORY's write is inferred from the
disassembly, not traced to a single instruction here. `FALTORY` sits in the string
table directly beside `PROGRAM`:

```
$ strings -n 4 rt95-lcd.bin | sed -n '875,880p'
PROGRAM
FALTORY
RT95-P
V100
NEWEROM
RT95-P
```

Factory mode is a one-way door (or at least, I didn't find a way to exit it).
The radio stops receiving, stops sending status frames,
and parks the display on a calibration screen. Neither `END` nor the power
button leaves it; only disconnecting DC power clears the flag. Do not send that
byte sequence.

The same string table holds `NEWEROM`, which reads as a codeplug-erase command.
The dispatcher has no reachable arm for it in this image, so it is dead code, but
treat the string as destructive and never send it.

So in normal operation the eleven gated arms never answer. They sit one byte away,
and nothing on the ungated surface can set that byte.

## What is behind it

Behind the gate, besides calibration, the disassembly shows:

- **An arm that reads as serial PTT** (`0x59`). The disassembly keys and unkeys the
  transmitter here, which is the one control the ungated surface lacks. It was
  never reachable and never keyed, so this reading is inferred.
- **A full read-back of the live channel record** (`0x82`), which is the read side
  the ungated surface almost entirely lacks.
- **A calibration read path** (`0x47`) with 31 sub-commands.
- **A relay to the RF processor.** `0x08015544` copies twelve payload bytes to
  `0x20000C6A` and forwards them as inter-CPU opcodes `0xA7` to `0xAA`. That is a
  route to the second processor directly, past the LCD firmware's own command set.

None of these was keyed, because reaching them means entering factory mode, and
factory mode is unusable.

## The hypothesis, and why it is future work

The gate is a single flag byte in SRAM. If that byte could be set without
`FALTORY`, or the test patched out, the eleven commands would answer in normal
operation without factory mode's cost. There are three routes, in order of risk:

1. **Characterise the arms statically.** No risk, and it may settle whether
   anything behind the gate is worth reaching. The `G`, `T` and `d` sub-command
   structs and the `0x82` and `0xA4` payloads can be read from the firmware
   without touching a radio. This comes first.
2. **Set the gate byte without FALTORY.** `0x200002E1` is in SRAM, and nothing on
   the ungated surface writes arbitrary SRAM, so this needs a route that does not
   currently exist. Worth checking whether any ungated arm writes near it.
3. **Patch the firmware.** Change the test and reflash. This would work and has no
   recovery path, because both bootloaders refuse reads, so a bad image cannot be
   rolled back. Not to be attempted on a radio anyone cares about.

This write-up stops at `D` because `D` was enough to control the radio. The gated
half is unexamined, one of its arms is the read-back the ungated surface lacks,
and behind it is a second processor whose command set is not characterised in any
source I found.
That is the next piece of work, and most of it is reading the firmware, not
flashing it.
