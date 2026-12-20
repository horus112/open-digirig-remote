"""WebSocket control hub (`/ws/control`) with immediate disconnect PTT failsafe."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from remote.api.auth import verify_ws_auth
from remote.core.service import TransceiverService, TxActiveError
from remote.core.watchdog import PttDeniedError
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
        # CRITICAL SAFETY: synchronously release PTT if this client held TX.
        service.watchdog.on_client_disconnect(client_id)
        webrtc = getattr(websocket.app.state, "webrtc", None)
        if webrtc is not None:
            await webrtc.close_for_client(client_id)
        await manager.unregister(client_id)
