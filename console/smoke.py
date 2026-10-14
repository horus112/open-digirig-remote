#!/usr/bin/env python3
"""Drive at778/radio.py against the Hamlib simulator, or a real radio on a given port."""

import contextlib
import errno
import http.client
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from at778 import channels as c
from at778 import radio as r
from at778 import server as v

HERE = os.path.dirname(os.path.abspath(__file__))
SIM = os.environ.get("AT778_SIM") or os.path.normpath(
    os.path.join(HERE, "..", "..", "Hamlib", "simulators", "simat778uv"))

BENCH_BITMAP = bytes.fromhex("ff" * 9 + "3f") + bytes(r.BITMAP - 10)
IDENT = {"model": "AT778UV", "version": "V200"}

passed = 0
failed = 0


def eq(got, want):
    if got != want:
        raise AssertionError(f"got {got!r}, want {want!r}")
    return repr(got)


def raises(exc, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc as caught:
        return type(caught).__name__
    raise AssertionError(f"expected {exc.__name__}, nothing raised")


def check(name, fn):
    global passed, failed
    try:
        detail = fn()
    except Exception as exc:
        failed += 1
        print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
    else:
        passed += 1
        print(f"PASS  {name}" + (f"  [{detail}]" if detail else ""))


def skip(name, why):
    print(f"SKIP  {name}: {why}")


@contextlib.contextmanager
def simulator(*args):
    """Run the Hamlib simulator and yield the pty it created."""
    if not os.path.exists(SIM):
        raise RuntimeError(f"no simulator at {SIM}; build it or set AT778_SIM")
    log = tempfile.NamedTemporaryFile(prefix="simat778uv-", suffix=".log", delete=False)
    port = tempfile.mkdtemp(prefix="at778-smoke-") + "/pty"
    proc = subprocess.Popen([SIM, port, *args], stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            match = re.search(r"name=(\S+)", open(log.name).read())
            if match:
                break
            time.sleep(0.05)
        else:
            proc.kill()
            raise RuntimeError(f"simulator did not report a pty; see {log.name}")
        yield match.group(1)
        if proc.poll() is not None:
            raise RuntimeError(f"simulator exited during the run; see {log.name}")
    finally:
        proc.kill()
        proc.wait()
        time.sleep(0.3)


def restore_tone(rig, rx):
    mode = rig.get_tone_mode(rx=rx)
    if mode == "ctcss":
        tone = rig.get_ctcss(rx=rx)
        return lambda: rig.set_ctcss(tone, rx=rx)
    if mode == "dcs":
        dcs = rig.get_dcs(rx=rx)
        return lambda: rig.set_dcs(dcs["code"], rx=rx, invert=dcs["invert"])
    return lambda: rig.set_tone_off(rx=rx)


def codec_checks():
    print("-- codecs")
    check("bcd encode", lambda: eq(r.freq_to_bcd(446006250).hex(), "44600625"))
    check("bcd decode", lambda: eq(r.bcd_to_freq(bytes.fromhex("14550000")), 145500000))
    check("bcd rejects 1 GHz", lambda: raises(ValueError, r.freq_to_bcd, 1000000000))
    check("bcd rejects a garbage record",
          lambda: raises(r.ProtocolError, r.bcd_to_freq, b"\xff\xff\xff\xff"))
    check("unprogrammed record reads as no frequency",
          lambda: eq(r.record_freq(b"\xff" * 32, r.REC_FREQ), None))
    check("ctcss 100.0 Hz is code 0x0d", lambda: eq(r.ctcss_to_code(1000), 0x0D))
    check("ctcss 62.5 Hz is code 0x00", lambda: eq(r.ctcss_to_code(625), 0x00))
    check("ctcss rejects a tone off the map",
          lambda: raises(ValueError, r.ctcss_to_code, 1234))
    check("dcs 023 packs octal to 0x13", lambda: eq(r.dcs_to_wire(23), 0x13))
    check("dcs 754 round trips",
          lambda: eq(r.dcs_from_wire(r.dcs_to_wire(754)), 754))
    check("dcs rejects a non-octal digit", lambda: raises(ValueError, r.dcs_to_wire, 89))
    check("dcs rejects a negative code", lambda: raises(ValueError, r.dcs_to_wire, -1))
    check("band limits reject 0 Hz", lambda: raises(ValueError, r.check_band, 0, 1))
    check("band limits accept 145.5 MHz", lambda: r.check_band(145500000, 1) or "ok")
    check("an unknown band byte falls back to the widest limits",
          lambda: r.check_band(145500000, 9) or "145.5 MHz accepted")
    check("a known mic key code gets its label",
          lambda: eq([k["label"] for k in r.decode_keys(bytes(4) + b"\x02\x04\x0d\x08")],
                     ["V/M", "VOL", "MON", "SCN"]))
    check("an unknown mic key code shows the raw byte",
          lambda: eq(r.decode_keys(bytes(4) + b"\xee\x02\x02\x02")[0]["label"], "0xee"))
    check("slot B scan bit reads as scanning, with the position",
          lambda: eq(scan_fields(slot_b=True, bits=0x05),
                     (True, 67)))
    check("the same bit on slot A stays unknown",
          lambda: eq(scan_fields(slot_b=False, bits=0x05), (None, None)))
    check("the channel bitmap is read LSB-first", bitmap_boundary)
    check("a bitmap bit outside the programmed run is clear",
          lambda: eq([r.channel_bit(BENCH_BITMAP, n) for n in (1, 72, 78, 79, 200)],
                     [True, True, True, False, False]))
    check("the other slot's mode and channel come off the same block",
          lambda: eq(other_slot(), ({"slot": "B", "vfo": False, "channel": 67},
                                    {"slot": "A", "vfo": True, "channel": None})))
    check("a channel name loses its padding",
          lambda: eq(r.record_name(bench_record()), "GB3BC"))
    check("a blank name reads as None, not an empty string",
          lambda: eq((r.record_name(blank_record()), r.record_name(b"\xff" * 32)),
                     (None, None)))
    check("duplex direction decodes from record byte 9",
          lambda: eq([r.record_duplex(bytes([0] * 9 + [code] + [0] * 22))
                      for code in (0, 1, 2, 3)],
                     ["simplex", "+", "-", "split"]))
    check("tone squelch is bit 0 of record byte 20",
          lambda: eq((r.record_tone_squelch(bench_record()),
                      r.record_tone_squelch(blank_record())), (True, False)))
    check("frequency step decodes from the low nibble of 0x3201",
          lambda: eq([r.settings_step(bytes([0, code] + [0] * 14))
                      for code in (0, 4, 8, 15)],
                     [(0, 2500), (4, 12500), (8, 50000), (15, None)]))
    check("a port held by another process is named as such", port_errors)


def bitmap_boundary():
    got = r.bitmap_channels(BENCH_BITMAP)
    return eq((len(got), got[-6:]), (78, [73, 74, 75, 76, 77, 78]))


def other_slot():
    settings = bytes([0] * r.SET_MAIN + [1] + [0] * 4)
    live = bytearray(r.BLOCK)
    live[r.LIVE_MODE_A], live[r.LIVE_MODE_B] = 0x01, 0x00
    live[r.LIVE_CHAN_B] = 66
    state = r.decode_live(settings, bytes(live))
    return {k: state[k] for k in ("slot", "vfo", "channel")}, state["other"]


def port_errors():
    taken = r.port_error("/dev/ttyUSB0", OSError(errno.EBUSY, "Resource busy"))
    locked = r.port_error("/dev/ttyUSB0", OSError("could not exclusively lock port"))
    gone = r.port_error("/dev/ttyUSB0", OSError(errno.ENOENT, "No such file"))
    return eq(("already open in another process" in taken,
               "already open in another process" in locked,
               "does not exist" in gone, "Errno" in taken),
              (True, True, True, False))


def bench_record(hz=145750000, name=b"GB3BC"):
    rec = bytearray(r.RECORD)
    rec[r.REC_FREQ:r.REC_FREQ + 4] = r.freq_to_bcd(hz)
    rec[r.REC_OFFSET:r.REC_OFFSET + 4] = r.freq_to_bcd(600000)
    rec[r.REC_DUPLEX] = 2 << 2 | r.DUPLEX_NEG
    rec[r.REC_TONE_MODE] = 1 << 2 | 1
    rec[r.REC_RX_CTCSS] = rec[r.REC_TX_CTCSS] = 0x0D
    rec[r.REC_TONE_SQUELCH] = 1
    rec[r.REC_NAME:r.REC_NAME + len(name)] = name
    return bytes(rec)


def blank_record(hz=145500000):
    rec = bytearray(r.RECORD)
    rec[r.REC_FREQ:r.REC_FREQ + 4] = r.freq_to_bcd(hz)
    return bytes(rec)


def scan_fields(slot_b, bits):
    settings = bytes([0] * r.SET_MAIN + [int(slot_b)] + [0] * 4)
    live = bytearray(r.BLOCK)
    live[r.LIVE_MODE_A] = bits
    live[r.LIVE_MODE_B] = bits
    live[r.LIVE_CHAN_B] = 66
    state = r.decode_live(settings, bytes(live))
    return state["scanning"], state["scan_channel"]


def scan_three_state(rig):
    state = rig.live_state()
    if state["slot"] == "A":
        return eq(state["scanning"], None)
    return eq(isinstance(state["scanning"], bool), True)


def bus_checks(rig):
    print("-- bus")
    check("identify", lambda: eq(sorted(rig.identify()), ["model", "version"]))
    check("status frame",
          lambda: eq(sorted(rig.status()), ["cos_a", "cos_b", "monitor"]))
    check("live state", lambda: str(rig.live_state()))
    check("snapshot", lambda: eq(sorted(rig.snapshot()),
                                 ["band_limit", "channel", "cos_a", "cos_b",
                                  "dual_watch", "frequency", "monitor", "other",
                                  "scan_channel", "scanning", "slot", "vfo"]))
    check("mic key bindings read",
          lambda: eq([k["key"] for k in rig.key_bindings()], list(r.PKEY_NAMES)))
    check("scan state is unknown on slot A, readable on B",
          lambda: scan_three_state(rig))
    check("a key outside PA-PD refused",
          lambda: raises(ValueError, rig.press_pkey, "PE"))
    check("unknown key refused", lambda: raises(ValueError, rig.press, 0x40))
    check("short parameter frame refused",
          lambda: raises(ValueError, rig._param, r.SUB_SQUELCH, b"\x00\x00", None))
    check("address outside the space refused",
          lambda: raises(ValueError, rig.read_block, 0x10000))
    check("squelch out of range refused",
          lambda: raises(ValueError, rig.set_squelch, 10))
    check("volume out of range refused",
          lambda: raises(ValueError, rig.set_volume, 37))
    check("a bitmap is two blocks, read as one",
          lambda: eq(len(rig.bitmap(r.ADDR_OCCUPIED)), r.BITMAP))
    check("a channel record reads by number, off the bus",
          lambda: eq((r.record_freq(rig.channel_record(45), r.REC_FREQ),
                      r.record_name(rig.channel_record(45))),
                     (145625000, "MEM 1")))
    check("a channel number outside 1..200 refused",
          lambda: raises(ValueError, rig.channel_record, 201))


def frequency_check(rig):
    def run():
        before = rig.get_freq()
        target = 145525000 if before != 145525000 else 145550000
        rig.set_freq(target)
        got = rig.get_freq()
        if before is not None:
            rig.set_freq(before)
        return eq(got, target)

    def out_of_band():
        return eq(raises(ValueError, rig.set_freq, 0), "ValueError")

    check("frequency round trip", run)
    check("out-of-band frequency refused", out_of_band)


def squelch_check(rig):
    before = rig.get_squelch()
    if not 0 <= before <= r.SQUELCH_MAX:
        skip("squelch round trip",
             f"the radio holds an unclamped {before}; leaving it alone")
        return

    def run():
        target = 5 if before != 5 else 3
        rig.set_squelch(target)
        got = rig.get_squelch()
        rig.set_squelch(before)
        return eq(got, target)

    check("squelch round trip", run)


def volume_check(rig):
    before = rig.get_volume()
    if not r.VOLUME_MIN <= before <= r.VOLUME_MAX:
        skip("volume round trip",
             f"the radio holds {before}, outside the settable range; leaving it alone")
        return

    def run():
        target = 20 if before != 20 else 12
        rig.set_volume(target)
        got = rig.get_volume()
        rig.set_volume(before)
        return eq(got, target)

    check("volume round trip", run)


def tone_checks(rig):
    def ctcss():
        undo = restore_tone(rig, False)
        try:
            rig.set_ctcss(1000)
            return eq(rig.get_ctcss(), 1000)
        finally:
            undo()

    def dcs():
        undo = restore_tone(rig, True)
        try:
            rig.set_dcs(754, rx=True, invert=True)
            return eq(rig.get_dcs(rx=True), {"code": 754, "invert": True})
        finally:
            undo()

    def off():
        undo = restore_tone(rig, True)
        try:
            rig.set_ctcss(1230, rx=True)
            rig.set_tone_off(rx=True)
            return eq((rig.get_tone_mode(rx=True), rig.get_ctcss(rx=True)),
                      ("off", None))
        finally:
            undo()

    check("ctcss tx round trip", ctcss)
    check("dcs rx round trip, inversion carried", dcs)
    check("tone off clears the mode", off)


def record_checks(rig):
    def power():
        before = rig.get_power()
        target = "low" if before != "low" else "high"
        rig.set_power(target)
        got = rig.get_power()
        if before is not None:
            rig.set_power(before)
        return eq(got, target)

    def bandwidth():
        before = rig.get_bandwidth()
        target = 12500 if before != 12500 else 25000
        rig.set_bandwidth(target)
        got = rig.get_bandwidth()
        if before is not None:
            rig.set_bandwidth(before)
        return eq(got, target)

    check("tx power round trip", power)
    check("bandwidth round trip", bandwidth)


def offset_check(rig):
    def run():
        rig.set_offset(600000)
        return eq((rig.get_offset(), rig._record()[r.REC_DUPLEX] & 3),
                  (600000, r.DUPLEX_NEG))

    check("offset round trip, negative shift forced", run)


def noop_check(rig):
    def run():
        calls = []
        real = rig._param
        rig._param = lambda sub, data, addr: (calls.append(sub),
                                              real(sub, data, addr))[1]
        try:
            before = rig.get_freq()
            target = 145575000 if before != 145575000 else 145600000
            rig.set_freq(target)
            rig.set_freq(target)
        finally:
            del rig._param
        if before is not None:
            rig.set_freq(before)
        return eq(calls, [r.SUB_FREQ])

    check("repeat write is skipped", run)


def write_pacing(rig):
    def run():
        at = []
        real = rig._param
        rig._param = lambda sub, data, addr: (at.append(time.monotonic()),
                                              real(sub, data, addr))[1]
        try:
            level = rig.get_squelch()
            name = raises(r.VerifyError, rig._write, r.SUB_SQUELCH,
                          bytes([level, 0, 0, 0]),
                          lambda: rig.read_block(r.ADDR_SETTINGS),
                          lambda block: "unverifiable", "never")
        finally:
            del rig._param
        gaps = [later - earlier for earlier, later in zip(at, at[1:])]
        return eq((name, len(at), all(gap >= r.WRITE_INTERVAL for gap in gaps)),
                  ("VerifyError", rig.bus.retries, True))

    check("a write that never verifies paces its retries", run)


def slot_check(rig):
    def run():
        before = rig.selected_slot()
        other = rig.toggle_slot()
        rig.select_slot(before)
        return eq((other != before, rig.selected_slot()), (True, before))

    check("slot toggle", run)


def memory_refusal(rig):
    def run():
        state = rig.live_state()
        if state["vfo"]:
            raise AssertionError("slot is in VFO mode, so nothing to refuse")
        name = raises(r.MemoryModeError, rig.set_freq, 145500000)
        return f"{name} on channel {state['channel']}"

    def chokepoint():
        addr, _ = rig._target()
        return raises(r.MemoryModeError, rig._param, r.SUB_FREQ,
                      r.freq_to_bcd(145500000), addr)

    check("memory mode refuses a record write", run)
    check("memory mode refuses a raw parameter write too", chokepoint)


def suite(port, keypresses=True, pacing=True):
    with r.Radio(port) as rig:
        bus_checks(rig)
        print("-- parameters")
        frequency_check(rig)
        squelch_check(rig)
        volume_check(rig)
        tone_checks(rig)
        record_checks(rig)
        offset_check(rig)
        noop_check(rig)
        if pacing:
            write_pacing(rig)
        else:
            skip("write pacing", "fault injection makes the retry count a race")
        if keypresses:
            slot_check(rig)
        else:
            skip("slot toggle", "a keypress is a toggle and must never be retried")


class BitmapRig:
    def __init__(self, occupied, records, scan=None):
        self.occupied = occupied
        self.scan = occupied if scan is None else scan
        self.records = records
        self.exchanges = 0

    def identify(self):
        self.exchanges += 1
        return dict(IDENT)

    def read_block(self, addr):
        self.exchanges += 1
        block = bytearray(r.BLOCK)
        block[r.LIVE_BAND] = 1
        return bytes(block)

    def bitmap(self, addr):
        self.exchanges += 2
        return self.occupied if addr == r.ADDR_OCCUPIED else self.scan

    def channel_record(self, number):
        self.exchanges += 2
        return self.records[number]


def bitmap_for(numbers):
    bitmap = bytearray(r.BITMAP)
    for number in numbers:
        index, bit = divmod(number - 1, 8)
        bitmap[index] |= 1 << bit
    return bytes(bitmap)


def sparse_rig():
    return BitmapRig(bitmap_for((1, 68)),
                     {1: blank_record(), 68: bench_record()}, bitmap_for((68,)))


def channel_row():
    row = c.row(68, bench_record(), True)
    blank = c.row(1, blank_record(), False)
    return eq((row["name"], row["hz"], row["offset_hz"], row["duplex"],
               row["power"], row["bandwidth_hz"], row["tone"]["tx"]["tone"],
               row["tone"]["squelch"], row["scan_enabled"], row["occupied"],
               blank["name"], blank["tone"]),
              ("GB3BC", 145750000, 600000, "-", "high", 12500, 1000,
               True, True, True, None, None))


def csv_round_trip():
    rows = [c.row(1, blank_record(), False), c.row(68, bench_record(), True)]
    cached = c.meta("/dev/ttys9", IDENT, 1, bitmap_for((1, 68)), bytes(r.BITMAP))
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "cache", "channels.csv")
        c.write_cache(path, cached, rows)
        head = open(path).read().splitlines()
        back = c.read_cache(path)
    return eq((back[1] == rows, back[0]["occupied"] == bitmap_for((1, 68)).hex(),
               back[0]["port"], back[0]["model"], back[0]["band"],
               head[0], len(head), "read=" in head[7]),
              (True, True, "/dev/ttys9", "AT778UV", "1",
               c.TITLE, 11, True))


def cache_staleness():
    scan = bitmap_for((3,))
    cached = c.meta("/dev/ttys9", IDENT, 1, BENCH_BITMAP, scan)
    added = bytearray(BENCH_BITMAP)
    added[9] = 0x7F
    return eq((c.matches(cached, "/dev/ttys9", IDENT, 1, BENCH_BITMAP, scan),
               c.matches(cached, "/dev/ttys9", IDENT, 1, bytes(added), scan),
               c.matches(cached, "/dev/ttys9", IDENT, 2, BENCH_BITMAP, scan),
               c.matches(cached, "/dev/ttys9", {"model": "RT95", "version": "V141"},
                         1, BENCH_BITMAP, scan),
               c.matches(cached, "/dev/ttys8", IDENT, 1, BENCH_BITMAP, scan),
               c.matches(cached, "/dev/ttys9", IDENT, 1, BENCH_BITMAP,
                         bitmap_for((3, 4)))),
              (True, False, False, False, False, False))


def cache_rejects_rubbish():
    with tempfile.TemporaryDirectory() as home:
        headerless = os.path.join(home, "headerless.csv")
        open(headerless, "w").write("number,name\n1,X\n")
        short = os.path.join(home, "short.csv")
        open(short, "w").write(f"{c.TITLE}\n# port=/dev/x\nnumber\n1\n")
        return eq((c.read_cache(os.path.join(home, "none.csv")),
                   c.read_cache(headerless), c.read_cache(short)),
                  (None, None, None))


def channel_load():
    rig = sparse_rig()
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "cache", "channels.csv")
        first = c.load(rig, "/dev/ttys9", path)
        cold = rig.exchanges
        rig.exchanges = 0
        second = c.load(rig, "/dev/ttys9", path)
        warm = rig.exchanges
        forced = c.load(rig, "/dev/ttys9", path, force=True)
    return eq((first["source"], first["occupied_count"],
               [row["number"] for row in first["channels"]],
               [row["scan_enabled"] for row in first["channels"]],
               second["source"], second["channels"] == first["channels"],
               forced["source"], cold, warm),
              ("radio", 2, [1, 68], [False, True], "cache", True, "radio", 10, 6))


