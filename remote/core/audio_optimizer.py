"""Automatic 2-second pre-DSP RX audio analysis and rule-based DSP/Gain optimization.

Captures raw 48 kHz mono Int16 PCM frames right before the RX DSP chain, measures
real-world radio signal metrics (RMS/Peak, 10th/90th percentile noise floor & SNR,
narrowband tonal interference, spectral tilt/centroid), and proposes conservative,
speech-intelligibility-first RX DSP + RX Gain settings.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

# Conservative gain bounds for automatic level targeting (well within -24..+12 dB)
_AUTO_GAIN_MIN_DB = -12.0
_AUTO_GAIN_MAX_DB = 10.0
_TARGET_SPEECH_DBFS = -16.0
_MAX_POST_GAIN_PEAK_DBFS = -2.0


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _round_step(value: float, step: float) -> float:
    return round(value / step) * step


@dataclass(frozen=True)
class RxSignalMetrics:
    """Measured acoustic & spectral characteristics of a raw pre-DSP RX capture."""

    rms_dbfs: float
    peak_dbfs: float
    noise_floor_dbfs: float
    speech_peak_dbfs: float
    snr_db: float
    tone_detected: bool
    tone_freq_hz: float | None
    tone_prominence_db: float
    low_energy_ratio: float
    mid_energy_ratio: float
    high_energy_ratio: float
    spectral_centroid_hz: float
    duration_s: float
    frame_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rms_dbfs": round(self.rms_dbfs, 1),
            "peak_dbfs": round(self.peak_dbfs, 1),
            "noise_floor_dbfs": round(self.noise_floor_dbfs, 1),
            "speech_peak_dbfs": round(self.speech_peak_dbfs, 1),
            "snr_db": round(self.snr_db, 1),
            "tone_detected": self.tone_detected,
            "tone_freq_hz": round(self.tone_freq_hz, 1) if self.tone_freq_hz is not None else None,
            "tone_prominence_db": round(self.tone_prominence_db, 1),
            "low_energy_ratio": round(self.low_energy_ratio, 3),
            "mid_energy_ratio": round(self.mid_energy_ratio, 3),
            "high_energy_ratio": round(self.high_energy_ratio, 3),
            "spectral_centroid_hz": round(self.spectral_centroid_hz, 1),
            "duration_s": round(self.duration_s, 2),
            "frame_count": self.frame_count,
        }


def analyze_rx_audio(pcm_frames: list[bytes], sample_rate: int = 48000) -> RxSignalMetrics:
    """Analyze a sequence of raw 48 kHz mono Int16 PCM frames using pure NumPy."""
    if not pcm_frames:
        raise ValueError("Keine RX-Audio-Frames für die Analyse empfangen.")

    chunks: list[np.ndarray] = []
    frame_rms_db: list[float] = []
    for raw in pcm_frames:
        if len(raw) < 2:
            continue
        usable = (len(raw) // 2) * 2
        arr = np.frombuffer(raw[:usable], dtype="<i2").astype(np.float64) / 32768.0
        if arr.size == 0:
            continue
        chunks.append(arr)
        rms_f = float(np.sqrt(np.mean(arr * arr)))
        frame_rms_db.append(-96.0 if rms_f <= 1e-5 else max(-96.0, 20.0 * math.log10(rms_f)))

    if not chunks:
        raise ValueError("Keine gültigen PCM-Daten für die Analyse empfangen.")

    x = np.concatenate(chunks)
    total_samples = x.size
    duration_s = total_samples / float(sample_rate)

    rms = float(np.sqrt(np.mean(x * x)))
    peak = float(np.max(np.abs(x)))
    rms_dbfs = -96.0 if rms <= 1e-5 else max(-96.0, 20.0 * math.log10(rms))
    peak_dbfs = -96.0 if peak <= 1e-5 else max(-96.0, 20.0 * math.log10(peak))

    # 10th percentile (noise floor) vs 90th percentile (speech peaks) across 20 ms frames
    energies = np.asarray(frame_rms_db, dtype=np.float64)
    noise_floor_dbfs = float(np.percentile(energies, 10))
    speech_peak_dbfs = float(np.percentile(energies, 90))
    snr_db = max(0.0, speech_peak_dbfs - noise_floor_dbfs)

    # Averaged Welch-style FFT spectrum (2048-pt Hann, 50% overlap -> ~23.4 Hz bins @ 48 kHz)
    nfft = 2048
    hop = nfft // 2
    if total_samples < nfft:
        padded = np.zeros(nfft, dtype=np.float64)
        padded[:total_samples] = x
        segments = [padded]
    else:
        segments = [x[i : i + nfft] for i in range(0, total_samples - nfft + 1, hop)]

    win = np.hanning(nfft)
    win_norm = float(np.sum(win * win)) + 1e-12
    seg_psds: list[np.ndarray] = []
    psd = np.zeros(nfft // 2 + 1, dtype=np.float64)
    for seg in segments:
        spec = np.fft.rfft(seg * win)
        seg_p = (np.abs(spec) ** 2) / win_norm
        seg_psds.append(seg_p)
        psd += seg_p
    psd /= max(1, len(segments))
    psd_db = 10.0 * np.log10(psd + 1e-15)
    freqs = np.fft.rfftfreq(nfft, d=1.0 / sample_rate)

    # Narrowband tone detection in 300..3400 Hz (> 11.5 dB over local median AND persistent >=70%)
    tone_detected = False
    tone_freq_hz: float | None = None
    tone_prominence_db = 0.0

    band_idx = np.where((freqs >= 300.0) & (freqs <= 3400.0))[0]
    if band_idx.size >= 16 and rms_dbfs > -65.0:
        best_prom = 0.0
        best_bin = -1
        for k in band_idx:
            lo = max(1, int(k) - 10)
            hi = min(psd_db.size, int(k) + 11)
            # Exclude peak neighborhood (±2 bins) when estimating local spectral floor
            neighbors = np.concatenate(
                (psd_db[lo : max(lo, int(k) - 2)], psd_db[min(hi, int(k) + 3) : hi])
            )
            if neighbors.size < 4:
                continue
            local_med = float(np.median(neighbors))
            prom = float(psd_db[k]) - local_med
            if prom > best_prom:
                best_prom = prom
                best_bin = int(k)

        if best_bin >= 0:
            tone_prominence_db = max(0.0, best_prom)
            # Require strong prominence (>11.5 dB), meaningful absolute level, and temporal persistence
            if best_prom >= 11.5 and float(psd_db[best_bin]) > -55.0:
                k = best_bin
                lo = max(1, k - 10)
                hi = min(psd_db.size, k + 11)
                persistent_hits = 0
                for seg_p in seg_psds:
                    seg_db = 10.0 * np.log10(seg_p + 1e-15)
                    seg_nb = np.concatenate(
                        (seg_db[lo : max(lo, k - 2)], seg_db[min(hi, k + 3) : hi])
                    )
                    if seg_nb.size >= 4 and (float(seg_db[k]) - float(np.median(seg_nb))) >= 9.0:
                        persistent_hits += 1
                persistence = persistent_hits / max(1, len(seg_psds))
                if persistence >= 0.70:
                    # Parabolic interpolation around peak bin for accurate frequency readout
                    if 0 < k < psd_db.size - 1:
                        alpha_v = float(psd_db[k - 1])
                        beta_v = float(psd_db[k])
                        gamma_v = float(psd_db[k + 1])
                        denom = alpha_v - 2.0 * beta_v + gamma_v
                        delta = 0.5 * (alpha_v - gamma_v) / denom if abs(denom) > 1e-9 else 0.0
                        delta = _clamp(delta, -0.5, 0.5)
                        tone_freq_hz = float((k + delta) * (sample_rate / nfft))
                    else:
                        tone_freq_hz = float(freqs[k])
                    tone_detected = True

    # Spectral tilt & centroid across voice band (150..4500 Hz)
    voice_mask = (freqs >= 150.0) & (freqs <= 4500.0)
    low_mask = (freqs >= 150.0) & (freqs < 600.0)
    mid_mask = (freqs >= 1200.0) & (freqs <= 2800.0)
    high_mask = (freqs > 2800.0) & (freqs <= 4500.0)

    total_voice_pwr = float(np.sum(psd[voice_mask])) + 1e-15
    low_ratio = float(np.sum(psd[low_mask])) / total_voice_pwr
    mid_ratio = float(np.sum(psd[mid_mask])) / total_voice_pwr
    high_ratio = float(np.sum(psd[high_mask])) / total_voice_pwr
    centroid_hz = float(np.sum(freqs[voice_mask] * psd[voice_mask]) / total_voice_pwr)

    return RxSignalMetrics(
        rms_dbfs=rms_dbfs,
        peak_dbfs=peak_dbfs,
        noise_floor_dbfs=noise_floor_dbfs,
        speech_peak_dbfs=speech_peak_dbfs,
        snr_db=snr_db,
        tone_detected=tone_detected,
        tone_freq_hz=tone_freq_hz,
        tone_prominence_db=tone_prominence_db,
        low_energy_ratio=low_ratio,
        mid_energy_ratio=mid_ratio,
        high_energy_ratio=high_ratio,
        spectral_centroid_hz=centroid_hz,
        duration_s=duration_s,
        frame_count=len(chunks),
    )


def recommend_rx_settings(metrics: RxSignalMetrics) -> tuple[dict[str, Any], float, str]:
    """Compute conservative RX-DSP settings, RX-Gain, and German summary from signal metrics."""
    snr = metrics.snr_db
    is_muffled = metrics.low_energy_ratio > 0.45 and metrics.mid_energy_ratio < 0.28
    is_hissy = metrics.high_energy_ratio > 0.22 or metrics.spectral_centroid_hz > 2400.0

    # 1. SNR-driven Bandpass, NR, EQ & Soft Noise Gate
    if snr < 10.0:
        tier_label = "Starkes Rauschen"
        bp_low, bp_high = 350, 2400
        # 40..55 % NR (higher when SNR is closer to 0 dB)
        nr_raw = 55.0 - (snr / 10.0) * 15.0
        nr_strength = int(_clamp(_round_step(nr_raw, 5.0), 40.0, 55.0))
        eq_low = -2.0 if is_muffled else -1.0
        eq_mid = 4.0 if is_muffled else (2.0 if is_hissy else 3.0)
        eq_high = -4.0 if is_hissy else -2.5
        gate_on = True
        gate_thresh = _clamp(round(metrics.noise_floor_dbfs + 4.0), -65.0, -20.0)
        gate_atten = -14.0
    elif snr < 20.0:
        tier_label = "Mittleres Signal"
        bp_low, bp_high = 300, 2700
        # 20..35 % NR
        nr_raw = 35.0 - ((snr - 10.0) / 10.0) * 15.0
        nr_strength = int(_clamp(_round_step(nr_raw, 5.0), 20.0, 35.0))
        eq_low = -1.5 if is_muffled else 0.0
        eq_mid = 2.0 if is_muffled else 1.5
        eq_high = -2.0 if is_hissy else 0.0
        gate_on = True
        gate_thresh = _clamp(round(metrics.noise_floor_dbfs + 4.0), -65.0, -20.0)
        gate_atten = -12.0
    else:
        tier_label = "Sauberes Signal"
        bp_low, bp_high = 250, 3000
        nr_strength = 0 if snr >= 26.0 else 10
        eq_low = -1.0 if is_muffled else 0.0
        eq_mid = 1.0 if is_muffled else 0.0
        eq_high = -1.0 if is_hissy else 0.0
        gate_on = False
        gate_thresh = _clamp(round(metrics.noise_floor_dbfs + 4.0), -65.0, -20.0)
        gate_atten = -12.0

    # 2. Auto-Notch only when a clear narrowband interfering tone was detected
    autonotch_on = bool(metrics.tone_detected)

    # 3. Target RX-Gain into green zone (-20..-12 dBFS) without causing peak clipping
    ref_level = max(metrics.rms_dbfs, metrics.speech_peak_dbfs - 3.0)
    if ref_level <= -70.0:
        rx_gain_db = 0.0
    else:
        raw_gain = _TARGET_SPEECH_DBFS - ref_level
        max_safe_peak_gain = _MAX_POST_GAIN_PEAK_DBFS - metrics.peak_dbfs
        bounded_gain = min(raw_gain, max_safe_peak_gain)
        rx_gain_db = _round_step(_clamp(bounded_gain, _AUTO_GAIN_MIN_DB, _AUTO_GAIN_MAX_DB), 0.5)

    dsp_patch: dict[str, Any] = {
        "dsp_bypass": False,
        "rx_bandpass": True,
        "rx_bandpass_low_hz": bp_low,
        "rx_bandpass_high_hz": bp_high,
        "rx_autonotch": autonotch_on,
        "rx_nr_strength": nr_strength,
        "rx_eq_low_db": float(eq_low),
        "rx_eq_mid_db": float(eq_mid),
        "rx_eq_high_db": float(eq_high),
        "rx_agc": True,
        "rx_noise_gate": gate_on,
        "rx_gate_threshold_db": float(gate_thresh),
        "rx_gate_attenuation_db": float(gate_atten),
    }

    # Build concise, human-readable German summary
    parts = [f"Bandpass {bp_low}–{bp_high} Hz", f"NR {nr_strength} %"]
    if abs(eq_mid) >= 0.5:
        parts.append(f"Präsenz {eq_mid:+.1f} dB")
    if abs(eq_high) >= 0.5:
        parts.append(f"Höhen {eq_high:+.1f} dB")
    if autonotch_on:
        freq_txt = f" (~{round(metrics.tone_freq_hz)} Hz)" if metrics.tone_freq_hz else ""
        parts.append(f"Auto-Notch{freq_txt}")
    if gate_on:
        parts.append(f"Gate {gate_thresh:.0f} dBFS")
    if abs(rx_gain_db) >= 0.5:
        parts.append(f"RX-Gain {rx_gain_db:+.1f} dB")

    summary = f"{tier_label} (SNR ~{snr:.0f} dB) → " + ", ".join(parts)
    return dsp_patch, float(rx_gain_db), summary
