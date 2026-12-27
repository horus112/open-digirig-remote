"""Tests for TX Audio Calibration Sine Generator, PTT timeout, mic-mute, and WS failsafes."""

from __future__ import annotations

import math
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from remote.config import Settings
from remote.core.audio_webrtc import WebRtcAudioManager, apply_pcm_gain
from remote.core.calibration import AudioCalibrationController, CalibrationMode
from remote.core.watchdog import PttDeniedError, PttWatchdog
from remote.hal.audio_mock import AudioMock
from remote.hal.gpio_mock import GpioMock
from remote.hal.interfaces import compute_audio_level
from remote.main import create_app
from remote.storage.audio_settings import AudioSettingsStore


def _wait_until(predicate, timeout_s: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.015)
    return predicate()


def test_calibration_tone_only_no_ptt_and_calibrated_dbfs() -> None:
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock()
    wd = PttWatchdog(gpio, heartbeat_interval_ms=100, heartbeat_timeout_ms=1000)
    wd.start()
    cal = AudioCalibrationController(audio, wd, heartbeat_timeout_ms=1000)

    try:
        st = cal.start("alice", mode="tone_only", freq_hz=1000, level_dbfs=-20.0, duration_s=5.0)
        assert st.active is True
        assert st.mode == CalibrationMode.TONE_ONLY
        assert gpio.get_ptt() is False  # MUST NOT assert PTT in tone_only mode!

        assert _wait_until(lambda: audio.tx_frames_received >= 2)
        assert gpio.get_ptt() is False
        # Peak of -20 dBFS sine must sit right at -20.0 dBFS (+/- 0.5 dB)
        assert -20.6 <= audio.get_tx_level().peak_db <= -19.4

        # Live adjustment to 1500 Hz @ -6 dBFS
        cal.update("alice", freq_hz=1500, level_dbfs=-6.0)
        prev_frames = audio.tx_frames_received
        assert _wait_until(lambda: audio.tx_frames_received >= prev_frames + 2)
        assert -6.6 <= audio.get_tx_level().peak_db <= -5.4

        # Stop flushes silence immediately
        stopped = cal.stop("alice")
        assert stopped.active is False
        assert audio.get_tx_level().rms_db == -96.0
    finally:
        cal.stop(force=True)
        wd.stop()
        audio.close()
        gpio.cleanup()


def test_calibration_tone_ptt_asserts_ptt_and_auto_stops_after_timeout() -> None:
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock()
    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=100,
        heartbeat_timeout_ms=2000,
        max_duration_s=10.0,
    )
    wd.start()
    cal = AudioCalibrationController(audio, wd, heartbeat_timeout_ms=2000)

    try:
        st = cal.start("alice", mode="tone_ptt", freq_hz=1000, level_dbfs=-20.0, duration_s=0.3)
        assert st.active is True
        assert st.mode == CalibrationMode.TONE_PTT
        assert gpio.get_ptt() is True
        assert wd.is_tx_active() is True
        assert _wait_until(lambda: audio.tx_frames_received >= 2)

        # Wait for hard 0.3s safety timeout -> BOTH tone & PTT must automatically turn OFF
        assert _wait_until(lambda: not cal.is_active and not gpio.get_ptt(), timeout_s=1.5)
        assert cal.status().reason == "timeout"
        assert wd.is_tx_active() is False
        assert audio.get_tx_level().rms_db == -96.0
    finally:
        cal.stop(force=True)
        wd.stop()
        audio.close()
        gpio.cleanup()


def test_calibration_mutes_normal_webrtc_mic_while_active() -> None:
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock()
    wd = PttWatchdog(gpio, heartbeat_interval_ms=100, heartbeat_timeout_ms=2000)
    wd.start()
    cal = AudioCalibrationController(audio, wd, heartbeat_timeout_ms=2000)
    webrtc = WebRtcAudioManager(
        audio,
        wd,
        gpio,
        is_calibration_active=lambda: cal.is_active,
    )

    try:
        # Start calibration in tone_ptt -> PTT is active for alice, but WebRTC mic MUST be muted!
        cal.start("alice", mode="tone_ptt", freq_hz=1000, level_dbfs=-20.0, duration_s=5.0)
        assert gpio.get_ptt() is True
        assert webrtc.is_tx_audio_permitted("alice") is False

        # Stop calibration -> acquire normal PTT -> WebRTC mic works normally again!
        cal.stop("alice")
        assert gpio.get_ptt() is False
        wd.acquire("alice")
        assert webrtc.is_tx_audio_permitted("alice") is True
    finally:
        cal.stop(force=True)
        wd.stop()
        audio.close()
        gpio.cleanup()