def cache_rejects_a_short_file():
    rig = sparse_rig()
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "channels.csv")
        c.load(rig, "/dev/ttys9", path)
        whole = c.read_cache(path)
        lines = open(path).read().splitlines()
        open(path, "w").write("\n".join(lines[:-1]) + "\n")
        cut = c.read_cache(path)
        rig.exchanges = 0
        again = c.load(rig, "/dev/ttys9", path)
    return eq((len(whole[1]), cut, again["source"], again["occupied_count"],
               rig.exchanges),
              (2, None, "radio", 2, 10))


def cache_rejects_undecodable_bytes():
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "channels.csv")
        c.write_cache(path, c.meta("/dev/ttys9", IDENT, 1, bitmap_for((1,)),
                                   bytes(r.BITMAP)),
                      [c.row(1, blank_record(), False)])
        good = c.read_cache(path)
        binary = os.path.join(home, "binary.csv")
        open(binary, "wb").write(open(path, "rb").read().replace(b"number",
                                                                 b"n\xffmber", 1))
        huge = os.path.join(home, "huge.csv")
        open(huge, "w").write(open(path).read().replace("\n1,",
                                                        "\n" + "9" * 200000 + ",", 1))
        return eq((good is not None, c.read_cache(binary), c.read_cache(huge)),
                  (True, None, None))


