"""Modular 4-subsystem Hardware Abstraction Layer (CAT, PTT, COS, Audio proxies).

Decouples transceiver control into four independent pluggable subsystems while
keeping the central OS PTT Watchdog and WebRTC hard PTT audio gate permanently
attached via atomic fail-safe proxies (`SwappablePttProxy`, `SwappableAudioProxy`).

Subsystems:
- `CatBackend`: `rt95_micbus`, `hamlib` (rigctld TCP), `none` (audio+PTT only)
- `PttBackend`: `rpi_gpio`, `cat`, `serial_rts`, `serial_dtr`, `cm108_hid`, `mock`
- `CosBackend`: `cat_poll`, `rpi_gpio`, `serial_cts`, `audio_level`, `none`
"""

from __future__ import annotations

import contextlib
import logging
import socket
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, ClassVar, Literal

from remote.hal.interfaces import (
    AudioDeviceInfo,
    AudioHAL,
    AudioLevel,
    BusHealth,
    GpioHAL,
    HalError,
    PowerLevel,
    RadioError,
    RadioHAL,
    RadioSnapshot,
    RadioStatus,
    RxFrameCallback,
    SlotName,
    ToneState,
)

logger = logging.getLogger(__name__)


class UnsupportedCapabilityError(HalError):
    """Raised when an operation is not supported by the active device profile/backend."""


# ---------------------------------------------------------------------------
# 1. CAT Backends (CatBackend extends RadioHAL + optional CAT PTT & S-Meter)
# ---------------------------------------------------------------------------


def default_passband_for_mode(mode: str) -> int:
    """Return sensible default RX passband (Hz) for an operating mode."""
    norm = mode.strip().upper()
    if norm in ("CW", "CWR"):
        return 500
    if norm in ("USB", "LSB", "DATA-U", "DATA-L", "DATA-USB", "DATA-LSB", "PKTUSB", "PKTLSB"):
        return 2400
    if norm == "AM":
        return 6000
    if norm in ("FM", "NFM", "PKTFM"):
        return 12000
    return 2400


class CatBackend(RadioHAL, ABC):
    """Abstract CAT control backend extending `RadioHAL` with optional CAT PTT & HF features."""

    driver_name: str = "abstract"

    def set_cat_ptt(self, active: bool) -> None:
        """Assert or release PTT via CAT (override in CAT backends that support TX)."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support CAT PTT"
        )

    def get_cat_ptt(self) -> bool:
        """Query current CAT PTT state if supported."""
        return False

    def get_s_meter_db(self) -> float | None:
        """Optional S-meter reading in dB relative to S9 (Hamlib STRENGTH)."""
        return None

    def set_mode(self, mode: str, passband_hz: int = 0) -> None:
        """Optional mode setter (FM, USB, LSB, CW, AM, PKTUSB, etc.)."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support mode switching"
        )

    def set_passband(self, passband_hz: int) -> None:
        """Optional RX passband filter width setter in Hz (without changing mode)."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support RX passband control"
        )

    def set_atu(self, enabled: bool) -> None:
        """Optional internal antenna tuner enable/disable."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support ATU control"
        )

    def get_atu(self) -> bool:
        """Optional ATU enabled status."""
        return False

    def start_atu_tune(self) -> float | None:
        """Optional ATU tune trigger; returns measured SWR if available."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support ATU tuning"
        )

    def set_rf_power_percent(self, percent: int) -> None:
        """Optional continuous RF output power setter (1..100%)."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support RF power slider"
        )

    def get_rf_power_percent(self) -> int | None:
        """Optional continuous RF output power readout (1..100%)."""
        return None

    def set_preamp(self, enabled: bool) -> None:
        """Optional RX preamplifier toggle."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support preamp control"
        )

    def set_att(self, enabled: bool) -> None:
        """Optional RX attenuator toggle."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support attenuator control"
        )

    def set_nb(self, enabled: bool) -> None:
        """Optional transceiver noise blanker toggle."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support noise blanker control"
        )

    def set_nr(self, enabled: bool) -> None:
        """Optional transceiver noise reduction toggle."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support noise reduction control"
        )

    def vfo_swap(self) -> None:
        """Optional VFO A<->B exchange (Hamlib `G XCHG`)."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support VFO swap"
        )

    def vfo_copy(self) -> None:
        """Optional VFO A=B copy (Hamlib `G CPY`)."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support VFO copy"
        )

    def set_split(self, enabled: bool) -> None:
        """Optional split VFO enable/disable."""
        raise UnsupportedCapabilityError(
            f"CAT backend {self.driver_name!r} does not support split operation"
        )

    def get_swr(self) -> float | None:
        """Optional TX SWR readout (1.0..10.0)."""
        return None

    def get_extended_state(self) -> dict[str, Any]:
        """Optional extended HF/all-mode state fields merged into radio state."""
        return {}


class Rt95MicBusCatBackend(CatBackend):
    """Adapter wrapping existing `RadioReal` or `RadioMock` for Retevis RT95 / AT-778UV."""

    driver_name = "rt95_micbus"

    def __init__(self, inner: RadioHAL) -> None:
        self._inner = inner
        self.is_mock = inner.is_mock

    @property
    def inner(self) -> RadioHAL:
        return self._inner

    def connect(self) -> None:
        self._inner.connect()

    def close(self) -> None:
        self._inner.close()

    def identify(self) -> dict[str, str]:
        return self._inner.identify()

    def get_status(self) -> RadioStatus:
        return self._inner.get_status()

    def get_snapshot(self) -> RadioSnapshot:
        return self._inner.get_snapshot()

    def set_frequency(self, hz: int) -> None:
        self._inner.set_frequency(hz)

    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        self._inner.set_offset(hz, duplex)

    def set_bandwidth(self, hz: int) -> None:
        self._inner.set_bandwidth(hz)

    def set_power(self, level: PowerLevel) -> None:
        self._inner.set_power(level)

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        self._inner.set_ctcss(tenths, rx=rx)

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        self._inner.set_dcs(code, rx=rx, invert=invert)

    def set_tone_off(self, rx: bool = False) -> None:
        self._inner.set_tone_off(rx=rx)

    def set_squelch(self, level: int) -> None:
        self._inner.set_squelch(level)

    def set_volume(self, level: int) -> None:
        self._inner.set_volume(level)

    def select_slot(self, slot: SlotName) -> None:
        self._inner.select_slot(slot)

    def health(self) -> BusHealth:
        return self._inner.health()

    def __getattr__(self, name: str) -> Any:
        # Preserve mock helper methods such as `set_mock_cos`, `step_frequency`, `is_active_cos`
        return getattr(self._inner, name)