def test_calibration_validation_and_memory_mode_guard() -> None:
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock()
    wd = PttWatchdog(gpio, heartbeat_interval_ms=100, heartbeat_timeout_ms=1000)
    wd.start()
    cal = AudioCalibrationController(audio, wd)

    try:
        with pytest.raises(ValueError, match="freq_hz"):
            cal.start("alice", mode="tone_only", freq_hz=440)
        with pytest.raises(ValueError, match="level_dbfs"):
            cal.start("alice", mode="tone_only", level_dbfs=1.0)
        with pytest.raises(ValueError, match="level_dbfs"):
            cal.start("alice", mode="tone_only", level_dbfs=-45.0)
        with pytest.raises(ValueError, match="duration_s"):
            cal.start("alice", mode="tone_ptt", duration_s=60.0)
        with pytest.raises(PttDeniedError) as exc_info:
            cal.start("alice", mode="tone_ptt", is_vfo=False)
        assert exc_info.value.code == "MEMORY_MODE"
        assert gpio.get_ptt() is False
    finally:
        cal.stop(force=True)
        wd.stop()
        audio.close()
        gpio.cleanup()


def test_ws_calibration_failsafe_on_disconnect_and_emergency_stop(tmp_path: Path) -> None:
    settings = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        ptt_heartbeat_interval_ms=100,
        ptt_heartbeat_timeout_ms=600,
        ptt_lockout_cooldown_s=0.1,
    )
    app = create_app(settings, enable_poller=False, install_signals=False)

    with TestClient(app) as client:
        # 1. Start tone_ptt and disconnect WS abruptly -> BOTH calibration & PTT drop immediately
        with client.websocket_connect("/ws/control") as ws:
            init = ws.receive_json()
            assert init["type"] == "state.full"
            assert "calibration" in init["payload"]

            ws.send_json(
                {
                    "type": "calibration.start",
                    "payload": {
                        "mode": "tone_ptt",
                        "freq_hz": 1000,
                        "level_dbfs": -20.0,
                        "duration_s": 10,
                    },
                    "req_id": "cal1",
                }
            )
            ack = None
            for _ in range(10):
                msg = ws.receive_json()
                if msg.get("type") == "cmd.ack" and msg.get("req_id") == "cal1":
                    ack = msg
                    break
            assert ack is not None
            assert ack["payload"]["calibration"]["active"] is True
            assert app.state.hardware.gpio.get_ptt() is True
            assert app.state.calibration.is_active is True

        assert _wait_until(
            lambda: not app.state.calibration.is_active and not app.state.hardware.gpio.get_ptt()
        )

        # 2. Second client triggers NOT-AUS (ptt.emergency_stop) -> stops calibration & PTT
        with (
            client.websocket_connect("/ws/control") as ws1,
            client.websocket_connect("/ws/control") as ws2,
        ):
            ws1.receive_json()
            ws2.receive_json()
            ws1.send_json(
                {
                    "type": "calibration.start",
                    "payload": {"mode": "tone_ptt", "freq_hz": 1500, "level_dbfs": -15.0},
                    "req_id": "cal2",
                }
            )
            assert _wait_until(
                lambda: app.state.calibration.is_active and app.state.hardware.gpio.get_ptt()
            )

            ws2.send_json({"type": "ptt.emergency_stop", "req_id": "emg-cal"})
            assert _wait_until(
                lambda: not app.state.calibration.is_active and not app.state.hardware.gpio.get_ptt()
            )


# ---------------------------------------------------------------------------
# Persistent RX/TX Gain, Soft-Limiter, Profiles & WebSocket Sync Tests
# ---------------------------------------------------------------------------


def _sine_pcm(level_dbfs: float, *, freq_hz: float = 1000.0, samples: int = 960) -> bytes:
    amp = 32767.0 * (10.0 ** (level_dbfs / 20.0))
    t = np.arange(samples, dtype=np.float64) / 48000.0
    wave = np.round(np.clip(amp * np.sin(2.0 * math.pi * freq_hz * t), -32768.0, 32767.0))
    return wave.astype("<i2").tobytes()


