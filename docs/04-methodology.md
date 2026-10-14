# 4. Methodology

Two kinds of work produced everything above: watching the bus, and reading the
firmware. This section is how both were done.

## The harness

Everything here is tool output, so the tools come first. Two of them do the
work on the wire:

| tool | what it does |
|---|---|
| `miclog.py` | passive logger. Listens, never transmits. |
| `micprobe.py` | interactive prober. Sends frames, strips echo, refuses the dangerous ones. |

Start with the passive one. A resistor and a ground connection are enough to watch
a whole conversation between a hand microphone and a radio, with no way to affect
either. Several of the useful findings came from listening to a radio with nothing
attached, including the fact that it stays silent for 57 seconds at a stretch,
which only shows up when you are not transmitting.

Each capture is JSON lines, one event per line, with a monotonic timestamp:

```json
{"type": "rx",   "hex": "535400000000040401000f000006", "t": 581.823142}
{"type": "tx",   "hex": "44004335000006",               "t": 600.679010}
{"type": "echo", "hex": "44004335000006",               "t": 600.681304}
{"type": "rx",   "hex": "06",                           "t": 600.803480}
```

A command going out, the same bytes returning as echo 2.3 ms later, and the
radio's acknowledgement 124 ms after that. JSON lines rather than a flat log,
because the questions that mattered were queries: how long after the last
transmission did that frame arrive, and how often does an exchange go wrong.
Seventy-five sessions in this format are what the rest rests on.

### Design decisions

**Echo has to come off first.** The wire reflects everything, so a naive reader
sees its own transmission as a reply. The prober keeps a queue of the bytes it
expects back and pops them as they return. The subtlety is that status frames do
not wait their turn: one can arrive partway through an echo. So the prober scans
the raw stream for `53 54 … 06` before any echo bookkeeping and lifts status
frames out wherever they appear. The echo accounting stays correct, and
unsolicited frames are never lost inside it.

**Some commands must be hard to send by accident.** Three are behind flags:

- `PROGRAM` and `FALTORY` need `--allow-program`. `FALTORY` puts the radio into
  factory mode (section 5), which only a power disconnection undoes.
- `0x57` block writes need `--allow-write`, because they land in non-volatile
  storage.
- `0x42` and `0x4A` need `--allow-align`. In factory mode these push twelve bytes
  to the RF processor as alignment parameters, and a wrong value de-tunes the
  radio.

The guards refuse by default and print what they refused. A tool that asks for
confirmation gets confirmed reflexively, so the safe default is to do nothing and
say what was skipped.

One warning for anyone running this on their own radio: read your calibration data
out and keep it first. It lives above the region CHIRP touches, so a CHIRP backup
does not contain it, it is specific to your individual radio, and there is no
recovering it. Reading it takes a few seconds.

## Decompiling the firmware

The AT-778UV V1.14 LCD image is about 112 kB of ARM Thumb, with no symbols or
relocations and only the reset vector as an entry point. Decompiling it took
purpose-written Python, specific to this binary and built from the raw bytes up,
because a stock disassembler was not enough here.

This is the jump table that selects between the ten `D` sub-commands, as a stock
disassembler renders it:

```
8015120:  4005        ands  r5, r0
8015122:  996e        ldr   r1, [sp, #440]
8015124:  ebec e9ea   <UNDEFINED> instruction: 0xebece9ea
```

None of that is code. It is ten bytes of `tbb` offsets, a compact jump table the
instruction two lines above indexes into, and a linear disassembler decodes the
data as instructions and produces plausible nonsense. Everything in section 3
about the ten sub-commands sits behind reading those ten bytes correctly. Read
them wrong and the `D` command appears to have one arm, not ten.

The same table has a second trap. Entries four to nine do not point at handlers,
they point at one-instruction branches that point at handlers, because a `tbb`
offset is a single byte and reaches only 510 bytes forward, so the compiler
bridges anything further. Following the bridge is the difference between the real
handler addresses and six wrong ones.

The other step that mattered was telling the microphone bus apart from the internal
link by their peripheral addresses. `0x40013800` is USART1 and `0x40004800` is
USART3 on this family, and that distinction is what established that the LCD
processor owns the whole host protocol.

The result is annotated against addresses throughout, so every claim names the
instruction it came from. The dispatcher map in section 5, the gate flag at
`0x200002E1`, and the `D` command breakdown in section 3 all come out of it, each
tied to the instruction that produced it.