class NoneCatBackend(CatBackend):
    """No-CAT backend for handhelds / radios operated purely via Audio + PTT."""

    driver_name = "none"
    is_mock = False

    def __init__(self, *, model_name: str = "Audio+PTT (ohne CAT)") -> None:
        self._model_name = model_name
        self._connected = False
        self._cos_provider: Callable[[], bool] | None = None

    def set_cos_provider(self, provider: Callable[[], bool] | None) -> None:
        self._cos_provider = provider

    def connect(self) -> None:
        self._connected = True

    def close(self) -> None:
        self._connected = False

    def identify(self) -> dict[str, str]:
        return {"model": self._model_name, "version": "no-cat"}

    def get_status(self) -> RadioStatus:
        cos = bool(self._cos_provider()) if self._cos_provider is not None else False
        return RadioStatus(cos_a=cos, cos_b=False, monitor=False)

    def get_snapshot(self) -> RadioSnapshot:
        cos = bool(self._cos_provider()) if self._cos_provider is not None else False
        return RadioSnapshot(
            model=self._model_name,
            version="no-cat",
            slot="A",
            vfo=True,
            channel=None,
            band_limit=0,
            dual_watch=False,
            scanning=False,
            frequency_hz=None,
            offset_hz=0,
            duplex="simplex",
            bandwidth_hz=None,
            power=None,
            tx_tone=ToneState(),
            rx_tone=ToneState(),
            squelch=0,
            volume=18,
            step_hz=None,
            cos_a=cos,
            cos_b=False,
            monitor=False,
            other_slot="B",
            other_vfo=True,
            other_channel=None,
        )

    def _unsupported(self, action: str) -> None:
        raise UnsupportedCapabilityError(
            f"Aktion '{action}' nicht verfügbar: Aktives Profil hat kein CAT-Backend (driver='none')."
        )

    def set_frequency(self, hz: int) -> None:
        self._unsupported("set_frequency")

    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        self._unsupported("set_offset")

    def set_bandwidth(self, hz: int) -> None:
        self._unsupported("set_bandwidth")

    def set_power(self, level: PowerLevel) -> None:
        self._unsupported("set_power")

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        self._unsupported("set_ctcss")

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        self._unsupported("set_dcs")

    def set_tone_off(self, rx: bool = False) -> None:
        self._unsupported("set_tone_off")

    def set_squelch(self, level: int) -> None:
        self._unsupported("set_squelch")

    def set_volume(self, level: int) -> None:
        self._unsupported("set_volume")

    def select_slot(self, slot: SlotName) -> None:
        self._unsupported("select_slot")

    def health(self) -> BusHealth:
        return BusHealth(connected=self._connected, mock=False, consecutive_failures=0)


