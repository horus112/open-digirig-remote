"""In-memory GPIO mock mirroring GpioReal interlocks and timing behavior."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from remote.hal.gpio_real import MAX_PULSE_MS, MIN_PULSE_MS
from remote.hal.interfaces import GpioEvent, GpioHAL, GpioInterlockError, HalError


class GpioMock(GpioHAL):
    """Hardware-free GPIO controller with full interlock validation and event audit log."""

    is_mock = True

    def __init__(
        self,
        *,
        ptt_pin: int = 17,
        up_pin: int = 27,
        down_pin: int = 22,
        default_pulse_ms: int = 120,
        on_pulse: Callable[[str], None] | None = None,
    ) -> None:
        self._ptt_pin = ptt_pin
        self._up_pin = up_pin
        self._down_pin = down_pin
        self._default_pulse_ms = default_pulse_ms
        self._on_pulse = on_pulse

        self._lock = threading.RLock()
        self._initialized = False
        self._pins: dict[int, bool] = {
            ptt_pin: False,
            up_pin: False,
            down_pin: False,
        }
        self._pulsing = False
        self._events: list[GpioEvent] = []

    @property
    def events(self) -> list[GpioEvent]:
        with self._lock:
            return list(self._events)

    def pin_state(self, pin: int) -> bool:
        with self._lock:
            return self._pins[pin]

    def setup(self) -> None:
        with self._lock:
            for pin in self._pins:
                self._pins[pin] = False
            self._pulsing = False
            self._initialized = True

    def cleanup(self) -> None:
        with self._lock:
            if self._pins[self._ptt_pin]:
                self._events.append(
                    GpioEvent(
                        pin=self._ptt_pin,
                        button="PTT",
                        active=False,
                        timestamp=time.monotonic(),
                    )
                )
            for pin in self._pins:
                self._pins[pin] = False
            self._pulsing = False
            self._initialized = False

    def set_ptt(self, active: bool) -> None:
        with self._lock:
            if not self._initialized:
                if not active:
                    self._pins[self._ptt_pin] = False
                    return
                raise HalError("GPIO mock is not initialized; call setup() first")
            if not active:
                if self._pins[self._ptt_pin]:
                    self._pins[self._ptt_pin] = False
                    self._events.append(
                        GpioEvent(
                            pin=self._ptt_pin,
                            button="PTT",
                            active=False,
                            timestamp=time.monotonic(),
                        )
                    )
                return
            if self._pulsing:
                raise GpioInterlockError("cannot assert PTT while UP/DOWN pulse is active")
            if not self._pins[self._ptt_pin]:
                self._pins[self._ptt_pin] = True
                self._events.append(
                    GpioEvent(
                        pin=self._ptt_pin,
                        button="PTT",
                        active=True,
                        timestamp=time.monotonic(),
                    )
                )

    def get_ptt(self) -> bool:
        with self._lock:
            return self._pins[self._ptt_pin]

    def is_pulsing(self) -> bool:
        with self._lock:
            return self._pulsing

    def _pulse(self, pin: int, name: str, duration_ms: int | None) -> None:
        ms = self._default_pulse_ms if duration_ms is None else duration_ms
        if not MIN_PULSE_MS <= ms <= MAX_PULSE_MS:
            raise ValueError(f"pulse duration {ms} ms outside {MIN_PULSE_MS}..{MAX_PULSE_MS} ms")

        with self._lock:
            if not self._initialized:
                raise HalError("GPIO mock is not initialized; call setup() first")
            if self._pins[self._ptt_pin]:
                raise GpioInterlockError(f"cannot pulse {name} while PTT is active")
            if self._pulsing:
                raise GpioInterlockError(f"cannot pulse {name} while another pulse is active")
            self._pulsing = True
            self._pins[pin] = True
            self._events.append(
                GpioEvent(
                    pin=pin,
                    button=name,
                    active=True,
                    duration_ms=ms,
                    timestamp=time.monotonic(),
                )
            )

        try:
            time.sleep(ms / 1000.0)
            if self._on_pulse is not None:
                self._on_pulse(name)
        finally:
            with self._lock:
                self._pins[pin] = False
                self._pulsing = False
                self._events.append(
                    GpioEvent(
                        pin=pin,
                        button=name,
                        active=False,
                        duration_ms=ms,
                        timestamp=time.monotonic(),
                    )
                )

    def pulse_up(self, duration_ms: int | None = None) -> None:
        self._pulse(self._up_pin, "UP", duration_ms)

    def pulse_down(self, duration_ms: int | None = None) -> None:
        self._pulse(self._down_pin, "DOWN", duration_ms)
