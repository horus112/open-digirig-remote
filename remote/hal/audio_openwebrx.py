"""Live OpenWebRX / WebSDR AudioHAL with jitter-buffered 20 ms monotonic pacing.

Connects to an OpenWebRX/OpenWebRX+ WebSocket endpoint (e.g. `wss://openwebrx.example.org/ws/`),
decodes live IMA-ADPCM audio (12 kHz), performs stateful C1-continuous Catmull-Rom
resampling to 48 kHz mono Int16 PCM, buffers samples inside a thread-safe
`AudioJitterBuffer` (pre-buffering, smooth fade underrun recovery, max-latency cap),
and emits strictly paced 20 ms frames on a dedicated monotonic pacer thread so WebRTC
never starves or stutters on bursty network packets.
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import threading
import time
from collections import deque

import numpy as np

from remote.hal.interfaces import (
    AudioDeviceInfo,
    AudioHAL,
    AudioLevel,
    RxFrameCallback,
    compute_audio_level,
)

logger = logging.getLogger(__name__)

_IMA_INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)
_IMA_STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487,
    12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)


class ImaAdpcmDecoder:
    """Standard OpenWebRX/csdr 4-bit IMA-ADPCM decoder with `SYNC` block support."""

    def __init__(self) -> None:
        self.pred: int = 0
        self.idx: int = 0

    def reset(self) -> None:
        self.pred = 0
        self.idx = 0

    def decode(self, payload: bytes) -> np.ndarray:
        out: list[int] = []
        append = out.append
        pred = self.pred
        idx = self.idx
        i = 0
        n = len(payload)
        while i < n:
            if payload[i : i + 4] == b"SYNC" and i + 8 <= n:
                # OpenWebRX/csdr packs SYNC state as <hh (index, predictor)
                idx, pred = struct.unpack_from("<hh", payload, i + 4)
                idx = max(0, min(88, idx))
                i += 8
                continue
            b = payload[i]
            i += 1
            # OpenWebRX/csdr IMA-ADPCM encodes low nibble first, then high nibble
            for nib in (b & 0x0F, (b >> 4) & 0x0F):
                step = _IMA_STEP_TABLE[idx]
                diff = step >> 3
                if nib & 1:
                    diff += step >> 2
                if nib & 2:
                    diff += step >> 1
                if nib & 4:
                    diff += step
                if nib & 8:
                    pred -= diff
                else:
                    pred += diff
                if pred > 32767:
                    pred = 32767
                elif pred < -32768:
                    pred = -32768
                idx += _IMA_INDEX_TABLE[nib]
                if idx < 0:
                    idx = 0
                elif idx > 88:
                    idx = 88
                append(pred)
        self.pred = pred
        self.idx = idx
        return np.asarray(out, dtype=np.float64)


class ContinuousResampler:
    """Stateful C1-continuous Catmull-Rom resampler with click-free block boundaries."""

    def __init__(self, input_rate: int = 12000, output_rate: int = 48000) -> None:
        self._in_rate = input_rate
        self._out_rate = output_rate
        self._step = input_rate / float(output_rate)
        # Preserve trailing 3 samples across packet boundaries for cubic interpolation
        self._history = np.zeros(3, dtype=np.float64)
        self._frac: float = 0.0

    @property
    def input_rate(self) -> int:
        return self._in_rate

    def set_input_rate(self, input_rate: int) -> bool:
        """Dynamically adjust input sample rate if OpenWebRX reports a different `audio_rate`."""
        rate = int(input_rate)
        if rate <= 0 or rate == self._in_rate:
            return False
        self._in_rate = rate
        self._step = rate / float(self._out_rate)
        self._frac = 0.0
        return True

    def reset(self) -> None:
        self._history.fill(0.0)
        self._frac = 0.0

    def process(self, samples_in: np.ndarray) -> np.ndarray:
        if samples_in.size == 0:
            return np.empty(0, dtype=np.int16)
        if self._in_rate == self._out_rate:
            return np.round(np.clip(samples_in, -32768.0, 32767.0)).astype("<i2")

        buf = np.concatenate((self._history, samples_in.astype(np.float64, copy=False)))
        # Valid interpolation interval starts at index 1 and ends before buf.size - 2
        n_in = samples_in.size
        start_pos = 1.0 + self._frac
        end_pos = 1.0 + n_in
        positions = np.arange(start_pos, end_pos, self._step, dtype=np.float64)
        if positions.size == 0:
            self._history = buf[-3:].copy()
            return np.empty(0, dtype=np.int16)

        next_pos = float(positions[-1] + self._step)
        self._frac = next_pos - end_pos

        idx = np.floor(positions).astype(np.int64)
        t = positions - idx
        t2 = t * t
        t3 = t2 * t

        # Clamp p3 index cleanly at end of block (reduces to smooth quadratic at last sample)
        idx_m1 = np.clip(idx - 1, 0, buf.size - 1)
        idx_0 = np.clip(idx, 0, buf.size - 1)
        idx_p1 = np.clip(idx + 1, 0, buf.size - 1)
        idx_p2 = np.clip(idx + 2, 0, buf.size - 1)

        p0 = buf[idx_m1]
        p1 = buf[idx_0]
        p2 = buf[idx_p1]
        p3 = buf[idx_p2]

        y = 0.5 * (
            (2.0 * p1)
            + (-p0 + p2) * t
            + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t2
            + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * t3
        )
        self._history = buf[-3:].copy()
        return np.round(np.clip(y, -32768.0, 32767.0)).astype("<i2")


class AudioJitterBuffer:
    """Thread-safe PCM jitter buffer with pre-buffering, smooth fades, and max-cap trim.

    - Starts in `buffering=True` state, returning silence until `prebuffer_ms` (~200 ms)
      of audio is buffered, then applies a smooth 4 ms fade-in.
    - On underrun, smoothly fades out over 4 ms to silence and re-enters `buffering=True`
      until `rebuffer_ms` (~180 ms) is accumulated again (prevents choppy single-frame restarts).
    - If buffered audio exceeds `max_buffer_ms` (~600 ms), trims the oldest samples back
      to `trim_target_ms` (~220 ms) to cap end-to-end latency.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 48000,
        frame_ms: int = 20,
        prebuffer_ms: int = 200,
        rebuffer_ms: int = 180,
        max_buffer_ms: int = 600,
        trim_target_ms: int = 220,
        fade_ms: int = 4,
    ) -> None:
        self._sample_rate = sample_rate
        self._frame_samples = (sample_rate * frame_ms) // 1000
        self._prebuffer_samples = (sample_rate * prebuffer_ms) // 1000
        self._rebuffer_samples = (sample_rate * rebuffer_ms) // 1000
        self._max_samples = (sample_rate * max_buffer_ms) // 1000
        self._trim_target_samples = (sample_rate * trim_target_ms) // 1000
        self._fade_samples = max(1, min(self._frame_samples // 2, (sample_rate * fade_ms) // 1000))

        self._lock = threading.Lock()
        self._chunks: deque[np.ndarray] = deque()
        self._head_offset: int = 0
        self._buffered_samples: int = 0

        self._buffering: bool = True
        self._need_initial_prebuffer: bool = True
        self._need_fade_in: bool = True
        self._last_sample: float = 0.0

        self._silence_bytes = bytes(self._frame_samples * 2)
        self._fade_in_ramp = np.linspace(0.0, 1.0, self._fade_samples, dtype=np.float64)
        self._fade_out_ramp = np.linspace(1.0, 0.0, self._fade_samples, dtype=np.float64)

        # Telemetry counters
        self.underruns: int = 0
        self.overruns: int = 0

    @property
    def buffered_samples(self) -> int:
        with self._lock:
            return self._buffered_samples

    @property
    def buffered_ms(self) -> float:
        return (self.buffered_samples * 1000.0) / self._sample_rate

    @property
    def is_buffering(self) -> bool:
        with self._lock:
            return self._buffering

    def reset(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._head_offset = 0
            self._buffered_samples = 0
            self._buffering = True
            self._need_initial_prebuffer = True
            self._need_fade_in = True
            self._last_sample = 0.0

    def _drop_oldest_locked(self, count: int) -> None:
        remaining = min(count, self._buffered_samples)
        while remaining > 0 and self._chunks:
            head = self._chunks[0]
            avail = head.size - self._head_offset
            if remaining >= avail:
                self._chunks.popleft()
                self._head_offset = 0
                self._buffered_samples -= avail
                remaining -= avail
            else:
                self._head_offset += remaining
                self._buffered_samples -= remaining
                remaining = 0

    def _pop_samples_locked(self, count: int) -> np.ndarray:
        out = np.empty(count, dtype=np.int16)
        written = 0
        while written < count and self._chunks:
            head = self._chunks[0]
            avail = head.size - self._head_offset
            take = min(count - written, avail)
            out[written : written + take] = head[self._head_offset : self._head_offset + take]
            written += take
            self._buffered_samples -= take
            if take == avail:
                self._chunks.popleft()
                self._head_offset = 0
            else:
                self._head_offset += take
        return out

    def push(self, samples_int16: np.ndarray) -> None:
        if samples_int16.size == 0:
            return
        arr = np.asarray(samples_int16, dtype="<i2").reshape(-1)
        with self._lock:
            self._chunks.append(arr)
            self._buffered_samples += arr.size
            if self._buffered_samples > self._max_samples:
                excess = self._buffered_samples - self._trim_target_samples
                self._drop_oldest_locked(excess)
                self.overruns += 1
                # Short fade-in prevents a hard step if we trimmed mid-stream
                self._need_fade_in = True

    def pop_frame(self) -> bytes:
        """Pop one exact 20 ms Int16 PCM frame (or click-free silence while buffering)."""
        with self._lock:
            if self._buffering:
                threshold = (
                    self._prebuffer_samples
                    if self._need_initial_prebuffer
                    else self._rebuffer_samples
                )
                if self._buffered_samples < threshold:
                    return self._silence_bytes
                self._buffering = False
                self._need_initial_prebuffer = False
                self._need_fade_in = True

            if self._buffered_samples < self._frame_samples:
                # Underrun! Smoothly fade out remaining tail (or decay from last sample)
                # and return to re-buffering state until ~180 ms is accumulated again.
                self.underruns += 1
                self._buffering = True
                self._need_fade_in = True
                tail_len = self._buffered_samples
                frame = np.zeros(self._frame_samples, dtype=np.float64)
                if tail_len > 0:
                    tail = self._pop_samples_locked(tail_len).astype(np.float64)
                    fade_n = min(tail_len, self._fade_samples)
                    tail[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float64)
                    frame[:tail_len] = tail
                elif abs(self._last_sample) > 1.0:
                    frame[: self._fade_samples] = self._last_sample * self._fade_out_ramp
                self._last_sample = 0.0
                return np.round(np.clip(frame, -32768.0, 32767.0)).astype("<i2").tobytes()

            frame_i16 = self._pop_samples_locked(self._frame_samples)
            if self._need_fade_in:
                self._need_fade_in = False
                faded = frame_i16.astype(np.float64)
                faded[: self._fade_samples] *= self._fade_in_ramp
                frame_i16 = np.round(np.clip(faded, -32768.0, 32767.0)).astype("<i2")

            self._last_sample = float(frame_i16[-1])
            return frame_i16.tobytes()


class AudioOpenWebRx(AudioHAL):
    """Streams live RX audio from OpenWebRX with jitter buffering and 20 ms pacing."""

    is_mock = True

    def __init__(
        self,
        ws_url: str,
        *,
        profile: str | None = None,
        mod: str = "nfm",
        offset_hz: int = 0,
        squelch_level: int = -150,
        input_rate: int = 12000,
        sample_rate: int = 48000,
        frame_ms: int = 20,
        prebuffer_ms: int = 200,
        rebuffer_ms: int = 180,
        max_buffer_ms: int = 600,
    ) -> None:
        self._ws_url = ws_url
        self._profile = profile
        self._mod = mod
        self._offset_hz = offset_hz
        self._squelch_level = squelch_level
        self._input_rate = input_rate
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms

        self._resampler = ContinuousResampler(input_rate=input_rate, output_rate=sample_rate)
        self.jitter_buffer = AudioJitterBuffer(
            sample_rate=sample_rate,
            frame_ms=frame_ms,
            prebuffer_ms=prebuffer_ms,
            rebuffer_ms=rebuffer_ms,
            max_buffer_ms=max_buffer_ms,
        )

        self._lock = threading.RLock()
        self._rx_level = AudioLevel()
        self._tx_level = AudioLevel()
        self._rx_callback: RxFrameCallback | None = None
        self._stop_event = threading.Event()
        self._ws_thread: threading.Thread | None = None
        self._pacer_thread: threading.Thread | None = None
        self.rx_frames_generated = 0
        self.tx_frames_received = 0

        self._audio_compression: str = "adpcm"
        self._rx_samples_in_window: int = 0
        self._last_stats_ts: float = time.monotonic()

    def _apply_config_message(self, data: dict[str, object]) -> None:
        """Extract `audio_rate`/`output_rate` and `audio_compression` from OpenWebRX JSON config."""
        val = data.get("value")
        if not isinstance(val, dict):
            return

        comp = val.get("audio_compression")
        if isinstance(comp, str) and comp.lower() in ("adpcm", "none"):
            self._audio_compression = comp.lower()

        for key in ("audio_rate", "output_rate"):
            raw_rate = val.get(key)
            if isinstance(raw_rate, (int, float)) and raw_rate > 0:
                new_rate = round(raw_rate)
                if self._resampler.set_input_rate(new_rate):
                    self._input_rate = new_rate
                    logger.info(
                        "OpenWebRX reported %s=%d Hz -> resampler updated (%d -> %d Hz)",
                        key,
                        new_rate,
                        new_rate,
                        self.sample_rate,
                    )
                break

    def _maybe_log_stats(self, *, force: bool = False) -> None:
        now = time.monotonic()
        elapsed = now - self._last_stats_ts
        if not force and elapsed < 2.0:
            return
        if elapsed <= 0.0:
            return
        with self._lock:
            rx_samples = self._rx_samples_in_window
            self._rx_samples_in_window = 0
            self._last_stats_ts = now
        sps = rx_samples / elapsed
        jb = self.jitter_buffer
        logger.info(
            "OpenWebRX audio stats: audio_rate=%d Hz rx=%.0f samp/s buf=%.1f ms "
            "(buffering=%s) underruns=%d overruns=%d",
            self._resampler.input_rate,
            sps,
            jb.buffered_ms,
            jb.is_buffering,
            jb.underruns,
            jb.overruns,
        )

    async def _send_dsp_control(self, ws: object) -> None:
        mod_lower = self._mod.lower()
        dsp_params: dict[str, object] = {
            "mod": mod_lower,
            "offset_freq": self._offset_hz,
            # Keep OpenWebRX squelch completely open (-150 dB) so quiet speech is never gated
            "squelch_level": min(int(self._squelch_level), -150),
        }
        if mod_lower == "usb":
            dsp_params["low_cut"] = 300
            dsp_params["high_cut"] = 2800
        elif mod_lower == "lsb":
            dsp_params["low_cut"] = -2800
            dsp_params["high_cut"] = -300

        await ws.send(json.dumps({"type": "dspcontrol", "params": dsp_params}))  # type: ignore[attr-defined]
        await ws.send(json.dumps({"type": "dspcontrol", "action": "start"}))  # type: ignore[attr-defined]

    async def _stream_once(self) -> None:
        import websockets

        decoder = ImaAdpcmDecoder()
        self._resampler.reset()
        self._audio_compression = "adpcm"
        with self._lock:
            self._rx_samples_in_window = 0
            self._last_stats_ts = time.monotonic()

        target_profile_id = (
            self._profile.split("|", 1)[1] if self._profile and "|" in self._profile else self._profile
        )

        # OpenWebRX does not answer RFC6455 WebSocket pings; disable ping_interval to avoid
        # spurious ~38 s keepalive disconnects and rely on the audio-inactivity watchdog instead.
        async with websockets.connect(self._ws_url, open_timeout=8, ping_interval=None) as ws:
            await ws.send("SERVER DE CLIENT openwebrx.js type=receiver")
            await ws.send(
                json.dumps(
                    {
                        "type": "connectionproperties",
                        "params": {
                            "output_rate": self._input_rate,
                            "hd_output_rate": self.sample_rate,
                        },
                    }
                )
            )

            # Wait for initial handshake + config messages before selecting profile
            handshake_end = time.monotonic() + 3.0
            while time.monotonic() < handshake_end:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=0.6)
                except TimeoutError:
                    break
                if isinstance(msg, str) and msg.startswith("{"):
                    data = json.loads(msg)
                    if data.get("type") == "config":
                        self._apply_config_message(data)
                    elif data.get("type") == "profiles":
                        break

            if self._profile:
                await ws.send(
                    json.dumps({"type": "selectprofile", "params": {"profile": self._profile}})
                )
                settle_end = time.monotonic() + 6.0
                matched_profile = False
                while time.monotonic() < settle_end:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except TimeoutError:
                        if matched_profile:
                            break
                        continue
                    if isinstance(msg, str) and msg.startswith("{"):
                        data = json.loads(msg)
                        if data.get("type") == "config":
                            self._apply_config_message(data)
                            val = data.get("value")
                            if isinstance(val, dict):
                                if val.get("profile_id") == target_profile_id:
                                    matched_profile = True
                                    if val.get("center_freq"):
                                        break
                                elif matched_profile and val.get("center_freq"):
                                    break

            await self._send_dsp_control(ws)
            logger.info(
                "Connected to live OpenWebRX audio source: %s (mod=%s, offset=%d Hz, "
                "squelch=%d dB, audio_rate=%d Hz, compression=%s, profile=%s)",
                self._ws_url,
                self._mod.lower(),
                self._offset_hz,
                min(int(self._squelch_level), -150),
                self._resampler.input_rate,
                self._audio_compression,
                self._profile or "default",
            )

            last_rx_msg = time.monotonic()
            while not self._stop_event.is_set():
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except TimeoutError:
                    self._maybe_log_stats()
                    if time.monotonic() - last_rx_msg > 10.0:
                        raise TimeoutError("No messages received from OpenWebRX for >10s") from None
                    continue

                last_rx_msg = time.monotonic()
                if isinstance(msg, str) and msg.startswith("{"):
                    try:
                        data = json.loads(msg)
                    except json.JSONDecodeError:
                        continue
                    if data.get("type") == "config":
                        self._apply_config_message(data)
                    continue

                if isinstance(msg, bytes) and len(msg) > 1 and msg[0] in (2, 4):
                    payload = msg[1:]
                    if msg[0] == 4 and self._resampler.set_input_rate(self.sample_rate):
                        # HD audio channel runs at hd_output_rate (48 kHz)
                        self._input_rate = self.sample_rate
                    if self._audio_compression == "none":
                        usable = (len(payload) // 2) * 2
                        decoded = np.frombuffer(payload[:usable], dtype="<i2").astype(np.float64)
                    else:
                        decoded = decoder.decode(payload)

                    if decoded.size > 0:
                        with self._lock:
                            self._rx_samples_in_window += int(decoded.size)
                        pcm_48k = self._resampler.process(decoded)
                        self.jitter_buffer.push(pcm_48k)
                    self._maybe_log_stats()

    def _run_ws_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            while not self._stop_event.is_set():
                try:
                    loop.run_until_complete(self._stream_once())
                except Exception as exc:  # noqa: BLE001
                    if self._stop_event.is_set():
                        break
                    logger.warning("OpenWebRX stream interrupted (%s) — reconnecting in 3s", exc)
                    self._stop_event.wait(3.0)
        finally:
            loop.close()

    def _run_pacer_thread(self) -> None:
        """Emit strictly timed 20 ms frames from the jitter buffer to WebRTC & VU-meter."""
        period_s = self.frame_ms / 1000.0
        next_tick = time.monotonic()
        while not self._stop_event.is_set():
            pcm = self.jitter_buffer.pop_frame()
            level = compute_audio_level(pcm)
            with self._lock:
                self._rx_level = level
                self.rx_frames_generated += 1
                cb = self._rx_callback
            if cb is not None:
                try:
                    cb(pcm, level)
                except Exception:
                    logger.debug("OpenWebRX RX callback raised an exception", exc_info=True)

            next_tick += period_s
            sleep_s = next_tick - time.monotonic()
            if sleep_s > 0.0:
                self._stop_event.wait(sleep_s)
            else:
                next_tick = time.monotonic()

    def start_rx(self, callback: RxFrameCallback | None = None) -> None:
        with self._lock:
            self._rx_callback = callback
            if self._pacer_thread is not None and self._pacer_thread.is_alive():
                return
            self._stop_event.clear()
            self.jitter_buffer.reset()
            self._ws_thread = threading.Thread(
                target=self._run_ws_thread,
                name="rt95-openwebrx-ws",
                daemon=True,
            )
            self._pacer_thread = threading.Thread(
                target=self._run_pacer_thread,
                name="rt95-openwebrx-pacer",
                daemon=True,
            )
            self._ws_thread.start()
            self._pacer_thread.start()

    def stop_rx(self) -> None:
        with self._lock:
            self._stop_event.set()
            ws_t = self._ws_thread
            pacer_t = self._pacer_thread
            self._ws_thread = None
            self._pacer_thread = None
            self._rx_callback = None
        for thread in (pacer_t, ws_t):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)

    def write_tx(self, pcm_int16: bytes) -> None:
        if len(pcm_int16) % 2 != 0:
            raise ValueError("PCM Int16 frame byte length must be even")
        level = compute_audio_level(pcm_int16)
        with self._lock:
            self._tx_level = level
            self.tx_frames_received += 1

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
                name=f"OpenWebRX Live ({self._ws_url})",
                max_input_channels=1,
                max_output_channels=1,
                default_samplerate=float(self.sample_rate),
            )
        ]

    def close(self) -> None:
        self.stop_rx()