class HamlibCatBackend(CatBackend):
    """Hamlib `rigctld` TCP CAT backend (supports frequency, mode, PTT, power, CTCSS, S-meter)."""

    driver_name = "hamlib"
    is_mock = False

    _POWER_MAP: ClassVar[dict[PowerLevel, float]] = {
        "low": 0.25,
        "medium": 0.55,
        "high": 1.0,
    }

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 4532,
        timeout_s: float = 2.0,
        rig_model: int | None = None,
        serial_port: str | None = None,
        baudrate: int | None = None,
        socket_factory: Callable[[tuple[str, int], float], Any] | None = None,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._timeout_s = float(timeout_s)
        self._rig_model = rig_model
        self._serial_port = serial_port
        self._baudrate = baudrate
        self._socket_factory = socket_factory or socket.create_connection

        self._lock = threading.RLock()
        self._sock: Any = None
        self._rfile: Any = None
        self._connected = False
        self._consecutive_failures = 0
        self._last_ok_at: float | None = None
        self._last_error: str | None = None

        self._model = f"Hamlib ({host}:{port})"
        self._version = "rigctld"
        self._freq_hz: int = 145_500_000
        self._mode: str = "FM"
        self._passband_hz: int = 12500
        self._offset_hz: int = 0
        self._duplex: str = "simplex"
        self._power: PowerLevel = "medium"
        self._squelch: int = 0
        self._volume: int = 18
        self._tx_tone = ToneState()
        self._rx_tone = ToneState()
        self._slot: SlotName = "A"
        self._ptt_active: bool = False
        self._s_meter_db: float | None = None
        # Extended HF CAT state cache
        self._atu_enabled: bool = False
        self._rf_power_percent: int = 50
        self._preamp: bool = False
        self._att: bool = False
        self._nb: bool = False
        self._nr: bool = False
        self._split: bool = False
        self._swr: float | None = None

    def _open_socket_locked(self) -> None:
        if self._sock is not None:
            return
        sock = self._socket_factory((self._host, self._port), self._timeout_s)
        if hasattr(sock, "settimeout"):
            sock.settimeout(self._timeout_s)
        self._sock = sock
        self._rfile = sock.makefile("r", encoding="utf-8", errors="replace")

    def _close_socket_locked(self) -> None:
        if self._rfile is not None:
            with contextlib.suppress(Exception):
                self._rfile.close()
            self._rfile = None
        if self._sock is not None:
            with contextlib.suppress(Exception):
                self._sock.close()
            self._sock = None

    def _command_locked(self, cmd: str, *, expect_lines: int = 1) -> list[str]:
        """Send one rigctld ASCII command and read response lines."""
        try:
            self._open_socket_locked()
            payload = (cmd.strip() + "\n").encode("utf-8")
            self._sock.sendall(payload)
            lines: list[str] = []
            for _ in range(expect_lines):
                line = self._rfile.readline()
                if not line:
                    raise OSError("rigctld closed connection")
                lines.append(line.strip())
            if lines and lines[0].startswith("RPRT "):
                code = int(lines[0].split()[1])
                if code != 0:
                    raise RadioError(f"rigctld command '{cmd}' failed with RPRT {code}")
            self._consecutive_failures = 0
            self._last_ok_at = time.monotonic()
            self._last_error = None
            return lines
        except Exception as exc:
            self._consecutive_failures += 1
            self._last_error = str(exc)
            self._close_socket_locked()
            if isinstance(exc, RadioError):
                raise
            raise RadioError(f"Hamlib rigctld ({self._host}:{self._port}) error: {exc}") from exc

    def connect(self) -> None:
        with self._lock:
            self._open_socket_locked()
            self._connected = True
            with contextlib.suppress(RadioError):
                info = self._command_locked("_", expect_lines=1)
                if info and info[0] and not info[0].startswith("RPRT"):
                    self._model = info[0]
            with contextlib.suppress(RadioError):
                f_res = self._command_locked("f", expect_lines=1)
                if f_res and f_res[0].lstrip("-").isdigit():
                    self._freq_hz = int(f_res[0])

    def close(self) -> None:
        with self._lock:
            if self._ptt_active:
                with contextlib.suppress(Exception):
                    self._command_locked("T 0", expect_lines=1)
                self._ptt_active = False
            self._close_socket_locked()
            self._connected = False

    def identify(self) -> dict[str, str]:
        return {"model": self._model, "version": self._version}

    def set_cat_ptt(self, active: bool) -> None:
        with self._lock:
            self._command_locked(f"T {1 if active else 0}", expect_lines=1)
            self._ptt_active = bool(active)

    def get_cat_ptt(self) -> bool:
        with self._lock:
            try:
                res = self._command_locked("t", expect_lines=1)
                if res and res[0].isdigit():
                    self._ptt_active = int(res[0]) != 0
            except RadioError:
                pass
            return self._ptt_active

    def get_s_meter_db(self) -> float | None:
        with self._lock:
            try:
                res = self._command_locked("l STRENGTH", expect_lines=1)
                if res:
                    self._s_meter_db = float(res[0])
            except (RadioError, ValueError):
                pass
            return self._s_meter_db

    def get_status(self) -> RadioStatus:
        with self._lock:
            cos = False
            try:
                res = self._command_locked("get_dcd", expect_lines=1)
                if res and res[0].lstrip("-").isdigit():
                    cos = int(res[0]) != 0
            except RadioError:
                pass
            return RadioStatus(cos_a=cos, cos_b=False, monitor=False)

    def get_snapshot(self) -> RadioSnapshot:
        with self._lock:
            if self._connected:
                with contextlib.suppress(RadioError, ValueError):
                    f_res = self._command_locked("f", expect_lines=1)
                    if f_res and f_res[0].lstrip("-").isdigit():
                        self._freq_hz = int(f_res[0])
                with contextlib.suppress(RadioError, ValueError):
                    m_res = self._command_locked("m", expect_lines=2)
                    if len(m_res) >= 2 and not m_res[0].startswith("RPRT"):
                        self._mode = m_res[0]
                        if m_res[1].lstrip("-").isdigit():
                            self._passband_hz = int(m_res[1])
                self.get_s_meter_db()
            status = self.get_status()
            return RadioSnapshot(
                model=self._model,
                version=self._version,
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
                step_hz=12500,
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
        with self._lock:
            self._command_locked(f"F {int(hz)}", expect_lines=1)
            self._freq_hz = int(hz)

    def set_mode(self, mode: str, passband_hz: int = 0) -> None:
        norm = mode.strip().upper()
        with self._lock:
            self._command_locked(f"M {norm} {int(passband_hz)}", expect_lines=1)
            self._mode = norm
            if passband_hz > 0:
                self._passband_hz = int(passband_hz)
            else:
                self._passband_hz = default_passband_for_mode(norm)

    def set_passband(self, passband_hz: int) -> None:
        pb = int(passband_hz)
        if pb <= 0:
            raise ValueError("passband_hz must be positive")
        with self._lock:
            self._command_locked(f"M {self._mode} {pb}", expect_lines=1)
            self._passband_hz = pb

    def set_atu(self, enabled: bool) -> None:
        flag = 1 if enabled else 0
        with self._lock:
            self._command_locked(f"U TUNER {flag}", expect_lines=1)
            self._atu_enabled = bool(enabled)

    def get_atu(self) -> bool:
        with self._lock:
            try:
                res = self._command_locked("u TUNER", expect_lines=1)
                if res and res[0].lstrip("-").isdigit():
                    self._atu_enabled = int(res[0]) != 0
            except RadioError:
                pass
            return self._atu_enabled

    def start_atu_tune(self) -> float | None:
        with self._lock:
            self._command_locked("G TUNE", expect_lines=1)
            self._atu_enabled = True
            # Best-effort SWR read after tuning
            with contextlib.suppress(RadioError, ValueError):
                res = self._command_locked("l SWR", expect_lines=1)
                if res:
                    self._swr = max(1.0, round(float(res[0]), 2))
            return self._swr

    def set_rf_power_percent(self, percent: int) -> None:
        pct = max(1, min(100, int(percent)))
        with self._lock:
            self._command_locked(f"L RFPOWER {pct / 100.0:.2f}", expect_lines=1)
            self._rf_power_percent = pct
            self._power = "low" if pct <= 33 else ("medium" if pct <= 66 else "high")

    def get_rf_power_percent(self) -> int | None:
        with self._lock:
            try:
                res = self._command_locked("l RFPOWER", expect_lines=1)
                if res:
                    val = float(res[0])
                    self._rf_power_percent = max(1, min(100, round(val * 100)))
            except (RadioError, ValueError):
                pass
            return self._rf_power_percent

    def set_preamp(self, enabled: bool) -> None:
        val = 10 if enabled else 0
        with self._lock:
            self._command_locked(f"L PREAMP {val}", expect_lines=1)
            self._preamp = bool(enabled)

    def set_att(self, enabled: bool) -> None:
        val = 12 if enabled else 0
        with self._lock:
            self._command_locked(f"L ATT {val}", expect_lines=1)
            self._att = bool(enabled)

    def set_nb(self, enabled: bool) -> None:
        with self._lock:
            self._command_locked(f"U NB {1 if enabled else 0}", expect_lines=1)
            self._nb = bool(enabled)

    def set_nr(self, enabled: bool) -> None:
        with self._lock:
            self._command_locked(f"U NR {1 if enabled else 0}", expect_lines=1)
            self._nr = bool(enabled)

    def vfo_swap(self) -> None:
        with self._lock:
            self._command_locked("G XCHG", expect_lines=1)
            self._slot = "B" if self._slot == "A" else "A"
            with contextlib.suppress(RadioError, ValueError):
                f_res = self._command_locked("f", expect_lines=1)
                if f_res and f_res[0].lstrip("-").isdigit():
                    self._freq_hz = int(f_res[0])

    def vfo_copy(self) -> None:
        with self._lock:
            self._command_locked("G CPY", expect_lines=1)

    def set_split(self, enabled: bool) -> None:
        with self._lock:
            self._command_locked(f"S {1 if enabled else 0} VFOB", expect_lines=1)
            self._split = bool(enabled)

    def get_swr(self) -> float | None:
        with self._lock:
            try:
                res = self._command_locked("l SWR", expect_lines=1)
                if res:
                    self._swr = max(1.0, round(float(res[0]), 2))
            except (RadioError, ValueError):
                pass
            return self._swr

    def get_extended_state(self) -> dict[str, Any]:
        with self._lock:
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
            }

    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        if hz < 0:
            raise ValueError("offset_hz must be non-negative")
        shift = "0" if hz == 0 else ("-" if duplex in (None, "-") else "+")
        with self._lock:
            self._command_locked(f"R {shift}", expect_lines=1)
            if hz > 0:
                self._command_locked(f"O {int(hz)}", expect_lines=1)
            self._offset_hz = int(hz)
            self._duplex = "simplex" if hz == 0 else shift

    def set_bandwidth(self, hz: int) -> None:
        with self._lock:
            self._command_locked(f"M {self._mode} {int(hz)}", expect_lines=1)
            self._passband_hz = int(hz)

    def set_power(self, level: PowerLevel) -> None:
        if level not in self._POWER_MAP:
            raise ValueError(f"unsupported power level {level!r}")
        with self._lock:
            self._command_locked(f"L RFPOWER {self._POWER_MAP[level]:.2f}", expect_lines=1)
            self._power = level

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        cmd = f"set_ctcss_sql {int(tenths)}" if rx else f"C {int(tenths)}"
        with self._lock:
            self._command_locked(cmd, expect_lines=1)
            tone = ToneState(mode="ctcss", ctcss_tenths=int(tenths))
            if rx:
                self._rx_tone = tone
            else:
                self._tx_tone = tone

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        cmd = f"set_dcs_sql {int(code)}" if rx else f"D {int(code)}"
        with self._lock:
            self._command_locked(cmd, expect_lines=1)
            tone = ToneState(mode="dcs", dcs_code=int(code), dcs_invert=bool(invert))
            if rx:
                self._rx_tone = tone
            else:
                self._tx_tone = tone

    def set_tone_off(self, rx: bool = False) -> None:
        cmd = "set_ctcss_sql 0" if rx else "C 0"
        with self._lock:
            self._command_locked(cmd, expect_lines=1)
            if rx:
                self._rx_tone = ToneState()
            else:
                self._tx_tone = ToneState()

    def set_squelch(self, level: int) -> None:
        norm = max(0.0, min(1.0, float(level) / 9.0))
        with self._lock:
            self._command_locked(f"L SQL {norm:.2f}", expect_lines=1)
            self._squelch = int(level)

    def set_volume(self, level: int) -> None:
        norm = max(0.0, min(1.0, float(level) / 36.0))
        with self._lock:
            self._command_locked(f"L AF {norm:.2f}", expect_lines=1)
            self._volume = int(level)

    def select_slot(self, slot: SlotName) -> None:
        vfo_name = "VFOA" if slot == "A" else "VFOB"
        with self._lock:
            self._command_locked(f"V {vfo_name}", expect_lines=1)
            self._slot = slot

    def health(self) -> BusHealth:
        with self._lock:
            return BusHealth(
                connected=self._connected,
                mock=False,
                consecutive_failures=self._consecutive_failures,
                last_ok_at=self._last_ok_at,
                last_error=self._last_error,
            )