def cache_write_failure_keeps_the_read():
    rig = sparse_rig()
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "channels.csv")
        first = c.load(rig, "/dev/ttys9", path)
        os.chmod(home, 0o500)
        try:
            out = c.load(rig, "/dev/ttys9", path, force=True)
            kept = c.read_cache(path)
            left = sorted(os.listdir(home))
        finally:
            os.chmod(home, 0o700)
    return eq((first["cache_error"], out["source"], out["occupied_count"],
               out["cache_error"] is not None, len(kept[1]), left),
              (None, "radio", 2, True, 2, ["channels.csv"]))


def unknown_tone_mode_round_trips():
    rec = bytearray(bench_record())
    rec[r.REC_TONE_MODE] = 1 << 2 | 3
    row = c.row(9, bytes(rec), False)
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "channels.csv")
        c.write_cache(path, c.meta("/dev/ttys9", IDENT, 1, bitmap_for((9,)),
                                   bytes(r.BITMAP)), [row])
        back = c.read_cache(path)[1][0]
    return eq((row["tone"]["tx"]["mode"], row["tone"]["rx"]["mode"], back == row),
              (None, "ctcss", True))


def channel_checks():
    print("-- memory channels and the CSV cache")
    check("a record becomes a channel row", channel_row)
    check("the cache round trips through CSV", csv_round_trip)
    check("the bitmap, the port and the scan list decide whether the cache is stale",
          cache_staleness)
    check("a missing or malformed cache is ignored", cache_rejects_rubbish)
    check("a cache holding fewer rows than its bitmap is not served as the list",
          cache_rejects_a_short_file)
    check("a cache that is not text, or carries a vast field, is ignored",
          cache_rejects_undecodable_bytes)
    check("a cache that cannot be written keeps the read and the old file",
          cache_write_failure_keeps_the_read)
    check("a tone mode the radio does not document round trips as itself",
          unknown_tone_mode_round_trips)
    check("a load reads only the occupied slots, then serves from the file",
          channel_load)


