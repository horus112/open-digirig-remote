"""AnyTone AT-778UV / Retevis RT95 control over the RJ45 mic bus (pin 8)."""

from __future__ import annotations

import errno
import threading
import time
from typing import Any, Callable, Optional

import serial

BAUD = 9600

ACK = 0x06
CMD_IDENT = 0x02
CMD_KEY = 0x41
CMD_PARAM = 0x44
CMD_READ = 0x52
REPLY_READ = 0x57
REPLY_IDENT = 0x49
STATUS_LEAD = 0x53

BLOCK = 0x10
RECORD = 32
LEN_READ_REPLY = 22
LEN_STATUS = 14
LEN_IDENT = 16

ADDR_VFO_A = 0x1900
ADDR_VFO_B = 0x1920
ADDR_OCCUPIED = 0x1940
ADDR_SCAN_LIST = 0x1960
ADDR_SETTINGS = 0x3200
ADDR_PKEYS = 0x3210
ADDR_LIVE = 0x3260
CHANNELS = 200
BITMAP = 32

SET_STEP = 0x01
SET_SQUELCH = 0x04
SET_SQUELCH_B = 0x05
SET_VOLUME = 0x06
SET_MAIN = 0x0B
SET_DUAL_WATCH = 0x0C

LIVE_CHAN_A = 0x00
LIVE_MODE_A = 0x01
LIVE_CHAN_B = 0x07
LIVE_MODE_B = 0x08
MODE_B_SCANNING = 0x04
LIVE_BAND = 0x0D

PKEY_NAMES = ("PA", "PB", "PC", "PD")
PKEY_FIRST = 0x04

# The front panel keys at 0x3250 carry the same functions one code lower.
MIC_KEY_FUNCTIONS = {
    0x02: "V/M", 0x03: "SQL", 0x04: "VOL", 0x05: "POW", 0x06: "CDT",
    0x07: "REV", 0x08: "SCN", 0x09: "CAL", 0x0A: "TALK", 0x0B: "BND",
    0x0C: "SFT", 0x0D: "MON", 0x0E: "DIR", 0x0F: "TRF", 0x10: "RDW",
    0x11: "VOX",
}
FUNC_VM = 0x02
FUNC_SCAN = 0x08

REC_FREQ = 0
REC_OFFSET = 4
REC_POWER = 9
REC_DUPLEX = 9
REC_WIDTH = 10
REC_TONE_MODE = 11
REC_RX_CTCSS = 12
REC_TX_CTCSS = 13
REC_RX_DCS = 14
REC_RX_DCS_HI = 15
REC_TX_DCS = 16
REC_TX_DCS_HI = 17
REC_TONE_SQUELCH = 20
REC_NAME = 0x19
NAME_LEN = 5
REC_CUSTOM_CTCSS = 30

ST_COS_A = 2
ST_COS_B = 3
ST_MONITOR = 4

SUB_FREQ = 0
SUB_OFFSET = 1
SUB_BANDWIDTH = 2
SUB_RX_TONE = 3
SUB_TX_TONE = 4
SUB_SQUELCH = 6
SUB_VOLUME = 7
SUB_POWER = 8

RECORD_SUBS = frozenset({SUB_FREQ, SUB_OFFSET, SUB_BANDWIDTH, SUB_RX_TONE,
                         SUB_TX_TONE, SUB_POWER})
SETTINGS_SUBS = frozenset({SUB_SQUELCH, SUB_VOLUME})

TONE_OFF = 0
TONE_CTCSS = 1
TONE_DCS = 2
TONE_MODES = {TONE_OFF: "off", TONE_CTCSS: "ctcss", TONE_DCS: "dcs"}

DUPLEX_NEG = 2
DUPLEX = {0: "simplex", 1: "+", 2: "-", 3: "split"}

# Low nibble of 0x3201, in Hz.
STEPS = {0: 2500, 1: 5000, 2: 6250, 3: 10000, 4: 12500,
         5: 20000, 6: 25000, 7: 30000, 8: 50000}

KEY_STATUS = ord("R")
KEY_SLOT_TOGGLE = ord("/")

# An unmatched key code repeats the previous keypress, so only send known ones.
KEYS = frozenset(b"0123456789ABCD/R")

