"""Unit & integration tests for RX DSP Auto-Optimize (2 s pre-DSP analysis)."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from remote.config import Settings
from remote.core.audio_optimizer import analyze_rx_audio, recommend_rx_settings
from remote.main import create_app


def _make_speech_frames(
    *,
    duration_s: float = 2.0,
    sample_rate: int = 48000,
    frame_ms: int = 20,
    speech_amp: float = 0.20,
    noise_amp: float = 0.001,
    tone_hz: float | None = None,
    tone_amp: float = 0.0,
    seed: int = 42,
) -> list[bytes]:
    """Synthesize realistic bursty speech-like syllables with pauses, optional noise & tone."""
    rng = np.random.default_rng(seed=seed)
    n_total = int(duration_s * sample_rate)
    t = np.arange(n_total, dtype=np.float64) / sample_rate

    # Syllabic amplitude envelope (~3 Hz speech cadence with clear pauses between words)
    env = np.where((np.sin(2.0 * math.pi * 1.5 * t) > -0.15), 1.0, 0.0)
    # Smooth syllable edges slightly
    syllable = 0.5 * (1.0 + np.sin(2.0 * math.pi * 4.0 * t)) * env

    # Multi-formant speech-like harmonic stack (380 Hz, 850 Hz, 1650 Hz, 2350 Hz)
    voice = (
        0.45 * np.sin(2.0 * math.pi * 380.0 * t)
        + 0.30 * np.sin(2.0 * math.pi * 850.0 * t)
        + 0.18 * np.sin(2.0 * math.pi * 1650.0 * t)
        + 0.10 * np.sin(2.0 * math.pi * 2350.0 * t)
    )
    x = speech_amp * syllable * voice
    if noise_amp > 0.0:
        x = x + rng.normal(0.0, noise_amp, size=n_total)
    if tone_hz is not None and tone_amp > 0.0:
        x = x + tone_amp * np.sin(2.0 * math.pi * tone_hz * t)

    pcm = np.round(np.clip(x * 32767.0, -32768.0, 32767.0)).astype("<i2")
    frame_samples = (sample_rate * frame_ms) // 1000
    return [
        pcm[i : i + frame_samples].tobytes()
        for i in range(0, n_total - frame_samples + 1, frame_samples)
    ]


def test_auto_optimize_clean_speech_uses_wide_bandpass_and_gentle_nr() -> None:
    frames = _make_speech_frames(speech_amp=0.18, noise_amp=0.001, seed=101)
    metrics = analyze_rx_audio(frames)
    dsp_patch, rx_gain_db, summary = recommend_rx_settings(metrics)

    assert metrics.snr_db >= 20.0
    assert metrics.tone_detected is False
    assert dsp_patch["dsp_bypass"] is False
    assert dsp_patch["rx_bandpass"] is True
    assert dsp_patch["rx_bandpass_low_hz"] == 250
    assert dsp_patch["rx_bandpass_high_hz"] == 3000
    assert 0 <= dsp_patch["rx_nr_strength"] <= 15
    assert dsp_patch["rx_autonotch"] is False
    assert dsp_patch["rx_noise_gate"] is False
    assert dsp_patch["rx_agc"] is True
    assert -12.0 <= rx_gain_db <= 10.0
    assert "Sauberes Signal" in summary
    assert "250–3000 Hz" in summary


def test_auto_optimize_noisy_signal_tightens_bandpass_boosts_nr_and_sets_gate() -> None:
    # Heavy wideband noise floor (~ -24 dBFS) with weak speech bursts -> SNR < 10 dB
    frames = _make_speech_frames(speech_amp=0.11, noise_amp=0.065, seed=202)
    metrics = analyze_rx_audio(frames)
    dsp_patch, rx_gain_db, summary = recommend_rx_settings(metrics)

    assert metrics.snr_db < 10.0
    assert dsp_patch["dsp_bypass"] is False
    assert dsp_patch["rx_bandpass"] is True
    assert dsp_patch["rx_bandpass_low_hz"] == 350
    assert dsp_patch["rx_bandpass_high_hz"] == 2400
    assert 40 <= dsp_patch["rx_nr_strength"] <= 55
    assert dsp_patch["rx_eq_high_db"] <= -2.0
    assert dsp_patch["rx_eq_mid_db"] >= 2.0
    assert dsp_patch["rx_noise_gate"] is True
    assert metrics.noise_floor_dbfs + 2.0 <= dsp_patch["rx_gate_threshold_db"] <= metrics.noise_floor_dbfs + 6.0
    assert -15.0 <= dsp_patch["rx_gate_attenuation_db"] <= -12.0
    assert dsp_patch["rx_agc"] is True
    assert -12.0 <= rx_gain_db <= 10.0
    assert "Starkes Rauschen" in summary
    assert "350–2400 Hz" in summary


def test_auto_optimize_detects_1khz_interfering_tone_and_enables_autonotch() -> None:
    frames = _make_speech_frames(
        speech_amp=0.14,
        noise_amp=0.015,
        tone_hz=1000.0,
        tone_amp=0.12,
        seed=303,
    )
    metrics = analyze_rx_audio(frames)
    dsp_patch, _rx_gain_db, summary = recommend_rx_settings(metrics)

    assert metrics.tone_detected is True
    assert metrics.tone_freq_hz is not None
    assert 960.0 <= metrics.tone_freq_hz <= 1040.0
    assert dsp_patch["rx_autonotch"] is True
    assert "Auto-Notch" in summary


def test_rest_auto_optimize_endpoint_and_digimodes_guard(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # Turn on mock COS so the mock AudioHAL produces a 1 kHz tone + noise
        assert client.post("/api/v1/mock/cos", json={"active": True}).status_code == 200

        # Run auto-optimize on /api/audio/auto-optimize with fast 0.4 s capture
        resp = client.post("/api/audio/auto-optimize", json={"duration_s": 0.4})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["metrics"]["frame_count"] >= 10
        assert data["metrics"]["tone_detected"] is True
        assert data["applied"]["dsp"]["rx_autonotch"] is True
        assert data["applied"]["dsp"]["dsp_bypass"] is False
        assert data["audio_settings"]["dsp"]["rx_autonotch"] is True
        assert isinstance(data["summary"], str) and len(data["summary"]) > 10

        # Switch active profile to `digimodes` -> auto-optimize must be cleanly rejected (409)
        app.state.audio_settings.select_profile("digimodes")
        blocked_compat = client.post("/api/audio/auto-optimize", json={"duration_s": 0.4})
        assert blocked_compat.status_code == 409
        assert "Digimodes" in blocked_compat.json()["detail"]

        blocked_v1 = client.post("/api/v1/audio/auto-optimize", json={"duration_s": 0.4})
        assert blocked_v1.status_code == 409
        assert "Digimodes" in blocked_v1.json()["detail"]