class StubRig:
    def __init__(self, strict=True):
        self.strict = strict
        self.blocks = {}
        self.on_block = None
        self.on_param = None
        self.presses = []

    def read_block(self, addr):
        if self.strict:
            raise AssertionError(f"a GET read 0x{addr:04x} from the bus")
        data = self.blocks[addr]
        if self.on_block is not None:
            self.on_block(addr, data)
        return data

    def status(self):
        raise AssertionError("a GET read the status frame from the bus")

    def press_pkey(self, name):
        if name.upper() not in r.PKEY_NAMES:
            raise ValueError(f"key must be one of {', '.join(r.PKEY_NAMES)}")
        self.presses.append(name.upper())


def put_record(panel, addr, hz, name=b"", duplex=0):
    rec = bytearray(r.RECORD)
    rec[r.REC_FREQ:r.REC_FREQ + 4] = r.freq_to_bcd(hz)
    rec[r.REC_OFFSET:r.REC_OFFSET + 4] = r.freq_to_bcd(600000)
    rec[r.REC_DUPLEX] = 2 << 2 | duplex
    rec[r.REC_NAME:r.REC_NAME + len(name)] = name
    panel.cache.put(addr, bytes(rec[:r.BLOCK]))
    panel.cache.put(addr + r.BLOCK, bytes(rec[r.BLOCK:]))


def stub_panel(mode_a=0x01, mode_b=0x01, chan_a=0, chan_b=0, slot_b=False,
               keys=b"\x02\x04\x0d\x08", hz=145500000, strict=True,
               name=b"", duplex=0):
    panel = v.Panel(StubRig(strict), "/dev/stub", {"handle": "smoke"})
    panel.channels = {"source": "cache", "read_at": "2026-09-23T00:00:00Z",
                      "occupied_count": 1,
                      "channels": [c.row(68, bench_record(), True)]}
    panel.ident.update({"model": "AT778UV", "version": "V200"})
    panel.keys = r.decode_keys(bytes(r.PKEY_FIRST) + keys + bytes(r.BLOCK - r.PKEY_FIRST - 4))
    settings = bytearray(r.BLOCK)
    settings[r.SET_MAIN] = int(slot_b)
    settings[r.SET_SQUELCH] = 3
    settings[r.SET_SQUELCH_B] = 2
    settings[r.SET_VOLUME] = 12
    live = bytearray(r.BLOCK)
    live[r.LIVE_MODE_A], live[r.LIVE_MODE_B] = mode_a, mode_b
    live[r.LIVE_CHAN_A], live[r.LIVE_CHAN_B] = chan_a, chan_b
    live[r.LIVE_BAND] = 1
    panel.cache.put(r.ADDR_SETTINGS, bytes(settings))
    panel.cache.put(r.ADDR_LIVE, bytes(live))
    panel.cache.put(v.STATUS_FRAME, {"cos_a": False, "cos_b": True, "monitor": False})
    put_record(panel, r.record_addr(panel.state()[0])[0], hz, name, duplex)
    panel.rig.blocks = {key: block for key, (block, _) in panel.cache.snapshot().items()
                        if isinstance(key, int)}
    return panel


def move_live(panel, index, value):
    live = bytearray(panel.cache.snapshot()[r.ADDR_LIVE][0])
    live[index] = value
    panel.cache.put(r.ADDR_LIVE, bytes(live))


def gets():
    return sorted(name for name in dir(v) if name.startswith("get_"))


def cache_only():
    panel = stub_panel()
    payloads = {name: getattr(v, name)(panel) for name in gets()}
    unaged = sorted(name for name, out in payloads.items() if "age" not in out)
    return eq((len(payloads), unaged, payloads["get_status"]["frequency"]),
              (17, ["get_bandplan", "get_channels", "get_config", "get_health",
                    "get_keys"], 145500000))


def record_fallback():
    panel = stub_panel(mode_a=0x00, chan_a=44)
    before = v.get_status(panel)["frequency"]
    move_live(panel, r.LIVE_CHAN_A, 45)
    after = {name: getattr(v, name)(panel) for name in gets()}
    return eq((before, after["get_status"]["channel"], after["get_frequency"]["hz"],
               after["get_power"]["level"]),
              (145500000, 46, 145500000, "high"))


def fallback_age():
    panel = stub_panel(mode_a=0x00, chan_a=44)
    v.get_status(panel)
    with panel.cache.lock:
        for key in (44 * r.RECORD, 44 * r.RECORD + r.BLOCK):
            block, at = panel.cache.items[key]
            panel.cache.items[key] = (block, at - 4)
    panel.record()
    move_live(panel, r.LIVE_CHAN_A, 45)
    return eq(v.get_frequency(panel)["age"] >= 4, True)


def unread_record():
    panel = stub_panel()
    with panel.cache.lock:
        del panel.cache.items[r.ADDR_VFO_A]
    return raises(v.NotReady, v.get_status, panel)


def age_from_reading():
    panel = stub_panel()
    with panel.cache.lock:
        block, at = panel.cache.items[r.ADDR_SETTINGS]
        panel.cache.items[r.ADDR_SETTINGS] = (block, at - 4)
    return eq((v.get_squelch(panel)["age"] >= 4, v.get_volume(panel)["level"]), (True, 12))


def scan_routes():
    scanning = v.get_scan(stub_panel(slot_b=True, mode_b=0x05, chan_b=66))
    idle = v.get_scan(stub_panel(slot_b=True))
    unknown = v.get_scan(stub_panel(mode_a=0x05))
    return eq((scanning["state"], scanning["channel"], scanning["key"], idle["state"],
               unknown["state"], unknown["reason"] == v.SCAN_UNKNOWN),
              ("scanning", 67, "PD", "idle", "unknown", True))


def vm_absent():
    panel = stub_panel(keys=b"\x04\x0d\x08\x03")
    name = raises(v.Unsupported, v.set_mode, panel, {"vfo": True})
    return eq((name, v.get_mode(panel)["key"], v.get_keys(panel)["vm"]),
              ("Unsupported", None, None))


def keys_route():
    panel = stub_panel(keys=b"\xee\x04\x0d\x08", strict=False)
    listed = v.get_keys(panel)
    v.set_keys(panel, {"key": "pb"})
    return eq((listed["keys"][0]["label"], listed["vm"], listed["scan"],
               panel.rig.presses, raises(ValueError, v.set_keys, panel, {"key": "PE"})),
              ("0xee", None, "PD", ["PB"], "ValueError"))


def throttle():
    panel = stub_panel()
    panel.throttle()
    panel.wrote(r.SUB_FREQ)
    refused = raises(v.TooFast, panel.throttle)
    panel.last_write -= r.WRITE_INTERVAL
    panel.throttle()
    return f"{refused} inside {r.WRITE_INTERVAL} s, accepted after it"


def poller_steps():
    panel = stub_panel()
    seen = []
    def good(p):
        seen.append("ok")
    def bad(p):
        seen.append("bad")
        raise r.ProtocolError("injected")
    poller = v.Poller(panel, 0.05, (good, bad))
    poller.start()
    time.sleep(0.4)
    poller.stop.set()
    poller.join(timeout=2)
    return eq((seen[:4], poller.is_alive()), (["ok", "bad", "ok", "bad"], False))