class MockHamlibCatBackend(CatBackend):
    """In-memory multimode HF/VHF/UHF Hamlib CAT simulator for `--mock` mode testing."""

    driver_name = "hamlib"
    is_mock = True

    def __init__(
        self,
        *,
        model_name: str = "Hamlib Mock Transceiver",
        modes: list[str] | None = None,
        band_limits: list[tuple[int, int]] | None = None,
    ) -> None:
        self._model = model_name
        self._modes = [m.upper() for m in (modes or ["USB", "LSB", "CW", "FM", "AM", "DATA-U", "DATA-L"])]
        self._band_limits = list(band_limits or [(1_810_000, 70_500_000)])
        self._lock = threading.RLock()
        self._connected = False
        self._slot: SlotName = "A"
        # Pick sensible starting frequency (14.200 MHz if 20m is in limits, else midpoint of first band)
        self._freq_hz = self._pick_initial_freq()
        self._freq_a_hz = self._freq_hz
        self._freq_b_hz = 7_074_000 if self._freq_hz != 7_074_000 else 14_200_000
        self._mode = "USB" if "USB" in self._modes else (self._modes[0] if self._modes else "FM")
        self._passband_hz = default_passband_for_mode(self._mode)
        self._offset_hz = 0
        self._duplex = "simplex"
        self._power: PowerLevel = "medium"
        self._squelch = 0
        self._volume = 18
        self._tx_tone = ToneState()
        self._rx_tone = ToneState()
        self._ptt_active = False
        self._cos_active = False
        # Extended HF CAT simulation state
        self._atu_enabled = False
        self._rf_power_percent = 50
        self._preamp = False
        self._att = False
        self._nb = False
        self._nr = False
        self._split = False
        self._swr: float = 2.4

    def _pick_initial_freq(self) -> int:
        for lo, hi in self._band_limits:
            if lo <= 14_200_000 <= hi:
                return 14_200_000
        if self._band_limits:
            lo, hi = self._band_limits[0]
            return (lo + hi) // 2
        return 14_200_000

    def set_mock_cos(self, *, cos_a: bool = False, cos_b: bool = False) -> None:
        with self._lock:
            self._cos_active = bool(cos_a or cos_b)

    def update_capabilities(
        self,
        *,
        modes: list[str] | None = None,
        band_limits: list[tuple[int, int]] | None = None,
        model_name: str | None = None,
    ) -> None:
        """Hot-sync profile metadata/capabilities when the active profile is edited via PUT."""
        with self._lock:
            if model_name:
                self._model = model_name
            if modes is not None:
                self._modes = [m.upper() for m in modes if m]
                if self._modes and self._mode not in self._modes:
                    self._mode = "USB" if "USB" in self._modes else self._modes[0]
            if band_limits is not None:
                self._band_limits = [(int(lo), int(hi)) for lo, hi in band_limits]

    def is_active_cos(self) -> bool:
        with self._lock:
            return self._cos_active

    def connect(self) -> None:
        with self._lock:
            self._connected = True

    def close(self) -> None:
        with self._lock:
            self._ptt_active = False
            self._connected = False

    def identify(self) -> dict[str, str]:
        return {"model": self._model, "version": "mock-hamlib"}

    def set_cat_ptt(self, active: bool) -> None:
        with self._lock:
            self._ptt_active = bool(active)

    def get_cat_ptt(self) -> bool:
        with self._lock:
            return self._ptt_active

    def get_s_meter_db(self) -> float | None:
        with self._lock:
            return -6.0 if self._cos_active else -36.0

    def get_status(self) -> RadioStatus:
        with self._lock:
            return RadioStatus(cos_a=self._cos_active, cos_b=False, monitor=False)

    def get_snapshot(self) -> RadioSnapshot:
        with self._lock:
            return RadioSnapshot(
                model=self._model,
                version="mock-hamlib",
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
                cos_a=self._cos_active,
                cos_b=False,
                monitor=False,
                other_slot="B" if self._slot == "A" else "A",
                other_vfo=True,
                other_channel=None,
            )

    def set_frequency(self, hz: int) -> None:
        if hz <= 0:
            raise ValueError("frequency must be positive")
        with self._lock:
            self._freq_hz = int(hz)
            if self._slot == "A":
                self._freq_a_hz = self._freq_hz
            else:
                self._freq_b_hz = self._freq_hz

    def set_mode(self, mode: str, passband_hz: int = 0) -> None:
        norm = mode.strip().upper()
        with self._lock:
            if self._modes and norm not in self._modes:
                raise UnsupportedCapabilityError(f"Mode {norm!r} nicht unterstützt ({self._model})")
            self._mode = norm
            if passband_hz > 0:
                self._passband_hz = int(passband_hz)
            else:
                self._passband_hz = default_passband_for_mode(norm)

    def set_passband(self, passband_hz: int) -> None:
        pb = int(passband_hz)
        if pb <= 0:
            raise ValueError("passband_hz must be positive")
        with self._lock:
            self._passband_hz = pb

    def set_atu(self, enabled: bool) -> None:
        with self._lock:
            self._atu_enabled = bool(enabled)
            if not self._atu_enabled:
                self._swr = 2.4

    def get_atu(self) -> bool:
        with self._lock:
            return self._atu_enabled

    def start_atu_tune(self) -> float | None:
        with self._lock:
            self._atu_enabled = True
            self._swr = 1.2
            return self._swr

    def set_rf_power_percent(self, percent: int) -> None:
        pct = max(1, min(100, int(percent)))
        with self._lock:
            self._rf_power_percent = pct
            self._power = "low" if pct <= 33 else ("medium" if pct <= 66 else "high")

    def get_rf_power_percent(self) -> int | None:
        with self._lock:
            return self._rf_power_percent

    def set_preamp(self, enabled: bool) -> None:
        with self._lock:
            self._preamp = bool(enabled)

    def set_att(self, enabled: bool) -> None:
        with self._lock:
            self._att = bool(enabled)

    def set_nb(self, enabled: bool) -> None:
        with self._lock:
            self._nb = bool(enabled)

    def set_nr(self, enabled: bool) -> None:
        with self._lock:
            self._nr = bool(enabled)

    def vfo_swap(self) -> None:
        with self._lock:
            self._freq_a_hz, self._freq_b_hz = self._freq_b_hz, self._freq_a_hz
            self._freq_hz = self._freq_a_hz if self._slot == "A" else self._freq_b_hz

    def vfo_copy(self) -> None:
        with self._lock:
            if self._slot == "A":
                self._freq_b_hz = self._freq_a_hz
            else:
                self._freq_a_hz = self._freq_b_hz

    def set_split(self, enabled: bool) -> None:
        with self._lock:
            self._split = bool(enabled)

    def get_swr(self) -> float | None:
        with self._lock:
            return self._swr

    def get_extended_state(self) -> dict[str, Any]:
        with self._lock:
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
                "other_frequency_hz": self._freq_b_hz if self._slot == "A" else self._freq_a_hz,
            }

    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        with self._lock:
            self._offset_hz = max(0, int(hz))
            self._duplex = "simplex" if self._offset_hz == 0 else (duplex or "-")

    def set_bandwidth(self, hz: int) -> None:
        with self._lock:
            self._passband_hz = int(hz)

    def set_power(self, level: PowerLevel) -> None:
        with self._lock:
            self._power = level

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        with self._lock:
            tone = ToneState(mode="ctcss", ctcss_tenths=int(tenths))
            if rx:
                self._rx_tone = tone
            else:
                self._tx_tone = tone

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        with self._lock:
            tone = ToneState(mode="dcs", dcs_code=int(code), dcs_invert=bool(invert))
            if rx:
                self._rx_tone = tone
            else:
                self._tx_tone = tone

    def set_tone_off(self, rx: bool = False) -> None:
        with self._lock:
            if rx:
                self._rx_tone = ToneState()
            else:
                self._tx_tone = ToneState()

    def set_squelch(self, level: int) -> None:
        with self._lock:
            self._squelch = int(level)

    def set_volume(self, level: int) -> None:
        with self._lock:
            self._volume = int(level)

    def select_slot(self, slot: SlotName) -> None:
        with self._lock:
            self._slot = slot
            self._freq_hz = self._freq_a_hz if slot == "A" else self._freq_b_hz

    def health(self) -> BusHealth:
        with self._lock:
            return BusHealth(connected=self._connected, mock=True, consecutive_failures=0)


