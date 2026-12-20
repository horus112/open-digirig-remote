"""FastAPI application factory, lifecycle management, and CLI entrypoint."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from remote import __version__
from remote.api.rest import router as rest_router
from remote.api.webrtc import router as webrtc_router
from remote.api.ws import ConnectionManager
from remote.api.ws import router as ws_router
from remote.config import Settings, get_settings
from remote.core.audio_webrtc import WebRtcAudioManager
from remote.core.poller import RadioPoller
from remote.core.service import TransceiverService
from remote.core.watchdog import PttWatchdog
from remote.hal.factory import HardwareBundle, create_hardware
from remote.storage.database import Database
from remote.storage.repository import ChannelRepository

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    hardware: HardwareBundle | None = None,
    enable_poller: bool = True,
    install_signals: bool = False,
    watchdog_check_interval_s: float = 0.05,
) -> FastAPI:
    """Create and wire a configured FastAPI instance for the RT95 Remote backend."""
    cfg = settings or get_settings()
    hw = hardware or create_hardware(cfg)
    db = Database(cfg.database_path)
    repo = ChannelRepository(db)
    ws_manager = ConnectionManager()
    watchdog = PttWatchdog(
        hw.gpio,
        heartbeat_interval_ms=cfg.ptt_heartbeat_interval_ms,
        heartbeat_timeout_ms=cfg.ptt_heartbeat_timeout_ms,
        max_duration_s=cfg.ptt_max_duration_s,
        lockout_cooldown_s=cfg.ptt_lockout_cooldown_s,
        check_interval_s=watchdog_check_interval_s,
    )
    webrtc = WebRtcAudioManager(
        hw.audio,
        watchdog,
        hw.gpio,
        ice_servers=cfg.parsed_ice_servers(),
    )
    service = TransceiverService(
        cfg,
        hw,
        watchdog,
        repo,
        broadcast_fn=ws_manager.broadcast,
        subscriber_count_fn=ws_manager.client_count,
        on_ptt_off_fn=webrtc.flush_tx_silence,
    )
    poller = RadioPoller(service)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        hw.setup()
        db.connect()
        watchdog.start()
        if install_signals:
            watchdog.install_signal_handlers()

        loop = asyncio.get_running_loop()
        webrtc.bind_event_loop(loop)
        service.bind_event_loop(
            loop,
            broadcast_fn=ws_manager.broadcast,
            subscriber_count_fn=ws_manager.client_count,
        )

        # Populate initial radio snapshot and start shared RX capture (live meter + WebRTC fan-out).
        await service.refresh_snapshot(broadcast_delta=False)
        webrtc.start_rx_capture()
        if enable_poller:
            poller.start()

        logger.info(
            "RT95 Remote started (mock=%s, serial=%s, db=%s, webrtc=%s)",
            hw.mock_mode,
            cfg.serial_port,
            cfg.database_path,
            webrtc.available,
        )
        try:
            yield
        finally:
            await poller.stop()
            await webrtc.close_all()
            watchdog.stop()
            hw.close()
            db.close()
            logger.info("RT95 Remote stopped cleanly (PTT forced OFF)")

    app = FastAPI(
        title="RT95 / AT-778UV Remote Control",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.hardware = hw
    app.state.db = db
    app.state.channels = repo
    app.state.watchdog = watchdog
    app.state.webrtc = webrtc
    app.state.ws_manager = ws_manager
    app.state.service = service
    app.state.poller = poller

    app.include_router(rest_router)
    app.include_router(webrtc_router)
    app.include_router(ws_router)

    web_dir = Path(__file__).resolve().parent / "web"
    if web_dir.is_dir():
        css_dir = web_dir / "css"
        js_dir = web_dir / "js"
        if css_dir.is_dir():
            app.mount("/css", StaticFiles(directory=str(css_dir)), name="web-css")
        if js_dir.is_dir():
            app.mount("/js", StaticFiles(directory=str(js_dir)), name="web-js")

        index_file = web_dir / "index.html"

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(index_file, media_type="text/html; charset=utf-8")

    return app


def cli() -> None:
    """Run the RT95 Remote FastAPI server via Uvicorn."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    )
    cfg = get_settings()
    app = create_app(cfg, install_signals=True)
    uvicorn.run(app, host=cfg.host, port=cfg.port)


if __name__ == "__main__":
    cli()
