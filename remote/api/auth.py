"""Optional shared-token authentication for REST and WebSocket endpoints."""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request, WebSocket, status


def _extract_rest_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    header_token = request.headers.get("X-Auth-Token")
    if header_token:
        return header_token.strip()
    return None


def verify_rest_auth(request: Request) -> None:
    """FastAPI dependency enforcing optional `AUTH_TOKEN` on REST endpoints."""
    expected: str | None = request.app.state.settings.auth_token
    if not expected:
        return
    provided = _extract_rest_token(request)
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing authentication token",
        )


def verify_ws_auth(websocket: WebSocket, expected: str | None) -> bool:
    """Verify optional `AUTH_TOKEN` from WebSocket query string or headers."""
    if not expected:
        return True
    provided = websocket.query_params.get("token") or websocket.headers.get("X-Auth-Token")
    if not provided:
        auth_header = websocket.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
    return bool(provided and hmac.compare_digest(provided, expected))