def busy_object():
    panel = stub_panel()
    free = v.get_status(panel)["busy"]
    operation = v.Operation(panel, "channels", v.READING_CHANNELS, total=62)
    operation.step(37, "channel 45, 37 of 62")
    state = v.get_status(panel)["busy"]
    second = raises(v.Busy, v.Operation, panel, "channels", "a second reader")
    operation.finish()
    return eq((free, sorted(state), state["op"], state["what"], state["detail"],
               state["done"], state["total"], state["started"] >= 0, second,
               v.get_status(panel)["busy"]),
              (None, ["detail", "done", "op", "started", "total", "what"],
               "channels", v.READING_CHANNELS, "channel 45, 37 of 62", 37, 62,
               True, "Busy", None))


def busy_refuses_writes():
    panel = stub_panel()
    panel.refuse_if_busy()
    operation = v.Operation(panel, "startup", v.STARTING)
    refused = raises(v.Busy, panel.refuse_if_busy)
    reading = v.get_frequency(panel)["hz"]
    operation.finish()
    panel.refuse_if_busy()
    return eq((refused, reading), ("Busy", 145500000))


def busy_stands_the_poller_down():
    panel = stub_panel()
    seen = []
    poller = v.Poller(panel, 0.05, (lambda p: seen.append(1),))
    operation = v.Operation(panel, "channels", v.READING_CHANNELS)
    poller.start()
    time.sleep(0.3)
    locked = len(seen)
    operation.finish()
    time.sleep(0.3)
    poller.stop.set()
    poller.join(timeout=2)
    return eq((locked, len(seen) > 0), (0, True))


def stage_replaces_the_sentence():
    panel = stub_panel()
    operation = v.Operation(panel, "startup", v.STARTING)
    first = panel.busy()["what"]
    operation.step(4, "four")
    operation.stage("Reading 62 programmed memory channels from the radio", 62)
    state = panel.busy()
    operation.finish()
    return eq((first, state["what"], state["total"], state["done"],
               state["detail"]),
              (v.STARTING,
               "Reading 62 programmed memory channels from the radio", 62, 0,
               None))


def status_extras():
    panel = stub_panel(mode_a=0x00, chan_a=44, name=b"GB3BC")
    out = v.get_status(panel)
    vfo = v.get_status(stub_panel(name=b"GB3BC"))
    return eq((out["name"], out["record_for"], out["other"], out["step_hz"],
               out["step_code"], out["health"]["ok"], vfo["name"],
               vfo["record_for"]["vfo"]),
              ("GB3BC", {"slot": "A", "vfo": False, "channel": 45},
               {"slot": "B", "vfo": True, "channel": None}, 2500, 0, True,
               None, True))


def record_for_names_the_older_slot():
    panel = stub_panel(mode_a=0x00, chan_a=44, name=b"GB3BC")
    v.get_status(panel)
    move_live(panel, r.LIVE_CHAN_A, 45)
    out = v.get_status(panel)
    return eq((out["channel"], out["record_for"]["channel"], out["name"]),
              (46, 45, "GB3BC"))


def per_tier_ages():
    panel = stub_panel()
    with panel.cache.lock:
        block, at = panel.cache.items[r.ADDR_SETTINGS]
        panel.cache.items[r.ADDR_SETTINGS] = (block, at - 6)
    out = v.get_status(panel)
    return eq((out["settings_age"] >= 6, out["age"] >= 6, out["status_age"] < 1,
               out["live_age"] < 1, out["record_age"] < 1),
              (True, True, True, True, True))


def offset_carries_its_sign():
    return eq((v.get_offset(stub_panel(duplex=r.DUPLEX_NEG))["duplex"],
               v.get_offset(stub_panel(duplex=1))["duplex"],
               v.get_offset(stub_panel())["duplex"],
               v.get_offset(stub_panel())["hz"]),
              ("-", "+", "simplex", 600000))


def squelch_b_reported():
    out = v.get_squelch(stub_panel())
    return eq((out["level"], out["b"]), (3, 2))


def health_signal():
    panel = stub_panel()
    well = v.get_health(panel)
    for _ in range(v.HEALTH_FAILURES):
        panel.failed(r.ProtocolError("write failed: [Errno 5] Input/output error"))
    dead = v.get_health(panel)
    panel.worked()
    return eq((well["ok"], well["error"], dead["ok"], dead["failures"],
               "Errno 5" in dead["error"], v.get_health(panel)["ok"],
               v.get_status(panel)["health"]["ok"], dead["channels"]),
              (True, None, False, v.HEALTH_FAILURES, True, True, True, True))


def dead_bus_shows_up():
    panel = stub_panel()
    def dead(p):
        raise r.ProtocolError("timed out after 0 of 22 bytes")
    poller = v.Poller(panel, 0.05, (dead,))
    poller.start()
    time.sleep(0.4)
    poller.stop.set()
    poller.join(timeout=2)
    health = v.get_health(panel)
    return eq((health["ok"], health["failures"] >= v.HEALTH_FAILURES,
               "timed out" in health["error"]), (False, True, True))


def quiet_bus_stays_well():
    panel = stub_panel()
    poller = v.Poller(panel, 0.05, (lambda p: None,))
    poller.start()
    time.sleep(0.2)
    poller.stop.set()
    poller.join(timeout=2)
    return eq(v.get_health(panel)["ok"], True)


class BrokenRig:
    def identify(self):
        raise r.ProtocolError("timed out after 0 of 16 bytes")


def keys_unread():
    panel = stub_panel()
    panel.keys = None
    return eq((raises(v.NotReady, v.get_keys, panel),
               raises(v.NotReady, v.set_mode, panel, {"vfo": True}),
               raises(v.NotReady, v.set_keys, panel, {"key": "PA"}),
               panel.bound(r.FUNC_VM), panel.rig.presses),
              ("NotReady", "NotReady", "NotReady", None, []))


def never_answered_is_not_quiet():
    cold = v.get_health(stub_panel())
    dead = stub_panel()
    dead.failed(r.ProtocolError("timed out after 0 of 16 bytes"))
    quiet = stub_panel()
    quiet.worked()
    return eq((cold["ok"], cold["last_reply"], v.get_health(dead)["ok"],
               v.get_health(dead)["failures"], v.get_health(quiet)["ok"],
               v.get_health(quiet)["last_reply"] < 1),
              (True, None, False, 1, True, True))


def one_failing_tier_is_not_masked():
    panel = stub_panel()
    panel.worked(v.TIER_STATUS)
    for _ in range(v.HEALTH_FAILURES):
        panel.failed(r.ProtocolError("block read failed"), v.TIER_ROTATION)
        panel.worked(v.TIER_STATUS)
    health = v.get_health(panel)
    return eq((health["ok"], health["failures"], "block read" in health["error"]),
              (False, v.HEALTH_FAILURES, True))


def failed_channel_read_names_the_refresh():
    panel = stub_panel()
    panel.channels = None
    panel.rig = BrokenRig()
    with v.Operation(panel, "channels", v.READING_CHANNELS) as operation:
        v.load_channels(panel, operation)
    health = v.get_health(panel)
    return eq((raises(v.NotReady, v.get_channels, panel),
               "channels/refresh" in panel.channels_error, health["ok"],
               health["channels"], health["channels_error"] is not None),
              ("NotReady", True, False, False, True))


def band_plan_is_empty_by_default():
    out = v.get_bandplan(stub_panel())
    return eq((out["source"], out["bands"], out["error"]), (None, [], None))


