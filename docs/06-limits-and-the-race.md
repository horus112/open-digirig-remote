# 6. Limits, and the memory-mode race

The `D` command set does frequency, offset, bandwidth, both tones, tone squelch,
squelch, volume and power, in normal operating mode, with no gate and no
reinitialisation. That is enough to tune the radio from software, which was the
goal. The obvious use is digital modes: Winlink and VARA FM, packet and APRS with
Direwolf, anything in WSJT-X. These set a frequency from software and most want to
confirm it afterwards, which is the gap between the keypad and `D`. With a
Raspberry Pi and a cable, a radio that has no other remote interface becomes a
tunable one, which is useful for Doppler tracking on FM satellites.

I had a go at writing a Hamlib backend against this command set. Most of it
worked: `set_freq`/`get_freq`, `set_vfo`/`get_vfo`, `get_dcd` from the carrier
bit, `set_mode`/`get_mode` across the three FM bandwidths, AF, squelch and
RF-power levels, mute, CTCSS and DCS both ways, and repeater offset, across two
models (the AT-778UV against hardware, the RT95 from its firmware). I set that first attempt aside, partly because the code was not up to standard and
partly because of the memory-mode race below, which I do not believe can ever be
fully closed.

## What is not exposed

Three things are absent. In each case the firmware confirms there is no command
for it on the ungated surface.

**PTT is not on this bus.** The disassembly reads a gated arm (`0x59`) as serial
PTT, but reaching it means the factory mode that stops the radio receiving until
its power is pulled, so it is never usable. The socket carries PTT on a discrete
pin instead, which keeps a serial device on pin 8 and a PTT interface on pin 2
from contending.

**Signal strength never reaches the bus.** The RF processor has the number and
never forwards it to the microphone bus (section 2).

**Transmit state cannot be read back.** No bit in the status frame reports
transmit. The one that looked like it is the second slot's carrier detect.

## The memory-mode race

This is the catch any backend built here has to live with.

`D` writes whichever record is selected. In VFO mode that is the live VFO. In
memory mode it is the stored channel, and the write is persistent, acknowledges
normally, and changes nothing on the display. The running radio keeps using its
untouched RAM copy, so nothing looks wrong. A `set_freq` loop in memory mode walks
through the operator's stored channels and overwrites them one at a time, in
silence. This is measured, not theoretical: on channel 45, `44 00 14 55 00 00 06`
acknowledged in 128 ms and rewrote the stored channel from 155.625 to 145.500,
with VFO A untouched and the screen unchanged.

The backend guards against it. Before every record write it reads the selected
slot and its mode, and refuses with `-RIG_ERJCTED` unless the radio is in VFO. The
mode is never cached, because the front panel can change it at any moment without
telling the host.

The guard shrinks the window but cannot remove it. The mode is read, then the
write is sent, and the operator can turn the front-panel VFO/MEM key in the gap
between the two. Tightening the host-side code brought that gap down to about
1.2 ms, and the real window is wider once the write frame's own transit is counted,
but either way it is not zero. The radio offers the host no way to lock the mode,
and no way to address the VFO record specifically, so the window cannot be removed
from this side.

The obvious mitigations soften it but do not remove it. Reading the record back
after the write detects a mis-landed write, but only after the channel has already
been overwritten, so the detection comes too late to prevent the damage.
Snapshotting the target channel and writing it back with an addressed `0x57` block
write would repair it, and that write carries an address, so it is not itself
subject to the race. The residual is then a rare, single-channel corruption that
the backend repairs itself, firing only when the operator hits the window, with a
gap in which a crash or power loss between the bad write and the repair leaves the
channel wrong. The sibling D578 backend ships a "VFO required, refuse otherwise"
guard, an accepted pattern, but its wrong-mode failure is understood to be benign,
the set ignored. This one would corrupt the operator's memory and then repair it,
which is a different thing to ask them to trust.

A fully drop-in backend, the kind an operator trusts to set a frequency with no
thought, should not carry a standing chance of corrupting their memories under a
race it cannot prevent. But the race only fires if the operator switches between VFO
and memory mode while the software is driving the radio. A backend that asks the
operator to stay hands off, to leave the radio in VFO and not touch the front-panel
mode while it is in use, avoids the race in practice. That is a real condition to
impose rather than a transparent drop-in, but with it a service the digital-modes
software can talk to is buildable from this, most likely from the Python library
here, and it is something I may put together.

## Open threads

Two would yield more, and neither is being worked on.

**The eleven gated commands.** `G` carries 31 sub-commands, `T` and `d` write
calibration, and `0x82` returns the whole live record in one frame, which would
make a better `get_freq` than the block read the backend uses. All are unreachable in normal
operation because of one byte in SRAM (section 5).

**Direct control of the RF processor.** Behind the gate is a relay that hands a
payload across the internal link to the second processor's own 36-opcode set,
almost none of it characterised from the host side. Reaching it in normal
operation would mean patching firmware on a radio that cannot read its own
firmware back, which is why it has not been done.

## Where this stopped

The `D` command set was enough to drive the radio from software without touching
it. Stopping there was a choice. There is more behind the gate, and the open
question is whether reaching it is worth owning
a radio that has to be unplugged to recover.
