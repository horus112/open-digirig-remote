"""Phase 1 unit tests for HAL interfaces, mocks, factory, and SerialWorker."""

from __future__ import annotations

import math
import struct
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from remote.config import Settings
from remote.hal import (
    AudioMock,
    GpioInterlockError,
    GpioMock,
    HalError,
    MemoryModeError,
    RadioError,
    RadioMock,
    RadioReal,
    SerialWorker,
    UnsupportedDuplexError,
    compute_audio_level,
    create_hardware,
)
from remote.hal._at778_compat import at778_radio as r
from remote.hal.audio_openwebrx import (
    AudioJitterBuffer,
    AudioOpenWebRx,
    ContinuousResampler,
    ImaAdpcmDecoder,
)
from remote.hal.radio_real import PRIORITY_POLL, PRIORITY_WRITE

# ---------------------------------------------------------------------------
# Settings & Factory
# ---------------------------------------------------------------------------


def test_settings_validation_rejects_invalid_watchdog_and_duplicate_pins() -> None:
    with pytest.raises(ValueError, match="ptt_heartbeat_timeout_ms"):
        Settings(ptt_heartbeat_interval_ms=1000, ptt_heartbeat_timeout_ms=1000)

    with pytest.raises(ValueError, match="distinct"):
        Settings(gpio_ptt_pin=17, gpio_up_pin=17, gpio_down_pin=22)


def test_factory_creates_mock_bundle_and_wires_up_down_and_cos(mock_settings: Settings) -> None:
    bundle = create_hardware(mock_settings)
    assert bundle.mock_mode is True
    assert bundle.radio.is_mock is True
    assert bundle.gpio.is_mock is True
    assert bundle.audio.is_mock is True

    with bundle:
        before_hz = bundle.radio.get_snapshot().frequency_hz
        bundle.gpio.pulse_up(60)
        after_up_hz = bundle.radio.get_snapshot().frequency_hz
        assert after_up_hz == before_hz + 12500

        bundle.gpio.pulse_down(60)
        after_down_hz = bundle.radio.get_snapshot().frequency_hz
        assert after_down_hz == before_hz

        # Toggling mock COS activates the 1 kHz test tone on AudioMock.
        assert isinstance(bundle.radio, RadioMock)
        assert isinstance(bundle.audio, AudioMock)
        bundle.radio.set_mock_cos(cos_a=False)
        noise_pcm = bundle.audio.generate_rx_frame()
        noise_level = compute_audio_level(noise_pcm)

        bundle.radio.set_mock_cos(cos_a=True)
        tone_pcm = bundle.audio.generate_rx_frame()
        tone_level = compute_audio_level(tone_pcm)

        assert tone_level.rms_db > noise_level.rms_db + 20.0

        # Ensure bundle close forces PTT off even if left active.
        bundle.gpio.set_ptt(True)
        assert bundle.gpio.get_ptt() is True

    assert bundle.gpio.get_ptt() is False


# ---------------------------------------------------------------------------
# RadioMock: Tuning, Validation, VFO Guard, v1 Offset Policy
# ---------------------------------------------------------------------------


def test_radio_mock_requires_connect() -> None:
    radio = RadioMock()
    with pytest.raises(RadioError):
        radio.identify()

    radio.connect()
    ident = radio.identify()
    assert ident["model"] == "RT95-MOCK"
    assert radio.health().connected is True
    radio.close()
    assert radio.health().connected is False


def test_radio_mock_frequency_and_band_limits() -> None:
    with RadioMock(band_limit=0) as radio:
        radio.set_frequency(145_750_000)
        assert radio.get_snapshot().frequency_hz == 145_750_000

        radio.set_frequency(438_825_000)
        assert radio.get_snapshot().frequency_hz == 438_825_000

        # Outside band_limit 0 (144-148 / 430-440 MHz)
        with pytest.raises(ValueError, match="outside"):
            radio.set_frequency(150_000_000)

        # Not a multiple of 10 Hz
        with pytest.raises(ValueError, match="multiple of 10 Hz"):
            radio.set_frequency(145_500_005)