def band_plan_file():
    panel = stub_panel()
    with tempfile.TemporaryDirectory() as home:
        path = os.path.join(home, "plan.csv")
        open(path, "w").write(
            "# a format fixture, not a real band plan\n"
            "name,low_hz,high_hz,note\n"
            "EXAMPLE,144000000,144100000,invented for this test\n")
        good = v.get_bandplan(dict_config(panel, path))
        broken = os.path.join(home, "broken.csv")
        open(broken, "w").write("name,low\nEXAMPLE,144000000\n")
        bad = v.get_bandplan(dict_config(panel, broken))
        vast = os.path.join(home, "vast.csv")
        open(vast, "w").write("name,low_hz,high_hz,note\n"
                              + "9" * 200000 + ",1,2,x\n")
        huge = v.get_bandplan(dict_config(panel, vast))
        missing = v.get_bandplan(dict_config(panel, os.path.join(home, "none.csv")))
    return eq((len(good["bands"]), good["bands"][0]["name"],
               good["bands"][0]["low_hz"], good["bands"][0]["note"],
               good["error"], bad["bands"], bad["error"] is not None,
               huge["bands"], huge["error"] is not None,
               missing["bands"], missing["error"] is not None),
              (1, "EXAMPLE", 144000000, "invented for this test", None,
               [], True, [], True, [], True))


def dict_config(panel, path):
    panel.config["bandplan"] = path
    return panel


def config_route():
    panel = stub_panel()
    panel.config.update({"handle": "M0XYZ", "bandplan": None,
                         "channels": "/tmp/channels.csv"})
    out = v.get_config(panel)
    return eq((out["handle"], out["bandplan"], out["channels"], out["port"],
               out["model"], out["version"]),
              ("M0XYZ", None, "/tmp/channels.csv", "/dev/stub", "AT778UV",
               "V200"))


def channels_route():
    panel = stub_panel()
    loaded = v.get_channels(panel)
    panel.channels = None
    return eq((loaded["source"], loaded["occupied_count"],
               loaded["channels"][0]["name"], raises(v.NotReady, v.get_channels,
                                                     panel)),
              ("cache", 1, "GB3BC", "NotReady"))


def options_parsed():
    opts = v.options(["/dev/ttys9", "8778", "--handle", "M0XYZ",
                      "--channels", "/tmp/c.csv"])
    plain = v.options(["/dev/ttys9", "8778"])
    return eq((opts.port, opts.listen, opts.handle, opts.bandplan, opts.channels,
               plain.handle, plain.bandplan, plain.channels == str(v.CACHE)),
              ("/dev/ttys9", 8778, "M0XYZ", None, "/tmp/c.csv", "", None, True))


def server_checks():
    print("-- server, cache and routes")
    check("every GET answers from the cache without touching the bus", cache_only)
    check("a moved record address keeps every route serving", record_fallback)
    check("the fallback record carries its own age", fallback_age)
    check("an unread record is a 503, not a stale guess", unread_record)
    check("age counts from the reading, not the request", age_from_reading)
    check("scan reads scanning, idle or unknown", scan_routes)
    check("no V/M binding refuses a mode change", vm_absent)
    check("an unknown key code reaches /keys as raw hex", keys_route)
    check("a codeplug write inside the interval is refused", throttle)
    check("the poller steps once a tick and survives a bus error", poller_steps)
    check("a long operation is reported as one busy object", busy_object)
    check("a write is refused while busy, a read is not", busy_refuses_writes)
    check("the pollers stand down for the duration", busy_stands_the_poller_down)
    check("a new stage replaces the sentence and the count",
          stage_replaces_the_sentence)
    check("/status carries the channel name, the record's slot and the step",
          status_extras)
    check("record_for names the slot the cached bytes describe",
          record_for_names_the_older_slot)
    check("each tier carries its own age", per_tier_ages)
    check("/offset carries the duplex direction", offset_carries_its_sign)
    check("/squelch carries slot B as well", squelch_b_reported)
    check("health reads well until the bus fails repeatedly", health_signal)
    check("a dead bus is visible without a write", dead_bus_shows_up)
    check("a quiet bus is not mistaken for a dead one", quiet_bus_stays_well)
    check("a radio that has never answered is not reported as a reply",
          never_answered_is_not_quiet)
    check("one failing tier is not masked by the other", one_failing_tier_is_not_masked)
    check("the mic keys are a 503 until the radio has been read", keys_unread)
    check("a failed channel read names the refresh route",
          failed_channel_read_names_the_refresh)
    check("the band plan is empty and says so", band_plan_is_empty_by_default)
    check("a band plan file is read, and a broken one reported", band_plan_file)
    check("the configuration is readable", config_route)
    check("the channel list is a 503 until it is read", channels_route)
    check("the command line carries the three options", options_parsed)


@contextlib.contextmanager
def service(port):
    rig = r.Radio(port)
    home = tempfile.TemporaryDirectory()
    try:
        panel = v.Panel(rig, port, {"handle": "smoke",
                                    "channels": os.path.join(home.name,
                                                             "channels.csv")})
        v.connect(panel)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), v.Handler)
        httpd.daemon_threads = True
        httpd.panel = panel
        pollers = v.start(panel)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
    except BaseException:
        home.cleanup()
        rig.close()
        raise
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", panel
    finally:
        v.stop(pollers)
        httpd.shutdown()
        thread.join(timeout=2)
        httpd.server_close()
        rig.close()
        home.cleanup()


@contextlib.contextmanager
def starting_service(port, path, delay=0.0):
    """Bring a server up the way main() does: listener first, radio after."""
    rig = r.Radio(port)
    if delay:
        read_block = rig.read_block
        rig.read_block = lambda addr: (time.sleep(delay), read_block(addr))[1]
    panel = v.Panel(rig, port, {"handle": "smoke", "channels": path})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), v.Handler)
    httpd.daemon_threads = True
    httpd.panel = panel
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    worker = threading.Thread(target=v.startup, daemon=True,
                              args=(panel, v.Operation(panel, "startup", v.STARTING)))
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", panel, worker.start
    finally:
        if worker.is_alive():
            worker.join(timeout=30)
        v.stop(panel.pollers)
        httpd.shutdown()
        thread.join(timeout=2)
        httpd.server_close()
        rig.close()


@contextlib.contextmanager
def silent_pty():
    """A port that drains everything written to it and never answers."""
    master, slave = os.openpty()
    stop = threading.Event()

    def drain():
        while not stop.is_set():
            if select.select([master], [], [], 0.1)[0] and not os.read(master, 256):
                return

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    try:
        yield os.ttyname(slave)
    finally:
        stop.set()
        thread.join(timeout=2)
        os.close(slave)
        os.close(master)


def raw_get(base, path):
    """GET a path verbatim: urllib would tidy away the traversal we are testing."""
    conn = http.client.HTTPConnection(base.split("//")[1], timeout=5)
    try:
        conn.putrequest("GET", path, skip_accept_encoding=True)
        conn.endheaders()
        res = conn.getresponse()
        return res.status, res.read()
    finally:
        conn.close()