SQUELCH_MAX = 9
VOLUME_MIN = 1
VOLUME_MAX = 36
MAX_FREQ = 1_000_000_000

# Wire code 0x00..0x32, in tenths of a Hz. Not an index into any standard list.
CTCSS_TONES = (
    625, 670, 693, 719, 744, 770, 797, 825, 854, 885,
    915, 948, 974, 1000, 1035, 1072, 1109, 1148, 1188, 1230,
    1273, 1318, 1365, 1413, 1462, 1514, 1567, 1598, 1622, 1655,
    1679, 1713, 1738, 1773, 1799, 1835, 1862, 1899, 1928, 1966,
    1995, 2035, 2065, 2107, 2181, 2257, 2291, 2336, 2418, 2503,
    2541,
)
# 0x33 selects the custom tone held in the record rather than a table entry.
CTCSS_CUSTOM = 0x33

BANDWIDTHS = {0: 12500, 1: 20000, 2: 25000}
BANDWIDTH_CODES = {hz: code for code, hz in BANDWIDTHS.items()}

POWERS = {0: "low", 1: "medium", 2: "high"}
POWER_CODES = {name: code for code, name in POWERS.items()}

# Firmware tables at 0x0801CD7C, indexed by the band byte at 0x326D.
BAND_LIMITS = {
    0: ((144_000_000, 148_000_000), (430_000_000, 440_000_000)),
    1: ((136_000_000, 174_000_000), (400_000_000, 490_000_000)),
    2: ((144_000_000, 146_000_000), (430_000_000, 440_000_000)),
}
WIDEST_BAND = 1

MEMORY_REFUSAL = ("the selected slot is on a memory channel; 'D' would overwrite "
                  "the stored channel silently, with an ack and no display change")

PORT_TAKEN = ("{port} is already open in another process - a Hamlib backend, "
              "WSJT-X, CHIRP or another copy of this server. Close it and "
              "start again; the bus carries one master only.")
PORT_MISSING = "{port} does not exist; check the cable and the device name"
TAKEN_ERRNOS = frozenset({errno.EBUSY, errno.EACCES, errno.EAGAIN})

MAX_DISCARD = 64
RETRIES = 4
RETRY_DELAY = 0.05

SETTLE = 0.5
SETTLE_STEP = 0.1
WRITE_INTERVAL = 0.5
QUEUED_PRESS = ("a press made while the radio is off its operating screen is "
                "queued and may act later")


class RadioError(Exception):
    pass


class ProtocolError(RadioError):
    pass


class MemoryModeError(RadioError):
    pass


class VerifyError(RadioError):
    pass