def test_radio_mock_v1_offset_policy_simplex_and_negative_only() -> None:
    with RadioMock() as radio:
        # Negative repeater shift (e.g. 2m -600 kHz)
        radio.set_offset(600_000, duplex="-")
        snap = radio.get_snapshot()
        assert snap.offset_hz == 600_000
        assert snap.duplex == "-"

        # Simplex via offset = 0
        radio.set_offset(0)
        snap = radio.get_snapshot()
        assert snap.offset_hz == 0
        assert snap.duplex == "simplex"

        # Positive offset & split MUST be rejected in v1
        with pytest.raises(UnsupportedDuplexError):
            radio.set_offset(600_000, duplex="+")
        with pytest.raises(UnsupportedDuplexError):
            radio.set_offset(600_000, duplex="split")

        # Contradictory simplex + non-zero offset rejected
        with pytest.raises(ValueError, match="simplex"):
            radio.set_offset(600_000, duplex="simplex")


def test_radio_mock_tones_bandwidth_power_squelch_volume_and_slots() -> None:
    with RadioMock() as radio:
        radio.set_bandwidth(25000)
        radio.set_power("high")
        radio.set_ctcss(1230, rx=False)  # 123.0 Hz TX
        radio.set_dcs(23, rx=True, invert=True)
        radio.set_squelch(5)
        radio.set_volume(20)

        snap = radio.get_snapshot()
        assert snap.bandwidth_hz == 25000
        assert snap.power == "high"
        assert snap.tx_tone.mode == "ctcss"
        assert snap.tx_tone.ctcss_tenths == 1230
        assert snap.rx_tone.mode == "dcs"
        assert snap.rx_tone.dcs_code == 23
        assert snap.rx_tone.dcs_invert is True
        assert snap.squelch == 5
        assert snap.volume == 20

        # Invalid CTCSS / DCS / range checks
        with pytest.raises(ValueError):
            radio.set_ctcss(999)  # Not in radio table
        with pytest.raises(ValueError):
            radio.set_dcs(888)  # Invalid octal digit
        with pytest.raises(ValueError):
            radio.set_squelch(10)
        with pytest.raises(ValueError):
            radio.set_volume(0)

        radio.set_tone_off(rx=False)
        radio.set_tone_off(rx=True)
        snap = radio.get_snapshot()
        assert snap.tx_tone.mode == "off"
        assert snap.rx_tone.mode == "off"

        # Switch to Slot B and verify independent state
        radio.select_slot("B")
        snap_b = radio.get_snapshot()
        assert snap_b.slot == "B"
        assert snap_b.frequency_hz == 438_825_000
        assert snap_b.offset_hz == 7_600_000


def test_radio_mock_vfo_guard_blocks_record_writes_in_memory_mode() -> None:
    with RadioMock() as radio:
        radio.set_mock_vfo_mode(False, channel=45)
        snap = radio.get_snapshot()
        assert snap.vfo is False
        assert snap.channel == 45

        # Record writes must raise MemoryModeError
        with pytest.raises(MemoryModeError):
            radio.set_frequency(145_500_000)
        with pytest.raises(MemoryModeError):
            radio.set_offset(600_000)
        with pytest.raises(MemoryModeError):
            radio.set_power("high")
        with pytest.raises(MemoryModeError):
            radio.set_ctcss(885)

        # Settings writes (squelch & volume) remain allowed in memory mode
        radio.set_squelch(4)
        radio.set_volume(15)
        assert radio.get_snapshot().squelch == 4
        assert radio.get_snapshot().volume == 15


# ---------------------------------------------------------------------------
# GpioMock: Fail-Safe Init, Pulse Timing, Interlocks, Cleanup
# ---------------------------------------------------------------------------


def test_gpio_mock_failsafe_init_and_ptt_toggle() -> None:
    gpio = GpioMock(ptt_pin=17, up_pin=27, down_pin=22)
    gpio.setup()

    assert gpio.get_ptt() is False
    assert gpio.pin_state(17) is False
    assert gpio.pin_state(27) is False
    assert gpio.pin_state(22) is False

    gpio.set_ptt(True)
    assert gpio.get_ptt() is True
    assert gpio.pin_state(17) is True

    gpio.cleanup()
    assert gpio.get_ptt() is False
    assert gpio.pin_state(17) is False


def test_gpio_mock_pulse_timing_and_ptt_interlock() -> None:
    gpio = GpioMock(default_pulse_ms=80)
    gpio.setup()
    try:
        # Normal UP pulse stays within expected duration and returns LOW
        t0 = time.monotonic()
        gpio.pulse_up(80)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms >= 70.0
        assert gpio.pin_state(27) is False
        assert gpio.is_pulsing() is False

        # UP/DOWN must be rejected while PTT is active
        gpio.set_ptt(True)
        with pytest.raises(GpioInterlockError):
            gpio.pulse_up(60)
        with pytest.raises(GpioInterlockError):
            gpio.pulse_down(60)

        # Releasing PTT always succeeds
        gpio.set_ptt(False)
        assert gpio.get_ptt() is False

        # Invalid pulse durations rejected
        with pytest.raises(ValueError):
            gpio.pulse_up(10)
        with pytest.raises(ValueError):
            gpio.pulse_down(1000)
    finally:
        gpio.cleanup()