def fetch(base, path, body=None, origin=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if origin is not None:
        req.add_header("Origin", origin)
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def call(base, path, body=None, origin=None):
    code, raw = fetch(base, path, body, origin)
    return code, json.loads(raw or b"{}")


def http_checks(base):
    print("-- server over HTTP")
    check("the panel is served at /",
          lambda: eq((fetch(base, "/")[0], b"<title>AT-778UV" in fetch(base, "/")[1]),
                     (200, True)))
    check("GET /status answers from the cache", lambda: status_fields(base))
    check("GET /keys lists the four mic keys",
          lambda: eq([k["key"] for k in call(base, "/keys")[1]["keys"]],
                     list(r.PKEY_NAMES)))
    check("a foreign Origin is refused",
          lambda: eq(call(base, "/status", origin="http://evil.example")[0], 403))
    check("an unknown path is a 404", lambda: eq(call(base, "/nope")[0], 404))
    check("POST to a read-only route is a 405",
          lambda: eq(call(base, "/status", {})[0], 405))
    check("a bad field is a 400",
          lambda: eq(call(base, "/frequency", {"hz": "145.5"})[0], 400))
    check("POST /frequency writes and reports it back", lambda: http_write(base))
    check("a second codeplug write inside the interval is a 429",
          lambda: http_throttle(base))
    check("POST /slot toggles and refreshes the cached slot", lambda: http_slot(base))


def status_fields(base):
    wanted = {"age", "band_limit", "channel", "cos_a", "busy", "health", "name",
              "record_for", "other", "status_age", "settings_age", "live_age",
              "record_age", "step_hz", "step_code", "frequency"}
    out = call(base, "/status")[1]
    return eq(sorted(wanted - set(out)), [])


def http_write(base):
    was = call(base, "/frequency")[1]["hz"]
    target = 145525000 if was != 145525000 else 145550000
    code, out = call(base, "/frequency", {"hz": target})
    time.sleep(r.WRITE_INTERVAL)
    call(base, "/frequency", {"hz": was})
    return eq((code, out["hz"], out["age"] < 1), (200, target, True))


def http_throttle(base):
    time.sleep(r.WRITE_INTERVAL)
    was = call(base, "/frequency")[1]["hz"]
    targets = [hz for hz in (145625000, 145650000, 145675000) if hz != was]
    first = call(base, "/frequency", {"hz": targets[0]})[0]
    second = call(base, "/frequency", {"hz": targets[1]})
    time.sleep(r.WRITE_INTERVAL)
    third = call(base, "/frequency", {"hz": was})[0]
    return eq((first, second[0], "0.5 s" in second[1]["error"], third),
              (200, 429, True, 200))


def http_slot(base):
    was = call(base, "/slot")[1]["slot"]
    code, out = call(base, "/slot", {})
    back = call(base, "/slot", {"slot": was})[1]["slot"]
    return eq((code, out["slot"] != was, out["age"] < 1, back), (200, True, True, was))


def http_busy_checks(base, panel):
    print("-- server over HTTP, busy and health")
    check("a write while busy is a 423 carrying the busy object",
          lambda: http_locked(base, panel))
    check("GET /status keeps answering while busy",
          lambda: http_reads_while_busy(base, panel))
    check("GET /health reports the bus",
          lambda: eq(sorted(call(base, "/health")[1]),
                     ["busy", "channels", "channels_error", "error", "failures",
                      "last_reply", "ok"]))
    check("GET /config reports the handle and the cache path",
          lambda: eq((call(base, "/config")[1]["handle"],
                      call(base, "/config")[1]["model"]), ("smoke", "AT778UV")))
    check("GET /bandplan is an empty plan, not an error",
          lambda: eq(call(base, "/bandplan")[1], {"source": None, "bands": [],
                                                  "error": None}))
    check("GET /channels is a 503 carrying busy and health until it is read",
          lambda: eq([call(base, "/channels")[0],
                      sorted(call(base, "/channels")[1]),
                      call(base, "/channels")[1]["health"]["ok"]],
                     [503, ["busy", "error", "health"], True]))
    check("POST /channels/refresh reads the list and leaves the busy state",
          lambda: http_refresh(base, panel))
    check("GET on the refresh route is a 405",
          lambda: eq(call(base, "/channels/refresh")[0], 405))


def http_locked(base, panel):
    time.sleep(r.WRITE_INTERVAL)
    operation = v.Operation(panel, "channels", v.READING_CHANNELS, total=62)
    operation.step(3, "channel 4, 3 of 62")
    code, out = call(base, "/frequency", {"hz": 145525000})
    operation.finish()
    return eq((code, out["error"], out["op"], out["what"], out["done"],
               out["total"], out["detail"]),
              (423, v.READING_CHANNELS, "channels", v.READING_CHANNELS, 3, 62,
               "channel 4, 3 of 62"))


def http_reads_while_busy(base, panel):
    operation = v.Operation(panel, "startup", v.STARTING)
    code, out = call(base, "/status")
    frequency = call(base, "/frequency")[0]
    operation.finish()
    return eq((code, out["busy"]["op"], out["busy"]["what"], frequency,
               call(base, "/status")[1]["busy"]),
              (200, "startup", v.STARTING, 200, None))


def http_refresh(base, panel):
    code, out = call(base, "/channels/refresh", {})
    deadline = time.time() + 30
    while time.time() < deadline and panel.busy() is not None:
        if call(base, "/status")[0] not in (200, 503):
            raise AssertionError("a GET stopped answering during the refresh")
        time.sleep(0.05)
    listed = call(base, "/channels")
    return eq((code, "busy" in out, listed[0], listed[1]["source"],
               listed[1]["occupied_count"], len(listed[1]["channels"]),
               panel.busy()),
              (200, True, 200, "radio", 0, 0, None))


def http_static_checks(base):
    print("-- server over HTTP, static pages")
    check("the named page route serves index.html",
          lambda: eq((raw_get(base, "/index.html")[0],
                      b"<title>AT-778UV" in raw_get(base, "/index.html")[1]),
                     (200, True)))
    check("the named page route serves console.html",
          lambda: eq((raw_get(base, "/console.html")[0],
                      b"<title>AT-778UV console" in raw_get(base, "/console.html")[1]),
                     (200, True)))
    check("a page that does not exist is a 404",
          lambda: eq(raw_get(base, "/faceplate.html")[0], 404))
    check("a traversing page name is refused by the name rule",
          lambda: eq([(raw_get(base, path)[0],
                       b"no path is accepted" in raw_get(base, path)[1])
                      for path in ("/../design/console.html",
                                   "/../../design/console.html",
                                   "/%2e%2e%2fdesign%2fconsole.html",
                                   "/static/index.html")],
                     [(404, True)] * 4))
    check("a traversal outside .html never reaches the file system",
          lambda: eq([raw_get(base, path)[0]
                      for path in ("/../radio.py", "/../../smoke.py",
                                   "/../../../../etc/passwd")],
                     [404, 404, 404]))
    page_checks()


CONSOLE = v.STATIC / "console.html"
EXTERNAL = re.compile(rb"""(?:src|href)\s*=\s*["'](?!#)(?:[a-z]+:)?//""", re.I)
SUBRESOURCE = re.compile(rb"<script[^>]+src=|<link[^>]+rel=[\"']?stylesheet", re.I)
OFFSITE = re.compile(r"""@import|@font-face|url\(|https?:|(?<![:/])//[A-Za-z0-9-]+\.[A-Za-z]"""
                     r"""|\.src\s*=|\bnew\s+(?:Image|Worker|EventSource|WebSocket)\b"""
                     r"""|XMLHttpRequest|importScripts|\bimport\s*\(""")
ENDPOINT = re.compile(r"""["'](/[a-z][a-z/]*)["']""")
INDIRECT = re.compile(r"""\b(?:api|fetch)\(\s*(?!["']/)[^\n]{0,24}""")
POSTED = re.compile(r"""path:\s*["'](/[^"']*)["']\s*,\s*body|api\(\s*["'](/[^"']*)["']\s*,\s*\{""")
QUEUED = ["api(path, body) {", "fetch(path, opt);", "api(job.path, job.body);"]


def page_paths(pattern, text):
    return {hit for row in pattern.findall(text) for hit in row if hit}


def page_checks():
    print("-- the console page")
    text = CONSOLE.read_text()
    check("static/ holds the two pages and nothing else",
          lambda: eq(sorted(f.name for f in v.STATIC.iterdir()),
                     ["console.html", "index.html"]))
    check("the console is one self-contained file",
          lambda: eq((EXTERNAL.search(text.encode()), SUBRESOURCE.search(text.encode()),
                      text.count("<script"), text.count("<style")),
                     (None, None, 1, 1)))
    check("the console names no font, image, stylesheet or socket outside itself",
          lambda: eq((OFFSITE.findall(text), text.count("fetch(")), ([], 1)))
    check("every endpoint the console names is a route this server serves",
          lambda: eq(sorted(set(ENDPOINT.findall(text)) - set(v.ROUTES)), []))
    check("no request leaves the page by a path this check cannot read",
          lambda: eq([hit.strip() for hit in INDIRECT.findall(text)], QUEUED))
    check("every endpoint the console posts to accepts a POST",
          lambda: eq(sorted(path for path in page_paths(POSTED, text)
                            if v.ROUTES[path][1] is None), []))
    check("the console reads the routes the panel at / does not",
          lambda: eq(sorted({"/bandplan", "/channels", "/config", "/dcs", "/offset"}
                            - set(ENDPOINT.findall(text))), []))


def startup_checks(port, path):
    print("-- startup: the listener comes up before the radio")
    with starting_service(port, path, delay=0.02) as (base, panel, begin):
        check("the listener answers before the radio has been touched",
              lambda: eq((call(base, "/status")[0], call(base, "/status")[1]["busy"]["op"],
                          panel.ident, os.path.exists(path)),
                         (503, "startup", {}, False)))
        check("a refresh is refused before the radio is up",
              lambda: eq(call(base, "/channels/refresh", {})[0], 423))
        begin()
        codes, writes, busy = [], [], []
        deadline = time.time() + 30
        while panel.channels is None and time.time() < deadline:
            code, out = call(base, "/status")
            codes.append(code)
            busy.append(out.get("busy"))
            writes.append(call(base, "/squelch", {"level": 4})[0])
        check("every startup GET answered, none was refused",
              lambda: eq(set(codes) <= {200, 503}, True))
        check("a startup /status carries the busy object",
              lambda: eq(next((b["op"] for b in busy if b), None), "startup"))
        check("a write during startup is a 423", lambda: eq(423 in writes, True))
        check("the channel list is complete and written before the console is up",
              lambda: eq((panel.channels["source"],
                          panel.channels["occupied_count"],
                          os.path.exists(path), call(base, "/status")[1]["busy"]),
                         ("radio", 0, True, None)))
    check("a second start with the same radio reads the cached file",
          lambda: second_start(port, path))


def second_start(port, path):
    with starting_service(port, path) as (base, panel, begin):
        begin()
        deadline = time.time() + 30
        while time.time() < deadline and panel.channels is None:
            time.sleep(0.05)
        return eq((panel.channels["source"], call(base, "/channels")[1]["source"],
                   call(base, "/status")[1]["busy"]),
                  ("cache", "cache", None))


def http_memory_checks(base):
    print("-- server over HTTP, memory mode")
    check("a record write is refused with a 409",
          lambda: eq([call(base, path, body)[0] for path, body in
                      (("/frequency", {"hz": 145500000}), ("/power", {"level": "low"}),
                       ("/bandwidth", {"hz": 12500}), ("/ctcss", {"tone": 1000}))],
                     [409, 409, 409, 409]))
    check("squelch is still writable",
          lambda: eq(call(base, "/squelch", {"level": 4})[1]["level"], 4))
    check("the status route names the memory channel",
          lambda: eq([call(base, "/status")[1][k] for k in ("vfo", "channel")],
                     [False, 45]))
    check("the status route carries the channel's name and its provenance",
          lambda: eq([call(base, "/status")[1][k] for k in ("name", "record_for")],
                     ["MEM 1", {"slot": "A", "vfo": False, "channel": 45}]))
    check("a mode change keeps /status serving while the record address moves",
          lambda: http_mode(base))


def http_mode(base):
    codes = []
    for vfo in (True, False):
        if call(base, "/mode", {"vfo": vfo})[0] != 200:
            raise AssertionError(f"/mode did not switch to vfo={vfo}")
        codes += [call(base, "/status")[0] for _ in range(4)]
    return eq(sorted(set(codes)), [200])


def dead_radio_checks():
    print("\n== a radio that never answers")
    with silent_pty() as port, tempfile.TemporaryDirectory() as home:
        with starting_service(port, os.path.join(home, "channels.csv")) as (
                base, panel, begin):
            cold = call(base, "/status")
            begin()
            deadline = time.time() + 30
            while time.time() < deadline and panel.health()["ok"]:
                time.sleep(0.1)
            dead = call(base, "/status")
            health = call(base, "/health")[1]
            listed = call(base, "/channels")
            keys = call(base, "/keys")
            check("a cold start is a 503 that has not heard from the radio yet",
                  lambda: eq((cold[0], cold[1]["health"]["ok"],
                              cold[1]["health"]["last_reply"],
                              cold[1]["busy"]["op"]),
                             (503, True, None, "startup")))
            check("a radio that never answers is reported as not answering",
                  lambda: eq((dead[0], dead[1]["health"]["ok"],
                              dead[1]["health"]["last_reply"],
                              "timed out" in (health["error"] or ""),
                              health["ok"], health["last_reply"]),
                             (503, False, None, True, False, None)))
            check("the startup releases the bus instead of wedging it",
                  lambda: eq((panel.busy(), health["busy"],
                              [poller.is_alive() for poller in panel.pollers]),
                             (None, None, [True, True])))
            check("the channel list names the refresh route rather than waiting",
                  lambda: eq((listed[0], "channels/refresh" in listed[1]["error"],
                              listed[1]["health"]["ok"]),
                             (503, True, False)))
            check("the mic keys are a 503, not an empty set of bindings",
                  lambda: eq((keys[0], "keys" in keys[1]), (503, False)))


def against_simulator():
    codec_checks()
    channel_checks()
    server_checks()

    print("\n== simulator, both slots on VFO")
    with simulator() as port:
        suite(port)

    print("\n== simulator, both slots on memory channels")
    with simulator("memory") as port:
        with r.Radio(port) as rig:
            memory_refusal(rig)
            check("frequency still readable in memory mode",
                  lambda: eq(rig.get_freq(), 145625000))
            check("squelch still writable in memory mode",
                  lambda: eq((rig.set_squelch(4), rig.get_squelch())[1], 4))

    print("\n== simulator, slot B on an unprogrammed memory channel")
    with simulator("memory", "blank") as port:
        with r.Radio(port) as rig:
            rig.select_slot("B")
            check("blank channel reads as no frequency",
                  lambda: eq(rig.get_freq(), None))
            check("blank channel does not crash the decoders",
                  lambda: eq((rig.get_bandwidth(), rig.get_power(),
                              rig.get_ctcss(), rig.get_tone_mode()),
                             (None, None, None, None)))
            check("blank channel snapshot still serves",
                  lambda: eq(rig.snapshot()["frequency"], None))
            check("slot B reports a scan bit; the simulator leaves it clear",
                  lambda: eq(rig.live_state()["scanning"], False))
            rig.select_slot("A")

    print("\n== simulator, fault injection on")
    with simulator("noise") as port:
        suite(port, keypresses=False, pacing=False)

    print("\n== server over HTTP, both slots on VFO")
    with simulator() as port:
        with service(port) as (base, panel):
            http_checks(base)
            http_busy_checks(base, panel)
            http_static_checks(base)

    print("\n== server over HTTP, both slots on memory channels")
    with simulator("memory") as port:
        with service(port) as (base, panel):
            http_memory_checks(base)

    dead_radio_checks()

    print("\n== server over HTTP, starting up")
    with tempfile.TemporaryDirectory() as home:
        with simulator() as port:
            startup_checks(port, os.path.join(home, "cache", "channels.csv"))


def against_radio(port):
    codec_checks()
    channel_checks()
    server_checks()
    print(f"\n== {port}")
    with r.Radio(port) as rig:
        state = rig.live_state()
        print(f"      slot {state['slot']}, "
              f"{'VFO' if state['vfo'] else 'memory channel %d' % state['channel']}")
        bus_checks(rig)
        if not state["vfo"]:
            memory_refusal(rig)
            skip("parameter round trips", "the selected slot is on a memory channel")
            return
        print("-- parameters")
        frequency_check(rig)
        squelch_check(rig)
        volume_check(rig)
        tone_checks(rig)
        record_checks(rig)
        noop_check(rig)
        slot_check(rig)
        skip("offset round trip",
             "sub 1 forces a negative duplex shift that nothing on this bus undoes")
        skip("memory mode refusal", "put the radio on a memory channel and re-run")


def main():
    if len(sys.argv) > 2:
        sys.exit("usage: smoke.py [serial port]")
    if len(sys.argv) == 2:
        against_radio(sys.argv[1])
    else:
        against_simulator()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