# ---------------------------------------------------------------------------
# 2. PTT Backends (PttBackend extends GpioHAL so Watchdog works transparently)
# ---------------------------------------------------------------------------


class PttBackend(GpioHAL, ABC):
    """Abstract PTT actuator backend compatible with `PttWatchdog` (`GpioHAL`)."""

    driver_name: str = "abstract"

    def pulse_up(self, duration_ms: int | None = None) -> None:
        raise UnsupportedCapabilityError(
            f"PTT backend {self.driver_name!r} does not support UP/DOWN GPIO pulses"
        )

    def pulse_down(self, duration_ms: int | None = None) -> None:
        raise UnsupportedCapabilityError(
            f"PTT backend {self.driver_name!r} does not support UP/DOWN GPIO pulses"
        )

    def is_pulsing(self) -> bool:
        return False


class GpioPttBackend(PttBackend):
    """Adapts existing `GpioReal` (`rpi_gpio`) or `GpioMock` (`mock`) to `PttBackend`."""

    def __init__(self, inner: GpioHAL, *, driver_name: str | None = None) -> None:
        self._inner = inner
        self.is_mock = inner.is_mock
        self.driver_name = driver_name or ("mock" if inner.is_mock else "rpi_gpio")

    @property
    def inner(self) -> GpioHAL:
        return self._inner

    def setup(self) -> None:
        self._inner.setup()

    def cleanup(self) -> None:
        self._inner.cleanup()

    def set_ptt(self, active: bool) -> None:
        self._inner.set_ptt(active)

    def get_ptt(self) -> bool:
        return self._inner.get_ptt()

    def pulse_up(self, duration_ms: int | None = None) -> None:
        self._inner.pulse_up(duration_ms)

    def pulse_down(self, duration_ms: int | None = None) -> None:
        self._inner.pulse_down(duration_ms)

    def is_pulsing(self) -> bool:
        return self._inner.is_pulsing()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class CatPttBackend(PttBackend):
    """Drives PTT over the active `CatBackend` (e.g. Hamlib `T 1` / `T 0`)."""

    driver_name = "cat"
    is_mock = False

    def __init__(self, cat: CatBackend) -> None:
        self._cat = cat
        self._lock = threading.RLock()
        self._ptt_active = False
        self._initialized = False

    def setup(self) -> None:
        with self._lock:
            self._initialized = True
            self._ptt_active = False
            # Best-effort fail-safe off once CAT is connected
            with contextlib.suppress(Exception):
                self._cat.set_cat_ptt(False)

    def cleanup(self) -> None:
        with self._lock:
            with contextlib.suppress(Exception):
                self._cat.set_cat_ptt(False)
            self._ptt_active = False
            self._initialized = False

    def set_ptt(self, active: bool) -> None:
        with self._lock:
            if not active:
                self._ptt_active = False
                try:
                    self._cat.set_cat_ptt(False)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("CatPttBackend.set_ptt(False) failed: %s", exc)
                return
            if not self._initialized:
                raise HalError("CatPttBackend.setup() must be called before asserting PTT")
            self._cat.set_cat_ptt(True)
            self._ptt_active = True

    def get_ptt(self) -> bool:
        with self._lock:
            return self._ptt_active