def test_gpio_mock_interlocks_concurrent_pulses_and_ptt_during_pulse() -> None:
    gpio = GpioMock()
    gpio.setup()
    started = threading.Event()
    errors: list[Exception] = []

    def _run_up() -> None:
        started.set()
        gpio.pulse_up(120)

    t = threading.Thread(target=_run_up)
    t.start()
    started.wait(timeout=1.0)
    # Wait briefly until pulse is active
    deadline = time.monotonic() + 0.5
    while not gpio.is_pulsing() and time.monotonic() < deadline:
        time.sleep(0.005)

    assert gpio.is_pulsing() is True
    try:
        with pytest.raises(GpioInterlockError):
            gpio.pulse_down(60)
        with pytest.raises(GpioInterlockError):
            gpio.set_ptt(True)
        # Safety: releasing PTT (False) is NEVER blocked even during a pulse
        gpio.set_ptt(False)
    except Exception as exc:  # noqa: BLE001
        errors.append(exc)
    finally:
        t.join(timeout=1.0)
        gpio.cleanup()

    assert not errors
    assert gpio.is_pulsing() is False


def test_gpio_mock_requires_setup_for_asserting_pins() -> None:
    gpio = GpioMock()
    with pytest.raises(HalError):
        gpio.set_ptt(True)
    with pytest.raises(HalError):
        gpio.pulse_up(60)
    # Safety: set_ptt(False) is always safe even before setup
    gpio.set_ptt(False)


# ---------------------------------------------------------------------------
# AudioMock & dBFS Level Metering
# ---------------------------------------------------------------------------


def test_compute_audio_level_silence_sine_and_clipping() -> None:
    silence = bytes(960 * 2)
    lvl_silent = compute_audio_level(silence)
    assert lvl_silent.rms_db == -96.0
    assert lvl_silent.peak_db == -96.0
    assert lvl_silent.clipping is False

    # Full-scale sine wave: peak ~0 dBFS, RMS ~ -3.01 dBFS
    n = 960
    t = np.arange(n, dtype=np.float64) / 48000.0
    sine = np.round(32767.0 * np.sin(2.0 * math.pi * 1000.0 * t)).astype("<i2")
    lvl_full = compute_audio_level(sine.tobytes())
    assert -3.2 <= lvl_full.rms_db <= -2.8
    assert -0.2 <= lvl_full.peak_db <= 0.0
    assert lvl_full.clipping is True


def test_audio_mock_streaming_callback_and_tx_metering() -> None:
    audio = AudioMock(sample_rate=48000, frame_ms=20)
    assert audio.frame_samples == 960
    assert audio.frame_bytes == 1920
    assert len(audio.list_devices()) == 1

    received: list[tuple[int, float]] = []
    got_frames = threading.Event()

    def _on_rx(pcm: bytes, level) -> None:
        received.append((len(pcm), level.rms_db))
        if len(received) >= 3:
            got_frames.set()

    audio.set_tone_enabled(True)
    audio.start_rx(_on_rx)
    try:
        assert got_frames.wait(timeout=1.0), "expected at least 3 mock RX frames"
    finally:
        audio.close()

    assert all(length == 1920 for length, _ in received)
    assert audio.get_rx_level().rms_db > -25.0

    # Write a TX frame and verify TX metering
    tx_tone = audio.generate_rx_frame()
    audio.write_tx(tx_tone)
    assert audio.tx_frames_received == 1
    assert audio.last_tx_frame == tx_tone
    assert audio.get_tx_level().rms_db > -25.0


# ---------------------------------------------------------------------------
# SerialWorker & RadioReal (with injected fake at778.radio.Radio)
# ---------------------------------------------------------------------------


