"""Server-side TX Audio Calibration Sine Generator with strict PTT safety timeout.

Generates a phase-continuous 1000 Hz or 1500 Hz sine wave directly into
`AudioHAL.write_tx()` at a calibrated level (`-40 dBFS` .. `0 dBFS`), cleanly
muting normal WebRTC microphone audio while active.

Supports two modes:
- `tone_only`: Outputs sine wave without asserting PTT (dry testing / scope).
- `tone_ptt`:  Acquires PTT via `PttWatchdog` with a mandatory hard countdown
               (default 10 s, max 30 s) and automatic fail-safe shutdown on
               timeout, missing heartbeat, dialog close, WS disconnect, or exit.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import numpy as np

from remote.core.watchdog import PttDeniedError, PttWatchdog
from remote.hal.interfaces import AudioHAL

logger = logging.getLogger(__name__)

ALLOWED_TONE_FREQUENCIES_HZ = frozenset({1000, 1500})
MIN_LEVEL_DBFS = -40.0
MAX_LEVEL_DBFS = 0.0
DEFAULT_LEVEL_DBFS = -20.0
DEFAULT_PTT_DURATION_S = 10.0
MAX_PTT_DURATION_S = 30.0
DEFAULT_TONE_ONLY_DURATION_S = 60.0
MAX_TONE_ONLY_DURATION_S = 300.0


class CalibrationMode(StrEnum):
    IDLE = "idle"
    TONE_ONLY = "tone_only"
    TONE_PTT = "tone_ptt"


class CalibrationError(Exception):
    """Raised when a calibration request is invalid or conflicts with active state."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CalibrationStatus:
    """Immutable snapshot of the TX calibration generator state."""

    active: bool
    mode: CalibrationMode
    owner_client_id: str | None
    freq_hz: int
    level_dbfs: float
    duration_s: float
    elapsed_s: float
    remaining_s: float
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "mode": self.mode.value,
            "owner_client_id": self.owner_client_id,
            "freq_hz": self.freq_hz,
            "level_dbfs": round(self.level_dbfs, 1),
            "duration_s": round(self.duration_s, 1),
            "elapsed_s": round(self.elapsed_s, 2),
            "remaining_s": round(self.remaining_s, 2),
            "reason": self.reason,
        }


CalibrationCallback = Callable[[CalibrationStatus], None]


