"""In-memory AudioHAL mock generating synthetic 48 kHz mono 20 ms PCM frames."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

import numpy as np

from remote.hal.interfaces import (
    AudioDeviceInfo,
    AudioHAL,
    AudioLevel,
    RxFrameCallback,
    compute_audio_level,
)

logger = logging.getLogger(__name__)


class AudioMock(AudioHAL):
    """Hardware-free audio backend for PC development and WebRTC loopback testing."""

    is_mock = True

    def __init__(
        self,
        *,
        sample_rate: int = 48000,
        frame_ms: int = 20,
        tone_hz: float = 1000.0,
        tone_amplitude: float = 0.25,
        noise_amplitude: float = 0.002,
        cos_provider: Callable[[], bool] | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self._tone_hz = tone_hz
        self._tone_amplitude = tone_amplitude
        self._noise_amplitude = noise_amplitude
        self._cos_provider = cos_provider

        self._lock = threading.RLock()
        self._tone_override: bool | None = None
        self._rx_level = AudioLevel()
        self._tx_level = AudioLevel()
        self._rx_callback: RxFrameCallback | None = None
        self._stop_event = threading.Event()
        self._rx_thread: threading.Thread | None = None
        self._phase = 0.0
        self._rng = np.random.default_rng(seed=778)

        self.rx_frames_generated = 0
        self.tx_frames_received = 0
        self.last_tx_frame: bytes | None = None

    def set_tone_enabled(self, enabled: bool | None) -> None:
        """Override tone state (`True`=always 1kHz, `False`=noise only, `None`=follow COS)."""
        with self._lock:
            self._tone_override = enabled

    def _should_play_tone(self) -> bool:
        with self._lock:
            override = self._tone_override
        if override is not None:
            return override
        if self._cos_provider is not None:
            try:
                return bool(self._cos_provider())
            except Exception:  # noqa: BLE001
                return False
        return False

    def generate_rx_frame(self) -> bytes:
        """Synthesize one mono Int16 PCM frame (used both internally and in unit tests)."""
        n = self.frame_samples
        # Low-level comfort noise (~ -55 dBFS)
        samples = self._rng.uniform(-self._noise_amplitude, self._noise_amplitude, size=n)

        if self._should_play_tone():
            t = (np.arange(n, dtype=np.float64) / self.sample_rate) + self._phase
            samples = samples + self._tone_amplitude * np.sin(2.0 * math.pi * self._tone_hz * t)
            self._phase = (self._phase + n / self.sample_rate) % (1.0 / self._tone_hz)

        pcm = np.clip(samples * 32767.0, -32768, 32767).astype("<i2").tobytes()
        level = compute_audio_level(pcm)
        with self._lock:
            self._rx_level = level
            self.rx_frames_generated += 1
        return pcm

    def _rx_loop(self) -> None:
        period = self.frame_ms / 1000.0
        next_tick = time.monotonic()
        while not self._stop_event.is_set():
            pcm = self.generate_rx_frame()
            with self._lock:
                cb = self._rx_callback
                level = self._rx_level
            if cb is not None:
                try:
                    cb(pcm, level)
                except Exception:
                    logger.debug("Mock RX callback raised an exception", exc_info=True)
            next_tick += period
            sleep_s = next_tick - time.monotonic()
            if sleep_s > 0:
                self._stop_event.wait(sleep_s)
            else:
                next_tick = time.monotonic()

    def start_rx(self, callback: RxFrameCallback | None = None) -> None:
        with self._lock:
            self._rx_callback = callback
            if self._rx_thread is not None and self._rx_thread.is_alive():
                return
            self._stop_event.clear()
            self._rx_thread = threading.Thread(
                target=self._rx_loop,
                name="rt95-audio-mock-rx",
                daemon=True,
            )
            self._rx_thread.start()

    def stop_rx(self) -> None:
        with self._lock:
            self._stop_event.set()
            thread = self._rx_thread
            self._rx_thread = None
            self._rx_callback = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def write_tx(self, pcm_int16: bytes) -> None:
        if len(pcm_int16) % 2 != 0:
            raise ValueError("PCM Int16 frame byte length must be even")
        level = compute_audio_level(pcm_int16)
        with self._lock:
            self._tx_level = level
            self.tx_frames_received += 1
            self.last_tx_frame = pcm_int16

    def get_rx_level(self) -> AudioLevel:
        with self._lock:
            return self._rx_level

    def get_tx_level(self) -> AudioLevel:
        with self._lock:
            return self._tx_level

    def list_devices(self) -> list[AudioDeviceInfo]:
        return [
            AudioDeviceInfo(
                index=0,
                name="Mock USB Audio (CM108 Virtual)",
                max_input_channels=1,
                max_output_channels=1,
                default_samplerate=float(self.sample_rate),
            )
        ]

    def close(self) -> None:
        self.stop_rx()
