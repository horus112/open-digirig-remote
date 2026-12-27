"""Bidirectional WebRTC audio bridge (`aiortc`) with strict PTT audio gating.

RX path:
    AudioHAL (48 kHz mono 20 ms Int16) -> WebRtcAudioManager fan-out
        -> RxAudioStreamTrack (per WebRTC peer, Opus) -> Browser speaker

TX path:
    Browser microphone (Opus) -> RTCPeerConnection incoming audio track
        -> AudioResampler (48 kHz mono s16)
        -> HARD PTT AUDIO GATE (requires PttWatchdog TX_ACTIVE + GPIO PTT + owner match)
        -> AudioHAL.write_tx() (or immediate silence flush / drop when gated off)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

import numpy as np

from remote.core.audio_dsp import RxDspChain, TxDspChain
from remote.core.watchdog import PttWatchdog
from remote.hal.interfaces import AudioHAL, AudioLevel, GpioHAL, HalError, compute_audio_level
from remote.storage.audio_settings import AudioSettingsStore

logger = logging.getLogger(__name__)

# Soft-limiter curve constants: linear up to -3 dBFS, smooth tanh ceiling at -1 dBFS.
_SOFT_LIMITER_THRESHOLD = 10.0 ** (-3.0 / 20.0)  # ~0.70795
_SOFT_LIMITER_CEILING = 10.0 ** (-1.0 / 20.0)  # ~0.89125
_SOFT_LIMITER_HEADROOM = _SOFT_LIMITER_CEILING - _SOFT_LIMITER_THRESHOLD


def apply_pcm_gain(
    pcm_int16: bytes,
    gain_db: float,
    *,
    soft_limiter: bool = False,
) -> bytes:
    """Scale mono Int16 PCM by `gain_db` and optionally apply a C1 tanh soft-limiter.

    When `soft_limiter=True`, signals up to -3 dBFS pass linearly without coloration,
    while peaks above -3 dBFS smoothly saturate toward a -1 dBFS ceiling so sudden
    voice spikes cannot hard-clip the transceiver microphone input.
    """
    if not pcm_int16:
        return pcm_int16
    if abs(gain_db) < 1e-6 and not soft_limiter:
        return pcm_int16

    samples = np.frombuffer(pcm_int16, dtype="<i2").astype(np.float64) / 32768.0
    if abs(gain_db) >= 1e-6:
        samples = samples * (10.0 ** (gain_db / 20.0))

    if soft_limiter:
        abs_x = np.abs(samples)
        over = abs_x > _SOFT_LIMITER_THRESHOLD
        if np.any(over):
            excess = (abs_x[over] - _SOFT_LIMITER_THRESHOLD) / _SOFT_LIMITER_HEADROOM
            limited = _SOFT_LIMITER_THRESHOLD + _SOFT_LIMITER_HEADROOM * np.tanh(excess)
            samples[over] = np.sign(samples[over]) * limited

    scaled = np.round(np.clip(samples * 32768.0, -32768.0, 32767.0)).astype("<i2")
    return scaled.tobytes()

try:
    import av  # type: ignore[import-not-found]
    from aiortc import (  # type: ignore[import-not-found]
        MediaStreamTrack,
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCSessionDescription,
    )
    from aiortc.mediastreams import MediaStreamError  # type: ignore[import-not-found]

    WEBRTC_AVAILABLE = True
except ImportError:
    av = None  # type: ignore[assignment]
    MediaStreamTrack = object  # type: ignore[assignment,misc]
    RTCConfiguration = None  # type: ignore[assignment]
    RTCIceServer = None  # type: ignore[assignment]
    RTCPeerConnection = None  # type: ignore[assignment]
    RTCSessionDescription = None  # type: ignore[assignment]
    MediaStreamError = Exception  # type: ignore[assignment,misc]
    WEBRTC_AVAILABLE = False


class WebRtcUnavailableError(HalError):
    """Raised when WebRTC signaling is requested without `aiortc`/`av` installed."""


class RxAudioStreamTrack(MediaStreamTrack):  # type: ignore[misc]
    """`aiortc` outgoing audio track streaming 48 kHz mono 20 ms RX frames to one peer."""

    kind = "audio"

    def __init__(
        self,
        *,
        sample_rate: int = 48000,
        frame_ms: int = 20,
        max_queue_frames: int = 10,
    ) -> None:
        super().__init__()
        self._sample_rate = sample_rate
        self._frame_ms = frame_ms
        self._frame_samples = (sample_rate * frame_ms) // 1000
        self._frame_bytes = self._frame_samples * 2
        self._silence = bytes(self._frame_bytes)
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=max_queue_frames)
        self._pts = 0
        self._time_base = Fraction(1, sample_rate)
        self._closed = False

    def push_pcm_nowait(self, pcm_int16: bytes) -> None:
        """Enqueue one 20 ms PCM frame; drops oldest frame on overflow to keep latency low."""
        if self._closed:
            return
        if self._queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(pcm_int16)

    def stop(self) -> None:
        self._closed = True
        super().stop()

    async def recv(self) -> Any:
        if self._closed:
            raise MediaStreamError("RX track stopped")

        try:
            pcm = await asyncio.wait_for(self._queue.get(), timeout=0.1)
        except TimeoutError:
            pcm = self._silence

        if len(pcm) != self._frame_bytes:
            # Pad or trim to exact 20 ms mono s16 frame
            if len(pcm) < self._frame_bytes:
                pcm = pcm + bytes(self._frame_bytes - len(pcm))
            else:
                pcm = pcm[: self._frame_bytes]

        samples = np.frombuffer(pcm, dtype="<i2").reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
        frame.sample_rate = self._sample_rate
        frame.pts = self._pts
        frame.time_base = self._time_base
        self._pts += frame.samples
        return frame


@dataclass
class _WebRtcSession:
    session_id: str
    client_id: str | None
    pc: Any
    rx_track: RxAudioStreamTrack
    created_at: float = field(default_factory=time.monotonic)
    tx_tasks: list[asyncio.Task[None]] = field(default_factory=list)


class WebRtcAudioManager:
    """Manages WebRTC PeerConnections, RX audio fan-out, and strict PTT-gated TX audio."""

    def __init__(
        self,
        audio: AudioHAL,
        watchdog: PttWatchdog,
        gpio: GpioHAL,
        *,
        audio_settings: AudioSettingsStore | None = None,
        ice_servers: list[str] | None = None,
        ice_gather_timeout_s: float = 2.0,
        is_calibration_active: Callable[[], bool] | None = None,
        on_client_webrtc_lost: Callable[[str], None] | None = None,
    ) -> None:
        self._audio = audio
        self._watchdog = watchdog
        self._gpio = gpio
        self._audio_settings = audio_settings or AudioSettingsStore()
        self._ice_servers = ice_servers or []
        self._ice_gather_timeout_s = ice_gather_timeout_s
        self._is_calibration_active = is_calibration_active
        self._on_client_webrtc_lost = on_client_webrtc_lost

        self._loop: asyncio.AbstractEventLoop | None = None
        self._sessions: dict[str, _WebRtcSession] = {}
        self._rx_tracks: set[RxAudioStreamTrack] = set()
        self._raw_capture_sinks: list[list[bytes]] = []
        self._lock = threading.RLock()

        self._silence_frame = bytes(self._audio.frame_bytes)
        self._processed_rx_level = AudioLevel()
        self._rx_dsp = RxDspChain(self._audio.sample_rate, self._audio.frame_ms)
        self._tx_dsp = TxDspChain(self._audio.sample_rate)
        self._tx_frames_forwarded = 0
        self._tx_frames_dropped = 0
        self._tx_silence_flushes = 0
        self._rx_frames_received = 0
        self._rx_running = False

    @property
    def available(self) -> bool:
        return WEBRTC_AVAILABLE

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    def start_rx_capture(self) -> bool:
        """Start shared RX capture on AudioHAL feeding live level metering & WebRTC tracks."""
        with self._lock:
            if self._rx_running:
                return True
        try:
            self._audio.start_rx(self.on_rx_frame)
        except HalError as exc:
            logger.warning("RX audio capture could not start: %s", exc)
            return False
        with self._lock:
            self._rx_running = True
        return True

    def stop_rx_capture(self) -> None:
        with self._lock:
            self._rx_running = False
        self._audio.stop_rx()

    def reset_dsp(self) -> None:
        """Reset internal RX & TX DSP filter states cleanly (e.g. on profile switch/reset)."""
        self._rx_dsp.reset()
        self._tx_dsp.reset()

    def get_rx_level(self) -> AudioLevel:
        """Return latest post-DSP / post-RX-Gain audio level (or raw AudioHAL level if idle)."""
        with self._lock:
            if self._rx_running and self._rx_frames_received > 0:
                return self._processed_rx_level
        return self._audio.get_rx_level()

    async def capture_raw_rx_frames(self, duration_s: float = 2.0) -> list[bytes]:
        """Collect raw pre-DSP RX PCM frames for `duration_s` seconds (non-blocking)."""
        dur = max(0.3, min(5.0, float(duration_s)))
        if not self._rx_running:
            self.start_rx_capture()
        sink: list[bytes] = []
        with self._lock:
            self._raw_capture_sinks.append(sink)
        try:
            await asyncio.sleep(dur)
        finally:
            with self._lock, contextlib.suppress(ValueError):
                self._raw_capture_sinks.remove(sink)
        return list(sink)

    def on_rx_frame(self, pcm_int16: bytes, level: AudioLevel) -> None:
        """Callback invoked from AudioHAL capture thread for each 20 ms RX frame."""
        # Tap raw pre-DSP PCM before any RX DSP or gain processing runs
        with self._lock:
            if self._raw_capture_sinks:
                for sink in self._raw_capture_sinks:
                    sink.append(pcm_int16)

        cfg = self._audio_settings.active_settings()
        dsp_cfg, force_bypass = self._audio_settings.active_dsp_runtime()
        processed_pcm = self._rx_dsp.process_pcm(pcm_int16, dsp_cfg, force_bypass=force_bypass)
        if abs(cfg.rx_gain_db) >= 1e-6:
            processed_pcm = apply_pcm_gain(processed_pcm, cfg.rx_gain_db, soft_limiter=False)
        processed_level = level if processed_pcm is pcm_int16 else compute_audio_level(processed_pcm)

        with self._lock:
            self._rx_frames_received += 1
            self._processed_rx_level = processed_level
            loop = self._loop
            tracks = list(self._rx_tracks)
        if not tracks or loop is None or loop.is_closed():
            return

        def _fan_out() -> None:
            for track in tracks:
                track.push_pcm_nowait(processed_pcm)

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_fan_out)

    def is_tx_audio_permitted(self, session_client_id: str | None) -> bool:
        """Hard PTT gate: audio may ONLY pass to TX when watchdog & GPIO are TX_ACTIVE for owner.

        While the server-side TX calibration generator is active, normal browser
        microphone audio is strictly muted/dropped so only the clean sine wave transmits.
        """
        if self._is_calibration_active is not None and self._is_calibration_active():
            return False
        if not self._watchdog.is_tx_active():
            return False
        if not self._gpio.get_ptt():
            return False
        owner = self._watchdog.owner_client_id()
        if owner is None:
            return False
        return session_client_id is not None and session_client_id == owner

    def flush_tx_silence(self) -> None:
        """Push one frame of silence to AudioHAL TX output to clear residual TX audio."""
        try:
            self._audio.write_tx(self._silence_frame)
            with self._lock:
                self._tx_silence_flushes += 1
        except Exception:
            logger.debug("TX silence flush skipped (audio TX unavailable)", exc_info=True)

    def process_tx_pcm(self, pcm_int16: bytes, *, session_client_id: str | None) -> bool:
        """Apply hard PTT gate, TX DSP chain, TX gain, and optional soft-limiter to browser mic."""
        if self.is_tx_audio_permitted(session_client_id):
            cfg = self._audio_settings.active_settings()
            dsp_cfg, force_bypass = self._audio_settings.active_dsp_runtime()
            processed = self._tx_dsp.process_pcm(pcm_int16, dsp_cfg, force_bypass=force_bypass)
            processed = apply_pcm_gain(
                processed,
                cfg.tx_gain_db,
                soft_limiter=cfg.tx_soft_limiter,
            )
            self._audio.write_tx(processed)
            with self._lock:
                self._tx_frames_forwarded += 1
            return True
        with self._lock:
            self._tx_frames_dropped += 1
        return False

    async def _consume_tx_track(self, session: _WebRtcSession, track: Any) -> None:
        """Consume incoming WebRTC browser mic track through resampler + hard PTT audio gate."""
        resampler = av.AudioResampler(
            format="s16",
            layout="mono",
            rate=self._audio.sample_rate,
        )
        was_permitted = False
        try:
            while True:
                frame = await track.recv()
                if not self.is_tx_audio_permitted(session.client_id):
                    with self._lock:
                        self._tx_frames_dropped += 1
                    if was_permitted:
                        was_permitted = False
                        self.flush_tx_silence()
                    continue

                was_permitted = True
                resampled_frames = resampler.resample(frame)
                for out_frame in resampled_frames:
                    arr = out_frame.to_ndarray()
                    pcm_bytes = np.asarray(arr, dtype="<i2").tobytes()
                    if not self.process_tx_pcm(pcm_bytes, session_client_id=session.client_id):
                        was_permitted = False
                        self.flush_tx_silence()
                        break
        except MediaStreamError:
            logger.debug("Incoming TX track ended for session %s", session.session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("TX audio consumer stopped with error for session %s", session.session_id, exc_info=True)
        finally:
            if was_permitted:
                self.flush_tx_silence()

    async def handle_offer(
        self,
        *,
        sdp: str,
        sdp_type: str = "offer",
        client_id: str | None = None,
    ) -> dict[str, Any]:
        """Accept a browser WebRTC SDP offer and return a gathered SDP answer."""
        if not WEBRTC_AVAILABLE:
            raise WebRtcUnavailableError(
                "`aiortc` and `av` are not installed. Install audio extras (`pip install .[audio]`)."
            )

        if self._loop is None:
            self.bind_event_loop(asyncio.get_running_loop())

        # Replace existing WebRTC session for the same WS client_id to avoid zombie peers.
        if client_id is not None:
            await self.close_for_client(client_id)

        rtc_cfg = None
        if self._ice_servers:
            rtc_cfg = RTCConfiguration(
                iceServers=[RTCIceServer(urls=url) for url in self._ice_servers]
            )
        pc = RTCPeerConnection(configuration=rtc_cfg)
        rx_track = RxAudioStreamTrack(
            sample_rate=self._audio.sample_rate,
            frame_ms=self._audio.frame_ms,
        )
        session_id = f"rtc-{uuid.uuid4().hex[:8]}"
        session = _WebRtcSession(
            session_id=session_id,
            client_id=client_id,
            pc=pc,
            rx_track=rx_track,
        )

        with self._lock:
            self._sessions[session_id] = session
            self._rx_tracks.add(rx_track)

        pc.addTrack(rx_track)

        @pc.on("track")
        def _on_track(track: Any) -> None:
            if track.kind == "audio":
                task = asyncio.create_task(
                    self._consume_tx_track(session, track),
                    name=f"rt95-tx-audio-{session_id}",
                )
                session.tx_tasks.append(task)

        @pc.on("connectionstatechange")
        async def _on_connection_state_change() -> None:
            if pc.connectionState in ("failed", "closed", "disconnected"):
                if client_id is not None and self._on_client_webrtc_lost is not None:
                    with contextlib.suppress(Exception):
                        self._on_client_webrtc_lost(client_id)
                await self.hangup(session_id)

        try:
            offer = RTCSessionDescription(sdp=sdp, type=sdp_type)
            await pc.setRemoteDescription(offer)
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            await self._wait_ice_gathering(pc)
        except BaseException:
            await self.hangup(session_id)
            raise

        local = pc.localDescription
        return {
            "session_id": session_id,
            "sdp": local.sdp,
            "type": local.type,
            "client_id": client_id,
            "ice_servers": list(self._ice_servers),
        }

    async def _wait_ice_gathering(self, pc: Any) -> None:
        if pc.iceGatheringState == "complete":
            return
        done = asyncio.Event()

        @pc.on("icegatheringstatechange")
        def _on_ice_state() -> None:
            if pc.iceGatheringState == "complete":
                done.set()

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(done.wait(), timeout=self._ice_gather_timeout_s)

    async def hangup(self, session_id: str) -> bool:
        """Close one WebRTC session and clean up its RX/TX tasks."""
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is not None:
                self._rx_tracks.discard(session.rx_track)
        if session is None:
            return False

        session.rx_track.stop()
        for task in session.tx_tasks:
            task.cancel()
        for task in session.tx_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        with contextlib.suppress(Exception):
            await session.pc.close()
        return True

    async def close_for_client(self, client_id: str) -> int:
        """Close all WebRTC sessions bound to a disconnecting WebSocket client_id."""
        with self._lock:
            matching = [
                sid for sid, sess in self._sessions.items() if sess.client_id == client_id
            ]
        closed = 0
        for sid in matching:
            if await self.hangup(sid):
                closed += 1
        return closed

    async def close_all(self) -> None:
        """Close every active WebRTC session and stop RX capture."""
        with self._lock:
            all_ids = list(self._sessions.keys())
        for sid in all_ids:
            await self.hangup(sid)
        self.stop_rx_capture()

    def status(self) -> dict[str, Any]:
        with self._lock:
            sessions = [
                {
                    "session_id": s.session_id,
                    "client_id": s.client_id,
                    "connection_state": getattr(s.pc, "connectionState", "unknown"),
                }
                for s in self._sessions.values()
            ]
            return {
                "available": WEBRTC_AVAILABLE,
                "rx_running": self._rx_running,
                "active_sessions": len(sessions),
                "sessions": sessions,
                "rx_frames_received": self._rx_frames_received,
                "tx_frames_forwarded": self._tx_frames_forwarded,
                "tx_frames_dropped": self._tx_frames_dropped,
                "tx_silence_flushes": self._tx_silence_flushes,
            }
