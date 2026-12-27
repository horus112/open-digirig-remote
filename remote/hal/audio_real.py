"""ALSA / PipeWire USB soundcard AudioHAL via lazy `sounddevice` import.

Ready for full bidirectional WebRTC audio integration in Phase 3; safely
importable on PCs without `sounddevice` installed when running in mock mode.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Literal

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
    """Resolve an audio device selector by exact name, substring, or legacy integer index."""
    if selector is None:
        return None
    text = selector.strip()
    if not text:
        return None

    channel_key = "max_input_channels" if is_input else "max_output_channels"
    devices = list(sd.query_devices())
    needle = text.lower()

    # 1. Prefer exact stable device name match over index or partial match
    for idx, dev in enumerate(devices):
        if int(dev.get(channel_key, 0)) > 0 and str(dev.get("name", "")).strip().lower() == needle:
            return idx

    # 2. Case-insensitive substring match on device name
    for idx, dev in enumerate(devices):
        if int(dev.get(channel_key, 0)) > 0 and needle in str(dev.get("name", "")).lower():
            return idx

    # 3. Fallback to numeric index for backwards compatibility
    if text.isdigit():
        return int(text)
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
        channel_mode: Literal["mono", "left", "right"] = "mono",
    ) -> None:
        self._input_device = input_device or None
        self._output_device = output_device or None
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self._channel_mode: Literal["mono", "left", "right"] = (
            channel_mode if channel_mode in ("mono", "left", "right") else "mono"
        )

        self._lock = threading.RLock()
        self._rx_level = AudioLevel()
        self._tx_level = AudioLevel()
        self._rx_stream: Any = None
        self._tx_stream: Any = None
        self._rx_callback: RxFrameCallback | None = None
        self._null_tx = (output_device or "").strip().lower() == "null"

    def _extract_rx_channel(self, arr: np.ndarray) -> np.ndarray:
        if arr.ndim == 2 and arr.shape[1] > 1:
            if self._channel_mode == "left":
                return np.ascontiguousarray(arr[:, 0], dtype="<i2")
            if self._channel_mode == "right":
                return np.ascontiguousarray(arr[:, 1], dtype="<i2")
            return np.round(arr.astype(np.float64).mean(axis=1)).astype("<i2")
        return arr.reshape(-1)

    def _format_tx_frame(self, pcm_int16: bytes) -> bytes:
        if self._channel_mode == "mono":
            return pcm_int16
        mono = np.frombuffer(pcm_int16, dtype="<i2")
        stereo = np.zeros((mono.size, 2), dtype="<i2")
        if self._channel_mode == "left":
            stereo[:, 0] = mono
        else:
            stereo[:, 1] = mono
        return stereo.tobytes()

    def start_rx(self, callback: RxFrameCallback | None = None) -> None:
        sd = _import_sounddevice()
        with self._lock:
            self._rx_callback = callback
            if self._rx_stream is not None:
                return

            def _on_input(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
                arr = np.asarray(indata, dtype="<i2")
                mono = self._extract_rx_channel(arr)
                pcm = mono.tobytes()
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
            preferred_channels = 2 if self._channel_mode in ("left", "right") else 1
            fallback_channels = 1 if preferred_channels == 2 else 2
            try:
                self._rx_stream = sd.InputStream(
                    device=input_dev,
                    samplerate=self.sample_rate,
                    channels=preferred_channels,
                    dtype="int16",
                    blocksize=self.frame_samples,
                    callback=_on_input,
                )
            except (sd.PortAudioError, ValueError, OSError):
                # Fallback to alternate channel count (e.g. Windows WDM-KS Stereomix)
                self._rx_stream = sd.InputStream(
                    device=input_dev,
                    samplerate=self.sample_rate,
                    channels=fallback_channels,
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
            tx_channels = 2 if self._channel_mode in ("left", "right") else 1
            self._tx_stream = sd.RawOutputStream(
                device=output_dev,
                samplerate=self.sample_rate,
                channels=tx_channels,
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
            if self._null_tx:
                return
            stream = self._ensure_tx_stream()
            out_bytes = self._format_tx_frame(pcm_int16)
        stream.write(out_bytes)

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
