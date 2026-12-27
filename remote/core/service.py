"""Central TransceiverService coordinating HAL, PTT Watchdog, channels, and broadcasts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from remote.config import Settings
from remote.core.audio_optimizer import analyze_rx_audio, recommend_rx_settings
from remote.core.calibration import AudioCalibrationController, CalibrationStatus
from remote.core.state import (
    RadioStateStore,
    audio_level_to_dict,
    health_to_dict,
)
from remote.core.watchdog import PttDeniedError, PttStatus, PttWatchdog
from remote.hal._at778_compat import at778_radio as r
from remote.hal.backends import (
    SwappableAudioProxy,
    SwappablePttProxy,
    UnsupportedCapabilityError,
)
from remote.hal.factory import HardwareBundle, create_hardware_for_profile
from remote.hal.interfaces import AudioLevel, PowerLevel, SlotName
from remote.storage.audio_settings import AudioSettingsStore
from remote.storage.models import Channel
from remote.storage.profiles import (
    DeviceProfile,
    DeviceProfileCreate,
    DeviceProfileUpdate,
    ProfileRepository,
    build_default_rt95_profile,
)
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
        calibration: AudioCalibrationController | None = None,
        audio_settings: AudioSettingsStore | None = None,
        profiles: ProfileRepository | None = None,
        ptt_proxy: SwappablePttProxy | None = None,
        audio_proxy: SwappableAudioProxy | None = None,
        rx_level_provider: Callable[[], AudioLevel] | None = None,
        broadcast_fn: BroadcastFn | None = None,
        subscriber_count_fn: SubscriberCountFn | None = None,
        on_ptt_off_fn: Callable[[], None] | None = None,
        on_dsp_reset_fn: Callable[[], None] | None = None,
        raw_rx_capture_fn: Callable[[float], Awaitable[list[bytes]]] | None = None,
        on_stop_rx_fn: Callable[[], None] | None = None,
        on_start_rx_fn: Callable[[], bool] | None = None,
        hardware_builder: Callable[[DeviceProfile, Settings], HardwareBundle] | None = None,
    ) -> None:
        self.settings = settings
        self.hardware = hardware
        self.watchdog = watchdog
        self.channels = channels
        self.profiles = profiles
        self._ptt_proxy = ptt_proxy
        self._audio_proxy = audio_proxy
        self._on_stop_rx_fn = on_stop_rx_fn
        self._on_start_rx_fn = on_start_rx_fn
        self._hardware_builder = hardware_builder or create_hardware_for_profile
        self._active_profile: DeviceProfile | None = None
        self._profile_switch_lock = asyncio.Lock()
        self._atu_tune_lock = asyncio.Lock()
        self._last_polled_swr: float | None = None
        self._rigctld_status_provider: Callable[[], dict[str, Any]] | None = None
        self._current_mode: str = "FM"
        self.audio_settings = audio_settings or AudioSettingsStore(
            settings.resolved_audio_settings_path()
        )
        self.calibration = calibration or AudioCalibrationController(
            hardware.audio,
            watchdog,
            heartbeat_timeout_ms=settings.ptt_heartbeat_timeout_ms,
        )
        self.state = RadioStateStore()
        self._rx_level_provider = rx_level_provider
        self._broadcast_fn = broadcast_fn
        self._subscriber_count_fn = subscriber_count_fn
        self._on_ptt_off_fn = on_ptt_off_fn
        self._on_dsp_reset_fn = on_dsp_reset_fn
        self._raw_rx_capture_fn = raw_rx_capture_fn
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
        self.calibration.set_callback(self._on_calibration_state_change)
        self._bind_spectrum_callback(self.hardware.radio)

    def _bind_spectrum_callback(self, radio: Any) -> None:
        setter = getattr(radio, "set_spectrum_callback", None)
        if callable(setter):
            setter(self._on_spectrum_frame)

    def _unbind_spectrum_callback(self, radio: Any) -> None:
        setter = getattr(radio, "set_spectrum_callback", None)
        if callable(setter):
            with contextlib.suppress(Exception):
                setter(None)

    def _on_spectrum_frame(self, frame_dict: dict[str, Any]) -> None:
        """Thread-safe callback invoked by CI-V / Mock spectrum reader at <=12 FPS."""
        if not self.has_subscribers():
            return
        self._schedule_broadcast("spectrum.frame", frame_dict)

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
        if not status.active:
            self.calibration.on_ptt_dropped()
            if self._on_ptt_off_fn is not None:
                try:
                    self._on_ptt_off_fn()
                except Exception:
                    logger.debug("on_ptt_off_fn hook failed", exc_info=True)
        self._schedule_broadcast("ptt.state", status.to_dict())

    def _on_calibration_state_change(self, status: CalibrationStatus) -> None:
        self._schedule_broadcast("calibration.state", status.to_dict())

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
        if self.watchdog.is_tx_active() and self.get_active_device_profile().capabilities.swr_meter:
            get_swr_fn = getattr(self.hardware.radio, "get_swr", None)
            if callable(get_swr_fn):
                with contextlib.suppress(Exception):
                    swr = await asyncio.to_thread(get_swr_fn)
                    if swr is not None and swr != self._last_polled_swr:
                        self._last_polled_swr = swr
                        delta["swr"] = swr
        if delta:
            await self.broadcast("state.delta", {"radio": delta})
        return delta

    def get_audio_level_dict(self) -> dict[str, Any]:
        rx_level = (
            self._rx_level_provider()
            if self._rx_level_provider is not None
            else self.hardware.audio.get_rx_level()
        )
        cos_open = self.state.is_cos_open()
        cos_backend = getattr(self.hardware, "cos", None)
        if cos_backend is not None and getattr(cos_backend, "driver_name", "cat_poll") != "cat_poll":
            cos_open = bool(cos_backend.is_cos_open())
        return audio_level_to_dict(
            rx_level,
            self.hardware.audio.get_tx_level(),
            cos_open=cos_open,
        )

    def get_active_device_profile(self) -> DeviceProfile:
        if self._active_profile is not None:
            return self._active_profile
        if self.profiles is not None:
            active = self.profiles.get_active_profile()
            if active is not None:
                self._active_profile = active
                return active
        fallback = build_default_rt95_profile(self.settings)
        return DeviceProfile(id=0, is_default=True, is_active=True, **fallback.model_dump())

    def set_active_device_profile_cache(self, profile: DeviceProfile) -> None:
        self._active_profile = profile

    def set_rigctld_status_provider(self, provider: Callable[[], dict[str, Any]] | None) -> None:
        self._rigctld_status_provider = provider

    def get_rigctld_status(self) -> dict[str, Any]:
        if self._rigctld_status_provider is not None:
            return self._rigctld_status_provider()
        return {
            "enabled": bool(self.settings.rigctld_enabled),
            "running": False,
            "host": self.settings.rigctld_host,
            "port": self.settings.rigctld_port,
            "connected_clients": 0,
        }

    def get_current_mode_and_passband(self) -> tuple[str, int]:
        radio = self.state.as_dict()
        cat_pb = getattr(self.hardware.radio, "_passband_hz", None)
        bw = int(cat_pb) if isinstance(cat_pb, int) and cat_pb > 0 else int(radio.get("bandwidth_hz") or 12500)
        cat_mode = getattr(self.hardware.radio, "_mode", None)
        if isinstance(cat_mode, str) and cat_mode:
            return cat_mode.upper(), bw
        return self._current_mode, bw

    def _get_extended_radio_fields(self) -> dict[str, Any]:
        cur_mode, cur_pb = self.get_current_mode_and_passband()
        base: dict[str, Any] = {
            "mode": cur_mode,
            "passband_hz": cur_pb,
            "atu_enabled": False,
            "rf_power_percent": None,
            "preamp": False,
            "att": False,
            "nb": False,
            "nr": False,
            "split": False,
            "swr": None,
        }
        getter = getattr(self.hardware.radio, "get_extended_state", None)
        if callable(getter):
            ext = getter()
            if isinstance(ext, dict):
                base.update(ext)
        if base.get("passband_hz") is None:
            base["passband_hz"] = cur_pb
        return base

    def get_s_meter_db(self) -> float:
        getter = getattr(self.hardware.radio, "get_s_meter_db", None)
        if callable(getter):
            val = getter()
            if isinstance(val, (int, float)):
                return float(val)
        # Fallback: map live RX audio RMS dBFS (-96..0) onto Hamlib STRENGTH scale (-54..+40 dB rel S9)
        rx_level = (
            self._rx_level_provider()
            if self._rx_level_provider is not None
            else self.hardware.audio.get_rx_level()
        )
        return max(-54.0, min(40.0, rx_level.rms_db + 40.0))

    def get_full_state(self) -> dict[str, Any]:
        active_prof = self.get_active_device_profile()
        return {
            "radio": {**self.state.as_dict(), **self._get_extended_radio_fields()},
            "ptt": self.watchdog.status().to_dict(),
            "calibration": self.calibration.status().to_dict(),
            "audio_settings": self.audio_settings.get_state(),
            "device_profile": active_prof.model_dump(),
            "capabilities": active_prof.capabilities.model_dump(),
            "rigctld": self.get_rigctld_status(),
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
            "rigctld": self.get_rigctld_status(),
            "active_clients": active_clients,
        }

    def get_status_payload(self, *, active_clients: int = 0) -> dict[str, Any]:
        """Compact live status payload for `GET /api/status` and `GET /api/v1/status`."""
        active_prof = self.get_active_device_profile()
        caps = active_prof.capabilities.model_dump()
        return {
            "ok": True,
            "hardware_mode": "mock" if self.hardware.mock_mode else "real",
            "active_clients": active_clients,
            "ptt": self.watchdog.status().to_dict(),
            "device_profile": {
                "id": active_prof.id,
                "name": active_prof.name,
                "cat_driver": active_prof.cat.driver,
                "ptt_driver": active_prof.ptt.driver,
                "cos_driver": active_prof.cos.driver,
                "capabilities": caps,
            },
            "capabilities": caps,
            "rigctld": self.get_rigctld_status(),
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
            "device_profile": self.get_active_device_profile().model_dump(),
            "capabilities": self.get_active_device_profile().capabilities.model_dump(),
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

    async def set_mode(self, mode: str, passband_hz: int = 0) -> dict[str, Any]:
        """Set operating mode (FM/NFM/USB/LSB/CW/PKTUSB) and optional passband."""
        self._guard_not_transmitting()
        norm = mode.strip().upper()
        active_prof = self.get_active_device_profile()
        if active_prof.cat.driver == "none" or not active_prof.capabilities.vfo_tune:
            raise UnsupportedCapabilityError("Mode-Umschaltung ohne aktives CAT-Backend nicht möglich.")

        set_mode_fn = getattr(self.hardware.radio, "set_mode", None)
        if callable(set_mode_fn):
            try:
                await asyncio.to_thread(set_mode_fn, norm, int(passband_hz))
                self._current_mode = norm
                snap = await self.refresh_snapshot(broadcast_delta=False)
                merged = {**snap, **self._get_extended_radio_fields(), "mode": norm}
                await self.broadcast("state.delta", {"radio": merged})
                return merged
            except UnsupportedCapabilityError:
                # Fall through to FM bandwidth mapping for RT95 mic-bus rigs
                pass

        # RT95 / AT-778UV supports FM / NFM / PKTFM with 12.5 / 20 / 25 kHz bandwidth
        if norm in ("FM", "NFM", "PKTFM"):
            target_bw = 0
            if passband_hz > 0:
                target_bw = 12500 if passband_hz <= 15000 else (20000 if passband_hz <= 22000 else 25000)
            elif norm == "NFM":
                target_bw = 12500
            if target_bw > 0:
                await asyncio.to_thread(self.hardware.radio.set_bandwidth, target_bw)
            self._current_mode = norm
            snap = await self.refresh_snapshot(broadcast_delta=False)
            merged = {**snap, **self._get_extended_radio_fields(), "mode": norm}
            await self.broadcast("state.delta", {"radio": merged})
            return merged

        raise UnsupportedCapabilityError(
            f"Mode {norm!r} wird vom aktiven Profil '{active_prof.name}' nicht unterstützt."
        )

    def _require_cat_capability(self, flag: str, label: str) -> None:
        active_prof = self.get_active_device_profile()
        if active_prof.cat.driver == "none" or not bool(getattr(active_prof.capabilities, flag, False)):
            raise UnsupportedCapabilityError(
                f"{label} wird vom aktiven Profil '{active_prof.name}' nicht unterstützt."
            )

    async def _broadcast_extended_radio_state(self) -> dict[str, Any]:
        snap = await self.refresh_snapshot(broadcast_delta=False)
        merged = {**snap, **self._get_extended_radio_fields()}
        await self.broadcast("state.delta", {"radio": merged})
        return merged

    async def set_passband(self, passband_hz: int) -> dict[str, Any]:
        self._guard_not_transmitting()
        self._require_cat_capability("rx_filter", "Empfangsfilter (RX-Passband)")
        pb = int(passband_hz)
        if pb < 50 or pb > 50000:
            raise ValueError("passband_hz muss zwischen 50 und 50000 Hz liegen.")
        fn = getattr(self.hardware.radio, "set_passband", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt kein RX-Passband.")
        await asyncio.to_thread(fn, pb)
        return await self._broadcast_extended_radio_state()

    async def atu_toggle(self, enabled: bool) -> dict[str, Any]:
        self._guard_not_transmitting()
        self._require_cat_capability("atu", "Antennentuner (ATU)")
        fn = getattr(self.hardware.radio, "set_atu", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keinen ATU.")
        await asyncio.to_thread(fn, bool(enabled))
        return await self._broadcast_extended_radio_state()

    async def atu_tune(self, actor_client_id: str | None = None) -> dict[str, Any]:
        """Safely trigger ATU tune (`G TUNE`) guarded by central PTT Watchdog state."""
        self._require_cat_capability("atu", "Antennentuner (ATU)")
        ptt_status = self.watchdog.status()
        if ptt_status.mode == "lockout":
            raise PttDeniedError(
                "LOCKOUT",
                "ATU-Abstimmung während PTT-Schutzsperre (Lockout) blockiert.",
            )
        if ptt_status.active:
            raise PttDeniedError(
                "TX_BUSY",
                f"ATU-Abstimmung blockiert: TX bereits aktiv ({ptt_status.owner_client_id or 'unbekannt'}).",
            )
        if self.calibration.status().active:
            raise PttDeniedError(
                "TX_BUSY",
                "ATU-Abstimmung blockiert: Einpegel-Testton ist aktiv.",
            )
        fn = getattr(self.hardware.radio, "start_atu_tune", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keine ATU-Abstimmung.")
        if self._atu_tune_lock.locked():
            raise PttDeniedError("TX_BUSY", "ATU-Abstimmung läuft bereits.")

        async with self._atu_tune_lock:
            swr = await asyncio.to_thread(fn)
            if swr is not None:
                self._last_polled_swr = swr
            merged = await self._broadcast_extended_radio_state()
            return merged

    async def set_rf_power(self, percent: int) -> dict[str, Any]:
        self._guard_not_transmitting()
        self._require_cat_capability("rf_power_slider", "RF-Power-Slider")
        pct = int(percent)
        if pct < 1 or pct > 100:
            raise ValueError("percent muss zwischen 1 und 100 liegen.")
        fn = getattr(self.hardware.radio, "set_rf_power_percent", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keinen RF-Power-Slider.")
        await asyncio.to_thread(fn, pct)
        return await self._broadcast_extended_radio_state()

    async def set_preamp(self, enabled: bool) -> dict[str, Any]:
        self._require_cat_capability("preamp_att", "Preamp")
        fn = getattr(self.hardware.radio, "set_preamp", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keinen Preamp.")
        await asyncio.to_thread(fn, bool(enabled))
        return await self._broadcast_extended_radio_state()

    async def set_att(self, enabled: bool) -> dict[str, Any]:
        self._require_cat_capability("preamp_att", "Attenuator (ATT)")
        fn = getattr(self.hardware.radio, "set_att", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keinen Attenuator.")
        await asyncio.to_thread(fn, bool(enabled))
        return await self._broadcast_extended_radio_state()

    async def set_nb(self, enabled: bool) -> dict[str, Any]:
        self._require_cat_capability("nb_nr", "Noise Blanker (NB)")
        fn = getattr(self.hardware.radio, "set_nb", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keinen Noise Blanker.")
        await asyncio.to_thread(fn, bool(enabled))
        return await self._broadcast_extended_radio_state()

    async def set_nr(self, enabled: bool) -> dict[str, Any]:
        self._require_cat_capability("nb_nr", "Noise Reduction (NR)")
        fn = getattr(self.hardware.radio, "set_nr", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keine Noise Reduction.")
        await asyncio.to_thread(fn, bool(enabled))
        return await self._broadcast_extended_radio_state()

    async def vfo_swap(self) -> dict[str, Any]:
        self._guard_not_transmitting()
        self._require_cat_capability("split", "VFO-Swap (A↔B)")
        fn = getattr(self.hardware.radio, "vfo_swap", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keinen VFO-Swap.")
        await asyncio.to_thread(fn)
        self.state.set_active_channel_id(None)
        return await self._broadcast_extended_radio_state()

    async def vfo_copy(self) -> dict[str, Any]:
        self._guard_not_transmitting()
        self._require_cat_capability("split", "VFO-Copy (A=B)")
        fn = getattr(self.hardware.radio, "vfo_copy", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt kein VFO-Copy.")
        await asyncio.to_thread(fn)
        return await self._broadcast_extended_radio_state()

    async def set_split(self, enabled: bool) -> dict[str, Any]:
        self._guard_not_transmitting()
        self._require_cat_capability("split", "Split-Betrieb")
        fn = getattr(self.hardware.radio, "set_split", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt keinen Split-Betrieb.")
        await asyncio.to_thread(fn, bool(enabled))
        return await self._broadcast_extended_radio_state()

    async def set_spectrum_span(self, half_span_hz: int) -> dict[str, Any]:
        self._require_cat_capability("rf_spectrum", "HF-Spektrum (Spectrum Scope)")
        span = int(half_span_hz)
        if span < 2_500 or span > 500_000:
            raise ValueError("span_hz muss zwischen 2500 und 500000 Hz liegen (Half-Span ±kHz).")
        fn = getattr(self.hardware.radio, "set_spectrum_span", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt kein HF-Spektrum.")
        applied = await asyncio.to_thread(fn, span)
        merged = await self._broadcast_extended_radio_state()
        merged["spectrum_half_span_hz"] = applied
        return merged

    async def set_spectrum_ref_level(self, ref_level_db: float) -> dict[str, Any]:
        self._require_cat_capability("rf_spectrum", "HF-Spektrum (Spectrum Scope)")
        ref_db = float(ref_level_db)
        if ref_db < -20.0 or ref_db > 20.0:
            raise ValueError("ref_level_db muss zwischen -20.0 und +20.0 dB liegen.")
        fn = getattr(self.hardware.radio, "set_spectrum_ref_level", None)
        if not callable(fn):
            raise UnsupportedCapabilityError("Aktives CAT-Backend unterstützt kein HF-Spektrum.")
        applied = await asyncio.to_thread(fn, ref_db)
        merged = await self._broadcast_extended_radio_state()
        merged["spectrum_ref_level_db"] = applied
        return merged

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
        self.calibration.stop(reason="emergency_stop", force=True)
        return self.watchdog.emergency_stop(
            reason="emergency_stop", actor_client_id=actor_client_id
        )

    # --- Audio Calibration facade ---

    def calibration_start(
        self,
        client_id: str,
        *,
        mode: str,
        freq_hz: int = 1000,
        level_dbfs: float = -20.0,
        duration_s: float | None = None,
    ) -> CalibrationStatus:
        return self.calibration.start(
            client_id,
            mode=mode,
            freq_hz=freq_hz,
            level_dbfs=level_dbfs,
            duration_s=duration_s,
            is_vfo=self.state.is_vfo(),
        )

    def calibration_update(
        self,
        client_id: str,
        *,
        freq_hz: int | None = None,
        level_dbfs: float | None = None,
    ) -> CalibrationStatus:
        return self.calibration.update(client_id, freq_hz=freq_hz, level_dbfs=level_dbfs)

    def calibration_heartbeat(self, client_id: str) -> CalibrationStatus:
        return self.calibration.heartbeat(client_id)

    def calibration_stop(self, client_id: str) -> CalibrationStatus:
        return self.calibration.stop(client_id, reason="manual_stop")

    # --- Persistent RX/TX Audio Gain & Profiles facade ---

    def get_audio_settings(self) -> dict[str, Any]:
        return self.audio_settings.get_state()

    async def update_audio_settings(
        self,
        *,
        rx_gain_db: float | None = None,
        tx_gain_db: float | None = None,
        tx_soft_limiter: bool | None = None,
        dsp: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        updated = self.audio_settings.update_active(
            rx_gain_db=rx_gain_db,
            tx_gain_db=tx_gain_db,
            tx_soft_limiter=tx_soft_limiter,
            dsp=dsp,
        )
        await self.broadcast("audio.settings", updated)
        return updated

    async def select_audio_profile(self, profile: str) -> dict[str, Any]:
        updated = self.audio_settings.select_profile(profile)
        if self._on_dsp_reset_fn is not None:
            self._on_dsp_reset_fn()
        await self.broadcast("audio.settings", updated)
        return updated

    async def reset_audio_profile(self) -> dict[str, Any]:
        updated = self.audio_settings.reset_active_profile()
        if self._on_dsp_reset_fn is not None:
            self._on_dsp_reset_fn()
        await self.broadcast("audio.settings", updated)
        return updated

    async def auto_optimize_rx_dsp(self, *, duration_s: float = 2.0) -> dict[str, Any]:
        """Capture raw pre-DSP RX audio, analyze signal quality, and apply optimal RX DSP + Gain."""
        cur_state = self.audio_settings.get_state()
        if cur_state.get("active_profile") == "digimodes":
            raise PermissionError(
                "Auto-Optimieren ist im Digimodes-Profil deaktiviert (linearer Signalpfad)."
            )

        dur = max(0.3, min(5.0, float(duration_s)))
        if self._raw_rx_capture_fn is None:
            raise RuntimeError("Rohsignal-Mitschnitt (RX-Audio-Capture) ist nicht verfügbar.")

        frames = await self._raw_rx_capture_fn(dur)
        if not frames:
            raise RuntimeError(
                "Keine RX-Audio-Frames empfangen — ist die Audioquelle aktiv?"
            )

        sample_rate = self.hardware.audio.sample_rate
        metrics, dsp_patch, rx_gain_db, summary = await asyncio.to_thread(
            self._run_auto_optimize_analysis,
            frames,
            sample_rate,
        )

        # Re-check in case user switched to digimodes while measuring
        if self.audio_settings.get_state().get("active_profile") == "digimodes":
            raise PermissionError(
                "Profil wurde während der Messung auf Digimodes umgestellt — Optimierung abgebrochen."
            )

        updated = await self.update_audio_settings(
            rx_gain_db=rx_gain_db,
            dsp=dsp_patch,
        )
        return {
            "ok": True,
            "metrics": metrics.to_dict(),
            "applied": {
                "rx_gain_db": rx_gain_db,
                "dsp": dsp_patch,
            },
            "audio_settings": updated,
            "summary": summary,
        }

    @staticmethod
    def _run_auto_optimize_analysis(
        frames: list[bytes],
        sample_rate: int,
    ) -> tuple[Any, dict[str, Any], float, str]:
        metrics = analyze_rx_audio(frames, sample_rate=sample_rate)
        dsp_patch, rx_gain_db, summary = recommend_rx_settings(metrics)
        return metrics, dsp_patch, rx_gain_db, summary

    # --- Device Profiles CRUD & Fail-Safe Live Switching ---

    def _require_profiles(self) -> ProfileRepository:
        if self.profiles is None:
            raise RuntimeError("ProfileRepository ist nicht initialisiert.")
        return self.profiles

    def list_device_profiles(self) -> list[DeviceProfile]:
        return self._require_profiles().list_profiles()

    def get_device_profile(self, profile_id: int) -> DeviceProfile | None:
        return self._require_profiles().get_profile(profile_id)

    def create_device_profile(self, payload: DeviceProfileCreate) -> DeviceProfile:
        return self._require_profiles().create_profile(payload)

    def update_device_profile(
        self,
        profile_id: int,
        payload: DeviceProfileUpdate,
    ) -> DeviceProfile | None:
        updated = self._require_profiles().update_profile(profile_id, payload)
        if updated is not None and updated.is_active:
            self._active_profile = updated
            sync_caps = getattr(self.hardware.radio, "update_capabilities", None)
            if callable(sync_caps):
                sync_caps(
                    modes=list(updated.capabilities.modes),
                    band_limits=list(updated.capabilities.band_limits),
                    model_name=updated.name,
                )
        return updated

    async def update_device_profile_and_sync(
        self,
        profile_id: int,
        payload: DeviceProfileUpdate,
    ) -> DeviceProfile | None:
        """Update profile in SQLite and live-sync active HAL / WebSocket clients if active."""
        before = self.get_device_profile(profile_id)
        updated = self.update_device_profile(profile_id, payload)
        if updated is None or not updated.is_active:
            return updated

        hw_changed = before is not None and (
            before.cat != updated.cat
            or before.ptt != updated.ptt
            or before.cos != updated.cos
            or before.audio != updated.audio
        )
        if hw_changed:
            await self.activate_device_profile(profile_id)
            return self.get_active_device_profile()

        # Capabilities / metadata updated on the active profile: refresh snapshot & broadcast
        with contextlib.suppress(Exception):
            await self.refresh_snapshot(broadcast_delta=False)
        full_state = self.get_full_state()
        await self.broadcast(
            "profile.activated",
            {
                "profile": updated.model_dump(),
                "device_profile": updated.model_dump(),
                "capabilities": updated.capabilities.model_dump(),
                "state": full_state,
            },
        )
        await self.broadcast("state.full", full_state)
        return updated

    def delete_device_profile(self, profile_id: int) -> bool:
        return self._require_profiles().delete_profile(profile_id)

    async def activate_device_profile(self, profile_id: int) -> dict[str, Any]:
        """Fail-safe live hardware profile switch: force PTT OFF -> teardown -> setup -> swap."""
        repo = self._require_profiles()
        async with self._profile_switch_lock:
            target = repo.get_profile(profile_id)
            if target is None:
                raise KeyError(f"Geräteprofil {profile_id} nicht gefunden")

            # Prevent infinite recursion when a real Hamlib CAT target points at our own rigctld proxy
            if not self.settings.mock_hardware and target.cat.driver == "hamlib":
                rig_status = self.get_rigctld_status()
                host_norm = target.cat.rigctld_host.strip().lower()
                if (
                    rig_status.get("running")
                    and host_norm in ("127.0.0.1", "localhost", "::1")
                    and int(target.cat.rigctld_port) == int(rig_status.get("port", -1))
                ):
                    raise ValueError(
                        f"Hamlib CAT-Ziel {target.cat.rigctld_host}:{target.cat.rigctld_port} "
                        "ist identisch mit dem eigenen eingebauten rigctld-Proxy-Port. "
                        "Bitte anderen Port für das externe rigctld verwenden."
                    )

            previous_profile = self.get_active_device_profile()
            old_hw = self.hardware

            # 1. CRITICAL SAFETY: force calibration & PTT hard OFF before touching any hardware
            self.calibration.stop(reason="profile_switch", force=True)
            self.watchdog.emergency_stop(reason="profile_switch")
            if self._on_ptt_off_fn is not None:
                with contextlib.suppress(Exception):
                    self._on_ptt_off_fn()

            # 2. Stop RX audio capture and tear down old hardware cleanly
            self._unbind_spectrum_callback(old_hw.radio)
            if self._on_stop_rx_fn is not None:
                with contextlib.suppress(Exception):
                    self._on_stop_rx_fn()
            await asyncio.to_thread(old_hw.close)

            # 3. Build and initialize new hardware bundle (with automatic rollback on failure)
            new_hw: HardwareBundle | None = None
            try:
                new_hw = self._hardware_builder(target, self.settings)
                await asyncio.to_thread(new_hw.setup)
            except BaseException as exc:
                logger.error("Profile %d (%s) activation failed: %s", target.id, target.name, exc)
                if new_hw is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(new_hw.close)
                # Best-effort rollback to previous profile so server stays operational (PTT OFF)
                try:
                    rollback_hw = self._hardware_builder(previous_profile, self.settings)
                    await asyncio.to_thread(rollback_hw.setup)
                    if self._ptt_proxy is not None:
                        self._ptt_proxy.swap(rollback_hw.gpio)
                    if self._audio_proxy is not None:
                        self._audio_proxy.swap(rollback_hw.audio)
                    self.hardware = rollback_hw
                    self._bind_spectrum_callback(rollback_hw.radio)
                    if self._on_start_rx_fn is not None:
                        self._on_start_rx_fn()
                except Exception:
                    logger.exception("Rollback to previous profile failed; PTT remains forced OFF")
                raise

            # 4. Atomically bind new PTT & Audio backends into permanent Watchdog/WebRTC proxies
            if self._ptt_proxy is not None:
                self._ptt_proxy.swap(new_hw.gpio)
            if self._audio_proxy is not None:
                self._audio_proxy.swap(new_hw.audio)
            self.hardware = new_hw
            self._bind_spectrum_callback(new_hw.radio)

            # 5. Persist active profile & apply profile-specific audio defaults
            activated = repo.set_active_profile(profile_id)
            self._active_profile = activated
            self.audio_settings.select_profile(activated.audio.default_dsp_profile)
            self.audio_settings.update_active(
                rx_gain_db=activated.audio.rx_gain_db,
                tx_gain_db=activated.audio.tx_gain_db,
            )
            if self._on_dsp_reset_fn is not None:
                self._on_dsp_reset_fn()

            # 6. Restart RX capture & refresh radio state snapshot
            if self._on_start_rx_fn is not None:
                self._on_start_rx_fn()
            with contextlib.suppress(Exception):
                await self.refresh_snapshot(broadcast_delta=False)

            full_state = self.get_full_state()
            await self.broadcast(
                "profile.activated",
                {
                    "profile": activated.model_dump(),
                    "capabilities": activated.capabilities.model_dump(),
                },
            )
            await self.broadcast("state.full", full_state)
            logger.info(
                "Activated device profile #%d '%s' (cat=%s, ptt=%s, cos=%s)",
                activated.id,
                activated.name,
                activated.cat.driver,
                activated.ptt.driver,
                activated.cos.driver,
            )
            return {
                "ok": True,
                "profile": activated.model_dump(),
                "state": full_state,
            }

    # --- Active Profile Hardware Self-Tests (CAT read-only & Watchdog-gated PTT pulse) ---

    async def test_active_cat(self) -> dict[str, Any]:
        """Run a non-destructive read-only connectivity check against the active CAT backend."""
        active_prof = self.get_active_device_profile()
        driver = active_prof.cat.driver
        if driver == "none":
            return {
                "ok": False,
                "skipped": True,
                "driver": driver,
                "message": "Kein CAT-Treiber im aktiven Profil konfiguriert.",
            }

        t0 = time.monotonic()
        try:
            ident = await asyncio.to_thread(self.hardware.radio.identify)
            snap = await asyncio.to_thread(self.hardware.radio.get_snapshot)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)

            model_str = " ".join(
                part for part in (ident.get("model"), ident.get("version")) if part
            ) or active_prof.name
            parts = [model_str]
            if snap.frequency_hz is not None:
                parts.append(f"{snap.frequency_hz / 1_000_000:.4f} MHz")
            mode_name, _pb = self.get_current_mode_and_passband()
            if mode_name:
                parts.append(mode_name)
            parts.append("VFO" if snap.vfo else f"MEM #{snap.channel or '?'}")
            details = " · ".join(parts)

            return {
                "ok": True,
                "skipped": False,
                "driver": driver,
                "latency_ms": latency_ms,
                "details": details,
                "message": f"CAT OK ({latency_ms:.1f} ms) — {details}",
            }
        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": False,
                "skipped": False,
                "driver": driver,
                "latency_ms": latency_ms,
                "details": None,
                "message": f"CAT-Verbindungstest fehlgeschlagen ({driver}): {exc}",
            }

    async def test_active_ptt(self, *, duration_ms: int = 200) -> dict[str, Any]:
        """Trigger a safe, watchdog-gated short PTT pulse (hard-clamped 50..500 ms)."""
        active_prof = self.get_active_device_profile()
        if active_prof.ptt.driver == "vox":
            return {
                "ok": True,
                "skipped": True,
                "driver": "vox",
                "duration_ms": 0,
                "message": (
                    "VOX-Modus aktiv – PTT wird über den TX-Audio-Pegel ausgelöst "
                    "(im Einpegel-Tool mit Testton prüfen)."
                ),
            }

        clamped_ms = max(50, min(500, int(duration_ms)))
        owner_id = "profile_test"

        if self.calibration.is_active:
            raise PttDeniedError(
                "CALIBRATION_ACTIVE",
                "TX-Kalibrier-Testton ist aktiv — PTT-Kurztest gesperrt.",
            )

        # Acquire strictly through the central PttWatchdog (respects TX lock, lockout & VFO guard)
        self.ptt_acquire(owner_id)
        try:
            await asyncio.sleep(clamped_ms / 1000.0)
        finally:
            try:
                if self.watchdog.owner_client_id() == owner_id:
                    self.ptt_release(owner_id)
                else:
                    self.watchdog.on_client_disconnect(owner_id)
            except Exception:
                logger.exception("Failed releasing PTT after profile_test — forcing disconnect cleanup")
                self.watchdog.on_client_disconnect(owner_id)

        return {
            "ok": True,
            "driver": active_prof.ptt.driver,
            "duration_ms": clamped_ms,
            "message": f"PTT-Kurztest ({clamped_ms} ms über {active_prof.ptt.driver}) OK — PTT sicher AUS.",
        }
