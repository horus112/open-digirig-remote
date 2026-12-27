"""FastAPI REST endpoints (`/api/v1/...`) for health, state, config, and channels."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from remote.api.auth import verify_rest_auth
from remote.core.service import TransceiverService, TxActiveError
from remote.hal.interfaces import MemoryModeError, RadioError, UnsupportedDuplexError
from remote.storage.models import (
    Channel,
    ChannelCreate,
    ChannelImportRequest,
    ChannelImportResult,
    ChannelUpdate,
)

router = APIRouter(prefix="/api/v1", tags=["v1"])
compat_audio_router = APIRouter(prefix="/api/audio", tags=["audio"])
compat_status_router = APIRouter(prefix="/api", tags=["status"])


class AutoOptimizeRequest(BaseModel):
    duration_s: float = Field(default=2.0, ge=0.3, le=5.0)


def _service(request: Request) -> TransceiverService:
    return request.app.state.service


@router.get("/health")
def get_health(request: Request) -> dict[str, Any]:
    service = _service(request)
    ws_manager = request.app.state.ws_manager
    payload = service.get_health_payload(active_clients=ws_manager.client_count())
    webrtc = getattr(request.app.state, "webrtc", None)
    if webrtc is not None:
        payload["webrtc"] = {
            "available": webrtc.available,
            "rx_running": webrtc.status()["rx_running"],
            "active_sessions": webrtc.status()["active_sessions"],
        }
    return payload


@router.get("/status", dependencies=[Depends(verify_rest_auth)])
def get_status_v1(request: Request) -> dict[str, Any]:
    ws_manager = request.app.state.ws_manager
    return _service(request).get_status_payload(active_clients=ws_manager.client_count())


@compat_status_router.get("/status", dependencies=[Depends(verify_rest_auth)])
def get_status_compat(request: Request) -> dict[str, Any]:
    ws_manager = request.app.state.ws_manager
    return _service(request).get_status_payload(active_clients=ws_manager.client_count())


@router.get("/config", dependencies=[Depends(verify_rest_auth)])
def get_config(request: Request) -> dict[str, Any]:
    return _service(request).get_public_config()


@router.get("/state", dependencies=[Depends(verify_rest_auth)])
def get_state(request: Request) -> dict[str, Any]:
    return _service(request).get_full_state()


@router.get("/audio/settings", dependencies=[Depends(verify_rest_auth)])
def get_audio_settings(request: Request) -> dict[str, Any]:
    return _service(request).get_audio_settings()


async def _run_auto_optimize(
    request: Request,
    payload: AutoOptimizeRequest | None,
) -> dict[str, Any]:
    duration_s = payload.duration_s if payload is not None else 2.0
    try:
        return await _service(request).auto_optimize_rx_dsp(duration_s=duration_s)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/audio/auto-optimize", dependencies=[Depends(verify_rest_auth)])
async def auto_optimize_v1(
    request: Request,
    payload: AutoOptimizeRequest | None = None,
) -> dict[str, Any]:
    return await _run_auto_optimize(request, payload)


@compat_audio_router.post("/auto-optimize", dependencies=[Depends(verify_rest_auth)])
async def auto_optimize_compat(
    request: Request,
    payload: AutoOptimizeRequest | None = None,
) -> dict[str, Any]:
    return await _run_auto_optimize(request, payload)


@router.get("/channels", response_model=list[Channel], dependencies=[Depends(verify_rest_auth)])
def list_channels(
    request: Request,
    q: str | None = Query(default=None),
    group: str | None = Query(default=None),
    band: str | None = Query(default=None),
    favorites_only: bool = Query(default=False),
) -> list[Channel]:
    try:
        return _service(request).channels.list_channels(
            q=q, group=group, band=band, favorites_only=favorites_only
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/channels",
    response_model=Channel,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_rest_auth)],
)
def create_channel(request: Request, payload: ChannelCreate) -> Channel:
    return _service(request).channels.create_channel(payload)


@router.get("/channels/export", dependencies=[Depends(verify_rest_auth)])
def export_channels(
    request: Request,
    format: Literal["json", "csv"] = Query(default="json"),
) -> Any:
    repo = _service(request).channels
    if format == "csv":
        return Response(
            content=repo.export_chirp_csv(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="rt95-channels.csv"'},
        )
    return {"channels": repo.export_json()}


@router.post(
    "/channels/import",
    response_model=ChannelImportResult,
    dependencies=[Depends(verify_rest_auth)],
)
def import_channels(request: Request, payload: ChannelImportRequest) -> ChannelImportResult:
    repo = _service(request).channels
    if payload.format == "chirp_csv":
        if payload.csv_text is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="csv_text is required when format='chirp_csv'",
            )
        return repo.import_chirp_csv(payload.csv_text, replace=payload.replace)
    if payload.channels is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="channels list is required when format='json'",
        )
    return repo.import_json(payload.channels, replace=payload.replace)


@router.get("/channels/{channel_id}", response_model=Channel, dependencies=[Depends(verify_rest_auth)])
def get_channel(request: Request, channel_id: int) -> Channel:
    channel = _service(request).channels.get_channel(channel_id)
    if channel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Channel not found")
    return channel


@router.put("/channels/{channel_id}", response_model=Channel, dependencies=[Depends(verify_rest_auth)])
def update_channel(request: Request, channel_id: int, payload: ChannelUpdate) -> Channel:
    try:
        updated = _service(request).channels.update_channel(channel_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Channel not found")
    return updated


@router.delete("/channels/{channel_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(verify_rest_auth)])
def delete_channel(request: Request, channel_id: int) -> Response:
    deleted = _service(request).channels.delete_channel(channel_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Channel not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/channels/{channel_id}/tune", dependencies=[Depends(verify_rest_auth)])
async def tune_channel(request: Request, channel_id: int) -> dict[str, Any]:
    try:
        channel, radio_state = await _service(request).tune_channel(channel_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TxActiveError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.message) from exc
    except MemoryModeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except UnsupportedDuplexError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (ValueError, RadioError) as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {"tuned_channel": channel.model_dump(), "radio": radio_state}


@router.post("/mock/cos", dependencies=[Depends(verify_rest_auth)])
async def set_mock_cos(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """Mock-only helper to toggle simulated RX carrier/COS (1 kHz test tone + S-meter)."""
    service = _service(request)
    hardware = service.hardware
    if not hardware.mock_mode:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Mock endpoints are disabled in real hardware mode",
        )
    active = bool(payload.get("active", False))
    if hasattr(hardware.radio, "set_mock_cos"):
        hardware.radio.set_mock_cos(cos_a=active, cos_b=active)
    await service.poll_status_once()
    return {"mock_cos": active}
