"""Unit & integration tests for RX/TX DSP chain, A/B bypass, Digimodes bypass, and persistence."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from remote.config import Settings
from remote.core.audio_dsp import (
    RNNOISE_AVAILABLE,
    DeClicker,
    DspConfig,
    RxDspChain,
    TxDspChain,
)
from remote.core.audio_webrtc import WebRtcAudioManager
from remote.core.watchdog import PttWatchdog
from remote.hal.audio_mock import AudioMock
from remote.hal.gpio_mock import GpioMock
from remote.hal.interfaces import compute_audio_level
from remote.main import create_app
from remote.storage.audio_settings import AudioSettingsStore

FS = 48000
FRAME_SAMPLES = 960


def _sine_frames(
    freq_hz: float,
    level_dbfs: float,
    num_frames: int,
    *,
    sample_rate: int = FS,
) -> list[bytes]:
    amp = 32767.0 * (10.0 ** (level_dbfs / 20.0))
    total = num_frames * FRAME_SAMPLES
    t = np.arange(total, dtype=np.float64) / sample_rate
    wave = np.round(np.clip(amp * np.sin(2.0 * math.pi * freq_hz * t), -32768.0, 32767.0)).astype(
        "<i2"
    )
    return [
        wave[i * FRAME_SAMPLES : (i + 1) * FRAME_SAMPLES].tobytes() for i in range(num_frames)
    ]


def _noise_frames(level_dbfs: float, num_frames: int, *, seed: int = 42) -> list[bytes]:
    rng = np.random.default_rng(seed)
    rms_target = 32767.0 * (10.0 ** (level_dbfs / 20.0))
    frames: list[bytes] = []
    for _ in range(num_frames):
        raw = rng.normal(0.0, rms_target, size=FRAME_SAMPLES)
        frames.append(np.round(np.clip(raw, -32768.0, 32767.0)).astype("<i2").tobytes())
    return frames


def _flat_rx_cfg(**overrides) -> DspConfig:
    base = {
        "dsp_bypass": False,
        "rx_bandpass": False,
        "rx_declicker": False,
        "rx_autonotch": False,
        "rx_nr_strength": 0,
        "rx_eq_low_db": 0.0,
        "rx_eq_mid_db": 0.0,
        "rx_eq_high_db": 0.0,
        "rx_agc": False,
        "rx_noise_gate": False,
        "tx_highpass": False,
        "tx_compressor": 0,
        "tx_presence_db": 0.0,
    }
    base.update(overrides)
    return DspConfig(**base)


def test_rx_bandpass_suppresses_100hz_ctcss_and_passes_1000hz_voice() -> None:
    cfg = _flat_rx_cfg(rx_bandpass=True)

    # 100 Hz CTCSS subtone must be strongly attenuated by 4th-order ~290 Hz HPF
    rx_ctcss = RxDspChain()
    in_ctcss = _sine_frames(100.0, -12.0, 15)
    out_ctcss = [rx_ctcss.process_pcm(f, cfg) for f in in_ctcss]
    in_db = compute_audio_level(in_ctcss[-1]).rms_db
    out_db = compute_audio_level(out_ctcss[-1]).rms_db
    assert (in_db - out_db) > 25.0

    # 1000 Hz speech center frequency must pass virtually unattenuated
    rx_voice = RxDspChain()
    in_voice = _sine_frames(1000.0, -12.0, 15)
    out_voice = [rx_voice.process_pcm(f, cfg) for f in in_voice]
    in_v_db = compute_audio_level(in_voice[-1]).rms_db
    out_v_db = compute_audio_level(out_voice[-1]).rms_db
    assert abs(out_v_db - in_v_db) < 1.5

    # 5500 Hz high-frequency hiss attenuated by 3000 Hz LPF
    rx_hi = RxDspChain()
    in_hi = _sine_frames(5500.0, -12.0, 15)
    out_hi = [rx_hi.process_pcm(f, cfg) for f in in_hi]
    assert compute_audio_level(in_hi[-1]).rms_db - compute_audio_level(out_hi[-1]).rms_db > 8.0


def test_rx_declicker_suppresses_hard_impulse_spike() -> None:
    declicker = DeClicker()
    t = np.arange(FRAME_SAMPLES, dtype=np.float64) / FS
    clean = 0.1 * np.sin(2.0 * math.pi * 1000.0 * t)
    dirty = clean.copy()
    dirty[400] = 0.98  # Sharp squelch/ignition click

    cleaned = declicker.process(dirty)
    assert np.all(np.isfinite(cleaned))
    # Impulse peak should be suppressed back near the underlying 0.1 sine wave
    assert abs(cleaned[400]) < 0.25


def test_rx_autonotch_locks_and_attenuates_persistent_1750hz_tone() -> None:
    rx = RxDspChain()
    cfg = _flat_rx_cfg(rx_autonotch=True)
    frames = _sine_frames(1750.0, -10.0, 18)
    in_db = compute_audio_level(frames[-1]).rms_db

    outputs = [rx.process_pcm(f, cfg) for f in frames]
    out_db = compute_audio_level(outputs[-1]).rms_db

    assert rx.autonotch.active_frequencies
    assert abs(rx.autonotch.active_frequencies[0] - 1750.0) < 30.0
    assert (in_db - out_db) > 15.0


def test_rx_spectral_nr_reduces_stationary_noise_and_rnnoise_fallback_is_safe() -> None:
    rx = RxDspChain()
    cfg = _flat_rx_cfg(rx_nr_mode="spectral", rx_nr_strength=85)
    noise = _noise_frames(-24.0, 25)
    in_db = compute_audio_level(noise[-1]).rms_db

    outs = [rx.process_pcm(f, cfg) for f in noise]
    out_db = compute_audio_level(outs[-1]).rms_db
    assert (in_db - out_db) > 6.0

    # Selecting `rnnoise` must never crash even if RNNoise library is not installed
    rx_rn = RxDspChain()
    cfg_rn = _flat_rx_cfg(rx_nr_mode="rnnoise", rx_nr_strength=60)
    out_rn = rx_rn.process_pcm(noise[0], cfg_rn)
    assert len(out_rn) == len(noise[0])
    assert isinstance(RNNOISE_AVAILABLE, bool)


def test_rx_3band_eq_boosts_presence_and_cuts_lows() -> None:
    # +9 dB presence boost at ~2200 Hz
    rx_mid = RxDspChain()
    cfg_mid = _flat_rx_cfg(rx_eq_mid_db=9.0)
    frames_2k2 = _sine_frames(2200.0, -20.0, 10)
    outs_2k2 = [rx_mid.process_pcm(f, cfg_mid) for f in frames_2k2]
    assert compute_audio_level(outs_2k2[-1]).rms_db - compute_audio_level(frames_2k2[-1]).rms_db > 6.5

    # -9 dB cut at ~350 Hz
    rx_low = RxDspChain()
    cfg_low = _flat_rx_cfg(rx_eq_low_db=-9.0)
    frames_350 = _sine_frames(350.0, -20.0, 12)
    outs_350 = [rx_low.process_pcm(f, cfg_low) for f in frames_350]
    assert compute_audio_level(frames_350[-1]).rms_db - compute_audio_level(outs_350[-1]).rms_db > 6.0


def test_rx_agc_equalizes_levels_without_pumping_pause_noise() -> None:
    cfg = _flat_rx_cfg(rx_agc=True)

    # Quiet -36 dBFS station should be boosted cleanly toward -18 dBFS
    rx_q = RxDspChain()
    quiet_frames = _sine_frames(1000.0, -36.0, 25)
    out_q = [rx_q.process_pcm(f, cfg) for f in quiet_frames]
    assert compute_audio_level(out_q[-1]).rms_db > compute_audio_level(quiet_frames[-1]).rms_db + 8.0

    # Loud -4 dBFS station should be reduced without clipping
    rx_l = RxDspChain()
    loud_frames = _sine_frames(1000.0, -4.0, 15)
    out_l = [rx_l.process_pcm(f, cfg) for f in loud_frames]
    lvl_l = compute_audio_level(out_l[-1])
    assert lvl_l.clipping is False
    assert lvl_l.rms_db < compute_audio_level(loud_frames[-1]).rms_db - 4.0

    # Very quiet -60 dBFS pause noise must NOT be boosted above input
    rx_p = RxDspChain()
    pause_frames = _noise_frames(-60.0, 20)
    out_p = [rx_p.process_pcm(f, cfg) for f in pause_frames]
    assert compute_audio_level(out_p[-1]).rms_db <= compute_audio_level(pause_frames[-1]).rms_db + 1.0


def test_rx_soft_noise_gate_attenuates_pauses_and_passes_speech() -> None:
    rx = RxDspChain()
    cfg = _flat_rx_cfg(
        rx_noise_gate=True,
        rx_gate_threshold_db=-45.0,
        rx_gate_attenuation_db=-18.0,
    )
    # Pause noise below threshold (-55 dBFS) -> softly attenuated after hold expires
    pause = _noise_frames(-55.0, 30)
    out_pause = [rx.process_pcm(f, cfg) for f in pause]
    assert compute_audio_level(pause[-1]).rms_db - compute_audio_level(out_pause[-1]).rms_db > 10.0

    # Active speech above threshold (-18 dBFS) -> opens quickly to ~0 dB unity
    speech = _sine_frames(1000.0, -18.0, 10)
    out_speech = [rx.process_pcm(f, cfg) for f in speech]
    assert abs(compute_audio_level(out_speech[-1]).rms_db - compute_audio_level(speech[-1]).rms_db) < 1.5


def test_tx_dsp_highpass_compressor_and_presence_boost() -> None:
    # 1. TX 150 Hz HPF suppresses 50 Hz mains hum
    tx_hp = TxDspChain()
    cfg_hp = _flat_rx_cfg(tx_highpass=True)
    hum = _sine_frames(50.0, -15.0, 15)
    out_hum = [tx_hp.process_pcm(f, cfg_hp) for f in hum]
    assert compute_audio_level(hum[-1]).rms_db - compute_audio_level(out_hum[-1]).rms_db > 12.0

    # 2. TX Compressor boosts quiet speech cleanly without clipping
    tx_comp = TxDspChain()
    cfg_comp = _flat_rx_cfg(tx_compressor=80)
    quiet_mic = _sine_frames(1000.0, -28.0, 20)
    out_comp = [tx_comp.process_pcm(f, cfg_comp) for f in quiet_mic]
    lvl_comp = compute_audio_level(out_comp[-1])
    assert lvl_comp.clipping is False
    assert lvl_comp.rms_db > compute_audio_level(quiet_mic[-1]).rms_db + 3.0

    # 3. TX Presence (+6 dB at ~2 kHz)
    tx_pres = TxDspChain()
    cfg_pres = _flat_rx_cfg(tx_presence_db=6.0)
    tone_2k = _sine_frames(2000.0, -20.0, 10)
    out_2k = [tx_pres.process_pcm(f, cfg_pres) for f in tone_2k]
    assert compute_audio_level(out_2k[-1]).rms_db - compute_audio_level(tone_2k[-1]).rms_db > 4.0


def test_ab_bypass_and_digimodes_auto_bypass_are_bit_exact() -> None:
    rx = RxDspChain()
    tx = TxDspChain()
    frame = _sine_frames(100.0, -12.0, 1)[0]

    # Global A/B bypass returns exact input bytes
    bypass_cfg = DspConfig(dsp_bypass=True, rx_bandpass=True, rx_agc=True, tx_highpass=True)
    assert rx.process_pcm(frame, bypass_cfg) == frame
    assert tx.process_pcm(frame, bypass_cfg) == frame

    # Digimodes profile enforces automatic DSP bypass in WebRtcAudioManager
    gpio = GpioMock()
    gpio.setup()
    audio = AudioMock()
    wd = PttWatchdog(gpio, heartbeat_interval_ms=100, heartbeat_timeout_ms=2000)
    wd.start()
    store = AudioSettingsStore()
    store.select_profile("digimodes")
    # Even if someone tries to turn dsp_bypass off inside digimodes, runtime forces bypass!
    store.update_active(dsp={"dsp_bypass": False, "rx_bandpass": True, "tx_highpass": True})
    webrtc = WebRtcAudioManager(audio, wd, gpio, audio_settings=store)
    try:
        wd.acquire("alice")
        assert webrtc.process_tx_pcm(frame, session_client_id="alice") is True
        assert audio.last_tx_frame == frame
    finally:
        wd.stop()
        audio.close()
        gpio.cleanup()


def test_backwards_compatible_loading_of_pre_dsp_audio_settings_json(tmp_path: Path) -> None:
    legacy_path = tmp_path / "audio_settings.json"
    legacy_data = {
        "active_profile": "voice",
        "profiles": {
            "voice": {"rx_gain_db": 3.5, "tx_gain_db": -5.0, "tx_soft_limiter": True},
            "digimodes": {"rx_gain_db": -2.0, "tx_gain_db": -10.0, "tx_soft_limiter": False},
        },
    }
    legacy_path.write_text(json.dumps(legacy_data), encoding="utf-8")

    store = AudioSettingsStore(legacy_path)
    store.load()
    st = store.get_state()

    # Legacy gain values preserved verbatim
    assert st["active_profile"] == "voice"
    assert st["rx_gain_db"] == 3.5
    assert st["tx_gain_db"] == -5.0
    assert st["profiles"]["digimodes"]["tx_gain_db"] == -10.0

    # DSP defaults cleanly populated for both profiles
    assert st["dsp"]["rx_bandpass"] is True
    assert st["dsp"]["rx_nr_strength"] == 35
    assert st["dsp"]["tx_highpass"] is True
    assert st["effective_dsp_bypass"] is False
    assert st["profiles"]["digimodes"]["dsp"]["dsp_bypass"] is True


def test_ws_dsp_settings_update_ab_bypass_and_persistence(tmp_path: Path) -> None:
    def _make_app():
        settings = Settings(mock_hardware=True, database_path=tmp_path / "channels.db")
        return create_app(settings, enable_poller=False, install_signals=False)

    app1 = _make_app()
    with TestClient(app1) as client, client.websocket_connect("/ws/control") as ws:
        full = ws.receive_json()
        audio_cfg = full["payload"]["audio_settings"]
        assert "dsp" in audio_cfg
        assert "rnnoise_available" in audio_cfg
        assert audio_cfg["effective_dsp_bypass"] is False

        ws.send_json(
            {
                "type": "audio.settings.update",
                "payload": {
                    "dsp": {
                        "dsp_bypass": True,
                        "rx_autonotch": True,
                        "rx_eq_mid_db": 4.5,
                        "tx_compressor": 65,
                    }
                },
                "req_id": "dsp1",
            }
        )
        ack = None
        for _ in range(10):
            msg = ws.receive_json()
            if msg.get("type") == "cmd.ack" and msg.get("req_id") == "dsp1":
                ack = msg
                break
        assert ack is not None
        updated = ack["payload"]["audio_settings"]
        assert updated["effective_dsp_bypass"] is True
        assert updated["dsp"]["rx_autonotch"] is True
        assert updated["dsp"]["rx_eq_mid_db"] == 4.5
        assert updated["dsp"]["tx_compressor"] == 65

        # REST GET /api/v1/audio/settings reflects DSP fields too
        rest_data = client.get("/api/v1/audio/settings").json()
        assert rest_data["dsp"]["tx_compressor"] == 65

    # Restart app and confirm DSP parameters persisted cleanly
    app2 = _make_app()
    with TestClient(app2) as client2, client2.websocket_connect("/ws/control") as ws2:
        full2 = ws2.receive_json()
        persisted = full2["payload"]["audio_settings"]
        assert persisted["dsp"]["dsp_bypass"] is True
        assert persisted["dsp"]["rx_autonotch"] is True
        assert persisted["dsp"]["rx_eq_mid_db"] == 4.5
        assert persisted["dsp"]["tx_compressor"] == 65
