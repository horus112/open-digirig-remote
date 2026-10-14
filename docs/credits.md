# Prior art and credits

This research stands on other people's work. The most important is named first.

## CHIRP

CHIRP comes first and by a distance. Its `anytone778uv` driver, by Joe Milbourn and
Jim Unroe, documents the programming protocol, the memory map, and the 32-byte
channel record format. That record format is what made the `D` command legible: the
firmware shows sub-command 0 writing four bytes at offset 0 and sub-command 8
writing two bits at offset 9, and without CHIRP's `MEM_FORMAT` those are addresses
with no meaning. With it they are the frequency and the transmit power, and nine of
the ten sub-commands were named by reading the handler against that struct.

The driver stops at `0x3290`, and its author's note on the one region beyond it
that answers reads "something that looks a bit like a bitfield, but I don't know
what it is yet." That honest boundary marker is where I knew to start looking. CHIRP
issue #6425 carries USB captures of the vendor software driving an RT95, and that is
where the status frame was first seen.

<https://chirpmyradio.com>

## The microphone bus on neighbouring radios

- **unsword01 / KZ4TG**, building on **Filip OK1GOD**, documented the AT-779UV mic
  bus. That is a different radio, with a different baud rate and pinout, so little
  transfers directly, but it gave the shape of the `41 … 06` key frame and the idea
  that these radios take ASCII.
- **The AnyTone AT-D578UV work by K0HAX and jrobertfisher** showed the AnyTone house
  style, the `41 … 06` keypress frame with `06` as the frame terminator, which holds on
  the 778 too. The frame layout is identical; the section below sets out where the
  two radios diverge.

## How the 778 compares to the D578

jrobertfisher's `hex_keys` sheet lets the comparison be exact. The two radios share
the keypress frame's field layout, `41 [PTT] [press/release] [hold] [key] 00 00`,
with byte 1 flagging PTT, byte 2 press versus release, byte 3 a long-press repeat,
and byte 4 the key code. The D578 adds a `06` terminator that the 778 does not use.
Two differences matter:

- **Key codes are ordinal on the D578 and ASCII on the 778.** The D578 sends `01`
  to `0a` for digits 0 to 9 and `1a` to `1d` for A to D; the 778 sends the ASCII
  values `30` to `39` and `41` to `44`. Entering 0 is `41 00 01 00 01 00 00 06` on
  the D578 and `41 00 01 00 30 00 00` on the 778.
- **Serial PTT (byte 1 = `01`) keys the D578 but not the 778.**
  `41 01 00 00 00 00 00 06` transmits on the D578; on the 778 the same frame steps a
  key and does not key TX, because the 778 keys on its discrete PTT pin and its
  serial PTT command (`0x59`) is gated.

The D578 project is keypress replay, with frequency, volume and squelch still marked
TBD. What the 778 adds over it, the ungated `D` parameter command, the `52`/`57`
codeplug access and the `ST` status frame, is in the rest of this write-up.

## The hardware: boards, pinout, teardown

- **CircuitChaos**, author of **OpenMicron** and of the one public teardown video,
  identified the two processors, the FM24C256 codeplug memory and the AT1846S
  transceiver, and reverse-engineered the programming protocol independently of
  CHIRP. The board and MCU identification in this write-up rests on those images.
  <https://github.com/CircuitChaos/OpenMicron>,
  <https://www.youtube.com/watch?v=16qosqZoKHA>
- **The FCC filing for FCC ID `T4K-778UV`** (internal photos, exhibit 3731627) is
  the public source for the board and hand-mic photographs.
  <https://fccid.io/T4K-778UV>
- **The manufacturer manual**, via **miklor.com**, is the source for the RJ45 mic
  pinout. <https://www.miklor.com/RT95/>
- **Miles Hilliard**'s passive audio-cable write-up is the only published claim
  about which pin carries speaker audio.
  <https://www.mileshilliard.com/posts/at778-audio-pc/>
- **The digirig community forum** carries pinout and PTT discussion for the
  AT-778UV and RT95. <https://forum.digirig.net/t/cable-for-anytone-at-778uv/190>

## Also

- **Hamlib**, for `d578.c` as a working template of an AnyTone backend.
  <https://github.com/Hamlib/Hamlib>
- **Colin G4EML's AT_Options**, prior art for the dealer-tool class on the DMR
  models.
- **HamRadioDX (VK7HH)** published a video in September 2026 showing carrier detect
  pulled off this radio's mic serial line with an Arduino, the only other public
  sign I found that anyone was looking at this line.
- **The manufacturers**, for publishing unencrypted firmware on their own download
  pages and leaving it there.