class AudioCalibrationController:
    """Fail-safe server-side sine tone generator for TX audio level calibration."""

    def __init__(
        self,
        audio: AudioHAL,
        watchdog: PttWatchdog,
        *,
        heartbeat_timeout_ms: int = 2500,
        clock: Callable[[], float] = time.monotonic,
        on_state_change: CalibrationCallback | None = None,
    ) -> None:
        self._audio = audio
        self._watchdog = watchdog
        self._heartbeat_timeout_s = max(0.3, heartbeat_timeout_ms / 1000.0)
        self._clock = clock
        self._on_state_change = on_state_change

        self._lock = threading.RLock()
        self._mode: CalibrationMode = CalibrationMode.IDLE
        self._owner_client_id: str | None = None
        self._freq_hz: int = 1000
        self._level_dbfs: float = DEFAULT_LEVEL_DBFS
        self._duration_s: float = DEFAULT_PTT_DURATION_S
        self._started_at: float = 0.0
        self._deadline_at: float = 0.0
        self._last_heartbeat_at: float = 0.0
        self._last_reason: str | None = None

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._silence_frame = bytes(self._audio.frame_bytes)
        self.frames_generated: int = 0

    def set_callback(self, on_state_change: CalibrationCallback | None) -> None:
        with self._lock:
            self._on_state_change = on_state_change

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._mode != CalibrationMode.IDLE

    def status(self) -> CalibrationStatus:
        now = self._clock()
        with self._lock:
            return self._build_status_locked(now)

    def _build_status_locked(self, now: float) -> CalibrationStatus:
        if self._mode == CalibrationMode.IDLE:
            return CalibrationStatus(
                active=False,
                mode=CalibrationMode.IDLE,
                owner_client_id=None,
                freq_hz=self._freq_hz,
                level_dbfs=self._level_dbfs,
                duration_s=self._duration_s,
                elapsed_s=0.0,
                remaining_s=0.0,
                reason=self._last_reason,
            )
        elapsed = max(0.0, now - self._started_at)
        remaining = max(0.0, self._deadline_at - now)
        return CalibrationStatus(
            active=True,
            mode=self._mode,
            owner_client_id=self._owner_client_id,
            freq_hz=self._freq_hz,
            level_dbfs=self._level_dbfs,
            duration_s=self._duration_s,
            elapsed_s=elapsed,
            remaining_s=remaining,
            reason=self._last_reason,
        )

    def _emit(self, snap: CalibrationStatus) -> None:
        with self._lock:
            cb = self._on_state_change
        if cb is not None:
            try:
                cb(snap)
            except Exception:
                logger.exception("Calibration on_state_change callback failed")

    def _flush_silence(self) -> None:
        try:
            self._audio.write_tx(self._silence_frame)
        except Exception:
            logger.debug("Calibration silence flush skipped", exc_info=True)

    @staticmethod
    def _validate_freq(freq_hz: int) -> int:
        if isinstance(freq_hz, bool) or not isinstance(freq_hz, int):
            raise TypeError("freq_hz must be an integer")
        if freq_hz not in ALLOWED_TONE_FREQUENCIES_HZ:
            allowed = ", ".join(str(f) for f in sorted(ALLOWED_TONE_FREQUENCIES_HZ))
            raise ValueError(f"freq_hz must be one of {allowed} Hz")
        return freq_hz

    @staticmethod
    def _validate_level(level_dbfs: float) -> float:
        if isinstance(level_dbfs, bool) or not isinstance(level_dbfs, (int, float)):
            raise TypeError("level_dbfs must be a number")
        val = float(level_dbfs)
        if not MIN_LEVEL_DBFS <= val <= MAX_LEVEL_DBFS:
            raise ValueError(
                f"level_dbfs {val} outside {MIN_LEVEL_DBFS}..{MAX_LEVEL_DBFS} dBFS"
            )
        return val

    def start(
        self,
        client_id: str,
        *,
        mode: str,
        freq_hz: int = 1000,
        level_dbfs: float = DEFAULT_LEVEL_DBFS,
        duration_s: float | None = None,
        is_vfo: bool = True,
    ) -> CalibrationStatus:
        """Start TX calibration sine generator in `tone_only` or `tone_ptt` mode."""
        if not client_id:
            raise CalibrationError("INVALID_CLIENT", "client_id must not be empty")
        if mode not in (CalibrationMode.TONE_ONLY.value, CalibrationMode.TONE_PTT.value):
            raise ValueError("mode must be 'tone_only' or 'tone_ptt'")

        cal_mode = CalibrationMode(mode)
        valid_freq = self._validate_freq(freq_hz)
        valid_level = self._validate_level(level_dbfs)

        if cal_mode == CalibrationMode.TONE_PTT:
            dur = DEFAULT_PTT_DURATION_S if duration_s is None else float(duration_s)
            if not 0.2 <= dur <= MAX_PTT_DURATION_S:
                raise ValueError(
                    f"PTT calibration duration_s must be between 0.2 and {MAX_PTT_DURATION_S} s"
                )
        else:
            dur = DEFAULT_TONE_ONLY_DURATION_S if duration_s is None else float(duration_s)
            if not 0.2 <= dur <= MAX_TONE_ONLY_DURATION_S:
                raise ValueError(
                    f"Tone-only duration_s must be between 0.2 and {MAX_TONE_ONLY_DURATION_S} s"
                )

        with self._lock:
            if self._mode != CalibrationMode.IDLE:
                if self._owner_client_id != client_id:
                    raise CalibrationError(
                        "CALIBRATION_BUSY",
                        f"Audio calibration is already running for {self._owner_client_id}",
                    )
                # Stop own previous run cleanly before starting new mode.
                self._stop_locked(reason="restarted", release_ptt=True)

            if cal_mode == CalibrationMode.TONE_ONLY and self._watchdog.is_tx_active():
                raise CalibrationError(
                    "TX_ACTIVE",
                    "Cannot start tone-only test while PTT is transmitting",
                )

            if cal_mode == CalibrationMode.TONE_PTT:
                # Acquire exclusive PTT through the safety-critical watchdog first!
                self._watchdog.acquire(client_id, is_vfo=is_vfo)

            now = self._clock()
            self._mode = cal_mode
            self._owner_client_id = client_id
            self._freq_hz = valid_freq
            self._level_dbfs = valid_level
            self._duration_s = dur
            self._started_at = now
            self._deadline_at = now + dur
            self._last_heartbeat_at = now
            self._last_reason = "started"
            self._stop_event.clear()

            thread = threading.Thread(
                target=self._generator_loop,
                name="rt95-tx-calibration",
                daemon=True,
            )
            self._thread = thread
            snap = self._build_status_locked(now)
            thread.start()

        self._emit(snap)
        return snap

    def update(
        self,
        client_id: str,
        *,
        freq_hz: int | None = None,
        level_dbfs: float | None = None,
    ) -> CalibrationStatus:
        """Adjust tone frequency or TX dBFS level live while calibration is running."""
        valid_freq = self._validate_freq(freq_hz) if freq_hz is not None else None
        valid_level = self._validate_level(level_dbfs) if level_dbfs is not None else None

        now = self._clock()
        with self._lock:
            if self._mode != CalibrationMode.IDLE and self._owner_client_id != client_id:
                raise CalibrationError(
                    "NOT_CALIBRATION_OWNER",
                    "Only the active calibration owner may adjust test tone settings",
                )
            if valid_freq is not None:
                self._freq_hz = valid_freq
            if valid_level is not None:
                self._level_dbfs = valid_level
            snap = self._build_status_locked(now)

        self._emit(snap)
        return snap

    def heartbeat(self, client_id: str) -> CalibrationStatus:
        """Keep active calibration (and PTT watchdog in `tone_ptt` mode) alive."""
        now = self._clock()
        with self._lock:
            if self._mode == CalibrationMode.IDLE:
                raise CalibrationError("CALIBRATION_NOT_ACTIVE", "Calibration is not active")
            if self._owner_client_id != client_id:
                raise CalibrationError(
                    "NOT_CALIBRATION_OWNER",
                    "Heartbeat rejected: client does not own calibration session",
                )
            self._last_heartbeat_at = now
            is_ptt_mode = self._mode == CalibrationMode.TONE_PTT
            snap = self._build_status_locked(now)

        if is_ptt_mode:
            try:
                self._watchdog.heartbeat(client_id)
            except PttDeniedError:
                self.stop(reason="ptt_dropped", force=True)
                raise
        return snap

    def stop(
        self,
        client_id: str | None = None,
        *,
        reason: str = "manual_stop",
        force: bool = False,
    ) -> CalibrationStatus:
        """Stop calibration immediately, flush TX silence, and release PTT if active."""
        thread_to_join: threading.Thread | None = None
        was_active = False
        release_owner: str | None = None

        with self._lock:
            if self._mode != CalibrationMode.IDLE:
                if not force and client_id is not None and self._owner_client_id != client_id:
                    raise CalibrationError(
                        "NOT_CALIBRATION_OWNER",
                        "Only the calibration owner may stop it (use emergency_stop to force)",
                    )
                was_active = True
                if self._mode == CalibrationMode.TONE_PTT:
                    release_owner = self._owner_client_id
                thread_to_join = self._stop_locked(reason=reason, release_ptt=False)
            snap = self._build_status_locked(self._clock())

        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=1.0)

        if release_owner is not None:
            try:
                self._watchdog.release(release_owner)
            except PttDeniedError:
                self._watchdog.emergency_stop(reason=reason)

        if was_active:
            self._flush_silence()
            self._emit(snap)
        return snap

    def _stop_locked(self, *, reason: str, release_ptt: bool) -> threading.Thread | None:
        prev_mode = self._mode
        prev_owner = self._owner_client_id
        self._mode = CalibrationMode.IDLE
        self._owner_client_id = None
        self._started_at = 0.0
        self._deadline_at = 0.0
        self._last_heartbeat_at = 0.0
        self._last_reason = reason
        self._stop_event.set()
        thread = self._thread
        self._thread = None

        if release_ptt and prev_mode == CalibrationMode.TONE_PTT and prev_owner is not None:
            try:
                self._watchdog.release(prev_owner)
            except PttDeniedError:
                self._watchdog.emergency_stop(reason=reason)
        return thread

    def on_client_disconnect(self, client_id: str) -> bool:
        """Immediately stop calibration + PTT if the disconnecting client owns it."""
        with self._lock:
            is_owner = (
                self._mode != CalibrationMode.IDLE and self._owner_client_id == client_id
            )
        if not is_owner:
            return False
        logger.warning("Calibration owner %s disconnected - stopping tone & PTT", client_id)
        self.stop(reason="ws_disconnect", force=True)
        return True

    def on_ptt_dropped(self) -> None:
        """Hook called whenever PttWatchdog drops PTT: immediately kill `tone_ptt` generator."""
        with self._lock:
            should_stop = self._mode == CalibrationMode.TONE_PTT
        if should_stop:
            self.stop(reason="ptt_dropped", force=True)

    def _generator_loop(self) -> None:
        sample_rate = self._audio.sample_rate
        n_samples = self._audio.frame_samples
        period_s = self._audio.frame_ms / 1000.0
        phase = 0.0
        next_tick = self._clock()
        stop_reason: str | None = None

        try:
            while not self._stop_event.is_set():
                now = self._clock()
                with self._lock:
                    if self._mode == CalibrationMode.IDLE:
                        break
                    mode = self._mode
                    freq_hz = self._freq_hz
                    level_dbfs = self._level_dbfs
                    deadline_at = self._deadline_at
                    last_hb = self._last_heartbeat_at

                if now >= deadline_at:
                    stop_reason = "timeout"
                    break
                if now - last_hb >= self._heartbeat_timeout_s:
                    stop_reason = "heartbeat_timeout"
                    break
                if mode == CalibrationMode.TONE_PTT and not self._watchdog.is_tx_active():
                    stop_reason = "ptt_dropped"
                    break

                # Generate phase-continuous calibrated sine wave (peak = level_dbfs dBFS)
                amp = 32767.0 * (10.0 ** (level_dbfs / 20.0))
                t = (np.arange(n_samples, dtype=np.float64) / sample_rate)
                angles = 2.0 * math.pi * freq_hz * t + phase
                wave = np.round(np.clip(amp * np.sin(angles), -32768.0, 32767.0)).astype("<i2")
                phase = (phase + 2.0 * math.pi * freq_hz * (n_samples / sample_rate)) % (
                    2.0 * math.pi
                )

                self._audio.write_tx(wave.tobytes())
                self.frames_generated += 1

                next_tick += period_s
                sleep_s = next_tick - self._clock()
                if sleep_s > 0.0:
                    self._stop_event.wait(sleep_s)
                else:
                    next_tick = self._clock()
        except Exception:
            logger.exception("Unhandled error in TX calibration generator - forcing stop")
            stop_reason = "generator_error"
        finally:
            if stop_reason is not None:
                # Auto-stop path (timeout / heartbeat loss / ptt dropped / error)
                release_owner: str | None = None
                with self._lock:
                    if self._mode != CalibrationMode.IDLE:
                        if self._mode == CalibrationMode.TONE_PTT:
                            release_owner = self._owner_client_id
                        self._stop_locked(reason=stop_reason, release_ptt=False)
                        snap = self._build_status_locked(self._clock())
                    else:
                        snap = None
                if release_owner is not None:
                    try:
                        self._watchdog.release(release_owner)
                    except PttDeniedError:
                        self._watchdog.emergency_stop(reason=stop_reason)
                self._flush_silence()
                if snap is not None:
                    logger.info("TX calibration stopped automatically (reason=%s)", stop_reason)
                    self._emit(snap)
