"""Phase 3 tests: bidirectional aiortc WebRTC audio, hard PTT audio gate, and live RX meter."""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import numpy as np
import pytest
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from fastapi.testclient import TestClient

from remote.config import Settings
from remote.core.audio_webrtc import RxAudioStreamTrack, WebRtcAudioManager
from remote.core.watchdog import PttWatchdog
from remote.hal.audio_mock import AudioMock
from remote.hal.gpio_mock import GpioMock
from remote.hal.interfaces import compute_audio_level
from remote.hal.radio_mock import RadioMock
from remote.main import create_app


class _SyntheticMicTrack(MediaStreamTrack):
    """Generates a continuous loud 800 Hz sine wave (simulating a browser microphone)."""

    kind = "audio"

    def __init__(self, *, sample_rate: int = 48000, frame_ms: int = 20) -> None:
        super().__init__()
        self._sample_rate = sample_rate
        self._samples = (sample_rate * frame_ms) // 1000
        self._pts = 0
        self._time_base = Fraction(1, sample_rate)
        self._start: float | None = None

    async def recv(self) -> av.AudioFrame:
        if self._start is None:
            self._start = time.monotonic()
        else:
            target = self._start + (self._pts / self._sample_rate)
            delay = target - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)

        t = (np.arange(self._samples, dtype=np.float64) + self._pts) / self._sample_rate
        wave = np.round(16000.0 * np.sin(2.0 * math.pi * 800.0 * t)).astype("<i2")
        frame = av.AudioFrame.from_ndarray(wave.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = self._sample_rate
        frame.pts = self._pts
        frame.time_base = self._time_base
        self._pts += self._samples
        return frame


def _loud_pcm_frame(sample_rate: int = 48000, frame_ms: int = 20) -> bytes:
    n = (sample_rate * frame_ms) // 1000
    t = np.arange(n, dtype=np.float64) / sample_rate
    return np.round(16000.0 * np.sin(2.0 * math.pi * 1000.0 * t)).astype("<i2").tobytes()


# ---------------------------------------------------------------------------
# Unit tests: RxAudioStreamTrack & Hard PTT Audio Gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rx_audio_stream_track_produces_48khz_mono_frames() -> None:
    track = RxAudioStreamTrack(sample_rate=48000, frame_ms=20)
    pcm = _loud_pcm_frame()
    track.push_pcm_nowait(pcm)
    track.push_pcm_nowait(pcm)

    f1 = await track.recv()
    f2 = await track.recv()

    assert f1.sample_rate == 48000
    assert f1.samples == 960
    assert f1.format.name == "s16"
    assert f1.pts == 0
    assert f2.pts == 960

    arr = f1.to_ndarray()
    assert compute_audio_level(arr.tobytes()).rms_db > -15.0

    # When queue is empty, track falls back to silence rather than stalling RTP
    f3 = await track.recv()
    assert f3.samples == 960
    assert compute_audio_level(f3.to_ndarray().tobytes()).rms_db == -96.0
    track.stop()


def test_hard_ptt_audio_gate_blocks_idle_lockout_and_wrong_owner() -> None:
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock()
    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=100,
        heartbeat_timeout_ms=500,
        lockout_cooldown_s=0.3,
    )
    wd.start()
    manager = WebRtcAudioManager(audio, wd, gpio)
    pcm = _loud_pcm_frame()

    try:
        # 1. IDLE -> strictly blocked
        assert manager.is_tx_audio_permitted("alice") is False
        assert manager.process_tx_pcm(pcm, session_client_id="alice") is False
        assert audio.tx_frames_received == 0

        # 2. TX_ACTIVE owned by alice -> ONLY alice passes
        wd.acquire("alice")
        assert manager.is_tx_audio_permitted("bob") is False
        assert manager.is_tx_audio_permitted(None) is False
        assert manager.is_tx_audio_permitted("alice") is True

        assert manager.process_tx_pcm(pcm, session_client_id="bob") is False
        assert manager.process_tx_pcm(pcm, session_client_id=None) is False
        assert audio.tx_frames_received == 0

        assert manager.process_tx_pcm(pcm, session_client_id="alice") is True
        assert audio.tx_frames_received == 1
        assert audio.get_tx_level().rms_db > -15.0

        # 3. LOCKOUT after emergency stop -> immediately blocked again
        wd.emergency_stop(actor_client_id="bob")
        assert manager.is_tx_audio_permitted("alice") is False
        assert manager.process_tx_pcm(pcm, session_client_id="alice") is False
        assert audio.tx_frames_received == 1

        # Silence flush clears residual TX audio level
        manager.flush_tx_silence()
        assert audio.get_tx_level().rms_db == -96.0
    finally:
        wd.stop()
        audio.close()
        gpio.cleanup()


