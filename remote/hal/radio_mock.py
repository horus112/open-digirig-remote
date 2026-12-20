"""Full in-memory RT95 / AT-778UV RadioHAL mock for hardware-free PC development."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from remote.hal._at778_compat import at778_radio as r
from remote.hal.interfaces import (
    BusHealth,
    MemoryModeError,
    PowerLevel,
    RadioHAL,
    RadioSnapshot,
    RadioStatus,
    SlotName,
    ToneState,
    validate_v1_offset,
)


@dataclass
class _MockSlot:
    vfo: bool = True
    channel: int | None = None
    frequency_hz: int = 145_500_000
    offset_hz: int = 0
    duplex: str = "simplex"
    bandwidth_hz: int = 12500
    power: PowerLevel = "low"
    tx_tone: ToneState = field(default_factory=ToneState)
    rx_tone: ToneState = field(default_factory=ToneState)


class RadioMock(RadioHAL):
    """Realistic RT95 / AT-778UV mock matching firmware validations and VFO guard."""

    is_mock = True

    def __init__(
        self,
        *,
        model: str = "RT95-MOCK",
        version: str = "V1.41M",
        band_limit: int = 0,
        latency_s: float = 0.0,
    ) -> None:
        self._model = model
        self._version = version
        self._band_limit = band_limit
        self._latency_s = max(0.0, latency_s)
        self._lock = threading.RLock()
        self._connected = False
        self._last_ok_at: float | None = None

        self._active_slot: SlotName = "A"
        self._slots: dict[SlotName, _MockSlot] = {
            "A": _MockSlot(frequency_hz=145_500_000, offset_hz=0, duplex="simplex"),
            "B": _MockSlot(frequency_hz=438_825_000, offset_hz=7_600_000, duplex="-"),
        }
        self._squelch: int = 3
        self._volume: int = 12
        self._step_hz: int = 12500
        self._dual_watch: bool = False
        self._cos_a: bool = False
        self._cos_b: bool = False
        self._monitor: bool = False

    def _simulate_io(self) -> None:
        if not self._connected:
            raise r.RadioError("mock radio is not connected")
        if self._latency_s > 0.0:
            time.sleep(self._latency_s)
        self._last_ok_at = time.monotonic()

    def _require_vfo(self) -> _MockSlot:
        slot = self._slots[self._active_slot]
        if not slot.vfo:
            raise MemoryModeError(r.MEMORY_REFUSAL)
        return slot

    def connect(self) -> None:
        with self._lock:
            self._connected = True
            self._last_ok_at = time.monotonic()

    def close(self) -> None:
        with self._lock:
            self._connected = False

    def identify(self) -> dict[str, str]:
        with self._lock:
            self._simulate_io()
            return {"model": self._model, "version": self._version}

    def get_status(self) -> RadioStatus:
        with self._lock:
            self._simulate_io()
            return RadioStatus(
                cos_a=self._cos_a,
                cos_b=self._cos_b,
                monitor=self._monitor,
            )

    def get_snapshot(self) -> RadioSnapshot:
        with self._lock:
            self._simulate_io()
            active = self._slots[self._active_slot]
            other_name: SlotName = "B" if self._active_slot == "A" else "A"
            other = self._slots[other_name]
            return RadioSnapshot(
                model=self._model,
                version=self._version,
                slot=self._active_slot,
                vfo=active.vfo,
                channel=active.channel,
                band_limit=self._band_limit,
                dual_watch=self._dual_watch,
                scanning=False if self._active_slot == "B" else None,
                frequency_hz=active.frequency_hz,
                offset_hz=active.offset_hz,
                duplex=active.duplex,
                bandwidth_hz=active.bandwidth_hz,
                power=active.power,
                tx_tone=active.tx_tone,
                rx_tone=active.rx_tone,
                squelch=self._squelch,
                volume=self._volume,
                step_hz=self._step_hz,
                cos_a=self._cos_a,
                cos_b=self._cos_b,
                monitor=self._monitor,
                other_slot=other_name,
                other_vfo=other.vfo,
                other_channel=other.channel,
            )

    def set_frequency(self, hz: int) -> None:
        r.freq_to_bcd(hz)
        with self._lock:
            self._simulate_io()
            slot = self._require_vfo()
            r.check_band(hz, self._band_limit)
            slot.frequency_hz = hz

    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        validated_hz, effective_duplex = validate_v1_offset(hz, duplex)
        with self._lock:
            self._simulate_io()
            slot = self._require_vfo()
            slot.offset_hz = validated_hz
            slot.duplex = effective_duplex

    def set_bandwidth(self, hz: int) -> None:
        if hz not in r.BANDWIDTH_CODES:
            raise ValueError(f"bandwidth must be one of {sorted(r.BANDWIDTH_CODES)}")
        with self._lock:
            self._simulate_io()
            slot = self._require_vfo()
            slot.bandwidth_hz = hz

    def set_power(self, level: PowerLevel) -> None:
        if level not in r.POWER_CODES:
            raise ValueError(f"power must be one of {sorted(r.POWER_CODES)}")
        with self._lock:
            self._simulate_io()
            slot = self._require_vfo()
            slot.power = level

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        r.ctcss_to_code(tenths)
        with self._lock:
            self._simulate_io()
            slot = self._require_vfo()
            tone = ToneState(mode="ctcss", ctcss_tenths=tenths)
            if rx:
                slot.rx_tone = tone
            else:
                slot.tx_tone = tone

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        r.dcs_to_wire(code)
        with self._lock:
            self._simulate_io()
            slot = self._require_vfo()
            tone = ToneState(mode="dcs", dcs_code=code, dcs_invert=bool(invert))
            if rx:
                slot.rx_tone = tone
            else:
                slot.tx_tone = tone

    def set_tone_off(self, rx: bool = False) -> None:
        with self._lock:
            self._simulate_io()
            slot = self._require_vfo()
            if rx:
                slot.rx_tone = ToneState(mode="off")
            else:
                slot.tx_tone = ToneState(mode="off")

    def set_squelch(self, level: int) -> None:
        r._check_range("squelch", level, 0, r.SQUELCH_MAX)
        with self._lock:
            self._simulate_io()
            self._squelch = level

    def set_volume(self, level: int) -> None:
        r._check_range("volume", level, r.VOLUME_MIN, r.VOLUME_MAX)
        with self._lock:
            self._simulate_io()
            self._volume = level

    def select_slot(self, slot: SlotName) -> None:
        slot_upper = slot.upper()
        if slot_upper not in ("A", "B"):
            raise ValueError("slot must be A or B")
        with self._lock:
            self._simulate_io()
            self._active_slot = slot_upper  # type: ignore[assignment]

    def health(self) -> BusHealth:
        with self._lock:
            return BusHealth(
                connected=self._connected,
                mock=True,
                consecutive_failures=0,
                last_ok_at=self._last_ok_at,
                last_error=None,
            )

    # --- Mock-only test & simulation helpers ---

    def set_mock_vfo_mode(self, vfo: bool, channel: int | None = None) -> None:
        """Simulate front-panel switch between VFO and Memory mode for testing guards."""
        with self._lock:
            slot = self._slots[self._active_slot]
            slot.vfo = vfo
            slot.channel = None if vfo else (channel or 1)

    def set_mock_cos(
        self,
        *,
        cos_a: bool | None = None,
        cos_b: bool | None = None,
        monitor: bool | None = None,
    ) -> None:
        """Simulate carrier detect / monitor state."""
        with self._lock:
            if cos_a is not None:
                self._cos_a = cos_a
            if cos_b is not None:
                self._cos_b = cos_b
            if monitor is not None:
                self._monitor = monitor

    def is_active_cos(self) -> bool:
        """Return True if the active slot has carrier detect or monitor open."""
        with self._lock:
            return self._monitor or (
                self._cos_b if self._active_slot == "B" else self._cos_a
            )

    def step_frequency(self, direction: int) -> int:
        """Nudge active VFO frequency by +/- step_hz (wired to GpioMock UP/DOWN pulses)."""
        if direction not in (-1, 1):
            raise ValueError("direction must be -1 or +1")
        with self._lock:
            slot = self._slots[self._active_slot]
            if not slot.vfo:
                return slot.frequency_hz
            candidate = slot.frequency_hz + direction * self._step_hz
            try:
                r.check_band(candidate, self._band_limit)
            except ValueError:
                return slot.frequency_hz
            slot.frequency_hz = candidate
            return candidate
