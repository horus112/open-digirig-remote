"""ALSA / PipeWire USB soundcard AudioHAL via lazy `sounddevice` import.

Ready for full bidirectional WebRTC audio integration in Phase 3; safely
importable on PCs without `sounddevice` installed when running in mock mode.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import numpy as np

from remote.hal.interfaces import (
    AudioDeviceInfo,
    AudioHAL,
    AudioLevel,
    HalError,
    RxFrameCallback,
    compute_audio_level,
)

logger = logging.getLogger(__name__)


def _import_sounddevice() -> Any:
    try:
        import sounddevice as sd  # type: ignore[import-not-found]
    except ImportError as exc:
        raise HalError(
            "`sounddevice` is not installed. Install audio extras (`pip install .[audio]`), "
            "or set MOCK_HARDWARE=true for PC development."
        ) from exc
    return sd


def _resolve_device(sd: Any, selector: str | None, *, is_input: bool) -> int | str | None:
    """Resolve an audio device selector by integer index or case-insensitive substring."""
    if selector is None:
        return None
    text = selector.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)

    channel_key = "max_input_channels" if is_input else "max_output_channels"
    needle = text.lower()
    for idx, dev in enumerate(sd.query_devices()):
        if int(dev.get(channel_key, 0)) > 0 and needle in str(dev.get("name", "")).lower():
            return idx
    return text


class AudioReal(AudioHAL):
    """Real USB soundcard AudioHAL (e.g. C-Media CM108 via ALSA/PipeWire)."""

    is_mock = False

    def __init__(
        self,
        *,
        input_device: str | None = None,
        output_device: str | None = None,
        sample_rate: int = 48000,
        frame_ms: int = 20,
    ) -> None:
        self._input_device = input_device or None
        self._output_device = output_device or None
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms

        self._lock = threading.RLock()
        self._rx_level = AudioLevel()
        self._tx_level = AudioLevel()
        self._rx_stream: Any = None
        self._tx_stream: Any = None
        self._rx_callback: RxFrameCallback | None = None

    def start_rx(self, callback: RxFrameCallback | None = None) -> None:
        sd = _import_sounddevice()
        with self._lock:
            self._rx_callback = callback
            if self._rx_stream is not None:
                return

            def _on_input(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
                pcm = np.asarray(indata, dtype="<i2").tobytes()
                level = compute_audio_level(pcm)
                with self._lock:
                    self._rx_level = level
                    cb = self._rx_callback
                if cb is not None:
                    try:
                        cb(pcm, level)
                    except Exception:
                        logger.debug("RX audio callback raised an exception", exc_info=True)

            input_dev = _resolve_device(sd, self._input_device, is_input=True)
            self._rx_stream = sd.InputStream(
                device=input_dev,
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=self.frame_samples,
                callback=_on_input,
            )
            self._rx_stream.start()

    def stop_rx(self) -> None:
        with self._lock:
            stream = self._rx_stream
            self._rx_stream = None
            self._rx_callback = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                logger.debug("Failed to close RX audio stream cleanly", exc_info=True)

    def _ensure_tx_stream(self) -> Any:
        if self._tx_stream is None:
            sd = _import_sounddevice()
            output_dev = _resolve_device(sd, self._output_device, is_input=False)
            self._tx_stream = sd.RawOutputStream(
                device=output_dev,
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=self.frame_samples,
            )
            self._tx_stream.start()
        return self._tx_stream

    def write_tx(self, pcm_int16: bytes) -> None:
        if len(pcm_int16) % 2 != 0:
            raise ValueError("PCM Int16 frame byte length must be even")
        level = compute_audio_level(pcm_int16)
        with self._lock:
            self._tx_level = level
            stream = self._ensure_tx_stream()
        stream.write(pcm_int16)

    def get_rx_level(self) -> AudioLevel:
        with self._lock:
            return self._rx_level

    def get_tx_level(self) -> AudioLevel:
        with self._lock:
            return self._tx_level

    def list_devices(self) -> list[AudioDeviceInfo]:
        sd = _import_sounddevice()
        devices = sd.query_devices()
        return [
            AudioDeviceInfo(
                index=idx,
                name=str(dev["name"]),
                max_input_channels=int(dev["max_input_channels"]),
                max_output_channels=int(dev["max_output_channels"]),
                default_samplerate=float(dev["default_samplerate"]),
            )
            for idx, dev in enumerate(devices)
        ]

    def close(self) -> None:
        self.stop_rx()
        with self._lock:
            tx_stream = self._tx_stream
            self._tx_stream = None
        if tx_stream is not None:
            try:
                tx_stream.stop()
                tx_stream.close()
            except Exception:
                logger.debug("Failed to close TX audio stream cleanly", exc_info=True)
