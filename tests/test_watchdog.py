"""Critical safety tests for PttWatchdog (OS thread, timeouts, disconnects, signals)."""

from __future__ import annotations

import signal
import threading
import time

import pytest

from remote.core.watchdog import PttDeniedError, PttMode, PttStatus, PttWatchdog
from remote.hal.gpio_mock import GpioMock


@pytest.fixture
def gpio() -> GpioMock:
    dev = GpioMock(default_pulse_ms=60)
    dev.setup()
    try:
        yield dev
    finally:
        dev.cleanup()


def test_watchdog_acquire_heartbeat_release_happy_path(gpio: GpioMock) -> None:
    events: list[PttStatus] = []
    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=100,
        heartbeat_timeout_ms=300,
        max_duration_s=5.0,
        lockout_cooldown_s=0.2,
        check_interval_s=0.02,
        on_state_change=events.append,
    )
    wd.start()
    try:
        st = wd.acquire("client-1")
        assert st.active is True
        assert st.mode == PttMode.TX_ACTIVE
        assert st.owner_client_id == "client-1"
        assert gpio.get_ptt() is True

        # Keep alive with heartbeats beyond single timeout window
        for seq in range(4):
            time.sleep(0.08)
            hb = wd.heartbeat("client-1", seq=seq)
            assert hb.active is True
            assert gpio.get_ptt() is True

        rel = wd.release("client-1")
        assert rel.active is False
        assert rel.mode == PttMode.IDLE
        assert gpio.get_ptt() is False
        assert len(events) >= 2
    finally:
        wd.stop()


def test_watchdog_os_thread_drops_ptt_on_heartbeat_timeout_and_recovers_lockout(
    gpio: GpioMock,
) -> None:
    forced: list[tuple[str, PttStatus]] = []
    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=80,
        heartbeat_timeout_ms=180,
        max_duration_s=5.0,
        lockout_cooldown_s=0.15,
        check_interval_s=0.015,
        on_forced_off=lambda reason, st: forced.append((reason, st)),
    )
    wd.start()
    try:
        wd.acquire("client-1")
        assert gpio.get_ptt() is True

        # Stop sending heartbeats -> independent OS thread must drop PTT
        deadline = time.monotonic() + 1.0
        while gpio.get_ptt() and time.monotonic() < deadline:
            time.sleep(0.01)

        assert gpio.get_ptt() is False
        assert forced and forced[-1][0] == "heartbeat_timeout"
        assert wd.status().mode == PttMode.LOCKOUT

        # Immediate re-acquire must be rejected during lockout cooldown
        with pytest.raises(PttDeniedError) as exc_info:
            wd.acquire("client-1")
        assert exc_info.value.code == "PTT_LOCKOUT"

        # After cooldown expires, client can acquire again
        time.sleep(0.2)
        assert wd.status().mode == PttMode.IDLE
        wd.acquire("client-1")
        assert gpio.get_ptt() is True
    finally:
        wd.stop()
        assert gpio.get_ptt() is False


def test_watchdog_enforces_hard_tot_even_with_continuous_heartbeats(gpio: GpioMock) -> None:
    forced: list[str] = []
    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=50,
        heartbeat_timeout_ms=250,
        max_duration_s=0.28,
        lockout_cooldown_s=0.15,
        check_interval_s=0.015,
        on_forced_off=lambda reason, _st: forced.append(reason),
    )
    wd.start()
    try:
        wd.acquire("client-1")
        assert gpio.get_ptt() is True

        # Continuously send heartbeats; TOT must still kill TX at ~0.28s
        start = time.monotonic()
        while time.monotonic() - start < 0.7:
            if not gpio.get_ptt():
                break
            try:
                wd.heartbeat("client-1")
            except PttDeniedError:
                break
            time.sleep(0.04)

        assert gpio.get_ptt() is False
        assert forced == ["max_tx_timeout"]
        assert wd.status().mode == PttMode.LOCKOUT
    finally:
        wd.stop()


