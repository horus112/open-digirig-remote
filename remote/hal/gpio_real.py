"""Raspberry Pi GPIO implementation (Active-High -> Optocoupler -> Active-Low on RT95).

Pi-specific libraries (`gpiod` / `gpiozero`) are imported lazily inside `setup()`
so this module can be safely imported on Windows/macOS development machines.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from remote.hal.interfaces import GpioHAL, GpioInterlockError, HalError

logger = logging.getLogger(__name__)

MIN_PULSE_MS = 50
MAX_PULSE_MS = 500


class GpioReal(GpioHAL):
    """Fail-safe Raspberry Pi GPIO controller using `gpiod` v2 (fallback `gpiozero`)."""

    is_mock = False

    def __init__(
        self,
        *,
        chip_path: str = "/dev/gpiochip0",
        ptt_pin: int = 17,
        up_pin: int = 27,
        down_pin: int = 22,
        default_pulse_ms: int = 120,
    ) -> None:
        self._chip_path = chip_path
        self._ptt_pin = ptt_pin
        self._up_pin = up_pin
        self._down_pin = down_pin
        self._default_pulse_ms = default_pulse_ms

        self._lock = threading.RLock()
        self._backend: str | None = None
        self._gpiod_request: Any = None
        self._gpiod_value_cls: Any = None
        self._gpiozero_devices: dict[int, Any] = {}
        self._initialized = False
        self._ptt_active = False
        self._pulsing = False

    def setup(self) -> None:
        with self._lock:
            if self._initialized:
                return
            try:
                import gpiod  # type: ignore[import-not-found]
                from gpiod.line import Direction, Value  # type: ignore[import-not-found]

                line_cfg = {
                    self._ptt_pin: gpiod.LineSettings(
                        direction=Direction.OUTPUT, output_value=Value.INACTIVE
                    ),
                    self._up_pin: gpiod.LineSettings(
                        direction=Direction.OUTPUT, output_value=Value.INACTIVE
                    ),
                    self._down_pin: gpiod.LineSettings(
                        direction=Direction.OUTPUT, output_value=Value.INACTIVE
                    ),
                }
                self._gpiod_request = gpiod.request_lines(
                    self._chip_path,
                    consumer="rt95-remote",
                    config=line_cfg,
                )
                self._gpiod_value_cls = Value
                self._backend = "gpiod"
            except ImportError:
                try:
                    from gpiozero import OutputDevice  # type: ignore[import-not-found]
                except ImportError as exc:
                    raise HalError(
                        "Neither `gpiod` nor `gpiozero` is installed. "
                        "Install Raspberry Pi extras (`pip install .[pi]`) on Linux, "
                        "or set MOCK_HARDWARE=true for PC development."
                    ) from exc
                for pin in (self._ptt_pin, self._up_pin, self._down_pin):
                    self._gpiozero_devices[pin] = OutputDevice(
                        pin, active_high=True, initial_value=False
                    )
                self._backend = "gpiozero"

            self._ptt_active = False
            self._pulsing = False
            self._initialized = True

    def _write_pin(self, pin: int, active: bool) -> None:
        if not self._initialized:
            raise HalError("GPIO is not initialized; call setup() first")
        if self._backend == "gpiod":
            val = (
                self._gpiod_value_cls.ACTIVE
                if active
                else self._gpiod_value_cls.INACTIVE
            )
            self._gpiod_request.set_value(pin, val)
        elif self._backend == "gpiozero":
            dev = self._gpiozero_devices[pin]
            if active:
                dev.on()
            else:
                dev.off()

    def cleanup(self) -> None:
        with self._lock:
            if not self._initialized:
                return
            # Fail-safe: force every output LOW before releasing lines.
            for pin in (self._ptt_pin, self._up_pin, self._down_pin):
                try:
                    self._write_pin(pin, False)
                except Exception:
                    logger.warning("Failed to drive GPIO pin %d LOW during cleanup", pin, exc_info=True)
            self._ptt_active = False
            self._pulsing = False

            if self._backend == "gpiod" and self._gpiod_request is not None:
                try:
                    self._gpiod_request.release()
                finally:
                    self._gpiod_request = None
            elif self._backend == "gpiozero":
                for dev in self._gpiozero_devices.values():
                    try:
                        dev.close()
                    except Exception:
                        logger.debug("Failed to close gpiozero device cleanly", exc_info=True)
                self._gpiozero_devices.clear()

            self._backend = None
            self._initialized = False

    def set_ptt(self, active: bool) -> None:
        with self._lock:
            if not self._initialized:
                if not active:
                    self._ptt_active = False
                    return
                raise HalError("GPIO is not initialized; call setup() first")
            # Releasing PTT MUST always succeed immediately regardless of interlocks.
            if not active:
                self._write_pin(self._ptt_pin, False)
                self._ptt_active = False
                return
            if self._pulsing:
                raise GpioInterlockError("cannot assert PTT while UP/DOWN pulse is active")
            self._write_pin(self._ptt_pin, True)
            self._ptt_active = True

    def get_ptt(self) -> bool:
        with self._lock:
            return self._ptt_active

    def is_pulsing(self) -> bool:
        with self._lock:
            return self._pulsing

    def _pulse(self, pin: int, name: str, duration_ms: int | None) -> None:
        ms = self._default_pulse_ms if duration_ms is None else duration_ms
        if not MIN_PULSE_MS <= ms <= MAX_PULSE_MS:
            raise ValueError(f"pulse duration {ms} ms outside {MIN_PULSE_MS}..{MAX_PULSE_MS} ms")

        with self._lock:
            if not self._initialized:
                raise HalError("GPIO is not initialized; call setup() first")
            if self._ptt_active:
                raise GpioInterlockError(f"cannot pulse {name} while PTT is active")
            if self._pulsing:
                raise GpioInterlockError(f"cannot pulse {name} while another pulse is active")
            self._pulsing = True
            self._write_pin(pin, True)

        try:
            time.sleep(ms / 1000.0)
        finally:
            with self._lock:
                try:
                    self._write_pin(pin, False)
                finally:
                    self._pulsing = False

    def pulse_up(self, duration_ms: int | None = None) -> None:
        self._pulse(self._up_pin, "UP", duration_ms)

    def pulse_down(self, duration_ms: int | None = None) -> None:
        self._pulse(self._down_pin, "DOWN", duration_ms)