# ---------------------------------------------------------------------------
# End-to-End aiortc Loopback Test (RX stream + PTT-gated TX stream)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_end_to_end_aiortc_bidirectional_rx_and_ptt_gated_tx() -> None:
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock(sample_rate=48000, frame_ms=20)
    audio.set_tone_enabled(True)  # Loud 1 kHz RX tone from mock radio

    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=100,
        heartbeat_timeout_ms=2000,
        max_duration_s=10.0,
        lockout_cooldown_s=0.1,
    )
    wd.start()
    manager = WebRtcAudioManager(audio, wd, gpio)
    manager.bind_event_loop(asyncio.get_running_loop())
    assert manager.start_rx_capture() is True

    client_pc = RTCPeerConnection()
    mic_track = _SyntheticMicTrack()
    client_pc.addTrack(mic_track)

    rx_rms_samples: list[float] = []
    rx_got_loud = asyncio.Event()
    rx_reader_task: asyncio.Task[None] | None = None

    @client_pc.on("track")
    def _on_client_rx_track(track: Any) -> None:
        nonlocal rx_reader_task
        if track.kind == "audio":
            async def _read_rx() -> None:
                try:
                    while len(rx_rms_samples) < 40:
                        frame = await track.recv()
                        arr = frame.to_ndarray()
                        lvl = compute_audio_level(np.asarray(arr, dtype="<i2").tobytes())
                        rx_rms_samples.append(lvl.rms_db)
                        if lvl.rms_db > -30.0:
                            rx_got_loud.set()
                except (MediaStreamError, asyncio.CancelledError):
                    return

            rx_reader_task = asyncio.create_task(_read_rx())

    try:
        offer = await client_pc.createOffer()
        await client_pc.setLocalDescription(offer)
        # Wait briefly for client host ICE gathering
        await asyncio.sleep(0.1)

        answer_data = await manager.handle_offer(
            sdp=client_pc.localDescription.sdp,
            sdp_type=client_pc.localDescription.type,
            client_id="alice",
        )
        await client_pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer_data["sdp"], type=answer_data["type"])
        )

        # Wait for RX audio (server -> browser) to arrive over WebRTC
        await asyncio.wait_for(rx_got_loud.wait(), timeout=5.0)
        assert max(rx_rms_samples) > -30.0

        # Wait until browser mic packets are actively reaching server while PTT is OFF
        deadline = time.monotonic() + 3.0
        while manager.status()["tx_frames_dropped"] < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        assert manager.status()["tx_frames_dropped"] >= 3
        assert audio.tx_frames_received == 0  # HARD GATE: ZERO audio leaked while IDLE!

        # Acquire PTT for alice -> TX audio MUST now flow to AudioHAL.write_tx()
        wd.acquire("alice")
        deadline = time.monotonic() + 3.0
        while audio.tx_frames_received < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        assert audio.tx_frames_received >= 3
        assert audio.get_tx_level().rms_db > -30.0

        # Release PTT -> gate closes immediately and flushes silence
        wd.release("alice")
        deadline = time.monotonic() + 1.5
        while audio.get_tx_level().rms_db > -90.0 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

        assert audio.get_tx_level().rms_db == -96.0
        tx_count_after_release = audio.tx_frames_received

        # Wait another 200 ms while mic still runs -> NO further non-silence TX frames forwarded
        await asyncio.sleep(0.2)
        assert audio.tx_frames_received == tx_count_after_release
        assert manager.status()["tx_frames_dropped"] > 3
    finally:
        mic_track.stop()
        if rx_reader_task is not None:
            rx_reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rx_reader_task
        await client_pc.close()
        await manager.close_all()
        wd.stop()
        audio.close()
        gpio.cleanup()


