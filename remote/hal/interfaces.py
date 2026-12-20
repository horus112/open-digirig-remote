"""Abstract interfaces, shared data models, and exceptions for the HAL."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Self

import numpy as np

from remote.hal._at778_compat import at778_radio as r

# Re-export core radio exception hierarchy so callers depend on `remote.hal`.
RadioError = r.RadioError
ProtocolError = r.ProtocolError
MemoryModeError = r.MemoryModeError
VerifyError = r.VerifyError

PowerLevel = Literal["low", "medium", "high"]
SlotName = Literal["A", "B"]
ToneMode = Literal["off", "ctcss", "dcs"]
DuplexMode = Literal["simplex", "-"]


class HalError(Exception):
    """Base exception for HAL-specific hardware or safety errors."""


class GpioInterlockError(HalError):
    """Raised when a GPIO operation violates safety interlocks (e.g. UP/DOWN during PTT)."""


class UnsupportedDuplexError(HalError):
    """Raised when an unsupported duplex mode (e.g. '+' or 'split' in v1) is requested."""


@dataclass(frozen=True)
class ToneState:
    """TX or RX tone configuration."""

    mode: ToneMode = "off"
    ctcss_tenths: int | None = None
    dcs_code: int | None = None
    dcs_invert: bool = False


@dataclass(frozen=True)
class RadioStatus:
    """Fast carrier/monitor status frame (`ST`)."""

    cos_a: bool = False
    cos_b: bool = False
    monitor: bool = False


@dataclass(frozen=True)
class RadioSnapshot:
    """Complete live state snapshot of the transceiver."""

    model: str
    version: str
    slot: SlotName
    vfo: bool
    channel: int | None
    band_limit: int
    dual_watch: bool
    scanning: bool | None
    frequency_hz: int | None
    offset_hz: int | None
    duplex: str | None
    bandwidth_hz: int | None
    power: str | None
    tx_tone: ToneState
    rx_tone: ToneState
    squelch: int
    volume: int
    step_hz: int | None
    cos_a: bool
    cos_b: bool
    monitor: bool
    other_slot: SlotName
    other_vfo: bool
    other_channel: int | None


@dataclass(frozen=True)
class BusHealth:
    """Health telemetry for the radio serial bus."""

    connected: bool
    mock: bool
    consecutive_failures: int = 0
    last_ok_at: float | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class GpioEvent:
    """Audit event recorded when a GPIO pin changes state."""

    pin: int
    button: str
    active: bool
    timestamp: float
    duration_ms: int | None = None


@dataclass(frozen=True)
class AudioLevel:
    """Instantaneous audio level metrics in dBFS (used as S-meter substitute on RX)."""

    rms_db: float = -96.0
    peak_db: float = -96.0
    clipping: bool = False


@dataclass(frozen=True)
class AudioDeviceInfo:
    """Descriptor for a host audio device."""

    index: int
    name: str
    max_input_channels: int
    max_output_channels: int
    default_samplerate: float


MIN_DBFS = -96.0
CLIP_THRESHOLD_INT16 = 32760


def compute_audio_level(pcm_int16: bytes) -> AudioLevel:
    """Compute RMS and peak dBFS from mono 16-bit signed little-endian PCM bytes."""
    if not pcm_int16:
        return AudioLevel()
    samples = np.frombuffer(pcm_int16, dtype="<i2")
    if samples.size == 0:
        return AudioLevel()

    abs_samples = np.abs(samples.astype(np.float64))
    peak = float(np.max(abs_samples))
    rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))

    rms_db = MIN_DBFS if rms <= 0.0 else max(MIN_DBFS, 20.0 * math.log10(rms / 32768.0))
    peak_db = MIN_DBFS if peak <= 0.0 else max(MIN_DBFS, 20.0 * math.log10(peak / 32768.0))
    return AudioLevel(
        rms_db=round(rms_db, 2),
        peak_db=round(peak_db, 2),
        clipping=peak >= CLIP_THRESHOLD_INT16,
    )


def validate_v1_offset(hz: int, duplex: str | None = None) -> tuple[int, DuplexMode]:
    """Enforce v1 offset/duplex policy: only simplex (`offset=0`) and negative (`'-'`)."""
    if isinstance(hz, bool) or not isinstance(hz, int):
        raise TypeError("offset hz must be an integer")
    if hz < 0:
        raise ValueError(f"offset hz must be non-negative, got {hz}")
    # Ensure value fits the radio's 4-byte 10 Hz BCD codec.
    r.freq_to_bcd(hz)

    if duplex in ("+", "split"):
        raise UnsupportedDuplexError(
            f"Duplex mode {duplex!r} is not supported in v1 (avoids EEPROM writes on PTT). "
            "Use simplex (offset=0) or negative offset ('-')."
        )
    if duplex not in (None, "simplex", "-"):
        raise ValueError(f"unknown duplex mode {duplex!r}")
    if duplex == "simplex" and hz > 0:
        raise ValueError("simplex duplex requires offset_hz == 0")

    effective_duplex: DuplexMode = "simplex" if hz == 0 else "-"
    return hz, effective_duplex


class RadioHAL(ABC):
    """Abstract interface for RT95 / AT-778UV serial mic-bus control."""

    is_mock: bool = False

    @abstractmethod
    def connect(self) -> None:
        """Open connection and verify communication with the radio."""

    @abstractmethod
    def close(self) -> None:
        """Close connection and stop background workers."""

    @abstractmethod
    def identify(self) -> dict[str, str]:
        """Return radio model and firmware version."""

    @abstractmethod
    def get_status(self) -> RadioStatus:
        """Poll fast carrier/monitor status (`ST` frame)."""

    @abstractmethod
    def get_snapshot(self) -> RadioSnapshot:
        """Read complete live transceiver state."""

    @abstractmethod
    def set_frequency(self, hz: int) -> None:
        """Tune active VFO frequency in Hz (10 Hz resolution, VFO mode required)."""

    @abstractmethod
    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        """Set repeater offset (v1 supports simplex `hz=0` and negative shift `'-'`)."""

    @abstractmethod
    def set_bandwidth(self, hz: int) -> None:
        """Set FM bandwidth (12500, 20000, or 25000 Hz)."""

    @abstractmethod
    def set_power(self, level: PowerLevel) -> None:
        """Set TX RF power ('low', 'medium', 'high')."""

    @abstractmethod
    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        """Set TX or RX CTCSS tone in tenths of a Hz (e.g. 885 = 88.5 Hz)."""

    @abstractmethod
    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        """Set TX or RX DCS octal code (000..777) and polarity."""

    @abstractmethod
    def set_tone_off(self, rx: bool = False) -> None:
        """Disable TX or RX tone squelch/subtone."""

    @abstractmethod
    def set_squelch(self, level: int) -> None:
        """Set squelch level (0..9)."""

    @abstractmethod
    def set_volume(self, level: int) -> None:
        """Set audio volume level (1..36)."""

    @abstractmethod
    def select_slot(self, slot: SlotName) -> None:
        """Select active VFO slot ('A' or 'B')."""

    @abstractmethod
    def health(self) -> BusHealth:
        """Return current bus health telemetry."""

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class GpioHAL(ABC):
    """Abstract interface for PTT, UP, and DOWN GPIO control."""

    is_mock: bool = False

    @abstractmethod
    def setup(self) -> None:
        """Initialize all GPIO lines fail-safe to LOW (inactive)."""

    @abstractmethod
    def cleanup(self) -> None:
        """Force all GPIO lines LOW (PTT off!) and release hardware resources."""

    @abstractmethod
    def set_ptt(self, active: bool) -> None:
        """Assert (`True`) or release (`False`) PTT on GPIO 17."""

    @abstractmethod
    def get_ptt(self) -> bool:
        """Return current PTT hardware output state."""

    @abstractmethod
    def pulse_up(self, duration_ms: int | None = None) -> None:
        """Send an active-high pulse on GPIO 27 (RJ45 Pin 5 UP)."""

    @abstractmethod
    def pulse_down(self, duration_ms: int | None = None) -> None:
        """Send an active-high pulse on GPIO 22 (RJ45 Pin 6 DOWN)."""

    @abstractmethod
    def is_pulsing(self) -> bool:
        """Return True while an UP or DOWN pulse is currently in progress."""

    def __enter__(self) -> Self:
        self.setup()
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()


RxFrameCallback = Callable[[bytes, AudioLevel], None]


class AudioHAL(ABC):
    """Abstract interface for bidirectional USB soundcard audio (RX/TX)."""

    is_mock: bool = False
    sample_rate: int = 48000
    frame_ms: int = 20

    @property
    def frame_samples(self) -> int:
        return (self.sample_rate * self.frame_ms) // 1000

    @property
    def frame_bytes(self) -> int:
        return self.frame_samples * 2  # mono 16-bit signed PCM

    @abstractmethod
    def start_rx(self, callback: RxFrameCallback | None = None) -> None:
        """Start capturing RX audio frames and updating live RX level metrics."""

    @abstractmethod
    def stop_rx(self) -> None:
        """Stop RX audio capture."""

    @abstractmethod
    def write_tx(self, pcm_int16: bytes) -> None:
        """Write one mono Int16 PCM frame to the TX audio output."""

    @abstractmethod
    def get_rx_level(self) -> AudioLevel:
        """Return the latest RX RMS/Peak dBFS audio level."""

    @abstractmethod
    def get_tx_level(self) -> AudioLevel:
        """Return the latest TX RMS/Peak dBFS audio level."""

    @abstractmethod
    def list_devices(self) -> list[AudioDeviceInfo]:
        """List available input/output audio devices."""

    @abstractmethod
    def close(self) -> None:
        """Stop all audio streams and release devices."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
