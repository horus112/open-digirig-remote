# 1. Overview: two processors

This radio has two processors, referred to as "LCD" and "RF" (in the firmware).

The front panel is a **GD32F103CBT6** (LQFP48, Cortex-M3, 128 KB flash) running
the Micrium uC/OS-II kernel. It drives the display, reads the keypad, and owns
both of the radio's serial ports. The radio proper (meaning the synthesiser,
receiver, transmitter and signal metering) is a separate **GD32F130R8T6**
(LQFP64, Cortex-M3, 64 KB flash) running bare metal on the far side of an
internal serial link. The transceiver is an AT1846S. Both part numbers were read from 1080p teardown
stills and corroborated against the firmware image, not guessed.

Everything the host sends on pin 8 arrives at the front panel processor. The RF
processor holds none of the host-facing protocol. The command dispatcher, the
frame formats, the block reads and the factory-mode gate all live in the LCD
firmware and nowhere else.

Controlling this radio therefore means getting the front panel processor to act
for you, because nothing the host sends reaches the RF side directly.

```mermaid
graph LR
    HOST["host / PC"] -->|"RJ45 pin 8 · 9600 8N1 · half duplex"| U1
    subgraph LCD ["front panel CPU · GD32F103 · uC/OS-II"]
        U1["USART1"] --> DISP["command dispatcher"]
        DISP --> SRAM["live records 0x20000BB4 / 0x20000BD6<br/>settings 0x20000B80"]
        SRAM --> U3["USART3"]
    end
    U3 -->|"EE 01 … 45 01 FE"| RF
    subgraph RFC ["RF CPU · GD32F130 · bare metal"]
        RF["UART"] --> SYNTH["AT1846S · synthesiser · RSSI"]
        RF --> EE["codeplug EEPROM"]
    end
```

## The link between the processors

The processors talk in framed messages:

```
EE 01  <opcode> <payload ...>  <sum8>  45 01 FE
```

`06` acknowledges, `0A` rejects. The format is symmetric, with both ends sending
the same shape, and there are 36 opcodes from `0x89` to `0xAC`. The link's baud
rate was never measured, and nothing here needs it.

The opcode that matters is `0x89`. It carries a 32-byte channel record, and
sending it is what retunes the radio. When the front panel processor decides the
frequency has changed, for any reason, it pushes `0x89` across the link with the
new record and the RF processor acts on it.

The path for a frequency change is always the same: something writes the live
record in the front panel processor's SRAM, that record is pushed over the link,
and the radio retunes. It makes no difference whether the write came from a
keypress, a menu action, or the mic bus.

Codeplug reads and writes travel over the same link, so the non-volatile store
also sits on the RF side, in what appears to be an external 32 KB I2C EEPROM. This is why a block
read can be answered while the radio operates normally. It is a request to
another chip, not a mode the radio has to enter.

## Where the live state lives

The working state is in the front panel processor's SRAM, not in the codeplug.
The two live channel records sit at `0x20000BB4` (VFO A) and `0x20000BD6`
(VFO B), with the settings block at `0x20000B80`.

This explains something that looks contradictory from outside. Writing a new
frequency into the codeplug at `0x1900` succeeds, persists, and reads back
correctly, yet the radio stays on the old frequency until it restarts. The
codeplug write lands in the stored copy while the radio runs from the SRAM copy,
and nothing joins the two until initialisation reads the stored copy back.

The command that solves frequency control, in section 3, is the one that writes
the SRAM copy and pushes `0x89`. That is exactly what the front panel does when
you turn the knob.

## The firmware

The analysis used three firmware images, all published by the manufacturers on
their own download pages:

| image | file | version | bytes | SHA-256 |
|---|---|---|---|---|
| AT-778UV LCD CPU | `lcd.bin` | V1.14 | 112,368 | `cb5bda0e79df54cb82dcb7938e2679da1edd2e08cded8201328206fd43928146` |
| Retevis RT95 LCD CPU | `rt95-lcd.bin` | V1.41 | 105,628 | `50c00fc44b3122e54e9e6ea7273519df1b1d05f136d5313120e10d7eb5b03b84` |
| Retevis RT95 RF CPU | `rt95-main.bin` | V1.61 | 55,612 | `2f549fbbb14c69753180cbb95e2dda065708a5cfb27777fde9e0ce861c13c9fc` |

They were readable ARM Cortex-M code, with no encryption, compression or
obfuscation, which is what allowed the analysis that follows. The work below uses
the LCD image alone, since that is where the host protocol lives. The images are
not redistributed here, only the findings drawn from them. The hashes above
identify the exact images the analysis used, so anyone holding the same image can
confirm a byte-for-byte match.

The radio has two modes for updating its firmware, each entered by holding a key
combination at power-on. Both accept a new image, but there is no apparent
mechanism to read the existing firmware back from the device.