# ---------------------------------------------------------------------------
# FastAPI Signaling Endpoints & Live WS RX Level Meter Tests
# ---------------------------------------------------------------------------


def _build_real_sdp_offer() -> str:
    async def _gen() -> str:
        pc = RTCPeerConnection()
        pc.addTransceiver("audio", direction="sendrecv")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        sdp = pc.localDescription.sdp
        await pc.close()
        return sdp

    return asyncio.run(_gen())


def test_webrtc_rest_signaling_and_ws_disconnect_cleanup(tmp_path: Path) -> None:
    settings = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
    )
    app = create_app(settings, enable_poller=False, install_signals=False)
    offer_sdp = _build_real_sdp_offer()

    with TestClient(app) as client:
        with client.websocket_connect("/ws/control") as ws:
            initial = ws.receive_json()
            assert initial["type"] == "state.full"
            client_id = initial["payload"]["client_id"]

            r_offer = client.post(
                "/api/v1/webrtc/offer",
                json={"sdp": offer_sdp, "type": "offer", "client_id": client_id},
            )
            assert r_offer.status_code == 200
            body = r_offer.json()
            assert body["type"] == "answer"
            assert "v=0" in body["sdp"]
            session_id = body["session_id"]

            r_status = client.get("/api/v1/webrtc/status")
            assert r_status.status_code == 200
            st = r_status.json()
            assert st["available"] is True
            assert st["rx_running"] is True
            assert st["active_sessions"] == 1
            assert len(st["devices"]) >= 1

            r_health = client.get("/api/v1/health")
            assert r_health.json()["webrtc"]["active_sessions"] == 1

            # Explicit hangup closes session
            r_hang = client.post("/api/v1/webrtc/hangup", json={"session_id": session_id})
            assert r_hang.status_code == 200
            assert r_hang.json()["closed"] is True
            assert client.get("/api/v1/webrtc/status").json()["active_sessions"] == 0

            # Open another session bound to WS client_id and let WS disconnect clean it up
            r_offer2 = client.post(
                "/api/v1/webrtc/offer",
                json={"sdp": offer_sdp, "type": "offer", "client_id": client_id},
            )
            assert r_offer2.status_code == 200
            assert client.get("/api/v1/webrtc/status").json()["active_sessions"] == 1

        # After WS closes, bound WebRTC session is cleaned up automatically
        deadline = time.monotonic() + 1.5
        while (
            client.get("/api/v1/webrtc/status").json()["active_sessions"] > 0
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert client.get("/api/v1/webrtc/status").json()["active_sessions"] == 0


def test_live_rx_audio_level_meter_pushes_over_websocket(tmp_path: Path) -> None:
    settings = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
    )
    app = create_app(settings, enable_poller=True, install_signals=False)

    with TestClient(app) as client, client.websocket_connect("/ws/control") as ws:
        initial = ws.receive_json()
        assert initial["type"] == "state.full"

        # Wait for an audio.level message while COS is OFF (comfort noise only)
        noise_level: float | None = None
        for _ in range(20):
            msg = ws.receive_json()
            if msg["type"] == "audio.level":
                noise_level = msg["payload"]["rx_rms_db"]
                break
        assert noise_level is not None
        assert noise_level < -40.0

        # Activate mock COS -> AudioMock switches on 1 kHz tone -> live level meter jumps!
        mock_radio = app.state.hardware.radio
        assert isinstance(mock_radio, RadioMock)
        mock_radio.set_mock_cos(cos_a=True)

        tone_level: float | None = None
        for _ in range(30):
            msg = ws.receive_json()
            if msg["type"] == "audio.level" and msg["payload"]["rx_rms_db"] > -25.0:
                tone_level = msg["payload"]["rx_rms_db"]
                break
        assert tone_level is not None
        assert tone_level > noise_level + 20.0
