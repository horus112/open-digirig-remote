"""Real RT95 / AT-778UV RadioHAL wrapping `console/at778/radio.py`.

All blocking pyserial I/O runs on a single dedicated `SerialWorker` thread with
priority scheduling and EEPROM write pacing so the FastAPI / WebRTC / Watchdog
event loop is never blocked by serial timeouts or retries.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, TypeVar

from remote.hal._at778_compat import at778_radio as r
from remote.hal.interfaces import (
    BusHealth,
    PowerLevel,
    RadioHAL,
    RadioSnapshot,
    RadioStatus,
    SlotName,
    ToneState,
    validate_v1_offset,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

PRIORITY_WRITE = 10
PRIORITY_READ = 20
PRIORITY_POLL = 30


@dataclass(order=True)
class _QueuedTask:
    priority: int
    seq: int
    fn: Callable[[], Any] = None  # type: ignore[assignment]
    future: Future = None  # type: ignore[assignment]
    is_codeplug_write: bool = False
    is_stop: bool = False


class SerialWorker:
    """Single-threaded prioritized executor for synchronous serial mic-bus operations."""

    def __init__(self, write_interval_s: float = r.WRITE_INTERVAL) -> None:
        self._write_interval_s = max(0.0, write_interval_s)
        self._queue: queue.PriorityQueue[_QueuedTask] = queue.PriorityQueue()
        self._seq = itertools.count()
        self._stop_event = threading.Event()
        self._last_write_at = 0.0
        self._started = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="rt95-serial-worker",
                daemon=True,
            )
            self._started = True
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            if not self._started:
                return
            self._stop_event.set()
            self._queue.put(
                _QueuedTask(priority=0, seq=next(self._seq), is_stop=True)
            )
            thread = self._thread
            self._started = False
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def submit(
        self,
        fn: Callable[[], T],
        *,
        priority: int = PRIORITY_READ,
        is_codeplug_write: bool = False,
    ) -> Future[T]:
        if not self._started:
            raise RuntimeError("SerialWorker is not running; call connect() first")
        fut: Future[T] = Future()
        self._queue.put(
            _QueuedTask(
                priority=priority,
                seq=next(self._seq),
                fn=fn,
                future=fut,
                is_codeplug_write=is_codeplug_write,
            )
        )
        return fut

    async def submit_async(
        self,
        fn: Callable[[], T],
        *,
        priority: int = PRIORITY_READ,
        is_codeplug_write: bool = False,
    ) -> T:
        fut = self.submit(fn, priority=priority, is_codeplug_write=is_codeplug_write)
        return await asyncio.wrap_future(fut)

    def _run(self) -> None:
        while True:
            task = self._queue.get()
            if task.is_stop:
                self._queue.task_done()
                break
            try:
                if task.is_codeplug_write and self._write_interval_s > 0.0:
                    elapsed = time.monotonic() - self._last_write_at
                    remaining = self._write_interval_s - elapsed
                    if remaining > 0.0 and self._stop_event.wait(remaining):
                        task.future.set_exception(
                            RuntimeError("SerialWorker stopped before write executed")
                        )
                        self._queue.task_done()
                        break
                result = task.fn()
                if task.is_codeplug_write:
                    self._last_write_at = time.monotonic()
                if not task.future.done():
                    task.future.set_result(result)
            except BaseException as exc:  # noqa: BLE001
                if not task.future.done():
                    task.future.set_exception(exc)
            finally:
                self._queue.task_done()


def _decode_tone(rec: bytes, rx: bool) -> ToneState:
    mode_code = r.record_tone_mode(rec, rx)
    mode = r.TONE_MODES.get(mode_code, "off")
    if mode == "ctcss":
        return ToneState(mode="ctcss", ctcss_tenths=r.record_ctcss(rec, rx))
    if mode == "dcs":
        dcs = r.record_dcs(rec, rx)
        if dcs is not None:
            return ToneState(mode="dcs", dcs_code=dcs["code"], dcs_invert=bool(dcs["invert"]))
    return ToneState(mode="off")


class RadioReal(RadioHAL):
    """Production RadioHAL backed by `console/at778/radio.py` and `SerialWorker`."""

    is_mock = False

    def __init__(
        self,
        port: str,
        *,
        timeout: float = 0.6,
        retries: int = r.RETRIES,
        write_interval_s: float = r.WRITE_INTERVAL,
        radio_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._port = port
        self._timeout = timeout
        self._retries = retries
        self._radio_factory = radio_factory or r.Radio
        self._worker = SerialWorker(write_interval_s=write_interval_s)
        self._rig: Any | None = None
        self._ident: dict[str, str] = {"model": "", "version": ""}
        self._health_lock = threading.Lock()
        self._connected = False
        self._consecutive_failures = 0
        self._last_ok_at: float | None = None
        self._last_error: str | None = None

    def connect(self) -> None:
        if self._rig is not None:
            return
        self._worker.start()
        try:
            self._rig = self._worker.submit(
                lambda: self._radio_factory(
                    self._port, timeout=self._timeout, retries=self._retries
                ),
                priority=PRIORITY_READ,
            ).result()
            self._ident = self._execute(lambda rig: rig.identify(), priority=PRIORITY_READ)
            with self._health_lock:
                self._connected = True
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        rig = self._rig
        self._rig = None
        with self._health_lock:
            self._connected = False
        if rig is not None:
            try:
                if self._worker._started:
                    self._worker.submit(rig.close, priority=PRIORITY_WRITE).result(timeout=2.0)
                else:
                    rig.close()
            except Exception:
                logger.debug("Failed to close serial rig cleanly", exc_info=True)
        self._worker.stop()

    def _require_rig(self) -> Any:
        if self._rig is None:
            raise r.RadioError("radio is not connected")
        return self._rig

    def _record_ok(self) -> None:
        with self._health_lock:
            self._consecutive_failures = 0
            self._last_ok_at = time.monotonic()
            self._last_error = None

    def _record_error(self, exc: Exception) -> None:
        with self._health_lock:
            self._consecutive_failures += 1
            self._last_error = str(exc)

    def _execute(
        self,
        fn: Callable[[Any], T],
        *,
        priority: int = PRIORITY_READ,
        is_codeplug_write: bool = False,
    ) -> T:
        rig = self._require_rig()

        def wrapped() -> T:
            try:
                result = fn(rig)
            except (r.RadioError, OSError) as exc:
                self._record_error(exc)
                raise
            self._record_ok()
            return result

        return self._worker.submit(
            wrapped, priority=priority, is_codeplug_write=is_codeplug_write
        ).result()

    async def execute_async(
        self,
        fn: Callable[[Any], T],
        *,
        priority: int = PRIORITY_READ,
        is_codeplug_write: bool = False,
    ) -> T:
        """Async wrapper around SerialWorker for Phase 2 FastAPI handlers."""
        rig = self._require_rig()

        def wrapped() -> T:
            try:
                result = fn(rig)
            except (r.RadioError, OSError) as exc:
                self._record_error(exc)
                raise
            self._record_ok()
            return result

        return await self._worker.submit_async(
            wrapped, priority=priority, is_codeplug_write=is_codeplug_write
        )

    def identify(self) -> dict[str, str]:
        self._ident = self._execute(lambda rig: rig.identify(), priority=PRIORITY_READ)
        return dict(self._ident)

    def get_status(self) -> RadioStatus:
        raw = self._execute(lambda rig: rig.status(), priority=PRIORITY_POLL)
        return RadioStatus(
            cos_a=bool(raw["cos_a"]),
            cos_b=bool(raw["cos_b"]),
            monitor=bool(raw["monitor"]),
        )

    def get_snapshot(self) -> RadioSnapshot:
        def _read_all(rig: Any) -> RadioSnapshot:
            with rig.bus.lock:
                settings = rig.read_block(r.ADDR_SETTINGS)
                live_block = rig.read_block(r.ADDR_LIVE)
                live = r.decode_live(settings, live_block)
                addr, _ = r.record_addr(live)
                rec = rig.read_block(addr) + rig.read_block(addr + r.BLOCK)
                status = rig.status()

            _, step_hz = r.settings_step(settings)
            other = live["other"]
            offset_hz = r.record_freq(rec, r.REC_OFFSET)
            raw_duplex = r.record_duplex(rec)
            # Effective simplex when offset is 0 Hz even if hardware duplex bit is '-'.
            effective_duplex = "simplex" if offset_hz == 0 else raw_duplex

            return RadioSnapshot(
                model=self._ident.get("model", ""),
                version=self._ident.get("version", ""),
                slot=live["slot"],
                vfo=bool(live["vfo"]),
                channel=live["channel"],
                band_limit=int(live["band_limit"]),
                dual_watch=bool(live["dual_watch"]),
                scanning=live["scanning"],
                frequency_hz=r.record_freq(rec, r.REC_FREQ),
                offset_hz=offset_hz,
                duplex=effective_duplex,
                bandwidth_hz=r.record_bandwidth(rec),
                power=r.record_power(rec),
                tx_tone=_decode_tone(rec, rx=False),
                rx_tone=_decode_tone(rec, rx=True),
                squelch=int(settings[r.SET_SQUELCH]),
                volume=int(settings[r.SET_VOLUME]),
                step_hz=step_hz,
                cos_a=bool(status["cos_a"]),
                cos_b=bool(status["cos_b"]),
                monitor=bool(status["monitor"]),
                other_slot=other["slot"],
                other_vfo=bool(other["vfo"]),
                other_channel=other["channel"],
            )

        return self._execute(_read_all, priority=PRIORITY_POLL)

    def set_frequency(self, hz: int) -> None:
        r.freq_to_bcd(hz)
        self._execute(
            lambda rig: rig.set_freq(hz),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_offset(self, hz: int, duplex: str | None = None) -> None:
        validated_hz, _ = validate_v1_offset(hz, duplex)
        self._execute(
            lambda rig: rig.set_offset(validated_hz),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_bandwidth(self, hz: int) -> None:
        if hz not in r.BANDWIDTH_CODES:
            raise ValueError(f"bandwidth must be one of {sorted(r.BANDWIDTH_CODES)}")
        self._execute(
            lambda rig: rig.set_bandwidth(hz),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_power(self, level: PowerLevel) -> None:
        if level not in r.POWER_CODES:
            raise ValueError(f"power must be one of {sorted(r.POWER_CODES)}")
        self._execute(
            lambda rig: rig.set_power(level),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_ctcss(self, tenths: int, rx: bool = False) -> None:
        r.ctcss_to_code(tenths)
        self._execute(
            lambda rig: rig.set_ctcss(tenths, rx=rx),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_dcs(self, code: int, rx: bool = False, invert: bool = False) -> None:
        r.dcs_to_wire(code)
        self._execute(
            lambda rig: rig.set_dcs(code, rx=rx, invert=invert),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_tone_off(self, rx: bool = False) -> None:
        self._execute(
            lambda rig: rig.set_tone_off(rx=rx),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_squelch(self, level: int) -> None:
        r._check_range("squelch", level, 0, r.SQUELCH_MAX)
        self._execute(
            lambda rig: rig.set_squelch(level),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def set_volume(self, level: int) -> None:
        r._check_range("volume", level, r.VOLUME_MIN, r.VOLUME_MAX)
        self._execute(
            lambda rig: rig.set_volume(level),
            priority=PRIORITY_WRITE,
            is_codeplug_write=True,
        )

    def select_slot(self, slot: SlotName) -> None:
        slot_upper = slot.upper()
        if slot_upper not in ("A", "B"):
            raise ValueError("slot must be A or B")
        self._execute(lambda rig: rig.select_slot(slot_upper), priority=PRIORITY_WRITE)

    def health(self) -> BusHealth:
        with self._health_lock:
            return BusHealth(
                connected=self._connected,
                mock=False,
                consecutive_failures=self._consecutive_failures,
                last_ok_at=self._last_ok_at,
                last_error=self._last_error,
            )
