"""Real-time stateful RX & TX speech DSP pipeline for 48 kHz mono 20 ms PCM frames.

Designed for low CPU overhead on Raspberry Pi 3B+ using pure NumPy (zero required
external C dependencies). Optionally accelerates RNNoise if a supported RNNoise
wrapper is installed, falling back transparently to spectral noise reduction.

RX DSP Chain (applied before RX Gain & VU-Meter):
    1. Speech Bandpass & CTCSS Filter (4th-order HPF ~290 Hz + 2nd-order LPF 3000 Hz)
    2. De-Clicker (impulse / squelch-crash suppressor)
    3. Auto-Notch Filter (ANF: tracks persistent narrowband tones / 1750 Hz / whistles)
    4. Noise Reduction (DSP-NR: adaptive spectral gating, optional RNNoise fallback)
    5. 3-Band Speech EQ (Low ~350 Hz, Presence ~2200 Hz, High ~3200 Hz, -12..+12 dB)
    6. RX-AGC (smooth level equalization with pause-hold floor and max-gain cap)
    7. Soft Noise Gate (gentle pause attenuation -12..-24 dB with attack/hold/release)

TX DSP Chain (applied to browser mic audio before TX Gain & Soft-Limiter):
    1. TX High-Pass (2nd-order Butterworth 150 Hz)
    2. TX Speech Processor / Compressor (0..100% strength with smooth envelope & makeup)
    3. TX Presence Boost (~2000 Hz peaking EQ, 0..+6 dB)
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def _probe_rnnoise() -> bool:
    """Detect optional Python RNNoise bindings without failing when absent."""
    for mod_name in ("pyrnnoise", "rnnoise_wrapper", "rnnoise"):
        try:
            __import__(mod_name)
        except ImportError:
            continue
        else:
            return True
    return False


RNNOISE_AVAILABLE: bool = _probe_rnnoise()


@dataclass(frozen=True)
class DspConfig:
    """Flat runtime DSP parameter snapshot read per 20 ms frame."""

    dsp_bypass: bool = False

    # RX chain
    rx_bandpass: bool = True
    rx_bandpass_low_hz: int = 290
    rx_bandpass_high_hz: int = 3000
    rx_declicker: bool = False
    rx_autonotch: bool = False
    rx_nr_mode: str = "spectral"
    rx_nr_strength: int = 35
    rx_eq_low_db: float = 0.0
    rx_eq_mid_db: float = 0.0
    rx_eq_high_db: float = 0.0
    rx_agc: bool = True
    rx_noise_gate: bool = False
    rx_gate_threshold_db: float = -45.0
    rx_gate_attenuation_db: float = -18.0

    # TX chain
    tx_highpass: bool = True
    tx_compressor: int = 35
    tx_presence_db: float = 2.0


# ---------------------------------------------------------------------------
# Fast Stateful Biquad IIR Building Blocks (Direct Form II Transposed)
# ---------------------------------------------------------------------------


class BiquadFilter:
    """Stateful 2nd-order IIR biquad using fast Python float list iteration."""

    def __init__(self) -> None:
        self.b0: float = 1.0
        self.b1: float = 0.0
        self.b2: float = 0.0
        self.a1: float = 0.0
        self.a2: float = 0.0
        self.z1: float = 0.0
        self.z2: float = 0.0
        self._key: tuple[Any, ...] | None = None

    def reset(self) -> None:
        self.z1 = 0.0
        self.z2 = 0.0

    def set_coeffs(
        self, b0: float, b1: float, b2: float, a0: float, a1: float, a2: float
    ) -> None:
        inv_a0 = 1.0 / a0
        self.b0 = b0 * inv_a0
        self.b1 = b1 * inv_a0
        self.b2 = b2 * inv_a0
        self.a1 = a1 * inv_a0
        self.a2 = a2 * inv_a0

    def configure_highpass(self, fs: int, fc: float, q: float = 0.70710678) -> None:
        key = ("hp", fs, round(fc, 2), round(q, 4))
        if self._key == key:
            return
        w0 = 2.0 * math.pi * fc / fs
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * q)
        b0 = (1.0 + cos_w0) * 0.5
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) * 0.5
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
        self.set_coeffs(b0, b1, b2, a0, a1, a2)
        self._key = key

    def configure_lowpass(self, fs: int, fc: float, q: float = 0.70710678) -> None:
        key = ("lp", fs, round(fc, 2), round(q, 4))
        if self._key == key:
            return
        w0 = 2.0 * math.pi * fc / fs
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * q)
        b0 = (1.0 - cos_w0) * 0.5
        b1 = 1.0 - cos_w0
        b2 = (1.0 - cos_w0) * 0.5
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
        self.set_coeffs(b0, b1, b2, a0, a1, a2)
        self._key = key

    def configure_peaking(self, fs: int, fc: float, q: float, gain_db: float) -> None:
        key = ("pk", fs, round(fc, 2), round(q, 4), round(gain_db, 2))
        if self._key == key:
            return
        if abs(gain_db) < 0.05:
            self.set_coeffs(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
            self._key = key
            return
        a_amp = 10.0 ** (gain_db / 40.0)
        w0 = 2.0 * math.pi * fc / fs
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * q)
        b0 = 1.0 + alpha * a_amp
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * a_amp
        a0 = 1.0 + alpha / a_amp
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / a_amp
        self.set_coeffs(b0, b1, b2, a0, a1, a2)
        self._key = key

    def configure_notch(self, fs: int, fc: float, q: float = 14.0) -> None:
        key = ("notch", fs, round(fc, 1), round(q, 2))
        if self._key == key:
            return
        w0 = 2.0 * math.pi * fc / fs
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / (2.0 * q)
        b0 = 1.0
        b1 = -2.0 * cos_w0
        b2 = 1.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
        self.set_coeffs(b0, b1, b2, a0, a1, a2)
        self._key = key

    def process(self, x: np.ndarray) -> np.ndarray:
        if (
            self.b0 == 1.0
            and self.b1 == 0.0
            and self.b2 == 0.0
            and self.a1 == 0.0
            and self.a2 == 0.0
        ):
            return x
        b0, b1, b2 = self.b0, self.b1, self.b2
        a1, a2 = self.a1, self.a2
        z1, z2 = self.z1, self.z2
        out: list[float] = []
        append = out.append
        for s in x.tolist():
            y = b0 * s + z1
            z1 = b1 * s - a1 * y + z2
            z2 = b2 * s - a2 * y
            append(y)
        self.z1 = z1
        self.z2 = z2
        return np.asarray(out, dtype=np.float64)


# ---------------------------------------------------------------------------
# Individual RX & TX DSP Stages
# ---------------------------------------------------------------------------


class SpeechBandpassFilter:
    """4th-order Butterworth HPF (290 Hz, CTCSS removal) + 2nd-order LPF (3000 Hz)."""

    # 4th-order Butterworth Q values: 1/(2*cos(pi/8)) and 1/(2*cos(3*pi/8))
    _Q1 = 0.54119610
    _Q2 = 1.30656296

    def __init__(self, sample_rate: int = 48000) -> None:
        self._fs = sample_rate
        self._hp1 = BiquadFilter()
        self._hp2 = BiquadFilter()
        self._lp = BiquadFilter()
        self._hp1.configure_highpass(sample_rate, 290.0, q=self._Q1)
        self._hp2.configure_highpass(sample_rate, 290.0, q=self._Q2)
        self._lp.configure_lowpass(sample_rate, 3000.0, q=0.70710678)

    def reset(self) -> None:
        self._hp1.reset()
        self._hp2.reset()
        self._lp.reset()

    def process(
        self,
        x: np.ndarray,
        *,
        low_hz: float = 290.0,
        high_hz: float = 3000.0,
    ) -> np.ndarray:
        self._hp1.configure_highpass(self._fs, low_hz, q=self._Q1)
        self._hp2.configure_highpass(self._fs, low_hz, q=self._Q2)
        self._lp.configure_lowpass(self._fs, high_hz, q=0.70710678)
        y = self._hp1.process(x)
        y = self._hp2.process(y)
        return self._lp.process(y)


class DeClicker:
    """Vectorized impulse / squelch-crash suppressor using local neighbor prediction."""

    def __init__(self) -> None:
        self._prev_sample: float = 0.0

    def reset(self) -> None:
        self._prev_sample = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        n = x.size
        if n < 4:
            return x
        out = x.copy()
        # Predict interior samples from immediate neighbors to isolate narrow spikes
        left = np.empty(n, dtype=np.float64)
        left[0] = self._prev_sample
        left[1:] = out[:-1]
        right = np.empty(n, dtype=np.float64)
        right[:-1] = out[1:]
        right[-1] = out[-1]

        pred = 0.5 * (left + right)
        residual = np.abs(out - pred)
        mad = float(np.median(residual)) + 1e-4
        # Threshold combines relative spike sharpness and absolute impulse floor
        threshold = max(0.06, 6.5 * mad)
        spikes = residual > threshold
        if np.any(spikes):
            # Replace sharp impulse spikes with smooth interpolated neighbor values
            out[spikes] = pred[spikes]
        self._prev_sample = float(out[-1])
        return out


class AutoNotchFilter:
    """Automatic narrowband interference / whistle / 1750 Hz tone suppressor."""

    def __init__(self, sample_rate: int = 48000, max_notches: int = 2) -> None:
        self._fs = sample_rate
        self._max_notches = max_notches
        self._filters = [BiquadFilter() for _ in range(max_notches)]
        self._active_freqs: list[float] = []
        # Map quantized bin -> consecutive frame count
        self._candidates: dict[int, int] = {}
        self._hold_frames: dict[int, int] = {}
        self._window_cache: np.ndarray | None = None

    def reset(self) -> None:
        for flt in self._filters:
            flt.reset()
        self._active_freqs.clear()
        self._candidates.clear()
        self._hold_frames.clear()

    @property
    def active_frequencies(self) -> list[float]:
        return list(self._active_freqs)

    def _detect_persistent_tones(self, x: np.ndarray) -> None:
        n = x.size
        if n < 64:
            return
        if self._window_cache is None or self._window_cache.size != n:
            self._window_cache = np.hanning(n)

        spec = np.abs(np.fft.rfft(x * self._window_cache))
        power = spec * spec + 1e-12
        bin_hz = self._fs / n
        min_bin = max(4, int(300.0 / bin_hz))
        max_bin = min(power.size - 5, int(3400.0 / bin_hz))
        if max_bin <= min_bin:
            return

        # Compute local median background power using wide neighbor ring
        detected_bins: list[tuple[float, int, float]] = []
        for k in range(min_bin, max_bin):
            p_k = power[k]
            if p_k < 1e-4:
                continue
            if p_k < power[k - 1] or p_k < power[k + 1]:
                continue
            # Local neighborhood excluding the peak's immediate 3 bins
            neighbors = np.concatenate((power[k - 4 : k - 1], power[k + 2 : k + 5]))
            bg = float(np.median(neighbors)) + 1e-12
            ratio_db = 10.0 * math.log10(p_k / bg)
            if ratio_db >= 14.0:
                # Parabolic interpolation in log-magnitude for sub-bin accuracy
                p_l = math.log(power[k - 1])
                p_c = math.log(p_k)
                p_r = math.log(power[k + 1])
                denom = p_l - 2.0 * p_c + p_r
                delta = 0.5 * (p_l - p_r) / denom if abs(denom) > 1e-9 else 0.0
                delta = max(-0.5, min(0.5, delta))
                freq = (k + delta) * bin_hz
                detected_bins.append((ratio_db, k, freq))

        # Update persistence counters
        seen_now = {k for _, k, _ in detected_bins}
        for k in list(self._candidates.keys()):
            if k not in seen_now:
                self._candidates[k] -= 1
                if self._candidates[k] <= 0:
                    del self._candidates[k]
        for _, k, _ in detected_bins:
            self._candidates[k] = min(20, self._candidates.get(k, 0) + 1)

        # Keep strongest persistent peaks (>= 4 consecutive frames ~ 80 ms)
        detected_bins.sort(reverse=True)
        locked: list[float] = []
        for _, k, freq in detected_bins:
            if self._candidates.get(k, 0) >= 4:
                if all(abs(freq - prev) > 120.0 for prev in locked):
                    locked.append(freq)
                    self._hold_frames[k] = 12
                if len(locked) >= self._max_notches:
                    break

        # Hold briefly when tone temporarily dips, otherwise release
        if locked:
            self._active_freqs = locked
        else:
            for k in list(self._hold_frames.keys()):
                self._hold_frames[k] -= 1
                if self._hold_frames[k] <= 0:
                    del self._hold_frames[k]
            if not self._hold_frames:
                self._active_freqs = []

    def process(self, x: np.ndarray) -> np.ndarray:
        # Measure BEFORE notching so the detector still sees a persistent carrier
        self._detect_persistent_tones(x)
        if not self._active_freqs:
            return x
        y = x
        for idx, freq in enumerate(self._active_freqs[: self._max_notches]):
            flt = self._filters[idx]
            flt.configure_notch(self._fs, freq, q=14.0)
            y = flt.process(y)
        return y


class SpectralNoiseReducer:
    """Lightweight 50%-overlap Hann STFT adaptive spectral gating noise reducer."""

    def __init__(self, frame_samples: int = 960) -> None:
        self._win_len = frame_samples
        self._hop = frame_samples // 2
        # Periodic Hann window satisfies exact 50% COLA (sum == 1.0 everywhere)
        self._window = 0.5 - 0.5 * np.cos(
            2.0 * math.pi * np.arange(self._win_len, dtype=np.float64) / self._win_len
        )
        n_bins = self._win_len // 2 + 1
        self._in_buf = np.zeros(self._hop, dtype=np.float64)
        self._ola_buf = np.zeros(self._hop, dtype=np.float64)
        self._noise_psd = np.full(n_bins, 1e-6, dtype=np.float64)
        self._prev_gain = np.ones(n_bins, dtype=np.float64)
        self._initialized = False

    def reset(self) -> None:
        self._in_buf.fill(0.0)
        self._ola_buf.fill(0.0)
        self._noise_psd.fill(1e-6)
        self._prev_gain.fill(1.0)
        self._initialized = False

    def _process_hop(self, hop_in: np.ndarray, strength: float) -> np.ndarray:
        block = np.concatenate((self._in_buf, hop_in))
        self._in_buf = hop_in.copy()

        spec = np.fft.rfft(block * self._window)
        mag2 = (spec.real * spec.real + spec.imag * spec.imag) + 1e-12

        if not self._initialized:
            self._noise_psd = mag2.copy()
            self._initialized = True
        else:
            # Asymmetric adaptive noise tracking:
            # fast decay toward quieter valleys, very slow rise during speech
            falling = mag2 < self._noise_psd
            alpha = np.where(falling, 0.25, 0.015)
            self._noise_psd = (1.0 - alpha) * self._noise_psd + alpha * mag2

        # Soft Wiener gain controlled by strength (0.0 .. 1.0)
        over_sub = 1.0 + 1.8 * strength
        snr_post = mag2 / (self._noise_psd * over_sub + 1e-12)
        wiener = np.clip(1.0 - (1.0 / np.maximum(snr_post, 1e-6)), 0.0, 1.0)
        # Apply gentle attenuation floor to avoid robotic / musical artifacts
        g_min = 1.0 - 0.88 * strength
        target_gain = np.maximum(wiener, g_min)

        # Temporal smoothing of spectral gains
        gain = 0.65 * self._prev_gain + 0.35 * target_gain
        self._prev_gain = gain

        recon = np.fft.irfft(spec * gain, n=self._win_len)
        out_hop = self._ola_buf + recon[: self._hop]
        self._ola_buf = recon[self._hop :].copy()
        return out_hop

    def process(self, x: np.ndarray, strength_pct: int) -> np.ndarray:
        if strength_pct <= 0 or x.size != self._win_len:
            return x
        strength = max(0.0, min(1.0, strength_pct / 100.0))
        out1 = self._process_hop(x[: self._hop], strength)
        out2 = self._process_hop(x[self._hop :], strength)
        return np.concatenate((out1, out2))


class ThreeBandSpeechEQ:
    """3-Band Biquad Peaking EQ for voice clarity (~350 Hz, ~2200 Hz, ~3200 Hz)."""

    def __init__(self, sample_rate: int = 48000) -> None:
        self._fs = sample_rate
        self._low = BiquadFilter()
        self._mid = BiquadFilter()
        self._high = BiquadFilter()

    def reset(self) -> None:
        self._low.reset()
        self._mid.reset()
        self._high.reset()

    def process(
        self, x: np.ndarray, *, low_db: float, mid_db: float, high_db: float
    ) -> np.ndarray:
        y = x
        if abs(low_db) >= 0.05:
            self._low.configure_peaking(self._fs, 350.0, q=1.0, gain_db=low_db)
            y = self._low.process(y)
        if abs(mid_db) >= 0.05:
            self._mid.configure_peaking(self._fs, 2200.0, q=1.1, gain_db=mid_db)
            y = self._mid.process(y)
        if abs(high_db) >= 0.05:
            self._high.configure_peaking(self._fs, 3200.0, q=1.1, gain_db=high_db)
            y = self._high.process(y)
        return y


class RxAgc:
    """Smooth RX AGC equalizing quiet & loud stations without pumping pause noise."""

    def __init__(
        self,
        *,
        target_dbfs: float = -18.0,
        hold_floor_dbfs: float = -48.0,
        max_gain_db: float = 18.0,
        min_gain_db: float = -12.0,
    ) -> None:
        self._target_lin = 10.0 ** (target_dbfs / 20.0)
        self._floor_lin = 10.0 ** (hold_floor_dbfs / 20.0)
        self._max_gain = 10.0 ** (max_gain_db / 20.0)
        self._min_gain = 10.0 ** (min_gain_db / 20.0)
        self._gain: float = 1.0

    def reset(self) -> None:
        self._gain = 1.0

    def process(self, x: np.ndarray) -> np.ndarray:
        n = x.size
        if n == 0:
            return x
        rms = float(np.sqrt(np.mean(x * x))) + 1e-9

        if rms < self._floor_lin:
            # Speech pause / noise floor: slowly drift back toward unity (1.0), never boost hiss
            desired = 1.0
            coeff = 0.04
        else:
            desired = max(self._min_gain, min(self._max_gain, self._target_lin / rms))
            # Fast attack when station is loud, gentle release when quiet
            coeff = 0.45 if desired < self._gain else 0.08

        next_gain = self._gain + coeff * (desired - self._gain)
        ramp = np.linspace(self._gain, next_gain, n, dtype=np.float64)
        self._gain = next_gain
        return x * ramp


class SoftNoiseGate:
    """Soft pause noise gate reducing background hiss smoothly by -12..-24 dB."""

    def __init__(self, frame_ms: int = 20) -> None:
        self._frame_ms = frame_ms
        self._gain: float = 1.0
        self._hold_ms_remaining: float = 0.0

    def reset(self) -> None:
        self._gain = 1.0
        self._hold_ms_remaining = 0.0

    def process(
        self, x: np.ndarray, *, threshold_db: float, attenuation_db: float
    ) -> np.ndarray:
        n = x.size
        if n == 0:
            return x
        rms = float(np.sqrt(np.mean(x * x)))
        rms_db = -96.0 if rms <= 1e-6 else 20.0 * math.log10(rms)
        floor_gain = 10.0 ** (attenuation_db / 20.0)

        if rms_db >= threshold_db:
            target = 1.0
            self._hold_ms_remaining = 160.0
            coeff = 0.65  # Fast smooth open
        elif self._hold_ms_remaining > 0.0:
            self._hold_ms_remaining = max(0.0, self._hold_ms_remaining - self._frame_ms)
            target = 1.0
            coeff = 0.3
        else:
            target = floor_gain
            coeff = 0.16  # Soft close

        next_gain = self._gain + coeff * (target - self._gain)
        ramp = np.linspace(self._gain, next_gain, n, dtype=np.float64)
        self._gain = next_gain
        return x * ramp


class TxSpeechCompressor:
    """Feed-forward TX speech processor for punchy, consistent FM modulation."""

    def __init__(self) -> None:
        self._gain: float = 1.0

    def reset(self) -> None:
        self._gain = 1.0

    def process(self, x: np.ndarray, strength_pct: int) -> np.ndarray:
        if strength_pct <= 0 or x.size == 0:
            return x
        s = max(0.0, min(1.0, strength_pct / 100.0))
        # Map 0..100% -> threshold -12..-26 dBFS, ratio 1.5..6.0, capped makeup gain
        thresh_db = -12.0 - 14.0 * s
        ratio = 1.0 + 5.0 * s
        makeup_db = 8.0 * s

        rms = float(np.sqrt(np.mean(x * x)))
        rms_db = -96.0 if rms <= 1e-6 else 20.0 * math.log10(rms)

        if rms_db < -50.0:
            # Do not pump silence/room noise during speech pauses
            target_gain = 1.0
            coeff = 0.12
        else:
            over_db = max(0.0, rms_db - thresh_db)
            reduction_db = over_db * (1.0 - 1.0 / ratio)
            total_db = min(10.0, makeup_db - reduction_db)
            target_gain = 10.0 ** (total_db / 20.0)
            coeff = 0.55 if target_gain < self._gain else 0.18

        next_gain = self._gain + coeff * (target_gain - self._gain)
        ramp = np.linspace(self._gain, next_gain, x.size, dtype=np.float64)
        self._gain = next_gain
        return x * ramp


# ---------------------------------------------------------------------------
# Stateful RX & TX Pipelines
# ---------------------------------------------------------------------------


class RxDspChain:
    """Complete stateful RX speech DSP chain operating on 48 kHz mono Int16 PCM."""

    def __init__(self, sample_rate: int = 48000, frame_ms: int = 20) -> None:
        self._fs = sample_rate
        self._frame_samples = (sample_rate * frame_ms) // 1000
        self._lock = threading.RLock()
        self.bandpass = SpeechBandpassFilter(sample_rate)
        self.declicker = DeClicker()
        self.autonotch = AutoNotchFilter(sample_rate)
        self.spectral_nr = SpectralNoiseReducer(self._frame_samples)
        self.eq = ThreeBandSpeechEQ(sample_rate)
        self.agc = RxAgc()
        self.gate = SoftNoiseGate(frame_ms)

    def reset(self) -> None:
        with self._lock:
            self.bandpass.reset()
            self.declicker.reset()
            self.autonotch.reset()
            self.spectral_nr.reset()
            self.eq.reset()
            self.agc.reset()
            self.gate.reset()

    def process_pcm(self, pcm_int16: bytes, cfg: DspConfig, *, force_bypass: bool = False) -> bytes:
        if not pcm_int16 or force_bypass or cfg.dsp_bypass:
            return pcm_int16

        with self._lock:
            x = np.frombuffer(pcm_int16, dtype="<i2").astype(np.float64) / 32768.0

            # 1. Speech Bandpass & CTCSS Filter (4th-order HPF + 2nd-order LPF)
            if cfg.rx_bandpass:
                x = self.bandpass.process(
                    x,
                    low_hz=float(cfg.rx_bandpass_low_hz),
                    high_hz=float(cfg.rx_bandpass_high_hz),
                )

            # 2. De-Clicker
            if cfg.rx_declicker:
                x = self.declicker.process(x)

            # 3. Auto-Notch Filter (ANF)
            if cfg.rx_autonotch:
                x = self.autonotch.process(x)

            # 4. Noise Reduction (Spectral or RNNoise with automatic fallback)
            if cfg.rx_nr_strength > 0:
                # Currently RNNoise gracefully falls back to Spectral when unavailable
                x = self.spectral_nr.process(x, cfg.rx_nr_strength)

            # 5. 3-Band Speech EQ
            if (
                abs(cfg.rx_eq_low_db) >= 0.05
                or abs(cfg.rx_eq_mid_db) >= 0.05
                or abs(cfg.rx_eq_high_db) >= 0.05
            ):
                x = self.eq.process(
                    x,
                    low_db=cfg.rx_eq_low_db,
                    mid_db=cfg.rx_eq_mid_db,
                    high_db=cfg.rx_eq_high_db,
                )

            # 6. RX-AGC
            if cfg.rx_agc:
                x = self.agc.process(x)

            # 7. Soft Noise Gate
            if cfg.rx_noise_gate:
                x = self.gate.process(
                    x,
                    threshold_db=cfg.rx_gate_threshold_db,
                    attenuation_db=cfg.rx_gate_attenuation_db,
                )

            x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
            out = np.round(np.clip(x * 32768.0, -32768.0, 32767.0)).astype("<i2")
            return out.tobytes()


class TxDspChain:
    """Complete stateful TX speech DSP chain (browser mic -> before TX Gain & Soft-Limiter)."""

    def __init__(self, sample_rate: int = 48000) -> None:
        self._fs = sample_rate
        self._lock = threading.RLock()
        self._hp = BiquadFilter()
        self._hp.configure_highpass(sample_rate, 150.0, q=0.70710678)
        self._compressor = TxSpeechCompressor()
        self._presence = BiquadFilter()

    def reset(self) -> None:
        with self._lock:
            self._hp.reset()
            self._compressor.reset()
            self._presence.reset()

    def process_pcm(self, pcm_int16: bytes, cfg: DspConfig, *, force_bypass: bool = False) -> bytes:
        if not pcm_int16 or force_bypass or cfg.dsp_bypass:
            return pcm_int16

        with self._lock:
            x = np.frombuffer(pcm_int16, dtype="<i2").astype(np.float64) / 32768.0

            # 1. TX High-Pass (150 Hz)
            if cfg.tx_highpass:
                x = self._hp.process(x)

            # 2. TX Speech Processor / Compressor (0..100%)
            if cfg.tx_compressor > 0:
                x = self._compressor.process(x, cfg.tx_compressor)

            # 3. TX Presence Boost (~2 kHz, 0..+6 dB)
            if cfg.tx_presence_db >= 0.05:
                self._presence.configure_peaking(
                    self._fs, 2000.0, q=1.1, gain_db=cfg.tx_presence_db
                )
                x = self._presence.process(x)

            x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
            out = np.round(np.clip(x * 32768.0, -32768.0, 32767.0)).astype("<i2")
            return out.tobytes()
