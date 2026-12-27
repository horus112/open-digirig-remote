"""REST endpoints for device profiles (`/api/profiles`) and hardware probe (`/api/hardware/probe`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel

from remote.api.auth import verify_rest_auth
from remote.core.service import TransceiverService
from remote.core.watchdog import PttDeniedError
from remote.hal.interfaces import HalError, RadioError
from remote.hal.probe import probe_hardware
from remote.storage.presets import ProfilePreset, list_profile_presets
from remote.storage.profiles import DeviceProfile, DeviceProfileCreate, DeviceProfileUpdate


class PttTestRequest(BaseModel):
    """Optional payload for `POST /api/profiles/active/test/ptt` (server hard-clamps 50..500 ms)."""

    duration_ms: int = 200


def _service(request: Request) -> TransceiverService:
    return request.app.state.service


def _build_profiles_router(prefix: str, tag: str) -> APIRouter:
    api = APIRouter(prefix=prefix, tags=[tag])

    @api.get("/profiles", response_model=list[DeviceProfile], dependencies=[Depends(verify_rest_auth)])
    def list_profiles(request: Request) -> list[DeviceProfile]:
        return _service(request).list_device_profiles()

    @api.get(
        "/profiles/presets",
        response_model=list[ProfilePreset],
        dependencies=[Depends(verify_rest_auth)],
    )
    def get_profile_presets() -> list[ProfilePreset]:
        return list_profile_presets()

    @api.post(
        "/profiles/active/test/cat",
        dependencies=[Depends(verify_rest_auth)],
    )
    async def test_active_profile_cat(request: Request) -> dict[str, Any]:
        return await _service(request).test_active_cat()

    @api.post(
        "/profiles/active/test/ptt",
        dependencies=[Depends(verify_rest_auth)],
    )
    async def test_active_profile_ptt(
        request: Request,
        payload: PttTestRequest | None = None,
    ) -> dict[str, Any]:
        duration_ms = payload.duration_ms if payload is not None else 200
        try:
            return await _service(request).test_active_ptt(duration_ms=duration_ms)
        except PttDeniedError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=exc.message,
            ) from exc
        except (HalError, RadioError, OSError) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"PTT-Kurztest fehlgeschlagen: {exc}",
            ) from exc

    @api.post(
        "/profiles",
        response_model=DeviceProfile,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(verify_rest_auth)],
    )
    def create_profile(request: Request, payload: DeviceProfileCreate) -> DeviceProfile:
        try:
            return _service(request).create_device_profile(payload)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @api.get(
        "/profiles/{profile_id}",
        response_model=DeviceProfile,
        dependencies=[Depends(verify_rest_auth)],
    )
    def get_profile(request: Request, profile_id: int) -> DeviceProfile:
        profile = _service(request).get_device_profile(profile_id)
        if profile is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profil nicht gefunden")
        return profile

    @api.put(
        "/profiles/{profile_id}",
        response_model=DeviceProfile,
        dependencies=[Depends(verify_rest_auth)],
    )
    async def update_profile(
        request: Request,
        profile_id: int,
        payload: DeviceProfileUpdate,
    ) -> DeviceProfile:
        try:
            updated = await _service(request).update_device_profile_and_sync(profile_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except (HalError, RadioError, OSError) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Profil gespeichert, aber Live-Reload fehlgeschlagen (PTT sicher AUS): {exc}",
            ) from exc
        if updated is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profil nicht gefunden")
        return updated

    @api.delete(
        "/profiles/{profile_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(verify_rest_auth)],
    )
    def delete_profile(request: Request, profile_id: int) -> Response:
        try:
            deleted = _service(request).delete_device_profile(profile_id)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profil nicht gefunden")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @api.post("/profiles/{profile_id}/activate", dependencies=[Depends(verify_rest_auth)])
    async def activate_profile(request: Request, profile_id: int) -> dict[str, Any]:
        try:
            return await _service(request).activate_device_profile(profile_id)
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (HalError, RadioError, OSError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Profilwechsel fehlgeschlagen (PTT sicher AUS): {exc}",
            ) from exc

    @api.get("/hardware/probe", dependencies=[Depends(verify_rest_auth)])
    def get_hardware_probe() -> dict[str, Any]:
        return probe_hardware()

    return api


router = _build_profiles_router("/api", "profiles")
v1_router = _build_profiles_router("/api/v1", "profiles-v1")