def test_watchdog_single_owner_lock_and_emergency_stop(gpio: GpioMock) -> None:
    forced: list[str] = []
    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=100,
        heartbeat_timeout_ms=500,
        max_duration_s=10.0,
        lockout_cooldown_s=0.15,
        check_interval_s=0.02,
        on_forced_off=lambda reason, _st: forced.append(reason),
    )
    wd.start()
    try:
        wd.acquire("alice")
        assert gpio.get_ptt() is True

        # Second client cannot acquire, heartbeat, or release Alice's TX
        with pytest.raises(PttDeniedError) as e_acq:
            wd.acquire("bob")
        assert e_acq.value.code == "TX_BUSY"

        with pytest.raises(PttDeniedError) as e_hb:
            wd.heartbeat("bob")
        assert e_hb.value.code == "NOT_TX_OWNER"

        with pytest.raises(PttDeniedError) as e_rel:
            wd.release("bob")
        assert e_rel.value.code == "NOT_TX_OWNER"

        assert gpio.get_ptt() is True

        # Second client CAN trigger emergency stop
        st = wd.emergency_stop(actor_client_id="bob")
        assert gpio.get_ptt() is False
        assert st.active is False
        assert st.mode == PttMode.LOCKOUT
        assert forced == ["emergency_stop"]
    finally:
        wd.stop()


def test_watchdog_disconnect_drops_only_owner_ptt(gpio: GpioMock) -> None:
    forced: list[str] = []
    wd = PttWatchdog(
        gpio,
        heartbeat_interval_ms=100,
        heartbeat_timeout_ms=500,
        max_duration_s=10.0,
        on_forced_off=lambda reason, _st: forced.append(reason),
    )
    wd.start()
    try:
        wd.acquire("alice")
        # Non-owner disconnect must NOT drop TX
        assert wd.on_client_disconnect("bob") is False
        assert gpio.get_ptt() is True
        assert forced == []

        # Owner disconnect MUST drop TX immediately
        assert wd.on_client_disconnect("alice") is True
        assert gpio.get_ptt() is False
        assert wd.status().mode == PttMode.IDLE
        assert forced == ["ws_disconnect"]
    finally:
        wd.stop()


def test_watchdog_vfo_and_gpio_pulse_interlocks(gpio: GpioMock) -> None:
    wd = PttWatchdog(gpio, heartbeat_interval_ms=100, heartbeat_timeout_ms=300)
    wd.start()
    try:
        with pytest.raises(PttDeniedError) as e_mem:
            wd.acquire("alice", is_vfo=False)
        assert e_mem.value.code == "MEMORY_MODE"
        assert gpio.get_ptt() is False

        # Start an UP pulse on another thread and verify PTT acquire is denied
        started = threading.Event()

        def _pulse() -> None:
            started.set()
            gpio.pulse_up(100)

        t = threading.Thread(target=_pulse)
        t.start()
        started.wait(timeout=1.0)
        deadline = time.monotonic() + 0.5
        while not gpio.is_pulsing() and time.monotonic() < deadline:
            time.sleep(0.005)

        try:
            with pytest.raises(PttDeniedError) as e_busy:
                wd.acquire("alice", is_vfo=True)
            assert e_busy.value.code == "GPIO_BUSY"
        finally:
            t.join(timeout=1.0)
    finally:
        wd.stop()


def test_watchdog_shutdown_and_signal_handler_force_ptt_off(gpio: GpioMock) -> None:
    prev_sigint = signal.getsignal(signal.SIGINT)
    called_prev = []

    def _fake_prev(signum: int, frame: object) -> None:
        called_prev.append(signum)

    signal.signal(signal.SIGINT, _fake_prev)
    wd = PttWatchdog(gpio, heartbeat_interval_ms=100, heartbeat_timeout_ms=500)
    wd.start()
    try:
        wd.install_signal_handlers()
        wd.acquire("alice")
        assert gpio.get_ptt() is True

        # Invoke installed SIGINT wrapper directly -> must drop PTT AND chain previous handler
        current_handler = signal.getsignal(signal.SIGINT)
        assert callable(current_handler)
        current_handler(signal.SIGINT, None)

        assert gpio.get_ptt() is False
        assert wd.status().mode == PttMode.IDLE
        assert called_prev == [signal.SIGINT]

        # Re-acquire and verify stop() also forces PTT OFF
        wd.acquire("alice")
        assert gpio.get_ptt() is True
    finally:
        wd.stop()
        signal.signal(signal.SIGINT, prev_sigint)

    assert gpio.get_ptt() is False
