# at778 test Harness

The tools used to drive and observe the mic bus on RJ45 pin 8.
No dependencies beyond `pyserial`.

| file | what it does |
|---|---|
| `miclog.py` | passive logger. Listens, never transmits. Writes a timestamped JSONL and lets you type notes that land inline, so bytes can be matched to what you were doing to the radio. |
| `micprobe.py` | interactive prober. Sends frames, strips the wire's echo, lifts status frames out of the stream, and keeps the dangerous commands behind flags. |

## Start passive

A resistor from pin 8 to a logic input and a common ground is enough to watch a
whole conversation, and it cannot affect the radio because it never transmits.

```
python3 miclog.py /dev/cu.usbserial-XXXX --baud 9600
```

Each line is one event with a monotonic timestamp:

```json
{"type": "rx", "hex": "535400000000040401000f000006", "t": 581.823142}
{"type": "tx", "hex": "44004335000006",               "t": 600.679010}
```

## Probing

```
python3 micprobe.py /dev/cu.usbserial-XXXX --baud 9600
```

The guards refuse the dangerous commands unless asked:

- `--allow-write` for `0x57` block writes, which land in non-volatile storage.
  Writes to the calibration region are refused outright, and this flag does not
  override that.
- `--allow-program` for `PROGRAM` and `FALTORY`. Factory mode is a one-way door,
  cleared only by removing DC power.
- `--allow-align` for the twelve-byte pushes to the RF processor, where a wrong
  value de-tunes the radio.

Read your calibration tables out and keep them before probing. They live above the
region CHIRP touches, they are specific to your individual radio, and there is no
recovering them.

See `../docs/04-methodology.md` for how these were used, and
`../docs/02-frame-structure.md` for the wire.
