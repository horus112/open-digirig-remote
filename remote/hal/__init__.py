"""Hardware Abstraction Layer (HAL) for Radio, GPIO, and Audio."""

from remote.hal.audio_mock import AudioMock
from remote.hal.audio_real import AudioReal
from remote.hal.factory import HardwareBundle, create_hardware
from remote.hal.gpio_mock import GpioMock
from remote.hal.gpio_real import GpioReal
from remote.hal.interfaces import (
    AudioDeviceInfo,
    AudioHAL,
    AudioLevel,
    BusHealth,
    GpioEvent,
    GpioHAL,
    GpioInterlockError,
    HalError,
    MemoryModeError,
    ProtocolError,
    RadioError,
    RadioHAL,
    RadioSnapshot,
    RadioStatus,
    ToneState,
    UnsupportedDuplexError,
    VerifyError,
    compute_audio_level,
    validate_v1_offset,
)
from remote.hal.radio_mock import RadioMock
from remote.hal.radio_real import RadioReal, SerialWorker

__all__ = [
    "AudioDeviceInfo",
    "AudioHAL",
    "AudioLevel",
    "AudioMock",
    "AudioReal",
    "BusHealth",
    "GpioEvent",
    "GpioHAL",
    "GpioInterlockError",
    "GpioMock",
    "GpioReal",
    "HalError",
    "HardwareBundle",
    "MemoryModeError",
    "ProtocolError",
    "RadioError",
    "RadioHAL",
    "RadioMock",
    "RadioReal",
    "RadioSnapshot",
    "RadioStatus",
    "SerialWorker",
    "ToneState",
    "UnsupportedDuplexError",
    "VerifyError",
    "compute_audio_level",
    "create_hardware",
    "validate_v1_offset",
]