def test_serial_worker_priority_and_write_pacing() -> None:
    worker = SerialWorker(write_interval_s=0.06)
    worker.start()
    gate = threading.Event()
    order: list[str] = []
    write_times: list[float] = []

    try:
        # Hold the worker briefly so subsequent tasks queue up together
        blocker = worker.submit(lambda: gate.wait(timeout=1.0), priority=PRIORITY_WRITE)
        f_poll = worker.submit(lambda: order.append("poll"), priority=PRIORITY_POLL)
        f_write1 = worker.submit(
            lambda: (order.append("write1"), write_times.append(time.monotonic())),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )
        f_write2 = worker.submit(
            lambda: (order.append("write2"), write_times.append(time.monotonic())),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

        gate.set()
        blocker.result(timeout=1.0)
        f_write1.result(timeout=1.0)
        f_write2.result(timeout=1.0)
        f_poll.result(timeout=1.0)
    finally:
        worker.stop()

    assert order == ["write1", "write2", "poll"]
    assert write_times[1] - write_times[0] >= 0.05


@pytest.mark.asyncio
async def test_serial_worker_async_execution() -> None:
    worker = SerialWorker(write_interval_s=0.0)
    worker.start()
    try:
        result = await worker.submit_async(lambda: 42)
        assert result == 42
    finally:
        worker.stop()


def test_radio_real_wraps_at778_radio_and_enforces_v1_offset() -> None:
    """Verify RadioReal delegates cleanly to `at778.radio.Radio` without touching COM ports."""
    calls: list[tuple[str, object]] = []

    class FakeRig:
        def __init__(self, port: str, timeout: float = 0.6, retries: int = 4) -> None:
            self.bus = SimpleNamespace(lock=threading.RLock())
            calls.append(("init", port))

        def identify(self) -> dict[str, str]:
            calls.append(("identify", None))
            return {"model": "AT778UV", "version": "V114"}

        def status(self) -> dict[str, bool]:
            return {"cos_a": True, "cos_b": False, "monitor": False}

        def set_freq(self, hz: int) -> None:
            calls.append(("set_freq", hz))

        def set_offset(self, hz: int) -> None:
            calls.append(("set_offset", hz))

        def read_block(self, addr: int) -> bytes:
            if addr == r.ADDR_SETTINGS:
                b = bytearray(16)
                b[r.SET_STEP] = 4  # 12.5 kHz
                b[r.SET_SQUELCH] = 3
                b[r.SET_VOLUME] = 15
                b[r.SET_MAIN] = 0  # Slot A
                return bytes(b)
            if addr == r.ADDR_LIVE:
                b = bytearray(16)
                b[r.LIVE_MODE_A] = 1  # VFO
                b[r.LIVE_MODE_B] = 1  # VFO
                b[r.LIVE_BAND] = 0
                return bytes(b)
            if addr == r.ADDR_VFO_A:
                rec = bytearray(16)
                rec[0:4] = r.freq_to_bcd(145_500_000)
                rec[4:8] = r.freq_to_bcd(600_000)
                rec[r.REC_POWER] = (2 << 2) | 2  # high power, negative duplex
                rec[r.REC_WIDTH] = 0 << 2  # 12.5 kHz
                rec[r.REC_TONE_MODE] = r.TONE_CTCSS  # TX CTCSS
                rec[r.REC_TX_CTCSS] = r.ctcss_to_code(885)
                return bytes(rec)
            if addr == r.ADDR_VFO_A + r.BLOCK:
                return bytes(16)
            return bytes(16)

        def close(self) -> None:
            calls.append(("close", None))

    real = RadioReal("COM99", write_interval_s=0.0, radio_factory=FakeRig)
    with real:
        assert real.health().connected is True
        real.set_frequency(145_600_000)
        real.set_offset(600_000, duplex="-")

        # Positive offset rejected BEFORE hitting FakeRig
        with pytest.raises(UnsupportedDuplexError):
            real.set_offset(600_000, duplex="+")

        snap = real.get_snapshot()
        assert snap.model == "AT778UV"
        assert snap.slot == "A"
        assert snap.vfo is True
        assert snap.frequency_hz == 145_500_000
        assert snap.offset_hz == 600_000
        assert snap.duplex == "-"
        assert snap.power == "high"
        assert snap.tx_tone.mode == "ctcss"
        assert snap.tx_tone.ctcss_tenths == 885
        assert snap.squelch == 3
        assert snap.volume == 15
        assert snap.step_hz == 12500
        assert snap.cos_a is True

    assert ("set_freq", 145_600_000) in calls
    assert ("set_offset", 600_000) in calls
    assert ("close", None) in calls
    assert real.health().connected is False


# ---------------------------------------------------------------------------
# OpenWebRX Jitter Buffer & Continuous Resampler Tests
# ---------------------------------------------------------------------------


def test_audio_jitter_buffer_prebuffer_underrun_recovery_and_max_cap() -> None:
    jb = AudioJitterBuffer(
        sample_rate=48000,
        frame_ms=20,
        prebuffer_ms=200,
        rebuffer_ms=180,
        max_buffer_ms=600,
        trim_target_ms=220,
        fade_ms=4,
    )
    tone = np.full(960, 12000, dtype="<i2")

    # 1. Pre-buffering: below 200 ms (9600 samples) -> returns silence and stays buffering
    for _ in range(9):  # 180 ms
        jb.push(tone)
    assert jb.is_buffering is True
    assert compute_audio_level(jb.pop_frame()).rms_db == -96.0

    # Push 10th frame (200 ms) -> leaves buffering and emits smooth fade-in frame
    jb.push(tone)
    first = np.frombuffer(jb.pop_frame(), dtype="<i2")
    assert jb.is_buffering is False
    assert first[0] == 0  # Fade-in starts cleanly at 0
    assert first[-1] == 12000

    # 2. Drain buffer until underrun -> fades out cleanly and enters re-buffering state
    for _ in range(9):
        jb.pop_frame()
    underrun_frame = np.frombuffer(jb.pop_frame(), dtype="<i2")
    assert jb.underruns == 1
    assert jb.is_buffering is True
    assert underrun_frame[-1] == 0  # Ends at clean silence

    # Single 20 ms frame MUST NOT restart playback (prevents choppy stutter)
    jb.push(tone)
    assert jb.is_buffering is True
    assert compute_audio_level(jb.pop_frame()).rms_db == -96.0

    # Accumulating >= 180 ms (8 more frames -> 9 total) resumes smoothly
    for _ in range(8):
        jb.push(tone)
    resumed = np.frombuffer(jb.pop_frame(), dtype="<i2")
    assert jb.is_buffering is False
    assert resumed[0] == 0
    assert resumed[-1] == 12000

    # 3. Max-cap drift protection (> 600 ms -> trims immediately back to 220 ms)
    while jb.overruns == 0:
        jb.push(tone)
    assert jb.overruns == 1
    assert abs(jb.buffered_ms - 220.0) < 0.1


def test_continuous_resampler_12k_to_48k_preserves_smooth_sine() -> None:
    resampler = ContinuousResampler(input_rate=12000, output_rate=48000)
    # 3 chunks of 300 samples at 12 kHz (1000 Hz sine) -> 3600 samples at 48 kHz
    t = np.arange(900, dtype=np.float64) / 12000.0
    sine_12k = 16000.0 * np.sin(2.0 * math.pi * 1000.0 * t)

    out_chunks = [
        resampler.process(sine_12k[0:300]),
        resampler.process(sine_12k[300:600]),
        resampler.process(sine_12k[600:900]),
    ]
    full = np.concatenate(out_chunks)
    assert full.size == 3600
    # Verify smooth continuity across packet boundaries (no large step clicks)
    max_step = int(np.max(np.abs(np.diff(full[200:].astype(np.int32)))))
    assert max_step < 2600  # 1 kHz at 48 kHz with amp 16000 has max slope ~2094/sample


def test_openwebrx_adpcm_sync_order_and_dynamic_audio_rate() -> None:
    # Verify OpenWebRX SYNC block parses <hh as (idx, pred) and decodes low nibble first
    dec = ImaAdpcmDecoder()
    payload = b"SYNC" + struct.pack("<hh", 10, -500) + bytes([0x80])  # low=0 (+step>>3), high=8 (-step>>3)
    samples = dec.decode(payload)
    assert samples.size == 2
    assert samples[0] > -500  # low nibble (0, positive) decoded first
    assert samples[1] < samples[0]  # high nibble (8, negative) decoded second
    assert dec.idx == 8  # 10 - 1 - 1

    # Verify AudioOpenWebRx updates resampler rate dynamically from config JSON
    src = AudioOpenWebRx("wss://example.invalid/ws/")
    assert src._resampler.input_rate == 12000
    src._apply_config_message({"type": "config", "value": {"audio_rate": 16000, "audio_compression": "none"}})
    assert src._resampler.input_rate == 16000
    assert src._audio_compression == "none"
    src._apply_config_message({"type": "config", "value": {"output_rate": 11025}})
    assert src._resampler.input_rate == 11025
