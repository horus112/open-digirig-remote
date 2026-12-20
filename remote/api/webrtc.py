"""FastAPI signaling endpoints (`/api/v1/webrtc/...`) for bidirectional WebRTC audio."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from remote.api.auth import verify_rest_auth
from remote.core.audio_webrtc import WebRtcAudioManager, WebRtcUnavailableError
from remote.hal.interfaces import HalError

router = APIRouter(prefix="/api/v1/webrtc", tags=["webrtc"])


class WebRtcOfferRequest(BaseModel):
    sdp: str = Field(..., min_length=10)
    type: Literal["offer"] = "offer"
    client_id: str | None = Field(
        default=None,
        description="WebSocket client_id bound to this peer (required for PTT-gated TX audio).",
    )


class WebRtcHangupRequest(BaseModel):
    session_id: str = Field(..., min_length=1)


def _webrtc(request: Request) -> WebRtcAudioManager:
    return request.app.state.webrtc


@router.post("/offer", dependencies=[Depends(verify_rest_auth)])
async def webrtc_offer(request: Request, payload: WebRtcOfferRequest) -> dict[str, Any]:
    manager = _webrtc(request)
    try:
        return await manager.handle_offer(
            sdp=payload.sdp,
            sdp_type=payload.type,
            client_id=payload.client_id,
        )
    except WebRtcUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"WebRTC offer failed: {exc}",
        ) from exc


@router.post("/hangup", dependencies=[Depends(verify_rest_auth)])
async def webrtc_hangup(request: Request, payload: WebRtcHangupRequest) -> dict[str, Any]:
    closed = await _webrtc(request).hangup(payload.session_id)
    return {"session_id": payload.session_id, "closed": closed}


@router.get("/status", dependencies=[Depends(verify_rest_auth)])
def webrtc_status(request: Request) -> dict[str, Any]:
    manager = _webrtc(request)
    hardware = request.app.state.hardware
    devices: list[dict[str, Any]] = []
    try:
        devices = [
            {
                "index": d.index,
                "name": d.name,
                "max_input_channels": d.max_input_channels,
                "max_output_channels": d.max_output_channels,
                "default_samplerate": d.default_samplerate,
            }
            for d in hardware.audio.list_devices()
        ]
    except HalError:
        devices = []
    return {
        **manager.status(),
        "devices": devices,
    }
