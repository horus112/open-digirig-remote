"""Hardware factory switching cleanly between real Raspberry Pi hardware and mocks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Self

from remote.config import Settings
from remote.hal.audio_mock import AudioMock
from remote.hal.audio_real import AudioReal
from remote.hal.gpio_mock import GpioMock
from remote.hal.gpio_real import GpioReal
from remote.hal.interfaces import AudioHAL, GpioHAL, RadioHAL
from remote.hal.radio_mock import RadioMock
from remote.hal.radio_real import RadioReal


@dataclass
class HardwareBundle:
    """Coordinated set of Radio, GPIO, and Audio HAL instances."""

    radio: RadioHAL
    gpio: GpioHAL
    audio: AudioHAL
    mock_mode: bool

    def setup(self) -> None:
        """Initialize GPIO fail-safe first, then connect radio serial bus."""
        self.gpio.setup()
        try:
            self.radio.connect()
        except BaseException:
            self.gpio.cleanup()
            raise

    def close(self) -> None:
        """Fail-safe shutdown: force PTT off immediately, then close audio & serial."""
        try:
            self.gpio.set_ptt(False)
        finally:
            try:
                self.audio.close()
            finally:
                try:
                    self.radio.close()
                finally:
                    self.gpio.cleanup()

    def __enter__(self) -> Self:
        self.setup()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def create_hardware(settings: Settings) -> HardwareBundle:
    """Create either full in-memory mocks (`MOCK_HARDWARE=true`) or real hardware HALs."""
    if settings.mock_hardware:
        radio = RadioMock()

        def _on_mock_pulse(button: str) -> None:
            if button == "UP":
                radio.step_frequency(+1)
            elif button == "DOWN":
                radio.step_frequency(-1)

        gpio = GpioMock(
            ptt_pin=settings.gpio_ptt_pin,
            up_pin=settings.gpio_up_pin,
            down_pin=settings.gpio_down_pin,
            default_pulse_ms=settings.gpio_pulse_ms,
            on_pulse=_on_mock_pulse,
        )
        audio = AudioMock(
            sample_rate=settings.audio_sample_rate,
            frame_ms=settings.audio_frame_ms,
            cos_provider=radio.is_active_cos,
        )
        return HardwareBundle(radio=radio, gpio=gpio, audio=audio, mock_mode=True)

    radio_real = RadioReal(
        settings.serial_port,
        timeout=settings.serial_timeout_s,
        retries=settings.serial_retries,
        write_interval_s=settings.serial_write_interval_s,
    )
    gpio_real = GpioReal(
        chip_path=settings.gpio_chip,
        ptt_pin=settings.gpio_ptt_pin,
        up_pin=settings.gpio_up_pin,
        down_pin=settings.gpio_down_pin,
        default_pulse_ms=settings.gpio_pulse_ms,
    )
    audio_real = AudioReal(
        input_device=settings.audio_input_device,
        output_device=settings.audio_output_device,
        sample_rate=settings.audio_sample_rate,
        frame_ms=settings.audio_frame_ms,
    )
    return HardwareBundle(radio=radio_real, gpio=gpio_real, audio=audio_real, mock_mode=False)
