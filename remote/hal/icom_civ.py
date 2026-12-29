"""Native Icom CI-V CAT & Spectrum Scope (`0x27`) backend (IC-7300 / IC-705 / IC-9700).

Provides:
- Pure CI-V frame & BCD codec helpers (`encode_bcd_freq`, `decode_bcd_freq`, etc.)
- `CivSpectrumAssembler`: reassembles IC-7300/705/9700 `0x27 0x00` 11-segment
  spectrum packets into normalized 475-bin frames (values 0..160)
- `IcomCivCatBackend`: direct pyserial CI-V driver (115200 baud, configurable CI-V
  address default `0x94`) with full CAT + throttled 10–15 FPS spectrum streaming
- `MockIcomCivCatBackend`: realistic 10 FPS animated 475-bin HF spectrum simulator
  with fixed-frequency SSB/CW/FT8 stations that pan naturally as VFO tunes
"""

from __future__ import annotations

import base64
import contextlib
import itertools
import logging
import math
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from remote.hal.backends import (
    CatBackend,
    MockHamlibCatBackend,
    default_passband_for_mode,
)
from remote.hal.interfaces import (
    BusHealth,
    PowerLevel,
    RadioError,
    RadioSnapshot,
    RadioStatus,
    SlotName,
    ToneState,
)

logger = logging.getLogger(__name__)

CIV_PREAMBLE = b"\xfe\xfe"
CIV_EOM = 0xFD
CIV_OK = 0xFB
CIV_NG = 0xFA
DEFAULT_CONTROLLER_ADDR = 0xE0
DEFAULT_IC7300_ADDR = 0x94
SPECTRUM_NUM_BINS = 475
SPECTRUM_MAX_VAL = 160

SpectrumCallback = Callable[[dict[str, Any]], None]

# Valid IC-7300 / IC-705 / IC-9700 half-spans in Hz (Center mode ±span)
VALID_HALF_SPANS_HZ: tuple[int, ...] = (
    2_500,
    5_000,
    10_000,
    25_000,
    50_000,
    100_000,
    250_000,
    500_000,
)


# ---------------------------------------------------------------------------
# 1. CI-V Binary & BCD Codec Helpers
# ---------------------------------------------------------------------------


