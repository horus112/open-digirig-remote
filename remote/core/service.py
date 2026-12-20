"""Central TransceiverService coordinating HAL, PTT Watchdog, channels, and broadcasts."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from remote.config import Settings
from remote.core.state import (
    RadioStateStore,
    audio_level_to_dict,
    health_to_dict,
)
from remote.core.watchdog import PttStatus, PttWatchdog
from remote.hal._at778_compat import at778_radio as r
from remote.hal.factory import HardwareBundle
from remote.hal.interfaces import PowerLevel, SlotName
from remote.storage.models import Channel
from remote.storage.repository import ChannelRepository

logger = logging.getLogger(__name__)

BroadcastFn = Callable[[str, dict[str, Any]], Awaitable[None]]
SubscriberCountFn = Callable[[], int]


class TxActiveError(Exception):
    """Raised when a radio write or UP/DOWN pulse is attempted while transmitting."""

    def __init__(self, message: str = "Cannot modify radio or pulse UP/DOWN while TX is active") -> None:
        super().__init__(message)
        self.code = "TX_ACTIVE"
        self.message = message


class TransceiverService:
    """High-level async facade for REST and WebSocket endpoints."""

    def __init__(
        self,
        settings: Settings,
        hardware: HardwareBundle,
        watchdog: PttWatchdog,
        channels: ChannelRepository,
        *,
        broadcast_fn: BroadcastFn | None = None,
        subscriber_count_fn: SubscriberCountFn | None = None,
        on_ptt_off_fn: Callable[[], None] | None = None,
    ) -> None:
        self.settings = settings
        self.hardware = hardware
        self.watchdog = watchdog
        self.channels = channels
        self.state = RadioStateStore()
        self._broadcast_fn = broadcast_fn
        self._subscriber_count_fn = subscriber_count_fn
        self._on_ptt_off_fn = on_ptt_off_fn
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_event_loop(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        broadcast_fn: BroadcastFn | None = None,
        subscriber_count_fn: SubscriberCountFn | None = None,
    ) -> None:
        """Bind running asyncio loop so watchdog OS-thread callbacks broadcast safely."""
        self._loop = loop
        if broadcast_fn is not None:
            self._broadcast_fn = broadcast_fn
        if subscriber_count_fn is not None:
            self._subscriber_count_fn = subscriber_count_fn
        self.watchdog.set_callbacks(
            on_state_change=self._on_watchdog_state_change,
            on_forced_off=self._on_watchdog_forced_off,
        )

    def has_subscribers(self) -> bool:
        if self._subscriber_count_fn is None:
            return False
        return self._subscriber_count_fn() > 0

    async def broadcast(self, msg_type: str, payload: dict[str, Any]) -> None:
        if self._broadcast_fn is not None:
            await self._broadcast_fn(msg_type, payload)

    def _schedule_broadcast(self, msg_type: str, payload: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or self._broadcast_fn is None:
            return

        def _dispatch() -> None:
            asyncio.create_task(self.broadcast(msg_type, payload))

        try:
            loop.call_soon_threadsafe(_dispatch)
        except RuntimeError:
            logger.debug("Event loop closed while scheduling broadcast %s", msg_type)

    def _on_watchdog_state_change(self, status: PttStatus) -> None:
        if not status.active and self._on_ptt_off_fn is not None:
            try:
                self._on_ptt_off_fn()
            except Exception:
                logger.debug("on_ptt_off_fn hook failed", exc_info=True)
        self._schedule_broadcast("ptt.state", status.to_dict())

    def _on_watchdog_forced_off(self, reason: str, status: PttStatus) -> None:
        self._schedule_broadcast(
            "ptt.forced_off",
            {"reason": reason, "ptt": status.to_dict()},
        )

    def _guard_not_transmitting(self) -> None:
        if self.watchdog.is_tx_active():
            raise TxActiveError()

    async def refresh_snapshot(self, *, broadcast_delta: bool = True) -> dict[str, Any]:
        snap = await asyncio.to_thread(self.hardware.radio.get_snapshot)
        delta = self.state.update_snapshot(snap)
        if delta and broadcast_delta:
            await self.broadcast("state.delta", {"radio": delta})
        return self.state.as_dict()

    async def poll_status_once(self) -> dict[str, Any]:
        status = await asyncio.to_thread(self.hardware.radio.get_status)
        delta = self.state.update_status(status)
        if delta:
            await self.broadcast("state.delta", {"radio": delta})
        return delta

    def get_audio_level_dict(self) -> dict[str, Any]:
        return audio_level_to_dict(
            self.hardware.audio.get_rx_level(),
            self.hardware.audio.get_tx_level(),
            cos_open=self.state.is_cos_open(),
        )

    def get_full_state(self) -> dict[str, Any]:
        return {
            "radio": self.state.as_dict(),
            "ptt": self.watchdog.status().to_dict(),
            "active_channel_id": self.state.active_channel_id,
            "audio": {
                "level": self.get_audio_level_dict(),
                "sample_rate": self.hardware.audio.sample_rate,
                "mock": self.hardware.audio.is_mock,
            },
            "health": health_to_dict(self.hardware.radio.health()),
        }

    def get_health_payload(self, *, active_clients: int = 0) -> dict[str, Any]:
        radio_health = self.hardware.radio.health()
        ptt = self.watchdog.status()
        return {
            "ok": radio_health.connected and radio_health.consecutive_failures < 3,
            "hardware_mode": "mock" if self.hardware.mock_mode else "real",
            "radio": health_to_dict(radio_health),
            "gpio": {
                "mock": self.hardware.gpio.is_mock,
                "ptt_active": self.hardware.gpio.get_ptt(),
                "pulsing": self.hardware.gpio.is_pulsing(),
            },
            "ptt": ptt.to_dict(),
            "audio": {
                "mock": self.hardware.audio.is_mock,
                "sample_rate": self.hardware.audio.sample_rate,
            },
            "active_clients": active_clients,
        }

    def get_public_config(self) -> dict[str, Any]:
        return {
            "mock_hardware": self.hardware.mock_mode,
            "ptt_heartbeat_interval_ms": self.settings.ptt_heartbeat_interval_ms,
            "ptt_heartbeat_timeout_ms": self.settings.ptt_heartbeat_timeout_ms,
            "ptt_max_duration_s": self.settings.ptt_max_duration_s,
            "ptt_lockout_cooldown_s": self.settings.ptt_lockout_cooldown_s,
            "gpio_pulse_ms": self.settings.gpio_pulse_ms,
            "supported_duplex": ["simplex", "-"],
            "bandwidths_hz": sorted(r.BANDWIDTH_CODES.keys()),
            "powers": list(r.POWER_CODES.keys()),
            "ctcss_tones_tenths": list(r.CTCSS_TONES),
            "squelch_range": [0, r.SQUELCH_MAX],
            "volume_range": [r.VOLUME_MIN, r.VOLUME_MAX],
            "band_limits": {
                str(k): [[lo, hi] for lo, hi in ranges]
                for k, ranges in r.BAND_LIMITS.items()
            },
            "auth_required": bool(self.settings.auth_token),
        }

    # --- Radio control commands (all non-blocking + TX-interlocked) ---

    async def set_frequency(self, hz: int) -> dict[str, Any]:
        self._guard_not_transmitting()
        await asyncio.to_thread(self.hardware.radio.set_frequency, hz)
        self.state.set_active_channel_id(None)
        return await self.refresh_snapshot()

    async def set_offset(self, hz: int, duplex: str | None = None) -> dict[str, Any]:
        self._guard_not_transmitting()
        await asyncio.to_thread(self.hardware.radio.set_offset, hz, duplex)
        self.state.set_active_channel_id(None)
        return await self.refresh_snapshot()

    async def set_bandwidth(self, hz: int) -> dict[str, Any]:
        self._guard_not_transmitting()
        await asyncio.to_thread(self.hardware.radio.set_bandwidth, hz)
        return await self.refresh_snapshot()

    async def set_power(self, level: PowerLevel) -> dict[str, Any]:
        self._guard_not_transmitting()
        await asyncio.to_thread(self.hardware.radio.set_power, level)
        return await self.refresh_snapshot()

    async def set_squelch(self, level: int) -> dict[str, Any]:
        self._guard_not_transmitting()
        await asyncio.to_thread(self.hardware.radio.set_squelch, level)
        return await self.refresh_snapshot()

    async def set_volume(self, level: int) -> dict[str, Any]:
        self._guard_not_transmitting()
        await asyncio.to_thread(self.hardware.radio.set_volume, level)
        return await self.refresh_snapshot()

    async def set_tone(
        self,
        *,
        direction: str,
        mode: str,
        ctcss_tenths: int | None = None,
        dcs_code: int | None = None,
        dcs_invert: bool = False,
    ) -> dict[str, Any]:
        self._guard_not_transmitting()
        dir_norm = direction.lower()
        if dir_norm not in ("tx", "rx"):
            raise ValueError("direction must be 'tx' or 'rx'")
        rx = dir_norm == "rx"

        mode_norm = mode.lower()
        if mode_norm == "off":
            await asyncio.to_thread(self.hardware.radio.set_tone_off, rx)
        elif mode_norm == "ctcss":
            if ctcss_tenths is None:
                raise ValueError("ctcss_tenths is required for mode='ctcss'")
            await asyncio.to_thread(self.hardware.radio.set_ctcss, ctcss_tenths, rx)
        elif mode_norm == "dcs":
            if dcs_code is None:
                raise ValueError("dcs_code is required for mode='dcs'")
            await asyncio.to_thread(self.hardware.radio.set_dcs, dcs_code, rx, dcs_invert)
        else:
            raise ValueError("mode must be 'off', 'ctcss', or 'dcs'")

        return await self.refresh_snapshot()

    async def select_slot(self, slot: SlotName) -> dict[str, Any]:
        self._guard_not_transmitting()
        await asyncio.to_thread(self.hardware.radio.select_slot, slot)
        self.state.set_active_channel_id(None)
        return await self.refresh_snapshot()

    async def pulse_gpio(self, button: str, duration_ms: int | None = None) -> dict[str, Any]:
        self._guard_not_transmitting()
        btn = button.lower()
        if btn == "up":
            await asyncio.to_thread(self.hardware.gpio.pulse_up, duration_ms)
        elif btn == "down":
            await asyncio.to_thread(self.hardware.gpio.pulse_down, duration_ms)
        else:
            raise ValueError("button must be 'up' or 'down'")
        self.state.set_active_channel_id(None)
        return await self.refresh_snapshot()

    async def tune_channel(self, channel_id: int) -> tuple[Channel, dict[str, Any]]:
        self._guard_not_transmitting()
        channel = self.channels.get_channel(channel_id)
        if channel is None:
            raise KeyError(f"channel {channel_id} not found")

        def _apply_channel() -> None:
            rig = self.hardware.radio
            rig.set_frequency(channel.rx_hz)
            rig.set_offset(channel.offset_hz, channel.duplex)
            rig.set_bandwidth(channel.bandwidth_hz)
            rig.set_power(channel.power)

            if channel.tx_tone_mode == "ctcss" and channel.tx_ctcss_tenths is not None:
                rig.set_ctcss(channel.tx_ctcss_tenths, rx=False)
            elif channel.tx_tone_mode == "dcs" and channel.tx_dcs_code is not None:
                rig.set_dcs(channel.tx_dcs_code, rx=False, invert=channel.tx_dcs_invert)
            else:
                rig.set_tone_off(rx=False)

            if channel.rx_tone_mode == "ctcss" and channel.rx_ctcss_tenths is not None:
                rig.set_ctcss(channel.rx_ctcss_tenths, rx=True)
            elif channel.rx_tone_mode == "dcs" and channel.rx_dcs_code is not None:
                rig.set_dcs(channel.rx_dcs_code, rx=True, invert=channel.rx_dcs_invert)
            else:
                rig.set_tone_off(rx=True)

        await asyncio.to_thread(_apply_channel)
        self.state.set_active_channel_id(channel.id)
        radio_state = await self.refresh_snapshot(broadcast_delta=False)
        await self.broadcast(
            "state.delta",
            {"radio": radio_state, "active_channel_id": channel.id},
        )
        return channel, radio_state

    # --- PTT Watchdog facade ---

    def ptt_acquire(self, client_id: str) -> PttStatus:
        return self.watchdog.acquire(client_id, is_vfo=self.state.is_vfo())

    def ptt_heartbeat(self, client_id: str, seq: int | None = None) -> PttStatus:
        return self.watchdog.heartbeat(client_id, seq=seq)

    def ptt_release(self, client_id: str) -> PttStatus:
        return self.watchdog.release(client_id)

    def ptt_emergency_stop(self, actor_client_id: str | None = None) -> PttStatus:
        return self.watchdog.emergency_stop(
            reason="emergency_stop", actor_client_id=actor_client_id
        )
