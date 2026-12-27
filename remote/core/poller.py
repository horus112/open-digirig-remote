"""Async background poller for radio status/state, PTT countdown, and audio levels."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from remote.core.service import TransceiverService

logger = logging.getLogger(__name__)


class RadioPoller:
    """Runs non-blocking background telemetry loops for connected WebSocket clients."""

    def __init__(
        self,
        service: TransceiverService,
        *,
        status_period_s: float = 1.0,
        snapshot_period_s: float = 2.0,
        ptt_tick_period_s: float = 1.0,
        audio_level_period_s: float = 0.05,
        calibration_tick_period_s: float = 0.25,
    ) -> None:
        self._service = service
        self._status_period_s = max(0.1, status_period_s)
        self._snapshot_period_s = max(0.2, snapshot_period_s)
        self._ptt_tick_period_s = max(0.1, ptt_tick_period_s)
        self._audio_level_period_s = max(0.03, audio_level_period_s)
        self._calibration_tick_period_s = max(0.1, calibration_tick_period_s)
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks = [
            asyncio.create_task(self._status_loop(), name="rt95-poll-status"),
            asyncio.create_task(self._snapshot_loop(), name="rt95-poll-snapshot"),
            asyncio.create_task(self._ptt_ticker_loop(), name="rt95-ptt-ticker"),
            asyncio.create_task(self._audio_level_loop(), name="rt95-audio-level"),
            asyncio.create_task(self._calibration_ticker_loop(), name="rt95-calibration-ticker"),
        ]

    async def stop(self) -> None:
        self._running = False
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _status_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._status_period_s)
            if self._service.watchdog.is_tx_active():
                continue
            try:
                await self._service.poll_status_once()
            except Exception:
                logger.debug("Status poll failed", exc_info=True)

    async def _snapshot_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._snapshot_period_s)
            if self._service.watchdog.is_tx_active():
                continue
            try:
                await self._service.refresh_snapshot()
            except Exception:
                logger.debug("Snapshot poll failed", exc_info=True)

    async def _ptt_ticker_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._ptt_tick_period_s)
            if self._service.watchdog.is_tx_active() and self._service.has_subscribers():
                try:
                    await self._service.broadcast("ptt.state", self._service.watchdog.status().to_dict())
                except Exception:
                    logger.debug("PTT ticker broadcast failed", exc_info=True)

    async def _audio_level_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._audio_level_period_s)
            if not self._service.has_subscribers():
                continue
            try:
                await self._service.broadcast("audio.level", self._service.get_audio_level_dict())
            except Exception:
                logger.debug("Audio level broadcast failed", exc_info=True)

    async def _calibration_ticker_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._calibration_tick_period_s)
            if self._service.calibration.is_active and self._service.has_subscribers():
                try:
                    await self._service.broadcast(
                        "calibration.state",
                        self._service.calibration.status().to_dict(),
                    )
                except Exception:
                    logger.debug("Calibration ticker broadcast failed", exc_info=True)
