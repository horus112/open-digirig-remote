"""Hardware factory switching cleanly between mocks, RT95 defaults, and device profiles."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self

from remote.config import Settings
from remote.hal.audio_mock import AudioMock
from remote.hal.audio_openwebrx import AudioOpenWebRx
from remote.hal.audio_real import AudioReal
from remote.hal.backends import (
    AudioLevelCosBackend,
    CatBackend,
    CatPollCosBackend,
    CatPttBackend,
    Cm108HidPttBackend,
    CosBackend,
    GpioPttBackend,
    HamlibCatBackend,
    MockHamlibCatBackend,
    NoneCatBackend,
    NoneCosBackend,
    RpiGpioCosBackend,
    Rt95MicBusCatBackend,
    SerialControlLinePttBackend,
    SerialCtsCosBackend,
    VoxPttBackend,
)
from remote.hal.gpio_mock import GpioMock
from remote.hal.gpio_real import GpioReal
from remote.hal.icom_civ import IcomCivCatBackend, MockIcomCivCatBackend
from remote.hal.interfaces import AudioHAL, GpioHAL, RadioHAL
from remote.hal.radio_mock import RadioMock
from remote.hal.radio_real import RadioReal

if TYPE_CHECKING:
    from remote.storage.profiles import DeviceProfile


@dataclass
class HardwareBundle:
    """Coordinated set of CAT/Radio, PTT/GPIO, COS, and Audio HAL instances."""

    radio: RadioHAL
    gpio: GpioHAL
    audio: AudioHAL
    mock_mode: bool
    cos: CosBackend = field(default_factory=NoneCosBackend)
    profile_id: int | None = None

    def setup(self) -> None:
        """Initialize PTT fail-safe first, then CAT and COS backends."""
        self.gpio.setup()
        try:
            self.radio.connect()
            self.cos.setup()
        except BaseException:
            with contextlib.suppress(Exception):
                self.cos.cleanup()
            with contextlib.suppress(Exception):
                self.radio.close()
            with contextlib.suppress(Exception):
                self.gpio.cleanup()
            raise

    def close(self) -> None:
        """Fail-safe shutdown: force PTT off immediately, then teardown audio, COS & CAT."""
        try:
            with contextlib.suppress(Exception):
                self.gpio.set_ptt(False)
        finally:
            try:
                with contextlib.suppress(Exception):
                    self.audio.close()
            finally:
                try:
                    with contextlib.suppress(Exception):
                        self.cos.cleanup()
                finally:
                    try:
                        with contextlib.suppress(Exception):
                            self.radio.close()
                    finally:
                        with contextlib.suppress(Exception):
                            self.gpio.cleanup()

    def __enter__(self) -> Self:
        self.setup()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _create_audio(
    settings: Settings,
    *,
    cos_provider: Any = None,
    input_device: str | None = None,
    output_device: str | None = None,
    sample_rate: int | None = None,
    frame_ms: int | None = None,
    channel_mode: str = "mono",
) -> AudioHAL:
    sr = sample_rate or settings.audio_sample_rate
    fm = frame_ms or settings.audio_frame_ms

    if settings.openwebrx_url:
        return AudioOpenWebRx(
            settings.openwebrx_url,
            profile=settings.openwebrx_profile,
            mod=settings.openwebrx_mod,
            offset_hz=settings.openwebrx_offset_hz,
            sample_rate=sr,
            frame_ms=fm,
        )
    use_mock_audio = (
        settings.mock_hardware if settings.mock_audio is None else settings.mock_audio
    )
    if use_mock_audio:
        return AudioMock(
            sample_rate=sr,
            frame_ms=fm,
            cos_provider=cos_provider,
        )
    return AudioReal(
        input_device=input_device if input_device is not None else settings.audio_input_device,
        output_device=output_device if output_device is not None else settings.audio_output_device,
        sample_rate=sr,
        frame_ms=fm,
        channel_mode=channel_mode,  # type: ignore[arg-type]
    )


def create_hardware(settings: Settings) -> HardwareBundle:
    """Create default RT95 mocks (`MOCK_HARDWARE=true`), hybrid audio, or real hardware HALs."""
    if settings.mock_hardware:
        radio_mock = RadioMock()

        def _on_mock_pulse(button: str) -> None:
            if button == "UP":
                radio_mock.step_frequency(+1)
            elif button == "DOWN":
                radio_mock.step_frequency(-1)

        gpio_mock = GpioMock(
            ptt_pin=settings.gpio_ptt_pin,
            up_pin=settings.gpio_up_pin,
            down_pin=settings.gpio_down_pin,
            default_pulse_ms=settings.gpio_pulse_ms,
            on_pulse=_on_mock_pulse,
        )
        cos = CatPollCosBackend(radio_mock)
        audio = _create_audio(settings, cos_provider=radio_mock.is_active_cos)
        return HardwareBundle(radio=radio_mock, gpio=gpio_mock, audio=audio, mock_mode=True, cos=cos)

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
    cat_real = Rt95MicBusCatBackend(radio_real)
    ptt_real = GpioPttBackend(gpio_real, driver_name="rpi_gpio")
    cos_real = CatPollCosBackend(cat_real)
    audio_real = _create_audio(settings)
    return HardwareBundle(radio=cat_real, gpio=ptt_real, audio=audio_real, mock_mode=False, cos=cos_real)


def create_hardware_for_profile(
    profile: DeviceProfile,
    settings: Settings,
) -> HardwareBundle:
    """Build a modular 4-subsystem HardwareBundle from a persisted `DeviceProfile`."""
    # 1. CAT Backend
    radio_mock_inner: RadioMock | None = None
    cat: CatBackend
    if profile.cat.driver == "rt95_micbus":
        if settings.mock_hardware:
            radio_mock_inner = RadioMock()
            cat = Rt95MicBusCatBackend(radio_mock_inner)
        else:
            cat = Rt95MicBusCatBackend(
                RadioReal(
                    profile.cat.serial_port or settings.serial_port,
                    timeout=profile.cat.timeout_s,
                    retries=profile.cat.retries,
                    write_interval_s=profile.cat.write_interval_s,
                )
            )
    elif profile.cat.driver == "hamlib":
        if settings.mock_hardware and profile.cat.rigctld_port != 1:
            cat = MockHamlibCatBackend(
                model_name=profile.name,
                modes=profile.capabilities.modes,
                band_limits=profile.capabilities.band_limits,
            )
        else:
            cat = HamlibCatBackend(
                host=profile.cat.rigctld_host,
                port=profile.cat.rigctld_port,
                timeout_s=profile.cat.timeout_s,
                rig_model=profile.cat.rig_model,
                serial_port=profile.cat.serial_port or None,
                baudrate=profile.cat.baudrate,
            )
    elif profile.cat.driver == "icom_civ":
        if settings.mock_hardware:
            cat = MockIcomCivCatBackend(
                model_name=profile.name,
                modes=profile.capabilities.modes,
                band_limits=profile.capabilities.band_limits,
                civ_address=profile.cat.civ_address,
            )
        else:
            cat = IcomCivCatBackend(
                serial_port=profile.cat.serial_port or settings.serial_port,
                baudrate=profile.cat.baudrate or 115200,
                civ_address=profile.cat.civ_address,
                timeout_s=profile.cat.timeout_s,
                scope_enabled=profile.cat.scope_enabled,
                model_name=profile.name,
            )
    else:
        cat = NoneCatBackend(model_name=profile.name)

    # 2. PTT Backend
    ptt_driver = profile.ptt.driver
    if ptt_driver == "mock" or (settings.mock_hardware and ptt_driver == "rpi_gpio"):
        def _on_pulse(button: str) -> None:
            if radio_mock_inner is not None:
                if button == "UP":
                    radio_mock_inner.step_frequency(+1)
                elif button == "DOWN":
                    radio_mock_inner.step_frequency(-1)

        ptt: GpioHAL = GpioPttBackend(
            GpioMock(
                ptt_pin=profile.ptt.gpio_ptt_pin,
                up_pin=profile.ptt.gpio_up_pin,
                down_pin=profile.ptt.gpio_down_pin,
                default_pulse_ms=profile.ptt.gpio_pulse_ms,
                on_pulse=_on_pulse,
            ),
            driver_name="mock",
        )
    elif ptt_driver == "rpi_gpio":
        ptt = GpioPttBackend(
            GpioReal(
                chip_path=profile.ptt.gpio_chip,
                ptt_pin=profile.ptt.gpio_ptt_pin,
                up_pin=profile.ptt.gpio_up_pin,
                down_pin=profile.ptt.gpio_down_pin,
                default_pulse_ms=profile.ptt.gpio_pulse_ms,
            ),
            driver_name="rpi_gpio",
        )
    elif ptt_driver == "cat":
        ptt = CatPttBackend(cat)
    elif ptt_driver == "serial_rts":
        ptt = SerialControlLinePttBackend(
            port=profile.ptt.serial_port or profile.cat.serial_port or settings.serial_port,
            line="rts",
            invert=profile.ptt.invert,
        )
    elif ptt_driver == "serial_dtr":
        ptt = SerialControlLinePttBackend(
            port=profile.ptt.serial_port or profile.cat.serial_port or settings.serial_port,
            line="dtr",
            invert=profile.ptt.invert,
        )
    elif ptt_driver == "cm108_hid":
        ptt = Cm108HidPttBackend(
            vid=profile.ptt.hid_vid,
            pid=profile.ptt.hid_pid,
            device_path=profile.ptt.hid_path,
            gpio_pin=profile.ptt.cm108_gpio_pin,
            invert=profile.ptt.invert,
        )
    elif ptt_driver == "vox":
        ptt = VoxPttBackend()
    else:
        raise ValueError(f"Unsupported PTT driver: {ptt_driver!r}")

    # 3. Audio HAL (preserving CLI overrides --openwebrx-url / --mock / --no-mock-audio)
    cos_provider = (
        radio_mock_inner.is_active_cos
        if radio_mock_inner is not None
        else (cat.is_active_cos if isinstance(cat, MockHamlibCatBackend) else None)
    )
    audio = _create_audio(
        settings,
        cos_provider=cos_provider,
        input_device=profile.audio.input_device,
        output_device=profile.audio.output_device,
        sample_rate=profile.audio.sample_rate,
        frame_ms=profile.audio.frame_ms,
        channel_mode=profile.audio.channel_mode,
    )

    # 4. COS Backend
    cos: CosBackend
    if profile.cos.driver == "cat_poll":
        cos = CatPollCosBackend(cat)
    elif profile.cos.driver == "audio_level":
        cos = AudioLevelCosBackend(
            audio.get_rx_level,
            threshold_dbfs=profile.cos.audio_threshold_dbfs,
        )
    elif profile.cos.driver == "serial_cts":
        cos = SerialCtsCosBackend(
            port=profile.cos.serial_port or profile.ptt.serial_port or profile.cat.serial_port,
            invert=profile.cos.invert,
        )
    elif profile.cos.driver == "rpi_gpio":
        cos = (
            NoneCosBackend()
            if settings.mock_hardware
            else RpiGpioCosBackend(
                chip_path=profile.cos.gpio_chip,
                pin=profile.cos.gpio_pin,
                invert=profile.cos.invert,
            )
        )
    else:
        cos = NoneCosBackend()

    if isinstance(cat, NoneCatBackend):
        cat.set_cos_provider(cos.is_cos_open)

    return HardwareBundle(
        radio=cat,
        gpio=ptt,
        audio=audio,
        mock_mode=settings.mock_hardware,
        cos=cos,
        profile_id=profile.id,
    )
