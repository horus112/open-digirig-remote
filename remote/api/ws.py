"""WebSocket control hub (`/ws/control`) with immediate disconnect PTT failsafe."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from remote.api.auth import verify_ws_auth
from remote.core.calibration import CalibrationError
from remote.core.service import TransceiverService, TxActiveError
from remote.core.watchdog import PttDeniedError
from remote.hal.backends import UnsupportedCapabilityError
from remote.hal.interfaces import (
    GpioInterlockError,
    MemoryModeError,
    RadioError,
    UnsupportedDuplexError,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class ConnectionManager:
    """Tracks connected WebSocket control clients and handles fan-out broadcasts."""

    def __init__(self) -> None:
        self._clients: dict[str, WebSocket] = {}
        self._lock = asyncio.Lock()

    async def register(self, websocket: WebSocket) -> str:
        client_id = f"c-{uuid.uuid4().hex[:8]}"
        async with self._lock:
            self._clients[client_id] = websocket
        return client_id

    async def unregister(self, client_id: str) -> None:
        async with self._lock:
            self._clients.pop(client_id, None)

    def client_count(self) -> int:
        return len(self._clients)

    async def send(
        self,
        websocket: WebSocket,
        msg_type: str,
        payload: dict[str, Any],
        *,
        req_id: str | None = None,
    ) -> None:
        envelope: dict[str, Any] = {"type": msg_type, "payload": payload}
        if req_id is not None:
            envelope["req_id"] = req_id
        await websocket.send_json(envelope)

    async def broadcast(self, msg_type: str, payload: dict[str, Any]) -> None:
        async with self._lock:
            targets = list(self._clients.items())
        if not targets:
            return
        envelope = {"type": msg_type, "payload": payload}
        stale: list[str] = []
        for client_id, ws in targets:
            try:
                await ws.send_json(envelope)
            except (WebSocketDisconnect, RuntimeError, OSError):
                logger.debug("Removing stale WebSocket client %s", client_id)
                stale.append(client_id)
        if stale:
            async with self._lock:
                for client_id in stale:
                    self._clients.pop(client_id, None)


def _require_field(payload: dict[str, Any], name: str, kind: type) -> Any:
    if name not in payload:
        raise ValueError(f"missing required field {name!r}")
    value = payload[name]
    if kind is int and isinstance(value, bool):
        raise TypeError(f"field {name!r} must be an integer")
    if not isinstance(value, kind):
        raise TypeError(f"field {name!r} must be {kind.__name__}")
    return value


async def _handle_message(
    service: TransceiverService,
    manager: ConnectionManager,
    websocket: WebSocket,
    client_id: str,
    raw: Any,
) -> None:
    if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "INVALID_MESSAGE", "message": "message must be JSON object with 'type'"},
        )
        return

    msg_type: str = raw["type"]
    req_id: str | None = raw.get("req_id") if isinstance(raw.get("req_id"), str) else None
    payload = raw.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "INVALID_PAYLOAD", "message": "'payload' must be a JSON object"},
            req_id=req_id,
        )
        return

    try:
        if msg_type == "ping":
            await manager.send(
                websocket,
                "pong",
                {"ts": payload.get("ts"), "server_ts": int(time.time() * 1000)},
                req_id=req_id,
            )
            return

        result: dict[str, Any] = {}

        if msg_type == "radio.set_freq":
            hz = _require_field(payload, "hz", int)
            result = {"radio": await service.set_frequency(hz)}
        elif msg_type == "radio.set_offset":
            hz = _require_field(payload, "hz", int)
            duplex = payload.get("duplex")
            result = {"radio": await service.set_offset(hz, duplex)}
        elif msg_type == "radio.set_bandwidth":
            hz = _require_field(payload, "hz", int)
            result = {"radio": await service.set_bandwidth(hz)}
        elif msg_type == "radio.set_mode":
            mode = _require_field(payload, "mode", str)
            pb = payload.get("passband_hz", 0)
            if isinstance(pb, bool) or not isinstance(pb, int):
                raise TypeError("field 'passband_hz' must be an integer")
            radio_state = await service.set_mode(mode, pb)
            cur_mode, cur_pb = service.get_current_mode_and_passband()
            result = {"radio": radio_state, "mode": cur_mode, "passband_hz": cur_pb}
        elif msg_type == "radio.set_passband":
            pb = _require_field(payload, "passband_hz", int)
            radio_state = await service.set_passband(pb)
            result = {"radio": radio_state, "passband_hz": radio_state.get("passband_hz", pb)}
        elif msg_type == "radio.atu_toggle":
            enabled = _require_field(payload, "enabled", bool)
            result = {"radio": await service.atu_toggle(enabled)}
        elif msg_type == "radio.atu_tune":
            result = {"radio": await service.atu_tune(actor_client_id=client_id)}
        elif msg_type == "radio.set_rf_power":
            percent = _require_field(payload, "percent", int)
            result = {"radio": await service.set_rf_power(percent)}
        elif msg_type == "radio.set_preamp":
            enabled = _require_field(payload, "enabled", bool)
            result = {"radio": await service.set_preamp(enabled)}
        elif msg_type == "radio.set_att":
            enabled = _require_field(payload, "enabled", bool)
            result = {"radio": await service.set_att(enabled)}
        elif msg_type == "radio.set_nb":
            enabled = _require_field(payload, "enabled", bool)
            result = {"radio": await service.set_nb(enabled)}
        elif msg_type == "radio.set_nr":
            enabled = _require_field(payload, "enabled", bool)
            result = {"radio": await service.set_nr(enabled)}
        elif msg_type == "radio.vfo_swap":
            result = {"radio": await service.vfo_swap()}
        elif msg_type == "radio.vfo_copy":
            result = {"radio": await service.vfo_copy()}
        elif msg_type == "radio.set_split":
            enabled = _require_field(payload, "enabled", bool)
            result = {"radio": await service.set_split(enabled)}
        elif msg_type == "radio.set_spectrum_span":
            span_hz = _require_field(payload, "span_hz", int)
            result = {"radio": await service.set_spectrum_span(span_hz)}
        elif msg_type == "radio.set_spectrum_ref_level":
            ref_db = payload.get("ref_level_db")
            if isinstance(ref_db, bool) or not isinstance(ref_db, (int, float)):
                raise TypeError("field 'ref_level_db' must be a number")
            result = {"radio": await service.set_spectrum_ref_level(float(ref_db))}
        elif msg_type == "radio.set_power":
            level = _require_field(payload, "level", str)
            result = {"radio": await service.set_power(level)}  # type: ignore[arg-type]
        elif msg_type == "radio.set_squelch":
            level = _require_field(payload, "level", int)
            result = {"radio": await service.set_squelch(level)}
        elif msg_type == "radio.set_volume":
            level = _require_field(payload, "level", int)
            result = {"radio": await service.set_volume(level)}
        elif msg_type == "radio.set_tone":
            direction = _require_field(payload, "direction", str)
            mode = _require_field(payload, "mode", str)
            ctcss = payload.get("ctcss_tenths")
            dcs_code = payload.get("dcs_code")
            dcs_invert = bool(payload.get("dcs_invert", False))
            result = {
                "radio": await service.set_tone(
                    direction=direction,
                    mode=mode,
                    ctcss_tenths=ctcss,
                    dcs_code=dcs_code,
                    dcs_invert=dcs_invert,
                )
            }
        elif msg_type == "radio.select_slot":
            slot = _require_field(payload, "slot", str)
            result = {"radio": await service.select_slot(slot)}  # type: ignore[arg-type]
        elif msg_type == "radio.tune_channel":
            channel_id = _require_field(payload, "channel_id", int)
            channel, radio_state = await service.tune_channel(channel_id)
            result = {"channel_id": channel.id, "radio": radio_state}
        elif msg_type == "gpio.pulse":
            button = _require_field(payload, "button", str)
            duration_ms = payload.get("duration_ms")
            if duration_ms is not None and (isinstance(duration_ms, bool) or not isinstance(duration_ms, int)):
                raise ValueError("duration_ms must be an integer")
            result = {"radio": await service.pulse_gpio(button, duration_ms)}
        elif msg_type == "ptt.acquire":
            ptt = service.ptt_acquire(client_id)
            result = {"ptt": ptt.to_dict()}
        elif msg_type == "ptt.heartbeat":
            seq = payload.get("seq")
            ptt = service.ptt_heartbeat(client_id, seq=seq if isinstance(seq, int) else None)
            result = {"ptt": ptt.to_dict()}
        elif msg_type == "ptt.release":
            ptt = service.ptt_release(client_id)
            result = {"ptt": ptt.to_dict()}
        elif msg_type == "ptt.emergency_stop":
            ptt = service.ptt_emergency_stop(actor_client_id=client_id)
            result = {"ptt": ptt.to_dict()}
        elif msg_type == "calibration.start":
            mode = _require_field(payload, "mode", str)
            freq_hz = payload.get("freq_hz", 1000)
            if isinstance(freq_hz, bool) or not isinstance(freq_hz, int):
                raise TypeError("field 'freq_hz' must be an integer")
            level_dbfs = payload.get("level_dbfs", -20.0)
            if isinstance(level_dbfs, bool) or not isinstance(level_dbfs, (int, float)):
                raise TypeError("field 'level_dbfs' must be a number")
            duration_s = payload.get("duration_s")
            if duration_s is not None and (
                isinstance(duration_s, bool) or not isinstance(duration_s, (int, float))
            ):
                raise TypeError("field 'duration_s' must be a number")
            cal = service.calibration_start(
                client_id,
                mode=mode,
                freq_hz=freq_hz,
                level_dbfs=float(level_dbfs),
                duration_s=float(duration_s) if duration_s is not None else None,
            )
            result = {"calibration": cal.to_dict()}
        elif msg_type == "calibration.update":
            freq_hz = payload.get("freq_hz")
            if freq_hz is not None and (isinstance(freq_hz, bool) or not isinstance(freq_hz, int)):
                raise TypeError("field 'freq_hz' must be an integer")
            level_dbfs = payload.get("level_dbfs")
            if level_dbfs is not None and (
                isinstance(level_dbfs, bool) or not isinstance(level_dbfs, (int, float))
            ):
                raise TypeError("field 'level_dbfs' must be a number")
            cal = service.calibration_update(
                client_id,
                freq_hz=freq_hz,
                level_dbfs=float(level_dbfs) if level_dbfs is not None else None,
            )
            result = {"calibration": cal.to_dict()}
        elif msg_type == "calibration.heartbeat":
            cal = service.calibration_heartbeat(client_id)
            result = {"calibration": cal.to_dict()}
        elif msg_type == "calibration.stop":
            cal = service.calibration_stop(client_id)
            result = {"calibration": cal.to_dict()}
        elif msg_type == "audio.settings.get":
            result = {"audio_settings": service.get_audio_settings()}
        elif msg_type == "audio.settings.update":
            rx_gain = payload.get("rx_gain_db")
            if rx_gain is not None and (isinstance(rx_gain, bool) or not isinstance(rx_gain, (int, float))):
                raise TypeError("field 'rx_gain_db' must be a number")
            tx_gain = payload.get("tx_gain_db")
            if tx_gain is not None and (isinstance(tx_gain, bool) or not isinstance(tx_gain, (int, float))):
                raise TypeError("field 'tx_gain_db' must be a number")
            limiter = payload.get("tx_soft_limiter")
            if limiter is not None and not isinstance(limiter, bool):
                raise TypeError("field 'tx_soft_limiter' must be a boolean")
            dsp_patch = payload.get("dsp")
            if dsp_patch is not None and not isinstance(dsp_patch, dict):
                raise TypeError("field 'dsp' must be a JSON object")
            updated_settings = await service.update_audio_settings(
                rx_gain_db=float(rx_gain) if rx_gain is not None else None,
                tx_gain_db=float(tx_gain) if tx_gain is not None else None,
                tx_soft_limiter=limiter,
                dsp=dsp_patch,
            )
            result = {"audio_settings": updated_settings}
        elif msg_type == "audio.profile.select":
            profile = _require_field(payload, "profile", str)
            updated_settings = await service.select_audio_profile(profile)
            result = {"audio_settings": updated_settings}
        elif msg_type == "audio.profile.reset":
            updated_settings = await service.reset_audio_profile()
            result = {"audio_settings": updated_settings}
        else:
            await manager.send(
                websocket,
                "cmd.error",
                {"ok": False, "code": "UNKNOWN_COMMAND", "message": f"unknown command {msg_type!r}"},
                req_id=req_id,
            )
            return

        await manager.send(
            websocket,
            "cmd.ack",
            {"ok": True, "type": msg_type, **result},
            req_id=req_id,
        )
    except PttDeniedError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": exc.code, "message": exc.message},
            req_id=req_id,
        )
    except CalibrationError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": exc.code, "message": exc.message},
            req_id=req_id,
        )
    except TxActiveError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": exc.code, "message": exc.message},
            req_id=req_id,
        )
    except MemoryModeError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "MEMORY_MODE", "message": str(exc)},
            req_id=req_id,
        )
    except UnsupportedDuplexError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "UNSUPPORTED_DUPLEX", "message": str(exc)},
            req_id=req_id,
        )
    except GpioInterlockError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "GPIO_INTERLOCK", "message": str(exc)},
            req_id=req_id,
        )
    except UnsupportedCapabilityError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "CAPABILITY_UNSUPPORTED", "message": str(exc)},
            req_id=req_id,
        )
    except KeyError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "NOT_FOUND", "message": str(exc)},
            req_id=req_id,
        )
    except (ValueError, TypeError) as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "INVALID_ARGUMENT", "message": str(exc)},
            req_id=req_id,
        )
    except RadioError as exc:
        await manager.send(
            websocket,
            "cmd.error",
            {"ok": False, "code": "RADIO_ERROR", "message": str(exc)},
            req_id=req_id,
        )


@router.websocket("/ws/control")
async def ws_control(websocket: WebSocket) -> None:
    expected_token: str | None = websocket.app.state.settings.auth_token
    if not verify_ws_auth(websocket, expected_token):
        await websocket.close(code=4401, reason="Unauthorized")
        return

    service: TransceiverService = websocket.app.state.service
    manager: ConnectionManager = websocket.app.state.ws_manager

    await websocket.accept()
    client_id = await manager.register(websocket)
    try:
        full_state = service.get_full_state()
        full_state["client_id"] = client_id
        await manager.send(websocket, "state.full", full_state)

        while True:
            raw = await websocket.receive_json()
            await _handle_message(service, manager, websocket, client_id, raw)
    except WebSocketDisconnect:
        logger.debug("WebSocket client %s disconnected", client_id)
    except Exception:
        logger.debug("WebSocket client %s terminated with error", client_id, exc_info=True)
    finally:
        # CRITICAL SAFETY: synchronously stop calibration & release PTT if this client held them.
        service.calibration.on_client_disconnect(client_id)
        service.watchdog.on_client_disconnect(client_id)
        webrtc = getattr(websocket.app.state, "webrtc", None)
        if webrtc is not None:
            await webrtc.close_for_client(client_id)
        await manager.unregister(client_id)
