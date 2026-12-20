"""Safety-critical PTT Watchdog with independent OS monitoring thread.

Defense-in-depth protections:
1. Single-owner TX lock (only one client may hold PTT at a time).
2. Strict client heartbeat requirement (default 1000 ms interval / 2500 ms timeout).
3. Hard Time-Out-Timer / TOT (default 180 s) with lockout cooldown.
4. Independent OS thread using `time.monotonic()` so PTT drops even if the
   asyncio event loop stalls or NTP adjusts wall-clock time.
5. Immediate synchronous drop on WebSocket disconnect, `ptt.emergency_stop`,
   `atexit`, `SIGINT`, and `SIGTERM`.
"""

from __future__ import annotations

import atexit
import logging
import signal
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from remote.hal.interfaces import GpioHAL, GpioInterlockError

logger = logging.getLogger(__name__)

TOT_WARNING_WINDOW_S = 15.0


class PttMode(StrEnum):
    IDLE = "idle"
    TX_ACTIVE = "tx_active"
    LOCKOUT = "lockout"


class PttDeniedError(Exception):
    """Raised when a PTT acquire/heartbeat/release operation is rejected."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PttStatus:
    """Immutable snapshot of the PTT watchdog state."""

    mode: PttMode
    active: bool
    owner_client_id: str | None
    elapsed_s: float
    remaining_s: float
    tot_warning: bool
    lockout_remaining_s: float
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "active": self.active,
            "owner_client_id": self.owner_client_id,
            "elapsed_s": round(self.elapsed_s, 2),
            "remaining_s": round(self.remaining_s, 2),
            "tot_warning": self.tot_warning,
            "lockout_remaining_s": round(self.lockout_remaining_s, 2),
            "reason": self.reason,
        }


StateChangeCallback = Callable[[PttStatus], None]
ForcedOffCallback = Callable[[str, PttStatus], None]


def _atexit_emergency_off(ref: weakref.ReferenceType[PttWatchdog]) -> None:
    wd = ref()
    if wd is not None:
        wd.emergency_shutdown(reason="process_exit")


class PttWatchdog:
    """Fail-safe PTT supervisor backed by an independent OS monitor thread."""

    def __init__(
        self,
        gpio: GpioHAL,
        *,
        heartbeat_interval_ms: int = 1000,
        heartbeat_timeout_ms: int = 2500,
        max_duration_s: float = 180.0,
        lockout_cooldown_s: float = 2.0,
        check_interval_s: float = 0.05,
        clock: Callable[[], float] = time.monotonic,
        on_state_change: StateChangeCallback | None = None,
        on_forced_off: ForcedOffCallback | None = None,
    ) -> None:
        if heartbeat_timeout_ms <= heartbeat_interval_ms:
            raise ValueError("heartbeat_timeout_ms must be greater than heartbeat_interval_ms")
        if max_duration_s <= 0:
            raise ValueError("max_duration_s must be positive")
        if lockout_cooldown_s < 0:
            raise ValueError("lockout_cooldown_s must be non-negative")

        self._gpio = gpio
        self._heartbeat_interval_s = heartbeat_interval_ms / 1000.0
        self._heartbeat_timeout_s = heartbeat_timeout_ms / 1000.0
        self._max_duration_s = float(max_duration_s)
        self._lockout_cooldown_s = float(lockout_cooldown_s)
        self._check_interval_s = max(0.005, float(check_interval_s))
        self._clock = clock

        self._on_state_change = on_state_change
        self._on_forced_off = on_forced_off

        self._lock = threading.RLock()
        self._mode: PttMode = PttMode.IDLE
        self._owner_client_id: str | None = None
        self._tx_started_at: float = 0.0
        self._last_heartbeat_at: float = 0.0
        self._lockout_until: float = 0.0
        self._last_reason: str | None = None

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._atexit_registered = False
        self._atexit_fn: Callable[[], None] | None = None
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None
        self._signals_installed = False

    def set_callbacks(
        self,
        *,
        on_state_change: StateChangeCallback | None = None,
        on_forced_off: ForcedOffCallback | None = None,
    ) -> None:
        with self._lock:
            self._on_state_change = on_state_change
            self._on_forced_off = on_forced_off

    def start(self) -> None:
        """Start the independent OS watchdog thread and register `atexit` failsafe."""
        with self._lock:
            # Ensure hardware starts in safe OFF state.
            self._safe_gpio_off()
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._monitor_loop,
                name="rt95-ptt-watchdog",
                daemon=True,
            )
            self._thread.start()
            if not self._atexit_registered:
                ref = weakref.ref(self)
                self._atexit_fn = lambda: _atexit_emergency_off(ref)
                atexit.register(self._atexit_fn)
                self._atexit_registered = True

    def install_signal_handlers(self) -> None:
        """Install fail-safe SIGINT/SIGTERM wrappers (main thread only)."""
        if threading.current_thread() is not threading.main_thread():
            return
        with self._lock:
            if self._signals_installed:
                return

            def _make_handler(sig_name: str, previous: Any) -> Any:
                def _handler(signum: int, frame: Any) -> None:
                    logger.warning("Received %s - forcing PTT OFF immediately", sig_name)
                    self.emergency_shutdown(reason=f"signal_{sig_name.lower()}")
                    if callable(previous):
                        previous(signum, frame)
                    elif previous == signal.SIG_DFL:
                        signal.signal(signum, signal.SIG_DFL)
                        if signum == signal.SIGINT:
                            raise KeyboardInterrupt
                        raise SystemExit(128 + signum)

                return _handler

            self._prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _make_handler("SIGINT", self._prev_sigint))
            if hasattr(signal, "SIGTERM"):
                self._prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, _make_handler("SIGTERM", self._prev_sigterm))
            self._signals_installed = True

    def uninstall_signal_handlers(self) -> None:
        """Restore previous signal handlers if installed by this watchdog."""
        if threading.current_thread() is not threading.main_thread():
            return
        with self._lock:
            if not self._signals_installed:
                return
            try:
                signal.signal(signal.SIGINT, self._prev_sigint)
                if hasattr(signal, "SIGTERM") and self._prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, self._prev_sigterm)
            except (ValueError, OSError):
                logger.debug("Could not restore previous signal handlers", exc_info=True)
            self._signals_installed = False

    def stop(self) -> None:
        """Force PTT OFF, stop OS monitor thread, and unregister `atexit`."""
        self.emergency_shutdown(reason="shutdown")
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            self._thread = None
            atexit_fn = self._atexit_fn
            self._atexit_fn = None
            self._atexit_registered = False
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if atexit_fn is not None:
            try:
                atexit.unregister(atexit_fn)
            except Exception:
                logger.debug("atexit unregister failed", exc_info=True)
        self.uninstall_signal_handlers()

    def _safe_gpio_off(self) -> None:
        try:
            self._gpio.set_ptt(False)
        except Exception:
            logger.error("Failed to release PTT GPIO during failsafe", exc_info=True)

    def _build_status_locked(self, now: float) -> PttStatus:
        if self._mode == PttMode.TX_ACTIVE:
            elapsed = max(0.0, now - self._tx_started_at)
            remaining = max(0.0, self._max_duration_s - elapsed)
            return PttStatus(
                mode=PttMode.TX_ACTIVE,
                active=True,
                owner_client_id=self._owner_client_id,
                elapsed_s=elapsed,
                remaining_s=remaining,
                tot_warning=remaining <= TOT_WARNING_WINDOW_S,
                lockout_remaining_s=0.0,
                reason=self._last_reason,
            )
        if self._mode == PttMode.LOCKOUT:
            lockout_rem = max(0.0, self._lockout_until - now)
            return PttStatus(
                mode=PttMode.LOCKOUT,
                active=False,
                owner_client_id=None,
                elapsed_s=0.0,
                remaining_s=self._max_duration_s,
                tot_warning=False,
                lockout_remaining_s=lockout_rem,
                reason=self._last_reason,
            )
        return PttStatus(
            mode=PttMode.IDLE,
            active=False,
            owner_client_id=None,
            elapsed_s=0.0,
            remaining_s=self._max_duration_s,
            tot_warning=False,
            lockout_remaining_s=0.0,
            reason=self._last_reason,
        )

    def _clear_expired_lockout_locked(self, now: float) -> bool:
        if self._mode == PttMode.LOCKOUT and now >= self._lockout_until:
            self._mode = PttMode.IDLE
            self._lockout_until = 0.0
            self._last_reason = None
            return True
        return False

    def _emit(
        self,
        status: PttStatus,
        *,
        forced_reason: str | None = None,
    ) -> None:
        with self._lock:
            on_state = self._on_state_change
            on_forced = self._on_forced_off
        if forced_reason is not None and on_forced is not None:
            try:
                on_forced(forced_reason, status)
            except Exception:
                logger.exception("on_forced_off callback raised an exception")
        if on_state is not None:
            try:
                on_state(status)
            except Exception:
                logger.exception("on_state_change callback raised an exception")

    def status(self) -> PttStatus:
        """Return current PTT watchdog status snapshot."""
        now = self._clock()
        cleared = False
        with self._lock:
            cleared = self._clear_expired_lockout_locked(now)
            snap = self._build_status_locked(now)
        if cleared:
            self._emit(snap)
        return snap

    def is_tx_active(self) -> bool:
        with self._lock:
            return self._mode == PttMode.TX_ACTIVE

    def owner_client_id(self) -> str | None:
        with self._lock:
            return self._owner_client_id if self._mode == PttMode.TX_ACTIVE else None

    def acquire(self, client_id: str, *, is_vfo: bool = True) -> PttStatus:
        """Acquire exclusive TX lock and assert PTT GPIO."""
        if not client_id:
            raise PttDeniedError("INVALID_CLIENT", "client_id must not be empty")
        if not is_vfo:
            raise PttDeniedError(
                "MEMORY_MODE",
                "PTT is refused while the radio is not in VFO mode",
            )

        now = self._clock()
        emit_state = False
        with self._lock:
            self._clear_expired_lockout_locked(now)

            if self._mode == PttMode.LOCKOUT:
                rem = max(0.0, self._lockout_until - now)
                raise PttDeniedError(
                    "PTT_LOCKOUT",
                    f"PTT is in safety lockout ({self._last_reason}); retry in {rem:.1f} s",
                )

            if self._mode == PttMode.TX_ACTIVE:
                if self._owner_client_id == client_id:
                    self._last_heartbeat_at = now
                    return self._build_status_locked(now)
                raise PttDeniedError(
                    "TX_BUSY",
                    f"TX is currently held by another client ({self._owner_client_id})",
                )

            if self._gpio.is_pulsing():
                raise PttDeniedError("GPIO_BUSY", "cannot assert PTT while UP/DOWN pulse is active")

            try:
                self._gpio.set_ptt(True)
            except GpioInterlockError as exc:
                raise PttDeniedError("GPIO_BUSY", str(exc)) from exc
            except Exception as exc:
                self._safe_gpio_off()
                raise PttDeniedError("GPIO_ERROR", f"failed to assert PTT: {exc}") from exc

            self._mode = PttMode.TX_ACTIVE
            self._owner_client_id = client_id
            self._tx_started_at = now
            self._last_heartbeat_at = now
            self._last_reason = "manual"
            snap = self._build_status_locked(now)
            emit_state = True

        if emit_state:
            self._emit(snap)
        return snap

    def heartbeat(self, client_id: str, seq: int | None = None) -> PttStatus:
        """Refresh the heartbeat timer for the active TX owner."""
        del seq  # Optional client sequence number for diagnostics
        now = self._clock()
        with self._lock:
            if self._mode != PttMode.TX_ACTIVE:
                raise PttDeniedError("PTT_NOT_ACTIVE", "PTT is not currently active")
            if self._owner_client_id != client_id:
                raise PttDeniedError("NOT_TX_OWNER", "heartbeat rejected: client is not TX owner")
            self._last_heartbeat_at = now
            return self._build_status_locked(now)

    def release(self, client_id: str) -> PttStatus:
        """Release PTT cleanly for the owning client."""
        now = self._clock()
        emit_state = False
        with self._lock:
            if self._mode == PttMode.TX_ACTIVE:
                if self._owner_client_id != client_id:
                    raise PttDeniedError(
                        "NOT_TX_OWNER",
                        "only the TX owner may release PTT (use ptt.emergency_stop to abort)",
                    )
                self._safe_gpio_off()
                self._mode = PttMode.IDLE
                self._owner_client_id = None
                self._tx_started_at = 0.0
                self._last_heartbeat_at = 0.0
                self._last_reason = "manual_release"
                emit_state = True
            else:
                self._clear_expired_lockout_locked(now)
            snap = self._build_status_locked(now)

        if emit_state:
            self._emit(snap)
        return snap

    def emergency_stop(
        self,
        *,
        reason: str = "emergency_stop",
        actor_client_id: str | None = None,
    ) -> PttStatus:
        """Immediately force PTT OFF regardless of owner and enter safety lockout."""
        now = self._clock()
        was_active = False
        with self._lock:
            was_active = self._mode == PttMode.TX_ACTIVE
            self._safe_gpio_off()
            self._owner_client_id = None
            self._tx_started_at = 0.0
            self._last_heartbeat_at = 0.0
            if was_active and self._lockout_cooldown_s > 0.0:
                self._mode = PttMode.LOCKOUT
                self._lockout_until = now + self._lockout_cooldown_s
            elif was_active:
                self._mode = PttMode.IDLE
                self._lockout_until = 0.0
            self._last_reason = reason
            snap = self._build_status_locked(now)

        if was_active:
            logger.warning("PTT emergency stop triggered (reason=%s, actor=%s)", reason, actor_client_id)
            self._emit(snap, forced_reason=reason)
        return snap

    def emergency_shutdown(self, *, reason: str = "shutdown") -> None:
        """Unconditional process-exit / signal failsafe: drop GPIO 17 LOW immediately."""
        with self._lock:
            was_active = self._mode == PttMode.TX_ACTIVE
            self._safe_gpio_off()
            self._mode = PttMode.IDLE
            self._owner_client_id = None
            self._tx_started_at = 0.0
            self._last_heartbeat_at = 0.0
            self._lockout_until = 0.0
            self._last_reason = reason
        if was_active:
            logger.warning("PTT forced OFF during shutdown (reason=%s)", reason)

    def on_client_disconnect(self, client_id: str) -> bool:
        """Synchronously drop PTT if the disconnecting client currently owns TX."""
        now = self._clock()
        dropped = False
        snap: PttStatus | None = None
        with self._lock:
            if self._mode == PttMode.TX_ACTIVE and self._owner_client_id == client_id:
                self._safe_gpio_off()
                self._mode = PttMode.IDLE
                self._owner_client_id = None
                self._tx_started_at = 0.0
                self._last_heartbeat_at = 0.0
                self._last_reason = "ws_disconnect"
                snap = self._build_status_locked(now)
                dropped = True
        if dropped and snap is not None:
            logger.warning("TX owner %s disconnected - PTT forced OFF", client_id)
            self._emit(snap, forced_reason="ws_disconnect")
        return dropped

    def _tick_once(self) -> None:
        """Run one deterministic watchdog check cycle (also callable directly in tests)."""
        now = self._clock()
        forced_reason: str | None = None
        state_changed = False
        snap: PttStatus | None = None

        with self._lock:
            if self._mode == PttMode.TX_ACTIVE:
                if now - self._last_heartbeat_at >= self._heartbeat_timeout_s:
                    forced_reason = "heartbeat_timeout"
                elif now - self._tx_started_at >= self._max_duration_s:
                    forced_reason = "max_tx_timeout"

                if forced_reason is not None:
                    self._safe_gpio_off()
                    self._owner_client_id = None
                    self._tx_started_at = 0.0
                    self._last_heartbeat_at = 0.0
                    self._last_reason = forced_reason
                    if self._lockout_cooldown_s > 0.0:
                        self._mode = PttMode.LOCKOUT
                        self._lockout_until = now + self._lockout_cooldown_s
                    else:
                        self._mode = PttMode.IDLE
                        self._lockout_until = 0.0
                    snap = self._build_status_locked(now)
                    state_changed = True
            elif self._mode == PttMode.LOCKOUT and self._clear_expired_lockout_locked(now):
                snap = self._build_status_locked(now)
                state_changed = True

        if state_changed and snap is not None:
            if forced_reason is not None:
                logger.warning("PTT Watchdog forced TX OFF (reason=%s)", forced_reason)
            self._emit(snap, forced_reason=forced_reason)

    def _monitor_loop(self) -> None:
        while not self._stop_event.wait(self._check_interval_s):
            try:
                self._tick_once()
            except Exception:
                logger.exception("Unhandled error in PTT watchdog thread - forcing PTT OFF")
                self._safe_gpio_off()