def test_pcm_gain_scaling_and_soft_limiter_ceiling() -> None:
    base_pcm = _sine_pcm(-20.0)
    base_lvl = compute_audio_level(base_pcm)

    # +6 dB scaling
    plus6 = apply_pcm_gain(base_pcm, 6.0, soft_limiter=False)
    assert abs((compute_audio_level(plus6).peak_db - base_lvl.peak_db) - 6.0) < 0.3

    # -12 dB attenuation
    minus12 = apply_pcm_gain(base_pcm, -12.0, soft_limiter=False)
    assert abs((compute_audio_level(minus12).peak_db - base_lvl.peak_db) + 12.0) < 0.3

    # Below -3 dBFS: soft-limiter is strictly linear (identical to limiter=False)
    quiet = _sine_pcm(-10.0)
    assert apply_pcm_gain(quiet, 0.0, soft_limiter=True) == apply_pcm_gain(
        quiet, 0.0, soft_limiter=False
    )

    # Heavily overdriven signal (+12 dB on -3 dBFS):
    # - Without limiter: hard clips at ~0 dBFS (clipping=True)
    # - With soft-limiter: smoothly capped <= -1.0 dBFS (clipping=False)
    hot = _sine_pcm(-3.0)
    hard_clipped = apply_pcm_gain(hot, 12.0, soft_limiter=False)
    soft_limited = apply_pcm_gain(hot, 12.0, soft_limiter=True)

    lvl_hard = compute_audio_level(hard_clipped)
    lvl_soft = compute_audio_level(soft_limited)
    assert lvl_hard.clipping is True
    assert lvl_soft.clipping is False
    assert lvl_soft.peak_db <= -0.95
    assert lvl_soft.peak_db >= -1.4


def test_audio_settings_store_profiles_persistence_and_reset(tmp_path: Path) -> None:
    cfg_file = tmp_path / "audio_settings.json"
    store = AudioSettingsStore(cfg_file)
    store.load()

    # Factory defaults: voice active, limiter ON; digimodes limiter OFF
    initial = store.get_state()
    assert initial["active_profile"] == "voice"
    assert initial["rx_gain_db"] == 0.0
    assert initial["tx_gain_db"] == 0.0
    assert initial["tx_soft_limiter"] is True
    assert initial["profiles"]["digimodes"]["tx_soft_limiter"] is False

    # Update voice profile and switch to digimodes
    store.update_active(rx_gain_db=6.5, tx_gain_db=-7.5)
    store.select_profile("digimodes")
    store.update_active(rx_gain_db=-3.0, tx_gain_db=-12.0, tx_soft_limiter=False)
    assert cfg_file.exists()

    # Reload from disk into a fresh store instance (simulates server restart)
    reloaded = AudioSettingsStore(cfg_file)
    reloaded.load()
    st = reloaded.get_state()
    assert st["active_profile"] == "digimodes"
    assert st["rx_gain_db"] == -3.0
    assert st["tx_gain_db"] == -12.0
    assert st["tx_soft_limiter"] is False
    assert st["profiles"]["voice"]["rx_gain_db"] == 6.5
    assert st["profiles"]["voice"]["tx_gain_db"] == -7.5
    assert st["profiles"]["voice"]["tx_soft_limiter"] is True

    # Reset active profile (digimodes) -> 0 dB / limiter OFF, voice remains intact
    reset_st = reloaded.reset_active_profile()
    assert reset_st["rx_gain_db"] == 0.0
    assert reset_st["tx_gain_db"] == 0.0
    assert reset_st["tx_soft_limiter"] is False
    assert reset_st["profiles"]["voice"]["rx_gain_db"] == 6.5

    # Range validation rejects out-of-bounds gains
    with pytest.raises(ValidationError):
        reloaded.update_active(rx_gain_db=-30.0)
    with pytest.raises(ValidationError):
        reloaded.update_active(tx_gain_db=18.0)