def freq_to_bcd(hz: int) -> bytes:
    """Pack a frequency as four BCD bytes of 10 Hz units, most significant first."""
    if hz < 0 or hz >= MAX_FREQ:
        raise ValueError(f"{hz} Hz does not fit four BCD bytes at 10 Hz")
    if hz % 10:
        raise ValueError(f"{hz} Hz is not a multiple of 10 Hz")
    v = hz // 10
    out = bytearray(4)
    for i in (3, 2, 1, 0):
        out[i] = ((v // 10) % 10) << 4 | (v % 10)
        v //= 100
    return bytes(out)


def bcd_to_freq(data: bytes) -> int:
    v = 0
    for b in data[:4]:
        hi, lo = b >> 4, b & 0x0F
        if hi > 9 or lo > 9:
            raise ProtocolError(f"not BCD: {data[:4].hex()}")
        v = v * 100 + hi * 10 + lo
    return v * 10


def record_freq(rec: bytes, at: int) -> Optional[int]:
    """Frequency field of a record, or None when it is unprogrammed."""
    field = rec[at:at + 4]
    if any(b >> 4 > 9 or b & 0x0F > 9 for b in field):
        return None
    return bcd_to_freq(field)


def record_bandwidth(rec: bytes) -> Optional[int]:
    return BANDWIDTHS.get(rec[REC_WIDTH] >> 2 & 3)


def record_power(rec: bytes) -> Optional[str]:
    return POWERS.get(rec[REC_POWER] >> 2 & 3)


def record_tone_mode(rec: bytes, rx: bool) -> int:
    return (rec[REC_TONE_MODE] >> 2 & 3) if rx else (rec[REC_TONE_MODE] & 3)


def record_ctcss(rec: bytes, rx: bool) -> Optional[int]:
    if record_tone_mode(rec, rx) != TONE_CTCSS:
        return None
    code = rec[REC_RX_CTCSS if rx else REC_TX_CTCSS]
    if code == CTCSS_CUSTOM:
        return rec[REC_CUSTOM_CTCSS] | rec[REC_CUSTOM_CTCSS + 1] << 8
    return CTCSS_TONES[code] if code < len(CTCSS_TONES) else None


def record_name(rec: bytes) -> Optional[str]:
    """The five-character name, or None when the channel carries none."""
    raw = bytes(rec[REC_NAME:REC_NAME + NAME_LEN]).rstrip(b"\x00\xff ")
    return raw.decode("ascii", "replace").strip() or None


def record_duplex(rec: bytes) -> Optional[str]:
    return DUPLEX.get(rec[REC_DUPLEX] & 3)


def record_tone_squelch(rec: bytes) -> bool:
    return bool(rec[REC_TONE_SQUELCH] & 1)


def settings_step(block: bytes) -> tuple[int, Optional[int]]:
    """The frequency step's wire code, and its width in Hz if we know it."""
    code = block[SET_STEP] & 0x0F
    return code, STEPS.get(code)


def channel_bit(bitmap: bytes, number: int) -> bool:
    """One channel's bit. Both bitmaps are LSB-first within each byte."""
    index, bit = divmod(number - 1, 8)
    return bool(bitmap[index] >> bit & 1)


def bitmap_channels(bitmap: bytes) -> list:
    return [n for n in range(1, CHANNELS + 1) if channel_bit(bitmap, n)]


def port_error(port: str, exc: OSError) -> str:
    if getattr(exc, "errno", None) == errno.ENOENT:
        return PORT_MISSING.format(port=port)
    if getattr(exc, "errno", None) in TAKEN_ERRNOS or "lock" in str(exc).lower():
        return PORT_TAKEN.format(port=port)
    return f"cannot open {port}: {exc}"


def record_dcs(rec: bytes, rx: bool) -> Optional[dict]:
    if record_tone_mode(rec, rx) != TONE_DCS:
        return None
    lo, hi = (REC_RX_DCS, REC_RX_DCS_HI) if rx else (REC_TX_DCS, REC_TX_DCS_HI)
    return {"code": dcs_from_wire(rec[lo] | (rec[hi] & 1) << 8),
            "invert": bool(rec[hi] & 2)}


def slot_state(live: bytes, is_b: bool) -> dict:
    vfo = bool(live[LIVE_MODE_B if is_b else LIVE_MODE_A] & 1)
    return {
        "slot": "B" if is_b else "A",
        "vfo": vfo,
        "channel": None if vfo else live[LIVE_CHAN_B if is_b else LIVE_CHAN_A] + 1,
    }


def decode_live(settings: bytes, live: bytes) -> dict:
    is_b = bool(settings[SET_MAIN] & 1)
    # A scan on slot A sets no bit anywhere this bus can read, so it is
    # unknown rather than false.
    scanning = bool(live[LIVE_MODE_B] & MODE_B_SCANNING) if is_b else None
    return {
        **slot_state(live, is_b),
        "band_limit": live[LIVE_BAND],
        "dual_watch": bool(settings[SET_DUAL_WATCH] & 1),
        "scanning": scanning,
        "scan_channel": live[LIVE_CHAN_B] + 1 if scanning else None,
        "other": slot_state(live, not is_b),
    }


def decode_keys(block: bytes) -> list:
    keys = []
    for i, name in enumerate(PKEY_NAMES):
        code = block[PKEY_FIRST + i]
        keys.append({"key": name, "code": code,
                     "label": MIC_KEY_FUNCTIONS.get(code, f"0x{code:02x}")})
    return keys


def record_addr(state: dict) -> tuple[int, bool]:
    if state["vfo"]:
        return (ADDR_VFO_B if state["slot"] == "B" else ADDR_VFO_A), True
    channel = state["channel"]
    if not 1 <= channel <= CHANNELS:
        raise ProtocolError(f"memory channel {channel} out of range")
    return (channel - 1) * RECORD, False


def ctcss_to_code(tenths: int) -> int:
    """Wire code for a CTCSS tone given in tenths of a Hz."""
    try:
        return CTCSS_TONES.index(tenths)
    except ValueError:
        raise ValueError(f"{tenths / 10:.1f} Hz is not one of this radio's tones")


def dcs_to_wire(code: int) -> int:
    """Pack a DCS code: its three digits are read as octal."""
    digits = f"{code:03d}"
    if not 0 <= code <= 777 or any(d > "7" for d in digits):
        raise ValueError(f"DCS {code} is not three octal digits")
    return int(digits, 8)


def dcs_from_wire(wire: int) -> int:
    return (wire >> 6 & 7) * 100 + (wire >> 3 & 7) * 10 + (wire & 7)


def check_band(hz: int, band: int) -> None:
    for lo, hi in BAND_LIMITS.get(band, BAND_LIMITS[WIDEST_BAND]):
        if lo <= hz <= hi:
            return
    ranges = " or ".join(f"{lo // 1000000}-{hi // 1000000} MHz"
                         for lo, hi in BAND_LIMITS.get(band, BAND_LIMITS[WIDEST_BAND]))
    raise ValueError(f"{hz} Hz is outside this radio's {ranges}")


def _check_range(name: str, value: int, lo: int, hi: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if not lo <= value <= hi:
        raise ValueError(f"{name} {value} outside {lo}..{hi}")


def _key_frame(code: int) -> bytes:
    return bytes([CMD_KEY, 0x00, 0x01, 0x00, code, 0x00, 0x00, ACK])


class Bus:
    def __init__(self, port: str, timeout: float = 0.6, retries: int = RETRIES):
        self.serial = serial.Serial(port, BAUD, timeout=timeout, write_timeout=timeout)
        self.lock = threading.RLock()
        self.retries = retries

    def close(self) -> None:
        self.serial.close()

    def _read_exact(self, n: int) -> bytes:
        data = self.serial.read(n)
        if len(data) != n:
            raise ProtocolError(f"timed out after {len(data)} of {n} bytes")
        return data

    def _await(self, lead: int, length: int) -> bytes:
        pending = bytearray()
        discarded = 0

        def take(n: int) -> bytes:
            if len(pending) < n:
                pending.extend(self._read_exact(n - len(pending)))
            out = bytes(pending[:n])
            del pending[:n]
            return out

        while discarded < MAX_DISCARD:
            c = take(1)

            if c[0] == STATUS_LEAD:
                head = c + take(1)
                if head[1] != ord("T"):
                    pending[:0] = head[1:]
                    discarded += 1
                    continue
                frame = head + take(LEN_STATUS - 2)
                if frame[-1] != ACK:
                    pending[:0] = frame[1:]
                    discarded += 1
                    continue
                discarded += LEN_STATUS
                if lead == STATUS_LEAD:
                    return frame
                continue

            if c[0] == lead:
                return c + (take(length - 1) if length > 1 else b"")

            discarded += 1

        raise ProtocolError(f"no 0x{lead:02x} frame after {discarded} stray bytes")

    def transaction(self, cmd: bytes, lead: int = 0, reply_len: int = 0,
                    tries: Optional[int] = None,
                    check: Optional[Callable[[bytes, bytes], None]] = None) -> bytes:
        tries = self.retries if tries is None else tries
        failure: Optional[Exception] = None
        for attempt in range(tries):
            if attempt:
                time.sleep(RETRY_DELAY)
            with self.lock:
                self.serial.reset_input_buffer()
                self.serial.write(cmd)
                try:
                    # Every sent byte is echoed before any reply, and a collision
                    # can damage the echo while the command still arrives intact.
                    self._read_exact(len(cmd))
                    if not reply_len:
                        return b""
                    reply = self._await(lead, reply_len)
                    if check is not None:
                        check(cmd, reply)
                    return reply
                except ProtocolError as exc:
                    failure = exc
        raise ProtocolError(f"{cmd.hex()} failed after {tries} attempts: {failure}")


def _check_read_reply(cmd: bytes, reply: bytes) -> None:
    if (reply[0] != REPLY_READ or reply[1] != cmd[1] or reply[2] != cmd[2]
            or reply[3] != BLOCK or reply[-1] != ACK):
        raise ProtocolError(f"read reply does not match request: {reply.hex()}")
    if sum(reply[1:-2]) & 0xFF != reply[-2]:
        raise ProtocolError(f"checksum mismatch: {reply.hex()}")


def _check_ident(cmd: bytes, reply: bytes) -> None:
    if reply[0] != REPLY_IDENT or reply[-1] != ACK:
        raise ProtocolError(f"malformed identify reply: {reply.hex()}")


class Radio:
    def __init__(self, port: str, timeout: float = 0.6, retries: int = RETRIES,
                 on_block: Optional[Callable[[int, bytes], None]] = None,
                 on_param: Optional[Callable[[int], None]] = None):
        self.bus = Bus(port, timeout=timeout, retries=retries)
        self.on_block = on_block
        self.on_param = on_param

    def close(self) -> None:
        self.bus.close()

    def __enter__(self) -> "Radio":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def identify(self) -> dict:
        reply = self.bus.transaction(bytes([CMD_IDENT]), REPLY_IDENT, LEN_IDENT,
                                     check=_check_ident)
        return {
            "model": reply[1:8].rstrip(b"\x00").decode("ascii", "replace"),
            "version": reply[9:15].rstrip(b"\x00").decode("ascii", "replace"),
        }

    def read_block(self, addr: int) -> bytes:
        # A length other than 0x10 returns a well-formed, correctly checksummed
        # frame whose tail is stale buffer content.
        if not 0 <= addr <= 0xFFFF:
            raise ValueError(f"address 0x{addr:x} is outside the 16-bit space")
        cmd = bytes([CMD_READ, addr >> 8, addr & 0xFF, BLOCK])
        data = self.bus.transaction(cmd, REPLY_READ, LEN_READ_REPLY,
                                    check=_check_read_reply)[4:4 + BLOCK]
        if self.on_block is not None:
            self.on_block(addr, data)
        return data

    def status(self) -> dict:
        frame = self._key(KEY_STATUS, STATUS_LEAD, LEN_STATUS)
        return {
            "cos_a": bool(frame[ST_COS_A]),
            "cos_b": bool(frame[ST_COS_B]),
            "monitor": bool(frame[ST_MONITOR]),
        }

    def selected_slot(self) -> str:
        return "B" if self.read_block(ADDR_SETTINGS)[SET_MAIN] & 1 else "A"

    def toggle_slot(self) -> str:
        with self.bus.lock:
            was = self.selected_slot()
            self.press(KEY_SLOT_TOGGLE)
            now = self._settle(self.selected_slot, "B" if was == "A" else "A")
        if now == was:
            raise VerifyError(f"the slot did not toggle within {SETTLE:.1f} s; "
                              f"{QUEUED_PRESS}")
        return now

    def select_slot(self, slot: str) -> None:
        slot = slot.upper()
        if slot not in ("A", "B"):
            raise ValueError("slot must be A or B")
        with self.bus.lock:
            if self.selected_slot() != slot:
                self.toggle_slot()

    def press(self, key: int | str) -> None:
        self._key(ord(key) if isinstance(key, str) else key)

    def _settle(self, read: Callable[[], Any], want: Any) -> Any:
        deadline = time.monotonic() + SETTLE
        got = read()
        while got != want and time.monotonic() < deadline:
            time.sleep(SETTLE_STEP)
            got = read()
        return got

    def live_state(self) -> dict:
        with self.bus.lock:
            settings = self.read_block(ADDR_SETTINGS)
            return decode_live(settings, self.read_block(ADDR_LIVE))

    def key_bindings(self) -> list:
        return decode_keys(self.read_block(ADDR_PKEYS))

    def bitmap(self, addr: int) -> bytes:
        with self.bus.lock:
            return b"".join(self.read_block(addr + at)
                            for at in range(0, BITMAP, BLOCK))

    def channel_record(self, number: int) -> bytes:
        if not 1 <= number <= CHANNELS:
            raise ValueError(f"channel {number} is outside 1..{CHANNELS}")
        with self.bus.lock:
            return self._read_record((number - 1) * RECORD)

    def press_pkey(self, name: str) -> None:
        name = name.upper()
        if name not in PKEY_NAMES:
            raise ValueError(f"key must be one of {', '.join(PKEY_NAMES)}")
        self.press(name[1])

    def set_vfo_mode(self, vfo: bool, key: str) -> None:
        with self.bus.lock:
            if self.live_state()["vfo"] == vfo:
                return
            self.press_pkey(key)
            if self._settle(lambda: self.live_state()["vfo"], vfo) != vfo:
                raise VerifyError(
                    f"{key} did not switch the slot to "
                    f"{'VFO' if vfo else 'memory'} within {SETTLE:.1f} s; "
                    f"{QUEUED_PRESS}")

    def snapshot(self) -> dict:
        with self.bus.lock:
            state = self.live_state()
            addr, _ = record_addr(state)
            rec = self._read_record(addr)
            state.update(self.status())
        state["frequency"] = record_freq(rec, REC_FREQ)
        return state

    def get_freq(self) -> Optional[int]:
        return record_freq(self._record(), REC_FREQ)

    def set_freq(self, hz: int) -> None:
        self._write_record(SUB_FREQ, freq_to_bcd(hz),
                           lambda rec: record_freq(rec, REC_FREQ), hz,
                           guard=lambda state: check_band(hz, state["band_limit"]))

    def get_offset(self) -> Optional[int]:
        return record_freq(self._record(), REC_OFFSET)

    def set_offset(self, hz: int) -> None:
        # Sub 1 also forces a negative shift; no sub-command can undo that.
        self._write_record(SUB_OFFSET, freq_to_bcd(hz), self._decode_offset,
                           (hz, DUPLEX_NEG))

    def get_bandwidth(self) -> Optional[int]:
        return record_bandwidth(self._record())

    def set_bandwidth(self, hz: int) -> None:
        if hz not in BANDWIDTH_CODES:
            raise ValueError(f"bandwidth must be one of {sorted(BANDWIDTH_CODES)}")
        self._write_record(SUB_BANDWIDTH, bytes([BANDWIDTH_CODES[hz], 0, 0, 0]),
                           record_bandwidth, hz)

    def get_power(self) -> Optional[str]:
        return record_power(self._record())

    def set_power(self, level: str) -> None:
        if level not in POWER_CODES:
            raise ValueError(f"power must be one of {sorted(POWER_CODES)}")
        self._write_record(SUB_POWER, bytes([POWER_CODES[level], 0, 0, 0]),
                           record_power, level)

    def get_ctcss(self, rx: bool = False) -> Optional[int]:
        """Tone in tenths of a Hz, or None when that direction is not on CTCSS."""
        return record_ctcss(self._record(), rx)

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        sub = SUB_RX_TONE if rx else SUB_TX_TONE
        data = bytes([TONE_CTCSS, ctcss_to_code(tenths), 0, 0])
        self._write_record(sub, data, lambda rec: record_ctcss(rec, rx), tenths)

    def get_dcs(self, rx: bool = False) -> Optional[dict]:
        return record_dcs(self._record(), rx)

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        sub = SUB_RX_TONE if rx else SUB_TX_TONE
        wire = dcs_to_wire(code)
        data = bytes([TONE_DCS, int(invert), wire & 0xFF, wire >> 8 & 1])
        self._write_record(sub, data, lambda rec: record_dcs(rec, rx),
                           {"code": code, "invert": invert})

    def get_tone_mode(self, rx: bool = False) -> Optional[str]:
        return TONE_MODES.get(record_tone_mode(self._record(), rx))

    def set_tone_off(self, rx: bool = False) -> None:
        sub = SUB_RX_TONE if rx else SUB_TX_TONE
        self._write_record(sub, bytes([TONE_OFF, 0, 0, 0]),
                           lambda rec: record_tone_mode(rec, rx), TONE_OFF)

    def get_squelch(self) -> int:
        return self.read_block(ADDR_SETTINGS)[SET_SQUELCH]

    def set_squelch(self, level: int) -> None:
        # The wire does not clamp: 'd 6 ff' stores 0xff verbatim.
        _check_range("squelch", level, 0, SQUELCH_MAX)
        self._write_settings(SUB_SQUELCH, bytes([level, 0, 0, 0]),
                             lambda s: s[SET_SQUELCH], level)

    def get_volume(self) -> int:
        return self.read_block(ADDR_SETTINGS)[SET_VOLUME]

    def set_volume(self, level: int) -> None:
        _check_range("volume", level, VOLUME_MIN, VOLUME_MAX)
        self._write_settings(SUB_VOLUME, bytes([level, 0, 0, 0]),
                             lambda s: s[SET_VOLUME], level)

    def _key(self, code: int, lead: int = 0, reply_len: int = 0) -> bytes:
        if code not in KEYS:
            raise ValueError(f"key 0x{code:02x} is not in the radio's table")
        # Keys are toggles, so a retry undoes the press. 'R' is the one code
        # that posts no UI event and may therefore be repeated.
        tries = self.bus.retries if code == KEY_STATUS else 1
        return self.bus.transaction(_key_frame(code), lead, reply_len, tries=tries)

    def _target(self) -> tuple[int, bool]:
        return record_addr(self.live_state())

    def _record(self) -> bytes:
        with self.bus.lock:
            addr, _ = self._target()
            return self._read_record(addr)

    def _read_record(self, addr: int) -> bytes:
        return self.read_block(addr) + self.read_block(addr + BLOCK)

    def _param(self, sub: int, data: bytes, addr: Optional[int]) -> None:
        if sub not in RECORD_SUBS | SETTINGS_SUBS:
            raise ValueError(f"unknown 'D' sub-command {sub}")
        # Rigidly seven bytes: a short frame draws no ack and the radio then
        # swallows whatever is sent next.
        if len(data) != 4:
            raise ValueError("a 'D' frame carries exactly four data bytes")
        with self.bus.lock:
            if sub in RECORD_SUBS:
                # 'D' carries no target, so re-resolve immediately before every
                # attempt: the operator can move the slot at any moment.
                target, is_vfo = self._target()
                if not is_vfo or target != addr:
                    raise MemoryModeError(MEMORY_REFUSAL)
            self.bus.transaction(bytes([CMD_PARAM, sub]) + data + bytes([ACK]),
                                 ACK, 1, tries=1)
        if self.on_param is not None:
            self.on_param(sub)

    def _write(self, sub: int, data: bytes, read: Callable[[], bytes],
               decode: Callable[[bytes], object], want: object,
               addr: Optional[int] = None) -> None:
        got = decode(read())
        failure: Optional[ProtocolError] = None
        for attempt in range(self.bus.retries):
            if got == want:
                return
            if attempt:
                time.sleep(WRITE_INTERVAL)
            try:
                self._param(sub, data, addr)
                failure = None
            except ProtocolError as exc:
                failure = exc
            got = decode(read())
        if got == want:
            return
        if failure is not None:
            raise failure
        raise VerifyError(f"sub {sub}: wrote {want!r}, read back {got!r}")

    def _write_record(self, sub: int, data: bytes,
                      decode: Callable[[bytes], object], want: object,
                      guard: Optional[Callable[[dict], None]] = None) -> None:
        if sub not in RECORD_SUBS:
            raise ValueError(f"sub-command {sub} does not write the record")
        with self.bus.lock:
            state = self.live_state()
            addr, is_vfo = record_addr(state)
            if not is_vfo:
                raise MemoryModeError(MEMORY_REFUSAL)
            if guard is not None:
                guard(state)
            self._write(sub, data, lambda: self._read_record(addr), decode, want, addr)

    def _write_settings(self, sub: int, data: bytes,
                        decode: Callable[[bytes], object], want: object) -> None:
        if sub not in SETTINGS_SUBS:
            raise ValueError(f"sub-command {sub} does not write the settings block")
        with self.bus.lock:
            self._write(sub, data, lambda: self.read_block(ADDR_SETTINGS), decode, want)

    @staticmethod
    def _decode_offset(rec: bytes) -> tuple[Optional[int], int]:
        return record_freq(rec, REC_OFFSET), rec[REC_DUPLEX] & 3

