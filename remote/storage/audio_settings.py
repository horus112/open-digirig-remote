"""Persistent RX/TX audio gain, soft-limiter, DSP chain, and profile storage (atomic JSON)."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from remote.core.audio_dsp import RNNOISE_AVAILABLE, DspConfig

logger = logging.getLogger(__name__)

ProfileName = Literal["voice", "digimodes"]
NrMode = Literal["spectral", "rnnoise"]

RX_GAIN_MIN_DB = -24.0
RX_GAIN_MAX_DB = 12.0
TX_GAIN_MIN_DB = -30.0
TX_GAIN_MAX_DB = 12.0


class AudioDspSettings(BaseModel):
    """Per-profile RX & TX speech DSP parameters."""

    dsp_bypass: bool = False

    # RX DSP chain
    rx_bandpass: bool = True
    rx_bandpass_low_hz: int = Field(default=290, ge=150, le=600)
    rx_bandpass_high_hz: int = Field(default=3000, ge=1800, le=4500)
    rx_declicker: bool = False
    rx_autonotch: bool = False
    rx_nr_mode: NrMode = "spectral"
    rx_nr_strength: int = Field(default=35, ge=0, le=100)
    rx_eq_low_db: float = Field(default=0.0, ge=-12.0, le=12.0)
    rx_eq_mid_db: float = Field(default=0.0, ge=-12.0, le=12.0)
    rx_eq_high_db: float = Field(default=0.0, ge=-12.0, le=12.0)
    rx_agc: bool = True
    rx_noise_gate: bool = False
    rx_gate_threshold_db: float = Field(default=-45.0, ge=-65.0, le=-20.0)
    rx_gate_attenuation_db: float = Field(default=-18.0, ge=-24.0, le=-12.0)

    # TX DSP chain (browser mic only, before TX Gain & Soft-Limiter)
    tx_highpass: bool = True
    tx_compressor: int = Field(default=35, ge=0, le=100)
    tx_presence_db: float = Field(default=2.0, ge=0.0, le=6.0)

    def to_runtime_config(self) -> DspConfig:
        return DspConfig(
            dsp_bypass=self.dsp_bypass,
            rx_bandpass=self.rx_bandpass,
            rx_bandpass_low_hz=self.rx_bandpass_low_hz,
            rx_bandpass_high_hz=self.rx_bandpass_high_hz,
            rx_declicker=self.rx_declicker,
            rx_autonotch=self.rx_autonotch,
            rx_nr_mode=self.rx_nr_mode,
            rx_nr_strength=self.rx_nr_strength,
            rx_eq_low_db=self.rx_eq_low_db,
            rx_eq_mid_db=self.rx_eq_mid_db,
            rx_eq_high_db=self.rx_eq_high_db,
            rx_agc=self.rx_agc,
            rx_noise_gate=self.rx_noise_gate,
            rx_gate_threshold_db=self.rx_gate_threshold_db,
            rx_gate_attenuation_db=self.rx_gate_attenuation_db,
            tx_highpass=self.tx_highpass,
            tx_compressor=self.tx_compressor,
            tx_presence_db=self.tx_presence_db,
        )


def default_dsp(name: ProfileName) -> AudioDspSettings:
    """Return practical DSP defaults for `voice` vs clean bypass for `digimodes`."""
    if name == "digimodes":
        return AudioDspSettings(
            dsp_bypass=True,
            rx_bandpass=False,
            rx_declicker=False,
            rx_autonotch=False,
            rx_nr_mode="spectral",
            rx_nr_strength=0,
            rx_eq_low_db=0.0,
            rx_eq_mid_db=0.0,
            rx_eq_high_db=0.0,
            rx_agc=False,
            rx_noise_gate=False,
            tx_highpass=False,
            tx_compressor=0,
            tx_presence_db=0.0,
        )
    return AudioDspSettings()


class AudioProfileSettings(BaseModel):
    """Per-profile RX/TX gain, TX soft-limiter, and DSP configuration."""

    rx_gain_db: float = Field(default=0.0, ge=RX_GAIN_MIN_DB, le=RX_GAIN_MAX_DB)
    tx_gain_db: float = Field(default=0.0, ge=TX_GAIN_MIN_DB, le=TX_GAIN_MAX_DB)
    tx_soft_limiter: bool = Field(default=True)
    dsp: AudioDspSettings = Field(default_factory=AudioDspSettings)


def default_profile(name: ProfileName) -> AudioProfileSettings:
    """Return factory default settings for a named audio profile."""
    if name == "digimodes":
        return AudioProfileSettings(
            rx_gain_db=0.0,
            tx_gain_db=0.0,
            tx_soft_limiter=False,
            dsp=default_dsp("digimodes"),
        )
    return AudioProfileSettings(
        rx_gain_db=0.0,
        tx_gain_db=0.0,
        tx_soft_limiter=True,
        dsp=default_dsp("voice"),
    )


class AudioSettingsModel(BaseModel):
    """Persisted root schema stored in `audio_settings.json`."""

    active_profile: ProfileName = "voice"
    profiles: dict[ProfileName, AudioProfileSettings] = Field(
        default_factory=lambda: {
            "voice": default_profile("voice"),
            "digimodes": default_profile("digimodes"),
        }
    )


class AudioSettingsStore:
    """Thread-safe, atomically persisted store for RX/TX gain, DSP & profiles."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path: Path | None = None if (path is None or str(path) == ":memory:") else Path(path)
        self._lock = threading.RLock()
        self._state = AudioSettingsModel()

    @property
    def path(self) -> Path | None:
        return self._path

    def load(self) -> None:
        """Load persisted JSON settings (backwards-compatible with older pre-DSP files)."""
        with self._lock:
            if self._path is None or not self._path.exists():
                return
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                # Ensure older JSON files without `dsp` get profile-appropriate defaults
                if isinstance(raw, dict) and isinstance(raw.get("profiles"), dict):
                    for key in ("voice", "digimodes"):
                        prof = raw["profiles"].get(key)
                        if isinstance(prof, dict) and "dsp" not in prof:
                            prof["dsp"] = default_dsp(key).model_dump()  # type: ignore[arg-type]

                parsed = AudioSettingsModel.model_validate(raw)
                for key in ("voice", "digimodes"):
                    if key not in parsed.profiles:
                        parsed.profiles[key] = default_profile(key)  # type: ignore[index]
                self._state = parsed
            except (OSError, json.JSONDecodeError, ValidationError) as exc:
                logger.warning(
                    "Could not load audio settings from %s (%s) — using defaults",
                    self._path,
                    exc,
                )
                self._state = AudioSettingsModel()

    def _save_locked(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_name(f"{self._path.name}.tmp")
        payload = json.dumps(self._state.model_dump(), indent=2, sort_keys=True) + "\n"
        try:
            with tmp_path.open("w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise

    def active_settings(self) -> AudioProfileSettings:
        """Fast read of the active profile's gain, limiter & DSP settings."""
        with self._lock:
            return self._state.profiles[self._state.active_profile]

    def active_dsp_runtime(self) -> tuple[DspConfig, bool]:
        """Return `(DspConfig, force_bypass)` for real-time audio threads.

        In `digimodes` profile, `force_bypass` is unconditionally True so digital
        modes pass through with bit-exact linearity.
        """
        with self._lock:
            name = self._state.active_profile
            prof = self._state.profiles[name]
            force_bypass = name == "digimodes"
            return prof.dsp.to_runtime_config(), force_bypass

    def get_state(self) -> dict[str, Any]:
        """Return full serializable audio + DSP settings payload for REST/WebSocket."""
        with self._lock:
            active_name = self._state.active_profile
            active = self._state.profiles[active_name]
            effective_bypass = active_name == "digimodes" or active.dsp.dsp_bypass
            return {
                "active_profile": active_name,
                "rx_gain_db": round(active.rx_gain_db, 1),
                "tx_gain_db": round(active.tx_gain_db, 1),
                "tx_soft_limiter": active.tx_soft_limiter,
                "dsp": active.dsp.model_dump(),
                "effective_dsp_bypass": effective_bypass,
                "rnnoise_available": RNNOISE_AVAILABLE,
                "profiles": {
                    name: {
                        "rx_gain_db": round(cfg.rx_gain_db, 1),
                        "tx_gain_db": round(cfg.tx_gain_db, 1),
                        "tx_soft_limiter": cfg.tx_soft_limiter,
                        "dsp": cfg.dsp.model_dump(),
                    }
                    for name, cfg in self._state.profiles.items()
                },
            }

    def update_active(
        self,
        *,
        rx_gain_db: float | None = None,
        tx_gain_db: float | None = None,
        tx_soft_limiter: bool | None = None,
        dsp: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update and persist gain, limiter, and/or DSP values for the active profile."""
        with self._lock:
            name = self._state.active_profile
            cur = self._state.profiles[name]

            next_dsp = cur.dsp
            if dsp is not None:
                merged_dsp = cur.dsp.model_dump()
                merged_dsp.update(dsp)
                next_dsp = AudioDspSettings.model_validate(merged_dsp)

            updated = AudioProfileSettings(
                rx_gain_db=cur.rx_gain_db if rx_gain_db is None else float(rx_gain_db),
                tx_gain_db=cur.tx_gain_db if tx_gain_db is None else float(tx_gain_db),
                tx_soft_limiter=(
                    cur.tx_soft_limiter if tx_soft_limiter is None else bool(tx_soft_limiter)
                ),
                dsp=next_dsp,
            )
            self._state.profiles[name] = updated
            self._save_locked()
            return self.get_state()

    def select_profile(self, profile: str) -> dict[str, Any]:
        """Switch active profile (`voice` or `digimodes`) and persist selection."""
        norm = profile.strip().lower()
        if norm not in ("voice", "digimodes"):
            raise ValueError("profile must be 'voice' or 'digimodes'")
        with self._lock:
            self._state.active_profile = norm  # type: ignore[assignment]
            self._save_locked()
            return self.get_state()

    def reset_active_profile(self) -> dict[str, Any]:
        """Reset the currently active profile to factory defaults (0 dB + default DSP)."""
        with self._lock:
            name = self._state.active_profile
            self._state.profiles[name] = default_profile(name)
            self._save_locked()
            return self.get_state()