def _to_bcd_byte(val: int) -> int:
    v = int(val)
    if v < 0 or v > 99:
        raise ValueError(f"BCD byte out of range (0..99): {val}")
    return ((v // 10) << 4) | (v % 10)


def _from_bcd_byte(byte: int) -> int:
    hi = (byte >> 4) & 0x0F
    lo = byte & 0x0F
    if hi > 9 or lo > 9:
        raise ValueError(f"Invalid BCD byte: 0x{byte:02X}")
    return hi * 10 + lo


def encode_bcd_freq(hz: int) -> bytes:
    """Encode frequency in Hz into 5-byte little-endian Icom CI-V BCD format.

    Example: `14_200_000` Hz ("0014200000") -> `bytes([0x00, 0x00, 0x20, 0x14, 0x00])`.
    """
    freq = int(hz)
    if freq < 0 or freq > 9_999_999_999:
        raise ValueError(f"CI-V frequency out of range: {hz}")
    digits = f"{freq:010d}"
    out = bytearray(5)
    # Pair digits from least significant (Hz/10Hz) to most significant (100MHz/1GHz)
    for i in range(5):
        pair = int(digits[8 - 2 * i : 10 - 2 * i])
        out[i] = _to_bcd_byte(pair)
    return bytes(out)


def decode_bcd_freq(data: bytes) -> int:
    """Decode 5-byte little-endian Icom CI-V BCD frequency into integer Hz."""
    if len(data) < 5:
        raise ValueError(f"Expected at least 5 BCD bytes, got {len(data)}")
    total = 0
    mult = 1
    for i in range(5):
        total += _from_bcd_byte(data[i]) * mult
        mult *= 100
    return total


def encode_bcd_u16(val: int) -> bytes:
    """Encode 0..9999 integer into 2-byte big-endian Icom CI-V BCD (e.g. 0..255 levels)."""
    v = int(val)
    if v < 0 or v > 9999:
        raise ValueError(f"CI-V u16 BCD out of range: {val}")
    return bytes([_to_bcd_byte(v // 100), _to_bcd_byte(v % 100)])


def decode_bcd_u16(data: bytes) -> int:
    """Decode 2-byte big-endian Icom CI-V BCD integer (0..9999)."""
    if len(data) < 2:
        raise ValueError(f"Expected 2 BCD bytes, got {len(data)}")
    return _from_bcd_byte(data[0]) * 100 + _from_bcd_byte(data[1])


def encode_bcd_ref_level(ref_db: float) -> bytes:
    """Encode `-20.0..+20.0` dB scope reference level for `0x27 0x19 0x00`."""
    clamped = max(-20.0, min(20.0, float(ref_db)))
    sign = 0x01 if clamped < 0 else 0x00
    tenths = round(abs(clamped) * 10)  # e.g., 12.5 dB -> 125 -> 0x12 0x50
    whole = tenths // 10
    frac = tenths % 10
    return bytes([_to_bcd_byte(whole), (frac << 4), sign])


def decode_swr_raw(raw: int) -> float:
    """Map Icom IC-7300/705/9700 `0x15 0x12` raw meter reading (0..255) to SWR (1.0..10.0)."""
    v = max(0, min(255, int(raw)))
    # Standard Icom calibration points: 0->1.0, 48->1.5, 80->2.0, 120->3.0, 255->10.0
    points = ((0, 1.0), (48, 1.5), (80, 2.0), (120, 3.0), (255, 10.0))
    for (x0, y0), (x1, y1) in itertools.pairwise(points):
        if v <= x1:
            t = (v - x0) / max(1, x1 - x0)
            return round(y0 + (y1 - y0) * t, 2)
    return 10.0


def decode_smeter_raw(raw: int) -> float:
    """Map Icom `0x15 0x02` raw S-meter reading (0..241) to dB relative to S9 (-54..+40)."""
    v = max(0, min(255, int(raw)))
    if v <= 120:
        return round(-54.0 + (v / 120.0) * 54.0, 1)
    return round(((v - 120.0) / 121.0) * 40.0, 1)


def build_civ_frame(
    to_addr: int,
    from_addr: int,
    cmd: int,
    payload: bytes = b"",
) -> bytes:
    """Construct one complete `FE FE <to> <from> <cmd> <payload> FD` CI-V packet."""
    return bytes([0xFE, 0xFE, to_addr & 0xFF, from_addr & 0xFF, cmd & 0xFF]) + payload + bytes([CIV_EOM])


def parse_civ_frames(buf: bytearray) -> list[tuple[int, int, int, bytes]]:
    """Extract all complete CI-V frames from `buf`, consuming parsed bytes in place.

    Returns list of `(to_addr, from_addr, cmd, data_bytes)`.
    """
    frames: list[tuple[int, int, int, bytes]] = []
    while True:
        start = buf.find(CIV_PREAMBLE)
        if start < 0:
            # Keep single trailing 0xFE in case preamble spans reads
            if buf.endswith(b"\xfe"):
                del buf[:-1]
            else:
                buf.clear()
            break
        if start > 0:
            del buf[:start]

        # Skip any extra leading 0xFE wake-up bytes while keeping two preamble bytes
        while len(buf) >= 3 and buf[2] == 0xFE:
            del buf[0]

        end = buf.find(bytes([CIV_EOM]), 2)
        if end < 0:
            # Wait for more bytes (cap runaway garbage buffer)
            if len(buf) > 4096:
                del buf[:-2]
            break

        raw = bytes(buf[2:end])
        del buf[: end + 1]
        if len(raw) >= 3:
            to_addr = raw[0]
            from_addr = raw[1]
            cmd = raw[2]
            data = raw[3:]
            frames.append((to_addr, from_addr, cmd, data))
    return frames


# ---------------------------------------------------------------------------
# 2. Spectrum Scope (`0x27 0x00`) Segment Assembler (11 Segments -> 475 Bins)
# ---------------------------------------------------------------------------


@dataclass
class SpectrumFrame:
    """Assembled 475-bin RF spectrum scope frame ready for WebSocket broadcast."""

    start_hz: int
    end_hz: int
    center_hz: int
    span_hz: int
    mode: str  # "center" or "fixed"
    bins: bytes  # 475 uint8 values in 0..160
    ref_level_db: float = 0.0
    out_of_range: bool = False

    def to_ws_dict(self) -> dict[str, Any]:
        return {
            "start_hz": self.start_hz,
            "end_hz": self.end_hz,
            "center_hz": self.center_hz,
            "span_hz": self.span_hz,
            "mode": self.mode,
            "num_bins": len(self.bins),
            "max_val": SPECTRUM_MAX_VAL,
            "ref_level_db": self.ref_level_db,
            "out_of_range": self.out_of_range,
            "bins_b64": base64.b64encode(self.bins).decode("ascii"),
        }


def _normalize_bins_475(raw: bytes) -> bytes:
    """Normalize assembled spectrum amplitudes to exact 475 bins clamped to 0..160."""
    n = len(raw)
    if n == SPECTRUM_NUM_BINS:
        return bytes(min(SPECTRUM_MAX_VAL, b) for b in raw)
    if n == 0:
        return bytes(SPECTRUM_NUM_BINS)
    out = bytearray(SPECTRUM_NUM_BINS)
    for i in range(SPECTRUM_NUM_BINS):
        idx = min(n - 1, int(i * n / SPECTRUM_NUM_BINS))
        out[i] = min(SPECTRUM_MAX_VAL, raw[idx])
    return bytes(out)


class CivSpectrumAssembler:
    """Reassembles multi-segment Icom `0x27 0x00` CI-V spectrum frames into 475 bins."""

    def __init__(self, *, ref_level_db: float = 0.0) -> None:
        self._ref_level_db = float(ref_level_db)
        self._expected_max: int = 0
        self._mode: str = "center"
        self._start_hz: int = 0
        self._end_hz: int = 0
        self._center_hz: int = 0
        self._span_hz: int = 100_000
        self._out_of_range: bool = False
        self._segments: dict[int, bytes] = {}
        self._has_header: bool = False

    def set_ref_level_db(self, ref_db: float) -> None:
        self._ref_level_db = float(ref_db)

    def reset(self) -> None:
        self._segments.clear()
        self._has_header = False
        self._expected_max = 0

    def feed_subcommand_data(self, data: bytes) -> SpectrumFrame | None:
        """Feed payload of a CI-V `0x27 0x00` packet (bytes after `0x27 0x00`).

        IC-7300 / IC-705 / IC-9700 layout:
        - `data[0]`: receiver (`0x00` Main)
        - `data[1]`: division number (BCD `0x01..0x11` -> 1..11)
        - `data[2]`: division max (BCD `0x11` -> 11)
        - If div == 1:
          - `data[3]`: scope mode (`0x00` center, `0x01` fixed/edge)
          - `data[4:9]`: 5-byte BCD freq (center or lower edge)
          - `data[9:14]`: 5-byte BCD freq (half-span or upper edge)
          - `data[14]`: out-of-range flag (`0x00`/`0x01`)
          - `data[15:]`: optional amplitude bytes (empty on IC-7300)
        - If div >= 2:
          - `data[3:]`: amplitude bytes (50 bytes for seg 2..10, 25 bytes for seg 11 -> 475 total)
        """
        if len(data) < 4:
            return None
        try:
            div_num = _from_bcd_byte(data[1])
            div_max = _from_bcd_byte(data[2])
        except ValueError:
            return None
        if div_num < 1 or div_max < 1 or div_num > div_max:
            return None

        if div_num == 1:
            if len(data) < 15:
                return None
            self._segments.clear()
            self._expected_max = div_max
            mode_byte = data[3]
            try:
                f1 = decode_bcd_freq(data[4:9])
                f2 = decode_bcd_freq(data[9:14])
            except ValueError:
                self.reset()
                return None
            self._out_of_range = data[14] != 0
            if mode_byte == 0x00:
                # Center mode: f1 = center_hz, f2 = half_span_hz
                self._mode = "center"
                half_span = max(1_000, f2)
                self._center_hz = f1
                self._start_hz = max(0, f1 - half_span)
                self._end_hz = f1 + half_span
                self._span_hz = half_span * 2
            else:
                # Fixed / Edge mode: f1 = lower_edge_hz, f2 = upper_edge_hz
                self._mode = "fixed"
                self._start_hz = min(f1, f2)
                self._end_hz = max(f1, f2)
                self._center_hz = (self._start_hz + self._end_hz) // 2
                self._span_hz = max(1_000, self._end_hz - self._start_hz)
            self._has_header = True
            if len(data) > 15:
                self._segments[1] = bytes(data[15:])
            if div_max == 1:
                return self._finalize()
            return None

        if not self._has_header or div_max != self._expected_max:
            return None

        self._segments[div_num] = bytes(data[3:])
        if div_num == div_max:
            # Require contiguous data segments 2..div_max
            missing = [idx for idx in range(2, div_max + 1) if idx not in self._segments]
            if missing:
                self.reset()
                return None
            return self._finalize()
        return None

    def _finalize(self) -> SpectrumFrame:
        ordered = bytearray()
        for idx in sorted(self._segments.keys()):
            ordered.extend(self._segments[idx])
        frame = SpectrumFrame(
            start_hz=self._start_hz,
            end_hz=self._end_hz,
            center_hz=self._center_hz,
            span_hz=self._span_hz,
            mode=self._mode,
            bins=_normalize_bins_475(bytes(ordered)),
            ref_level_db=self._ref_level_db,
            out_of_range=self._out_of_range,
        )
        self.reset()
        return frame


# ---------------------------------------------------------------------------
# 3. Real Native Icom CI-V Backend (pyserial)
# ---------------------------------------------------------------------------


class IcomCivCatBackend(CatBackend):
    """Direct pyserial Icom CI-V CAT & Spectrum Scope backend (IC-7300 / IC-705 / IC-9700)."""

    driver_name = "icom_civ"
    is_mock = False

    # CI-V operating mode codes
    _MODE_TO_CIV: ClassVar[dict[str, tuple[int, int]]] = {
        # mode_name -> (civ_mode_byte, data_mode_flag)
        "LSB": (0x00, 0x00),
        "USB": (0x01, 0x00),
        "AM": (0x02, 0x00),
        "CW": (0x03, 0x00),
        "RTTY": (0x04, 0x00),
        "FM": (0x05, 0x00),
        "NFM": (0x05, 0x00),
        "CWR": (0x07, 0x00),
        "DATA-L": (0x00, 0x01),
        "DATA-LSB": (0x00, 0x01),
        "PKTLSB": (0x00, 0x01),
        "DATA-U": (0x01, 0x01),
        "DATA-USB": (0x01, 0x01),
        "PKTUSB": (0x01, 0x01),
    }

    _CIV_TO_MODE: ClassVar[dict[tuple[int, int], str]] = {
        (0x00, 0x00): "LSB",
        (0x01, 0x00): "USB",
        (0x02, 0x00): "AM",
        (0x03, 0x00): "CW",
        (0x04, 0x00): "RTTY",
        (0x05, 0x00): "FM",
        (0x07, 0x00): "CWR",
        (0x00, 0x01): "DATA-L",
        (0x01, 0x01): "DATA-U",
    }

    def __init__(
        self,
        *,
        serial_port: str = "/dev/ttyUSB0",
        baudrate: int = 115200,
        civ_address: int = DEFAULT_IC7300_ADDR,
        controller_address: int = DEFAULT_CONTROLLER_ADDR,
        timeout_s: float = 0.8,
        scope_enabled: bool = True,
        max_scope_fps: float = 12.0,
        model_name: str = "Icom CI-V Transceiver",
        serial_factory: Callable[..., Any] | None = None,
        reconnect_interval_s: float = 0.4,
    ) -> None:
        self._port = serial_port
        self._baudrate = int(baudrate)
        self._civ_addr = int(civ_address) & 0xFF
        self._ctrl_addr = int(controller_address) & 0xFF
        self._timeout_s = float(timeout_s)
        self._scope_enabled = bool(scope_enabled)
        self._min_scope_interval_s = 1.0 / max(1.0, min(15.0, float(max_scope_fps)))
        self._model = model_name
        self._serial_factory = serial_factory
        self._reconnect_interval_s = max(0.02, float(reconnect_interval_s))

        self._lock = threading.RLock()
        self._cmd_lock = threading.Lock()
        self._ser: Any = None
        self._connected = False
        self._serial_broken = False
        self._pending_ptt_off = False
        self._stop_event = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._resp_queue: queue.Queue[tuple[int, bytes]] = queue.Queue(maxsize=64)

        self._consecutive_failures = 0
        self._last_ok_at: float | None = None
        self._last_error: str | None = None

        # Cached radio state
        self._freq_hz: int = 14_200_000
        self._mode: str = "USB"
        self._passband_hz: int = 2400
        self._filter_num: int = 2  # FIL1=1, FIL2=2, FIL3=3
        self._offset_hz: int = 0
        self._duplex: str = "simplex"
        self._power: PowerLevel = "medium"
        self._rf_power_percent: int = 50
        self._squelch: int = 0
        self._volume: int = 18
        self._tx_tone = ToneState()
        self._rx_tone = ToneState()
        self._slot: SlotName = "A"
        self._ptt_active: bool = False
        self._cos_active: bool = False
        self._s_meter_db: float | None = None
        self._swr: float | None = None
        self._atu_enabled: bool = False
        self._preamp: bool = False
        self._att: bool = False
        self._nb: bool = False
        self._nr: bool = False
        self._split: bool = False

        # Spectrum state
        self._half_span_hz: int = 50_000
        self._ref_level_db: float = 0.0
        self._assembler = CivSpectrumAssembler(ref_level_db=0.0)
        self._spectrum_cb: SpectrumCallback | None = None
        self._last_scope_emit_at: float = 0.0

    def set_spectrum_callback(self, callback: SpectrumCallback | None) -> None:
        with self._lock:
            self._spectrum_cb = callback

    def _open_serial(self) -> Any:
        if self._serial_factory is not None:
            return self._serial_factory(
                port=self._port,
                baudrate=self._baudrate,
                timeout=0.05,
            )
        import serial  # type: ignore[import-untyped]

        # Pre-clear DTR/RTS before open() so reconnecting never pulses USB SEND on Windows CP210x
        ser = serial.Serial()
        ser.port = self._port
        ser.baudrate = self._baudrate
        ser.bytesize = serial.EIGHTBITS
        ser.parity = serial.PARITY_NONE
        ser.stopbits = serial.STOPBITS_ONE
        ser.timeout = 0.05
        ser.rtscts = False
        ser.dsrdtr = False
        ser.dtr = False
        ser.rts = False
        ser.open()
        return ser

    def _invalidate_serial(self, reason: str) -> None:
        """Close a broken/disconnected serial handle (e.g. Windows ClearCommError after RF reset)."""
        with self._lock:
            was_broken = self._serial_broken
            ser = self._ser
            self._ser = None
            self._serial_broken = True
            self._consecutive_failures += 1
            self._last_error = reason
        if ser is not None:
            with contextlib.suppress(Exception):
                ser.close()
        if not was_broken:
            logger.warning(
                "Icom CI-V serial link lost on %s (%s) — scheduling auto-reconnect",
                self._port,
                reason,
            )

    def _try_reconnect_serial(self) -> bool:
        """Attempt to reopen the serial port after a USB/RF drop and flush fail-safe PTT OFF."""
        with self._lock:
            if not self._connected or self._stop_event.is_set():
                return False
            if self._ser is not None and not self._serial_broken:
                return True
            old_ser = self._ser
            self._ser = None

        if old_ser is not None:
            with contextlib.suppress(Exception):
                old_ser.close()

        try:
            new_ser = self._open_serial()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._consecutive_failures += 1
                self._last_error = str(exc)
            return False

        with self._lock:
            if not self._connected or self._stop_event.is_set():
                with contextlib.suppress(Exception):
                    new_ser.close()
                return False
            self._ser = new_ser
            self._serial_broken = False
            self._consecutive_failures = 0
            self._last_error = None
            self._assembler.reset()
            need_ptt_off = self._pending_ptt_off or not self._ptt_active
            scope_on = self._scope_enabled

        logger.info("Icom CI-V serial link reconnected on %s", self._port)

        # Fail-safe: immediately unkey transceiver on reconnect if PTT should be OFF
        if need_ptt_off:
            ptt_off_frame = build_civ_frame(self._civ_addr, self._ctrl_addr, 0x1C, b"\x00\x00")
            try:
                with self._cmd_lock:
                    new_ser.write(ptt_off_frame)
                    time.sleep(0.05)
                    new_ser.write(ptt_off_frame)
                with self._lock:
                    self._pending_ptt_off = False
                logger.warning("Sent fail-safe CI-V PTT OFF immediately after %s reconnect", self._port)
            except Exception as exc:  # noqa: BLE001
                self._invalidate_serial(str(exc))
                return False

        if scope_on:
            with contextlib.suppress(Exception), self._cmd_lock:
                new_ser.write(build_civ_frame(self._civ_addr, self._ctrl_addr, 0x27, b"\x10\x01"))
                new_ser.write(build_civ_frame(self._civ_addr, self._ctrl_addr, 0x27, b"\x11\x01"))
        return True

    def connect(self) -> None:
        with self._lock:
            if self._connected:
                return
            if not self._port:
                raise RadioError("CI-V Serial-Port ist nicht konfiguriert.")
            try:
                self._ser = self._open_serial()
            except Exception as exc:
                self._last_error = str(exc)
                raise RadioError(f"Icom CI-V Port '{self._port}' konnte nicht geöffnet werden: {exc}") from exc

            self._stop_event.clear()
            self._serial_broken = False
            self._pending_ptt_off = False
            self._connected = True
            self._reader_thread = threading.Thread(
                target=self._reader_loop,
                name="icom-civ-reader",
                daemon=True,
            )
            self._reader_thread.start()

        # Best-effort initial sync + optional Spectrum Scope output enable
        with contextlib.suppress(RadioError):
            self._read_frequency()
        with contextlib.suppress(RadioError):
            self._read_mode()
        if self._scope_enabled:
            with contextlib.suppress(RadioError):
                self._transact(0x27, b"\x10\x01")  # Scope ON
                self._transact(0x27, b"\x11\x01")  # Scope Data Output ON

    def close(self) -> None:
        with self._lock:
            was_connected = self._connected
            if was_connected and self._ser is not None:
                # Fail-safe: PTT OFF + Scope Data Output OFF
                with contextlib.suppress(Exception):
                    self._ser.write(build_civ_frame(self._civ_addr, self._ctrl_addr, 0x1C, b"\x00\x00"))
                if self._scope_enabled:
                    with contextlib.suppress(Exception):
                        self._ser.write(build_civ_frame(self._civ_addr, self._ctrl_addr, 0x27, b"\x11\x00"))
            self._ptt_active = False
            self._pending_ptt_off = False
            self._connected = False
            self._serial_broken = False
            self._stop_event.set()
            ser = self._ser
            self._ser = None
            thread = self._reader_thread
            self._reader_thread = None

        if ser is not None:
            with contextlib.suppress(Exception):
                ser.close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)

    def _reader_loop(self) -> None:
        buf = bytearray()
        while not self._stop_event.is_set():
            ser = self._ser
            if ser is None:
                if not self._connected:
                    break
                if self._stop_event.wait(self._reconnect_interval_s):
                    break
                self._try_reconnect_serial()
                buf.clear()
                continue
            try:
                waiting = getattr(ser, "in_waiting", 0)
                chunk = ser.read(max(1, min(2048, waiting or 64)))
            except Exception as exc:  # noqa: BLE001
                if not self._stop_event.is_set():
                    self._invalidate_serial(str(exc))
                    buf.clear()
                continue

            if not chunk:
                continue
            buf.extend(chunk)
            for to_addr, from_addr, cmd, data in parse_civ_frames(buf):
                # Ignore echoed commands originated by us
                if from_addr == self._ctrl_addr:
                    continue
                if to_addr not in (self._ctrl_addr, 0x00):
                    continue
                self._handle_incoming_frame(cmd, data)

    def _handle_incoming_frame(self, cmd: int, data: bytes) -> None:
        # Unsolicited Spectrum Scope data: cmd=0x27, subcmd=0x00
        if cmd == 0x27 and data.startswith(b"\x00"):
            frame = self._assembler.feed_subcommand_data(data[1:])
            if frame is not None:
                now = time.monotonic()
                if now - self._last_scope_emit_at >= self._min_scope_interval_s:
                    self._last_scope_emit_at = now
                    cb = self._spectrum_cb
                    if cb is not None:
                        try:
                            cb(frame.to_ws_dict())
                        except Exception:
                            logger.debug("Spectrum callback failed", exc_info=True)
            return

        # Unsolicited CI-V transceive frequency / mode updates
        if cmd == 0x00 and len(data) >= 5:
            with contextlib.suppress(ValueError):
                self._freq_hz = decode_bcd_freq(data[:5])
            return
        if cmd == 0x01 and len(data) >= 1:
            mode_name = self._CIV_TO_MODE.get((data[0], 0x00))
            if mode_name:
                self._mode = mode_name
            return

        try:
            self._resp_queue.put_nowait((cmd, data))
        except queue.Full:
            with contextlib.suppress(queue.Empty):
                self._resp_queue.get_nowait()
            with contextlib.suppress(queue.Full):
                self._resp_queue.put_nowait((cmd, data))

    def _transact(
        self,
        cmd: int,
        payload: bytes = b"",
        *,
        expect_cmd: int | None = None,
        timeout_s: float | None = None,
    ) -> tuple[int, bytes]:
        """Send one CI-V command and wait for matching response or ACK/NAK."""
        if not self._connected:
            raise RadioError("Icom CI-V ist nicht verbunden.")
        if self._ser is None and not self._try_reconnect_serial():
            raise RadioError(f"Icom CI-V Port '{self._port}' getrennt (Warte auf Reconnect).")

        with self._cmd_lock:
            ser = self._ser
            if ser is None:
                raise RadioError(f"Icom CI-V Port '{self._port}' ist derzeit nicht verfügbar.")
            # Drain stale responses
            while True:
                try:
                    self._resp_queue.get_nowait()
                except queue.Empty:
                    break

            frame = build_civ_frame(self._civ_addr, self._ctrl_addr, cmd, payload)
            try:
                ser.write(frame)
            except Exception as exc:
                self._invalidate_serial(str(exc))
                raise RadioError(f"CI-V Schreibfehler: {exc}") from exc

            deadline = time.monotonic() + (self._timeout_s if timeout_s is None else float(timeout_s))
            want = cmd if expect_cmd is None else expect_cmd
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self._consecutive_failures += 1
                    self._last_error = f"CI-V Timeout bei Befehl 0x{cmd:02X}"
                    raise RadioError(self._last_error)
                try:
                    rcmd, rdata = self._resp_queue.get(timeout=min(0.05, rem))
                except queue.Empty:
                    continue

                if rcmd == CIV_NG:
                    raise RadioError(f"Transceiver lehnte CI-V-Befehl 0x{cmd:02X} ab (NAK)")
                if rcmd in (want, CIV_OK):
                    self._consecutive_failures = 0
                    self._last_ok_at = time.monotonic()
                    self._last_error = None
                    return rcmd, rdata

    def _read_frequency(self) -> int:
        rcmd, rdata = self._transact(0x03)
        if rcmd == 0x03 and len(rdata) >= 5:
            self._freq_hz = decode_bcd_freq(rdata[:5])
        return self._freq_hz

    def _read_mode(self) -> str:
        rcmd, rdata = self._transact(0x04)
        if rcmd == 0x04 and len(rdata) >= 1:
            mode_code = rdata[0]
            fil = rdata[1] if len(rdata) >= 2 else 2
            self._filter_num = max(1, min(3, fil))
            self._mode = self._CIV_TO_MODE.get((mode_code, 0x00), self._mode)
            self._passband_hz = self._passband_for_filter(self._mode, self._filter_num)
        return self._mode

    @staticmethod
    def _filter_num_for_passband(mode: str, passband_hz: int) -> int:
        m = mode.upper()
        if m in ("CW", "CWR"):
            return 1 if passband_hz >= 800 else (2 if passband_hz >= 400 else 3)
        if m in ("FM", "NFM", "PKTFM"):
            return 1 if passband_hz >= 12000 else (2 if passband_hz >= 8000 else 3)
        if m == "AM":
            return 1 if passband_hz >= 7500 else (2 if passband_hz >= 4500 else 3)
        return 1 if passband_hz >= 2700 else (2 if passband_hz >= 2000 else 3)

    @staticmethod
    def _passband_for_filter(mode: str, fil: int) -> int:
        m = mode.upper()
        if m in ("CW", "CWR"):
            return {1: 1000, 2: 500, 3: 250}.get(fil, 500)
        if m in ("FM", "NFM", "PKTFM"):
            return {1: 15000, 2: 10000, 3: 6000}.get(fil, 10000)
        if m == "AM":
            return {1: 9000, 2: 6000, 3: 3000}.get(fil, 6000)
        if m in ("DATA-U", "DATA-L", "DATA-USB", "DATA-LSB", "PKTUSB"):
            return {1: 3000, 2: 2400, 3: 500}.get(fil, 2400)
        return {1: 3000, 2: 2400, 3: 1800}.get(fil, 2400)

    def identify(self) -> dict[str, str]:
        return {"model": self._model, "version": f"CI-V 0x{self._civ_addr:02X}"}

    def get_status(self) -> RadioStatus:
        if self._connected:
            with contextlib.suppress(RadioError):
                rcmd, rdata = self._transact(0x15, b"\x01")
                if rcmd == 0x15 and len(rdata) >= 2 and rdata[0] == 0x01:
                    self._cos_active = rdata[1] != 0
        return RadioStatus(cos_a=self._cos_active, cos_b=False, monitor=False)

    def get_snapshot(self) -> RadioSnapshot:
        if self._connected:
            with contextlib.suppress(RadioError):
                self._read_frequency()
            with contextlib.suppress(RadioError):
                self.get_s_meter_db()
        status = self.get_status()
        return RadioSnapshot(
            model=self._model,
            version=f"CI-V 0x{self._civ_addr:02X}",
            slot=self._slot,
            vfo=True,
            channel=None,
            band_limit=0,
            dual_watch=False,
            scanning=False,
            frequency_hz=self._freq_hz,
            offset_hz=self._offset_hz,
            duplex=self._duplex,
            bandwidth_hz=self._passband_hz,
            power=self._power,
            tx_tone=self._tx_tone,
            rx_tone=self._rx_tone,
            squelch=self._squelch,
            volume=self._volume,
            step_hz=100,
            cos_a=status.cos_a,
            cos_b=False,
            monitor=False,
            other_slot="B" if self._slot == "A" else "A",
            other_vfo=True,
            other_channel=None,
        )

    def set_frequency(self, hz: int) -> None:
        if hz <= 0:
            raise ValueError("frequency must be positive")
        self._transact(0x05, encode_bcd_freq(hz))
        self._freq_hz = int(hz)

    def set_mode(self, mode: str, passband_hz: int = 0) -> None:
        norm = mode.strip().upper()
        if norm not in self._MODE_TO_CIV:
            raise ValueError(f"Unbekannter CI-V Mode: {norm!r}")
        mode_code, data_flag = self._MODE_TO_CIV[norm]
        pb = int(passband_hz) if passband_hz > 0 else default_passband_for_mode(norm)
        fil = self._filter_num_for_passband(norm, pb)
        # 0x26 0x00 <mode> <data_mode> <fil> sets mode + DATA flag + filter atomically on IC-7300/705/9700
        self._transact(0x26, bytes([0x00, mode_code, data_flag, fil]))
        self._mode = norm
        self._filter_num = fil
        self._passband_hz = pb

    def set_passband(self, passband_hz: int) -> None:
        pb = int(passband_hz)
        if pb <= 0:
            raise ValueError("passband_hz must be positive")
        mode_code, data_flag = self._MODE_TO_CIV.get(self._mode, (0x01, 0x00))
        fil = self._filter_num_for_passband(self._mode, pb)
        self._transact(0x26, bytes([0x00, mode_code, data_flag, fil]))
        self._filter_num = fil
        self._passband_hz = pb

    def set_cat_ptt(self, active: bool) -> None:
        if active:
            with self._lock:
                self._pending_ptt_off = False
            self._transact(0x1C, b"\x00\x01")
            self._ptt_active = True
            return

        # PTT OFF is safety-critical: retry 3x and arm reconnect fail-safe if USB dropped
        with self._lock:
            self._ptt_active = False
            self._pending_ptt_off = True

        last_exc: Exception | None = None
        for attempt in range(1, 4):
            try:
                if self._ser is None:
                    self._try_reconnect_serial()
                self._transact(0x1C, b"\x00\x00", timeout_s=0.35)
                with self._lock:
                    self._pending_ptt_off = False
                return
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.warning("CI-V PTT OFF attempt %d/3 failed on %s: %s", attempt, self._port, exc)
                if attempt < 3:
                    time.sleep(0.08)

        logger.error(
            "CI-V PTT OFF could not be confirmed on %s (%s) — auto-retry armed on serial reconnect",
            self._port,
            last_exc,
        )
        if last_exc is not None:
            raise RadioError(f"CI-V PTT OFF fehlgeschlagen (Auto-Retry bei Reconnect aktiv): {last_exc}") from last_exc

    def get_cat_ptt(self) -> bool:
        with contextlib.suppress(RadioError):
            rcmd, rdata = self._transact(0x1C, b"\x00")
            if rcmd == 0x1C and len(rdata) >= 2 and rdata[0] == 0x00:
                self._ptt_active = rdata[1] != 0
        return self._ptt_active

    def set_atu(self, enabled: bool) -> None:
        self._transact(0x1C, bytes([0x01, 0x01 if enabled else 0x00]))
        self._atu_enabled = bool(enabled)

    def get_atu(self) -> bool:
        with contextlib.suppress(RadioError):
            rcmd, rdata = self._transact(0x1C, b"\x01")
            if rcmd == 0x1C and len(rdata) >= 2 and rdata[0] == 0x01:
                self._atu_enabled = rdata[1] != 0
        return self._atu_enabled

    def start_atu_tune(self) -> float | None:
        # 0x1C 0x01 0x02 starts manual antenna tune on IC-7300 / IC-705 / IC-9700
        self._transact(0x1C, b"\x01\x02")
        self._atu_enabled = True
        return self.get_swr()

    def set_rf_power_percent(self, percent: int) -> None:
        pct = max(1, min(100, int(percent)))
        raw = round((pct / 100.0) * 255)
        self._transact(0x14, b"\x0a" + encode_bcd_u16(raw))
        self._rf_power_percent = pct
        self._power = "low" if pct <= 33 else ("medium" if pct <= 66 else "high")

    def get_rf_power_percent(self) -> int | None:
        with contextlib.suppress(RadioError, ValueError):
            rcmd, rdata = self._transact(0x14, b"\x0a")
            if rcmd == 0x14 and len(rdata) >= 3 and rdata[0] == 0x0A:
                raw = decode_bcd_u16(rdata[1:3])
                self._rf_power_percent = max(1, min(100, round((raw / 255.0) * 100)))
        return self._rf_power_percent

    def get_s_meter_db(self) -> float | None:
        with contextlib.suppress(RadioError, ValueError):
            rcmd, rdata = self._transact(0x15, b"\x02")
            if rcmd == 0x15 and len(rdata) >= 3 and rdata[0] == 0x02:
                self._s_meter_db = decode_smeter_raw(decode_bcd_u16(rdata[1:3]))
        return self._s_meter_db

    def get_swr(self) -> float | None:
        with contextlib.suppress(RadioError, ValueError):
            rcmd, rdata = self._transact(0x15, b"\x12")
            if rcmd == 0x15 and len(rdata) >= 3 and rdata[0] == 0x12:
                self._swr = decode_swr_raw(decode_bcd_u16(rdata[1:3]))
        return self._swr

    def set_preamp(self, enabled: bool) -> None:
        self._transact(0x16, bytes([0x02, 0x01 if enabled else 0x00]))
        self._preamp = bool(enabled)

    def set_att(self, enabled: bool) -> None:
        # IC-7300: 0x11 0x00 (OFF) / 0x11 0x20 (20 dB ATT)
        self._transact(0x11, bytes([0x20 if enabled else 0x00]))
        self._att = bool(enabled)

    def set_nb(self, enabled: bool) -> None:
        self._transact(0x16, bytes([0x22, 0x01 if enabled else 0x00]))
        self._nb = bool(enabled)

    def set_nr(self, enabled: bool) -> None:
        self._transact(0x16, bytes([0x40, 0x01 if enabled else 0x00]))
        self._nr = bool(enabled)

    def select_slot(self, slot: SlotName) -> None:
        self._transact(0x07, bytes([0x00 if slot == "A" else 0x01]))
        self._slot = slot
        with contextlib.suppress(RadioError):
            self._read_frequency()

    def vfo_swap(self) -> None:
        self._transact(0x07, b"\xb0")
        self._slot = "B" if self._slot == "A" else "A"
        with contextlib.suppress(RadioError):
            self._read_frequency()

    def vfo_copy(self) -> None:
        self._transact(0x07, b"\xa0")

    def set_split(self, enabled: bool) -> None:
        self._transact(0x0F, bytes([0x01 if enabled else 0x00]))
        self._split = bool(enabled)

    def set_spectrum_span(self, half_span_hz: int) -> int:
        """Set CI-V Scope Center-Mode half-span (`0x27 0x15 0x00 <5-byte BCD>`)."""
        target = min(VALID_HALF_SPANS_HZ, key=lambda s: abs(s - int(half_span_hz)))
        self._transact(0x27, b"\x15\x00" + encode_bcd_freq(target))
        self._half_span_hz = target
        return target

    def set_spectrum_ref_level(self, ref_db: float) -> float:
        """Set CI-V Scope Reference Level (`0x27 0x19 0x00 <BCD tenths + sign>`)."""
        clamped = round(max(-20.0, min(20.0, float(ref_db))), 1)
        self._transact(0x27, b"\x19\x00" + encode_bcd_ref_level(clamped))
        self._ref_level_db = clamped
        self._assembler.set_ref_level_db(clamped)
        return clamped

    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        self._offset_hz = max(0, int(hz))
        self._duplex = "simplex" if self._offset_hz == 0 else (duplex or "-")

    def set_bandwidth(self, hz: int) -> None:
        self.set_passband(hz)

    def set_power(self, level: PowerLevel) -> None:
        pct_map = {"low": 20, "medium": 50, "high": 100}
        self.set_rf_power_percent(pct_map[level])

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        tone = ToneState(mode="ctcss", ctcss_tenths=int(tenths))
        if rx:
            self._rx_tone = tone
        else:
            self._tx_tone = tone

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        tone = ToneState(mode="dcs", dcs_code=int(code), dcs_invert=bool(invert))
        if rx:
            self._rx_tone = tone
        else:
            self._tx_tone = tone

    def set_tone_off(self, rx: bool = False) -> None:
        if rx:
            self._rx_tone = ToneState()
        else:
            self._tx_tone = ToneState()

    def set_squelch(self, level: int) -> None:
        self._squelch = int(level)

    def set_volume(self, level: int) -> None:
        self._volume = int(level)

    def get_extended_state(self) -> dict[str, Any]:
        return {
            "passband_hz": self._passband_hz,
            "atu_enabled": self._atu_enabled,
            "rf_power_percent": self._rf_power_percent,
            "preamp": self._preamp,
            "att": self._att,
            "nb": self._nb,
            "nr": self._nr,
            "split": self._split,
            "swr": self._swr,
            "spectrum_half_span_hz": self._half_span_hz,
            "spectrum_ref_level_db": self._ref_level_db,
        }

    def health(self) -> BusHealth:
        return BusHealth(
            connected=self._connected,
            mock=False,
            consecutive_failures=self._consecutive_failures,
            last_ok_at=self._last_ok_at,
            last_error=self._last_error,
        )


# ---------------------------------------------------------------------------
# 4. Realistic 10 FPS Mock Icom CI-V Backend (for `--mock` development)
# ---------------------------------------------------------------------------

# Fixed-frequency simulated HF signals: (freq_hz, bandwidth_hz, peak_height, kind)
_MOCK_BAND_STATIONS: tuple[tuple[int, int, float, str], ...] = (
    # 80m
    (3_525_000, 350, 72.0, "cw"),
    (3_573_800, 2600, 88.0, "ft8"),
    (3_600_000, 2400, 96.0, "ssb"),
    (3_645_000, 2400, 68.0, "ssb"),
    (3_710_000, 2500, 82.0, "ssb"),
    # 40m
    (7_022_000, 300, 78.0, "cw"),
    (7_030_000, 300, 65.0, "cw"),
    (7_055_000, 2400, 74.0, "ssb"),
    (7_074_900, 2700, 98.0, "ft8"),
    (7_090_000, 2400, 86.0, "ssb"),
    (7_115_000, 2500, 94.0, "ssb"),
    (7_145_000, 2400, 76.0, "ssb"),
    (7_175_000, 2400, 84.0, "ssb"),
    (7_200_000, 5000, 118.0, "am"),
    # 30m
    (10_116_000, 300, 70.0, "cw"),
    (10_136_800, 2600, 92.0, "ft8"),
    # 20m
    (14_025_000, 320, 80.0, "cw"),
    (14_074_900, 2700, 102.0, "ft8"),
    (14_150_000, 2400, 72.0, "ssb"),
    (14_185_000, 2400, 92.0, "ssb"),
    (14_200_000, 2500, 104.0, "ssb"),
    (14_230_000, 2600, 88.0, "ssb"),
    (14_265_000, 2400, 78.0, "ssb"),
    (14_300_000, 2400, 84.0, "ssb"),
    # 15m
    (21_074_900, 2600, 90.0, "ft8"),
    (21_200_000, 2400, 86.0, "ssb"),
    (21_255_000, 2400, 74.0, "ssb"),
    # 10m
    (28_074_900, 2600, 88.0, "ft8"),
    (28_400_000, 2500, 94.0, "ssb"),
    (28_450_000, 2400, 78.0, "ssb"),
    # 6m
    (50_150_000, 2400, 80.0, "ssb"),
    (50_313_800, 2600, 92.0, "ft8"),
)


class MockIcomCivCatBackend(MockHamlibCatBackend):
    """Mock Icom CI-V transceiver generating realistic 10 FPS 475-bin HF spectrum frames."""

    driver_name = "icom_civ"
    is_mock = True

    def __init__(
        self,
        *,
        model_name: str = "Icom IC-7300 (CI-V Mock)",
        modes: list[str] | None = None,
        band_limits: list[tuple[int, int]] | None = None,
        civ_address: int = DEFAULT_IC7300_ADDR,
        scope_fps: float = 10.0,
    ) -> None:
        super().__init__(model_name=model_name, modes=modes, band_limits=band_limits)
        self._civ_addr = int(civ_address) & 0xFF
        self._scope_fps = max(1.0, min(15.0, float(scope_fps)))
        self._half_span_hz: int = 50_000
        self._ref_level_db: float = 0.0
        self._spectrum_cb: SpectrumCallback | None = None
        self._scope_stop = threading.Event()
        self._scope_thread: threading.Thread | None = None
        self._tick_idx: int = 0

    def identify(self) -> dict[str, str]:
        return {"model": self._model, "version": f"mock-civ 0x{self._civ_addr:02X}"}

    def set_spectrum_callback(self, callback: SpectrumCallback | None) -> None:
        with self._lock:
            self._spectrum_cb = callback

    def set_spectrum_span(self, half_span_hz: int) -> int:
        target = min(VALID_HALF_SPANS_HZ, key=lambda s: abs(s - int(half_span_hz)))
        with self._lock:
            self._half_span_hz = target
        return target

    def set_spectrum_ref_level(self, ref_db: float) -> float:
        clamped = round(max(-20.0, min(20.0, float(ref_db))), 1)
        with self._lock:
            self._ref_level_db = clamped
        return clamped

    def connect(self) -> None:
        super().connect()
        self._scope_stop.clear()
        if self._scope_thread is None or not self._scope_thread.is_alive():
            self._scope_thread = threading.Thread(
                target=self._scope_loop,
                name="mock-icom-civ-scope",
                daemon=True,
            )
            self._scope_thread.start()

    def close(self) -> None:
        self._scope_stop.set()
        thread = self._scope_thread
        self._scope_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)
        super().close()

    def get_snapshot(self) -> RadioSnapshot:
        snap = super().get_snapshot()
        return RadioSnapshot(
            model=snap.model,
            version=f"mock-civ 0x{self._civ_addr:02X}",
            slot=snap.slot,
            vfo=snap.vfo,
            channel=snap.channel,
            band_limit=snap.band_limit,
            dual_watch=snap.dual_watch,
            scanning=snap.scanning,
            frequency_hz=snap.frequency_hz,
            offset_hz=snap.offset_hz,
            duplex=snap.duplex,
            bandwidth_hz=snap.bandwidth_hz,
            power=snap.power,
            tx_tone=snap.tx_tone,
            rx_tone=snap.rx_tone,
            squelch=snap.squelch,
            volume=snap.volume,
            step_hz=snap.step_hz,
            cos_a=snap.cos_a,
            cos_b=snap.cos_b,
            monitor=snap.monitor,
            other_slot=snap.other_slot,
            other_vfo=snap.other_vfo,
            other_channel=snap.other_channel,
        )

    def get_extended_state(self) -> dict[str, Any]:
        ext = super().get_extended_state()
        with self._lock:
            ext["spectrum_half_span_hz"] = self._half_span_hz
            ext["spectrum_ref_level_db"] = self._ref_level_db
        return ext

    def generate_spectrum_frame(self, now_s: float | None = None) -> SpectrumFrame:
        """Synthesize one realistic 475-bin HF spectrum frame centered at current VFO."""
        t = time.monotonic() if now_s is None else now_s
        with self._lock:
            center_hz = self._freq_hz
            half_span = self._half_span_hz
            ref_db = self._ref_level_db
            preamp = self._preamp
            att = self._att
            self._tick_idx += 1
            tick = self._tick_idx

        start_hz = max(0, center_hz - half_span)
        end_hz = center_hz + half_span
        span_hz = max(1_000, end_hz - start_hz)
        hz_per_bin = span_hz / (SPECTRUM_NUM_BINS - 1)

        # Base noise floor responds to ref-level, preamp (+12) and ATT (-18)
        floor = 26.0 + (ref_db * 1.6) + (12.0 if preamp else 0.0) - (18.0 if att else 0.0)
        bins = bytearray(SPECTRUM_NUM_BINS)

        # Collect visible fixed stations + 2 deterministic band-relative signals for any band
        visible: list[tuple[int, int, float, str]] = [
            st for st in _MOCK_BAND_STATIONS if (start_hz - 5000) <= st[0] <= (end_hz + 5000)
        ]
        if not visible:
            anchor = (center_hz // 100_000) * 100_000
            visible = [
                (anchor + 25_000, 2400, 82.0, "ssb"),
                (anchor + 50_000, 350, 74.0, "cw"),
                (anchor + 74_000, 2600, 90.0, "ft8"),
            ]

        # Precompute bin arrays for fast 10 FPS pure-Python rendering
        vals = [0.0] * SPECTRUM_NUM_BINS
        for i in range(SPECTRUM_NUM_BINS):
            # Lightweight deterministic pseudo-noise scintillation
            n1 = math.sin(i * 12.9898 + tick * 78.233) * 43758.5453
            n2 = math.sin(i * 39.3467 + tick * 11.135) * 24634.6345
            frac = ((n1 - math.floor(n1)) + (n2 - math.floor(n2))) * 0.5
            vals[i] = floor + (frac - 0.5) * 11.0

        for idx_st, (st_hz, bw_hz, peak, kind) in enumerate(visible):
            center_bin = (st_hz - start_hz) / hz_per_bin
            sigma_bins = max(1.0, (bw_hz * 0.42) / hz_per_bin)
            radius = math.ceil(sigma_bins * 3.5)
            b_lo = max(0, int(center_bin) - radius)
            b_hi = min(SPECTRUM_NUM_BINS - 1, int(center_bin) + radius)
            if b_lo > b_hi:
                continue

            # Realistic modulation envelopes per signal type
            if kind == "cw":
                # Morse keying rhythm (~16 WPM)
                key = 1.0 if math.sin(t * 9.5 + idx_st * 1.7) > -0.15 else 0.08
                mod_gain = key
            elif kind == "ft8":
                # 15-second FT8 cycle (~12.6 s TX, ~2.4 s quiet)
                phase = (t + idx_st * 3.0) % 15.0
                mod_gain = 1.0 if phase < 12.6 else 0.05
            elif kind == "ssb":
                # Syllabic voice envelope + slow QSB fading
                voice = 0.45 + 0.55 * abs(math.sin(t * 4.3 + idx_st) * math.cos(t * 1.9 + idx_st * 0.7))
                qsb = 0.8 + 0.2 * math.sin(t * 0.35 + idx_st * 2.1)
                mod_gain = voice * qsb
            else:
                # Steady AM carrier + slight sideband flutter
                mod_gain = 0.92 + 0.08 * math.sin(t * 5.0 + idx_st)

            amp = max(0.0, (peak + ref_db * 1.4 + (10.0 if preamp else 0.0) - (16.0 if att else 0.0)) * mod_gain)
            for b in range(b_lo, b_hi + 1):
                d = (b - center_bin) / sigma_bins
                if kind == "ft8":
                    # Multi-carrier FT8 comb structure inside 2.5 kHz window
                    comb = 0.65 + 0.35 * abs(math.sin(b * 1.9 + idx_st))
                    contrib = amp * math.exp(-0.5 * d * d) * comb
                elif kind == "ssb":
                    # Asymmetric voice formants
                    formant = 0.7 + 0.3 * math.sin(b * 0.8 + t * 6.0)
                    contrib = amp * math.exp(-0.5 * d * d) * formant
                else:
                    contrib = amp * math.exp(-0.5 * d * d)
                if contrib > 0:
                    vals[b] += contrib

        for i in range(SPECTRUM_NUM_BINS):
            bins[i] = max(0, min(SPECTRUM_MAX_VAL, round(vals[i])))

        return SpectrumFrame(
            start_hz=start_hz,
            end_hz=end_hz,
            center_hz=center_hz,
            span_hz=span_hz,
            mode="center",
            bins=bytes(bins),
            ref_level_db=ref_db,
            out_of_range=False,
        )

    def _scope_loop(self) -> None:
        interval = 1.0 / self._scope_fps
        while not self._scope_stop.wait(interval):
            cb = self._spectrum_cb
            if cb is None:
                continue
            try:
                frame = self.generate_spectrum_frame()
                cb(frame.to_ws_dict())
            except Exception:
                logger.debug("Mock CI-V spectrum emit failed", exc_info=True)