class SerialControlLinePttBackend(PttBackend):
    """Drives PTT via USB-Serial RTS (`serial_rts`) or DTR (`serial_dtr`, e.g. Digirig Mobile)."""

    is_mock = False

    def __init__(
        self,
        *,
        port: str,
        line: Literal["rts", "dtr"] = "rts",
        invert: bool = False,
        serial_factory: Callable[..., Any] | None = None,
    ) -> None:
        if line not in ("rts", "dtr"):
            raise ValueError(f"serial PTT line must be 'rts' or 'dtr', got {line!r}")
        self._port = port
        self._line = line
        self._invert = bool(invert)
        self._serial_factory = serial_factory
        self.driver_name = f"serial_{line}"

        self._lock = threading.RLock()
        self._ser: Any = None
        self._ptt_active = False

    def _open_serial(self) -> Any:
        if self._serial_factory is not None:
            return self._serial_factory(self._port)
        try:
            import serial  # type: ignore[import-untyped]
        except ImportError as exc:
            raise HalError(
                "`pyserial` is required for serial RTS/DTR PTT control."
            ) from exc
        # Open without pulsing RTS/DTR high during port initialization
        ser = serial.Serial()
        ser.port = self._port
        ser.baudrate = 9600
        ser.timeout = 0.2
        ser.rts = self._invert
        ser.dtr = self._invert
        ser.open()
        return ser

    def _apply_line_locked(self, active: bool) -> None:
        if self._ser is None:
            return
        physical = (not active) if self._invert else bool(active)
        if self._line == "rts":
            self._ser.rts = physical
        else:
            self._ser.dtr = physical

    def setup(self) -> None:
        with self._lock:
            if self._ser is None:
                self._ser = self._open_serial()
            self._ptt_active = False
            self._apply_line_locked(False)

    def cleanup(self) -> None:
        with self._lock:
            self._ptt_active = False
            try:
                self._apply_line_locked(False)
            finally:
                if self._ser is not None:
                    with contextlib.suppress(Exception):
                        self._ser.close()
                    self._ser = None

    def set_ptt(self, active: bool) -> None:
        with self._lock:
            if not active:
                self._ptt_active = False
                self._apply_line_locked(False)
                return
            if self._ser is None:
                raise HalError(
                    f"{self.driver_name} PTT backend is not initialized (call setup() first)"
                )
            self._apply_line_locked(True)
            self._ptt_active = True

    def get_ptt(self) -> bool:
        with self._lock:
            return self._ptt_active