def test_webrtc_applies_rx_tx_gain_and_limiter_in_realtime() -> None:
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock()
    wd = PttWatchdog(gpio, heartbeat_interval_ms=100, heartbeat_timeout_ms=2000)
    wd.start()
    store = AudioSettingsStore()
    webrtc = WebRtcAudioManager(audio, wd, gpio, audio_settings=store)

    try:
        # 1. RX gain updates live processed RX level (with DSP bypassed to isolate gain accuracy)
        webrtc._rx_running = True
        rx_in = _sine_pcm(-20.0)
        rx_raw_lvl = compute_audio_level(rx_in)

        store.update_active(rx_gain_db=6.0, dsp={"dsp_bypass": True})
        webrtc.on_rx_frame(rx_in, rx_raw_lvl)
        assert abs((webrtc.get_rx_level().peak_db - rx_raw_lvl.peak_db) - 6.0) < 0.3

        # 2. TX gain + soft-limiter active in voice profile
        wd.acquire("alice")
        hot_mic = _sine_pcm(-3.0)
        store.update_active(tx_gain_db=12.0, tx_soft_limiter=True)
        assert webrtc.process_tx_pcm(hot_mic, session_client_id="alice") is True
        assert audio.get_tx_level().clipping is False
        assert audio.get_tx_level().peak_db <= -0.95

        # 3. Switching to digimodes disables limiter (linear full-scale)
        store.select_profile("digimodes")
        store.update_active(tx_gain_db=12.0, tx_soft_limiter=False)
        assert webrtc.process_tx_pcm(hot_mic, session_client_id="alice") is True
        assert audio.get_tx_level().clipping is True
    finally:
        wd.stop()
        audio.close()
        gpio.cleanup()


def test_ws_audio_settings_sync_and_persistence_across_restart(tmp_path: Path) -> None:
    def _build_app():
        settings = Settings(
            mock_hardware=True,
            database_path=tmp_path / "channels.db",
        )
        return create_app(settings, enable_poller=False, install_signals=False)

    app1 = _build_app()
    with (
        TestClient(app1) as client, client.websocket_connect("/ws/control") as ws1,
        client.websocket_connect("/ws/control") as ws2,
    ):
        init1 = ws1.receive_json()
        ws2.receive_json()
        assert init1["payload"]["audio_settings"]["active_profile"] == "voice"

        # Client 1 updates RX/TX gain -> Client 2 receives audio.settings broadcast
        ws1.send_json(
            {
                "type": "audio.settings.update",
                "payload": {"rx_gain_db": 4.5, "tx_gain_db": -6.0, "tx_soft_limiter": True},
                "req_id": "g1",
            }
        )
        ack = None
        for _ in range(10):
            msg = ws1.receive_json()
            if msg.get("type") == "cmd.ack" and msg.get("req_id") == "g1":
                ack = msg
                break
        assert ack is not None
        assert ack["payload"]["audio_settings"]["rx_gain_db"] == 4.5
        assert ack["payload"]["audio_settings"]["tx_gain_db"] == -6.0

        bcast = None
        for _ in range(10):
            msg = ws2.receive_json()
            if msg.get("type") == "audio.settings":
                bcast = msg
                break
        assert bcast is not None
        assert bcast["payload"]["rx_gain_db"] == 4.5

        # Switch to digimodes profile
        ws1.send_json(
            {
                "type": "audio.profile.select",
                "payload": {"profile": "digimodes"},
                "req_id": "p1",
            }
        )
        ack_p = None
        for _ in range(10):
            msg = ws1.receive_json()
            if msg.get("type") == "cmd.ack" and msg.get("req_id") == "p1":
                ack_p = msg
                break
        assert ack_p is not None
        assert ack_p["payload"]["audio_settings"]["active_profile"] == "digimodes"
        assert ack_p["payload"]["audio_settings"]["tx_soft_limiter"] is False

        # REST endpoint reflects current state
        rest_cfg = client.get("/api/v1/audio/settings").json()
        assert rest_cfg["active_profile"] == "digimodes"
        assert rest_cfg["profiles"]["voice"]["rx_gain_db"] == 4.5

    # Simulate full server restart with new app instance on same data directory
    app2 = _build_app()
    with TestClient(app2) as client2, client2.websocket_connect("/ws/control") as ws_restarted:
        full = ws_restarted.receive_json()
        persisted = full["payload"]["audio_settings"]
        assert persisted["active_profile"] == "digimodes"
        assert persisted["profiles"]["voice"]["rx_gain_db"] == 4.5
        assert persisted["profiles"]["voice"]["tx_gain_db"] == -6.0