class Cm108HidPttBackend(PttBackend):
    """Drives USB-HID GPIO PTT on C-Media CM108 / CM108AH / CM119 / AIOC soundcards.

    Standard AllStarLink / Digirig / AIOC convention uses CM108 GPIO3 (bit 2, mask 0x04)
    via 5-byte HID output report `[0x00, 0x00, gpio_data, gpio_dir, 0x00]`.
    """

    driver_name = "cm108_hid"
    is_mock = False
    DEFAULT_VID = 0x0D8C
    DEFAULT_PID = 0x000C

    def __init__(
        self,
        *,
        vid: int = DEFAULT_VID,
        pid: int = DEFAULT_PID,
        device_path: str | None = None,
        gpio_pin: int = 3,
        invert: bool = False,
        hid_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not 1 <= int(gpio_pin) <= 4:
            raise ValueError(f"CM108 GPIO pin must be in 1..4, got {gpio_pin}")
        self._vid = int(vid)
        self._pid = int(pid)
        self._device_path = device_path or None
        self._gpio_pin = int(gpio_pin)
        self._gpio_mask = 1 << (self._gpio_pin - 1)
        self._invert = bool(invert)
        self._hid_factory = hid_factory

        self._lock = threading.RLock()
        self._dev: Any = None
        self._ptt_active = False

    def _build_report(self, active: bool) -> bytes:
        physical = (not active) if self._invert else bool(active)
        data_byte = self._gpio_mask if physical else 0x00
        dir_byte = self._gpio_mask
        return bytes([0x00, 0x00, data_byte, dir_byte, 0x00])

    def _open_hid(self) -> Any:
        if self._hid_factory is not None:
            return self._hid_factory(
                vid=self._vid, pid=self._pid, path=self._device_path
            )
        try:
            import hid  # type: ignore[import-not-found]
        except ImportError as exc:
            raise HalError(
                "`hidapi` (`hid`) is not installed. Install it (`pip install hidapi`) "
                "to use `cm108_hid` PTT."
            ) from exc
        dev = hid.device()
        if self._device_path:
            dev.open_path(self._device_path.encode("utf-8"))
        else:
            dev.open(self._vid, self._pid)
        return dev

    def setup(self) -> None:
        with self._lock:
            if self._dev is None:
                self._dev = self._open_hid()
            self._ptt_active = False
            self._dev.write(self._build_report(False))

    def cleanup(self) -> None:
        with self._lock:
            self._ptt_active = False
            try:
                if self._dev is not None:
                    with contextlib.suppress(Exception):
                        self._dev.write(self._build_report(False))
            finally:
                if self._dev is not None:
                    with contextlib.suppress(Exception):
                        self._dev.close()
                    self._dev = None

    def set_ptt(self, active: bool) -> None:
        with self._lock:
            if not active:
                self._ptt_active = False
                if self._dev is not None:
                    self._dev.write(self._build_report(False))
                return
            if self._dev is None:
                raise HalError("Cm108HidPttBackend.setup() must be called before asserting PTT")
            self._dev.write(self._build_report(True))
            self._ptt_active = True

    def get_ptt(self) -> bool:
        with self._lock:
            return self._ptt_active


class VoxPttBackend(PttBackend):
    """Software-only VOX PTT backend (e.g. SignaLink USB): no hardware PTT line.

    Reports logical PTT state back to the central `PttWatchdog` so single-owner
    TX locking, TOT enforcement, emergency stop, and the hard WebRTC TX audio gate
    remain 100% active while TX audio triggers the external VOX circuit.
    """

    driver_name = "vox"
    is_mock = False

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialized = False
        self._ptt_active = False

    def setup(self) -> None:
        with self._lock:
            self._initialized = True
            self._ptt_active = False

    def cleanup(self) -> None:
        with self._lock:
            self._ptt_active = False
            self._initialized = False

    def set_ptt(self, active: bool) -> None:
        with self._lock:
            if not active:
                self._ptt_active = False
                return
            if not self._initialized:
                raise HalError("VoxPttBackend.setup() must be called before asserting PTT")
            self._ptt_active = True

    def get_ptt(self) -> bool:
        with self._lock:
            return self._ptt_active


# ---------------------------------------------------------------------------
# 3. COS / Squelch Backends (`CosBackend`)
# ---------------------------------------------------------------------------


class CosBackend(ABC):
    """Abstract Carrier-Operated-Squelch / Busy-Channel detector."""

    driver_name: str = "abstract"

    def setup(self) -> None:
        """Optional resource initialization."""

    def cleanup(self) -> None:
        """Optional resource teardown."""

    @abstractmethod
    def is_cos_open(self) -> bool:
        """Return True when carrier / squelch is open."""


class NoneCosBackend(CosBackend):
    driver_name = "none"

    def is_cos_open(self) -> bool:
        return False


class CatPollCosBackend(CosBackend):
    driver_name = "cat_poll"

    def __init__(self, cat: RadioHAL) -> None:
        self._cat = cat

    def is_cos_open(self) -> bool:
        try:
            st = self._cat.get_status()
            return bool(st.cos_a or st.cos_b)
        except Exception:  # noqa: BLE001
            return False


class AudioLevelCosBackend(CosBackend):
    """Software squelch COS detector based on live RX RMS dBFS with 3 dB hysteresis."""

    driver_name = "audio_level"

    def __init__(
        self,
        level_provider: Callable[[], AudioLevel],
        *,
        threshold_dbfs: float = -40.0,
        hysteresis_db: float = 3.0,
    ) -> None:
        self._level_provider = level_provider
        self._threshold_dbfs = float(threshold_dbfs)
        self._hysteresis_db = max(0.5, float(hysteresis_db))
        self._open = False
        self._lock = threading.Lock()

    def is_cos_open(self) -> bool:
        rms = self._level_provider().rms_db
        with self._lock:
            if self._open:
                if rms < (self._threshold_dbfs - self._hysteresis_db):
                    self._open = False
            elif rms >= self._threshold_dbfs:
                self._open = True
            return self._open


class SerialCtsCosBackend(CosBackend):
    """Reads hardware COS from a USB-Serial CTS pin (with optional inversion)."""

    driver_name = "serial_cts"

    def __init__(
        self,
        *,
        port: str,
        invert: bool = False,
        serial_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._port = port
        self._invert = bool(invert)
        self._serial_factory = serial_factory
        self._lock = threading.Lock()
        self._ser: Any = None

    def setup(self) -> None:
        with self._lock:
            if self._ser is not None:
                return
            if self._serial_factory is not None:
                self._ser = self._serial_factory(self._port)
                return
            try:
                import serial  # type: ignore[import-untyped]
            except ImportError as exc:
                raise HalError("`pyserial` is required for serial_cts COS detection.") from exc
            self._ser = serial.Serial(self._port, baudrate=9600, timeout=0.2)

    def cleanup(self) -> None:
        with self._lock:
            if self._ser is not None:
                with contextlib.suppress(Exception):
                    self._ser.close()
                self._ser = None

    def is_cos_open(self) -> bool:
        with self._lock:
            if self._ser is None:
                return False
            raw = bool(getattr(self._ser, "cts", False))
            return (not raw) if self._invert else raw


class RpiGpioCosBackend(CosBackend):
    """Reads digital COS from a Raspberry Pi GPIO input pin via `gpiod`."""

    driver_name = "rpi_gpio"

    def __init__(
        self,
        *,
        chip_path: str = "/dev/gpiochip0",
        pin: int = 23,
        invert: bool = False,
    ) -> None:
        self._chip_path = chip_path
        self._pin = int(pin)
        self._invert = bool(invert)
        self._lock = threading.Lock()
        self._request: Any = None

    def setup(self) -> None:
        with self._lock:
            if self._request is not None:
                return
            try:
                import gpiod  # type: ignore[import-not-found]
                from gpiod.line import Direction  # type: ignore[import-not-found]
            except ImportError as exc:
                raise HalError(
                    "`gpiod` is required for `rpi_gpio` COS detection (install .[pi])."
                ) from exc
            self._request = gpiod.request_lines(
                self._chip_path,
                consumer="rt95-remote-cos",
                config={self._pin: gpiod.LineSettings(direction=Direction.INPUT)},
            )

    def cleanup(self) -> None:
        with self._lock:
            if self._request is not None:
                with contextlib.suppress(Exception):
                    self._request.release()
                self._request = None

    def is_cos_open(self) -> bool:
        with self._lock:
            if self._request is None:
                return False
            val = self._request.get_value(self._pin)
            raw = getattr(val, "value", int(val)) == 1
            return (not raw) if self._invert else raw


# ---------------------------------------------------------------------------
# 4. Atomic Fail-Safe Proxies for Hot-Swapping Hardware Without Breaking Watchdog
# ---------------------------------------------------------------------------


class SwappablePttProxy(GpioHAL):
    """Permanent `GpioHAL` proxy held by `PttWatchdog` & WebRTC PTT gate across profile swaps."""

    def __init__(self, initial: GpioHAL) -> None:
        self._lock = threading.RLock()
        self._target: GpioHAL = initial
        self.is_mock = initial.is_mock

    @property
    def target(self) -> GpioHAL:
        with self._lock:
            return self._target

    def swap(self, new_target: GpioHAL) -> GpioHAL:
        """Force old PTT OFF and atomically bind the new `PttBackend` (guaranteed OFF)."""
        with self._lock:
            old = self._target
            with contextlib.suppress(Exception):
                old.set_ptt(False)
            with contextlib.suppress(Exception):
                new_target.set_ptt(False)
            self._target = new_target
            self.is_mock = new_target.is_mock
            return old

    def setup(self) -> None:
        with self._lock:
            self._target.setup()

    def cleanup(self) -> None:
        with self._lock:
            self._target.cleanup()

    def set_ptt(self, active: bool) -> None:
        with self._lock:
            self._target.set_ptt(active)

    def get_ptt(self) -> bool:
        with self._lock:
            return self._target.get_ptt()

    def pulse_up(self, duration_ms: int | None = None) -> None:
        with self._lock:
            self._target.pulse_up(duration_ms)

    def pulse_down(self, duration_ms: int | None = None) -> None:
        with self._lock:
            self._target.pulse_down(duration_ms)

    def is_pulsing(self) -> bool:
        with self._lock:
            return self._target.is_pulsing()

    def __getattr__(self, name: str) -> Any:
        with self._lock:
            return getattr(self._target, name)


class SwappableAudioProxy(AudioHAL):
    """Permanent `AudioHAL` proxy held by `WebRtcAudioManager` & calibration across profile swaps."""

    def __init__(self, initial: AudioHAL) -> None:
        self._lock = threading.RLock()
        self._target: AudioHAL = initial
        self.sample_rate = initial.sample_rate
        self.frame_ms = initial.frame_ms
        self.is_mock = initial.is_mock

    @property
    def target(self) -> AudioHAL:
        with self._lock:
            return self._target

    def swap(self, new_target: AudioHAL) -> AudioHAL:
        with self._lock:
            old = self._target
            self._target = new_target
            self.sample_rate = new_target.sample_rate
            self.frame_ms = new_target.frame_ms
            self.is_mock = new_target.is_mock
            return old

    def start_rx(self, callback: RxFrameCallback | None = None) -> None:
        with self._lock:
            self._target.start_rx(callback)

    def stop_rx(self) -> None:
        with self._lock:
            self._target.stop_rx()

    def write_tx(self, pcm_int16: bytes) -> None:
        with self._lock:
            self._target.write_tx(pcm_int16)

    def get_rx_level(self) -> AudioLevel:
        with self._lock:
            return self._target.get_rx_level()

    def get_tx_level(self) -> AudioLevel:
        with self._lock:
            return self._target.get_tx_level()

    def list_devices(self) -> list[AudioDeviceInfo]:
        with self._lock:
            return self._target.list_devices()

    def close(self) -> None:
        with self._lock:
            self._target.close()

    def __getattr__(self, name: str) -> Any:
        with self._lock:
            return getattr(self._target, name)
