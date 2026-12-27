"""FastAPI application factory, lifecycle management, and CLI entrypoint."""

from __future__ import annotations

import argparse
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
from remote.api.profiles import router as profiles_router
from remote.api.profiles import v1_router as profiles_v1_router
from remote.api.rest import compat_audio_router, compat_status_router
from remote.api.rest import router as rest_router
from remote.api.webrtc import router as webrtc_router
from remote.api.ws import ConnectionManager
from remote.api.ws import router as ws_router
from remote.config import Settings, get_settings
from remote.core.audio_webrtc import WebRtcAudioManager
from remote.core.calibration import AudioCalibrationController
from remote.core.poller import RadioPoller
from remote.core.service import TransceiverService
from remote.core.tls import ensure_self_signed_cert, format_startup_urls
from remote.core.watchdog import PttWatchdog
from remote.hal.backends import (
    NoneCatBackend,
    NoneCosBackend,
    SwappableAudioProxy,
    SwappablePttProxy,
    VoxPttBackend,
)
from remote.hal.factory import (
    HardwareBundle,
    create_hardware,
    create_hardware_for_profile,
)
from remote.rigctld.server import RigctldServer
from remote.storage.audio_settings import AudioSettingsStore
from remote.storage.database import Database
from remote.storage.profiles import ProfileRepository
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
    custom_hardware_injected = hardware is not None
    hw = hardware or create_hardware(cfg)
    ptt_proxy = SwappablePttProxy(hw.gpio)
    audio_proxy = SwappableAudioProxy(hw.audio)
    db = Database(cfg.database_path)
    repo = ChannelRepository(db)
    profile_repo = ProfileRepository(db)
    audio_settings = AudioSettingsStore(cfg.resolved_audio_settings_path())
    ws_manager = ConnectionManager()
    watchdog = PttWatchdog(
        ptt_proxy,
        heartbeat_interval_ms=cfg.ptt_heartbeat_interval_ms,
        heartbeat_timeout_ms=cfg.ptt_heartbeat_timeout_ms,
        max_duration_s=cfg.ptt_max_duration_s,
        lockout_cooldown_s=cfg.ptt_lockout_cooldown_s,
        check_interval_s=watchdog_check_interval_s,
    )
    calibration = AudioCalibrationController(
        audio_proxy,
        watchdog,
        heartbeat_timeout_ms=cfg.ptt_heartbeat_timeout_ms,
    )

    def _on_webrtc_lost(lost_client_id: str) -> None:
        calibration.on_client_disconnect(lost_client_id)
        watchdog.on_client_disconnect(lost_client_id)

    webrtc = WebRtcAudioManager(
        audio_proxy,
        watchdog,
        ptt_proxy,
        audio_settings=audio_settings,
        ice_servers=cfg.parsed_ice_servers(),
        is_calibration_active=lambda: calibration.is_active,
        on_client_webrtc_lost=_on_webrtc_lost,
    )
    service = TransceiverService(
        cfg,
        hw,
        watchdog,
        repo,
        calibration=calibration,
        audio_settings=audio_settings,
        profiles=profile_repo,
        ptt_proxy=ptt_proxy,
        audio_proxy=audio_proxy,
        rx_level_provider=webrtc.get_rx_level,
        broadcast_fn=ws_manager.broadcast,
        subscriber_count_fn=ws_manager.client_count,
        on_ptt_off_fn=webrtc.flush_tx_silence,
        on_dsp_reset_fn=webrtc.reset_dsp,
        raw_rx_capture_fn=webrtc.capture_raw_rx_frames,
        on_stop_rx_fn=webrtc.stop_rx_capture,
        on_start_rx_fn=webrtc.start_rx_capture,
        hardware_builder=create_hardware_for_profile,
    )
    poller = RadioPoller(service)
    rigctld = RigctldServer(
        service,
        host=cfg.rigctld_host,
        port=cfg.rigctld_port,
        enabled=cfg.rigctld_enabled,
    )
    service.set_rigctld_status_provider(rigctld.status)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db.connect()
        active_profile = profile_repo.ensure_default_profile(cfg)
        service.set_active_device_profile_cache(active_profile)

        def _activate_safe_standby(reason: Exception) -> None:
            logger.warning(
                "Hardware startup failed (%s) — booting in safe standby (No-CAT / VOX). "
                "Open Web-UI -> 'Geräteprofile' to select your serial port & audio device.",
                reason,
            )
            standby_hw = HardwareBundle(
                radio=NoneCatBackend(model_name=f"{active_profile.name} (Offline)"),
                gpio=VoxPttBackend(),
                audio=hw.audio,
                mock_mode=False,
                cos=NoneCosBackend(),
                profile_id=active_profile.id,
            )
            standby_hw.setup()
            ptt_proxy.swap(standby_hw.gpio)
            audio_proxy.swap(standby_hw.audio)
            service.hardware = standby_hw
            app.state.hardware = standby_hw

        # If a non-default profile was persisted as active (and no test hardware was injected),
        # build its HAL stack directly while keeping CLI overrides intact.
        if not custom_hardware_injected:
            try:
                if not active_profile.is_default:
                    profile_hw = create_hardware_for_profile(active_profile, cfg)
                    profile_hw.setup()
                    ptt_proxy.swap(profile_hw.gpio)
                    audio_proxy.swap(profile_hw.audio)
                    service.hardware = profile_hw
                    app.state.hardware = profile_hw
                else:
                    service.hardware.setup()
            except Exception as exc:  # noqa: BLE001
                if not cfg.mock_hardware:
                    _activate_safe_standby(exc)
                else:
                    logger.warning(
                        "Active profile '%s' failed to initialize at startup (%s) — falling back to default",
                        active_profile.name,
                        exc,
                    )
                    service.hardware.setup()
        else:
            service.hardware.setup()

        audio_settings.load()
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
        if cfg.rigctld_enabled:
            await rigctld.start()

        logger.info(
            "RT95 Remote started (profile='%s', mock=%s, serial=%s, db=%s, webrtc=%s, rigctld=%s)",
            active_profile.name,
            service.hardware.mock_mode,
            cfg.serial_port,
            cfg.database_path,
            webrtc.available,
            f"{rigctld.host}:{rigctld.port}" if rigctld.running else "off",
        )
        try:
            yield
        finally:
            await rigctld.stop()
            await poller.stop()
            calibration.stop(reason="shutdown", force=True)
            await webrtc.close_all()
            watchdog.stop()
            service.hardware.close()
            db.close()
            logger.info("RT95 Remote stopped cleanly (PTT forced OFF)")

    app = FastAPI(
        title="RT95 / Universal Digi-Rig Remote Control",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.hardware = service.hardware
    app.state.ptt_proxy = ptt_proxy
    app.state.audio_proxy = audio_proxy
    app.state.db = db
    app.state.audio_settings = audio_settings
    app.state.channels = repo
    app.state.profiles = profile_repo
    app.state.watchdog = watchdog
    app.state.calibration = calibration
    app.state.webrtc = webrtc
    app.state.ws_manager = ws_manager
    app.state.service = service
    app.state.poller = poller
    app.state.rigctld = rigctld

    app.include_router(rest_router)
    app.include_router(compat_audio_router)
    app.include_router(compat_status_router)
    app.include_router(profiles_router)
    app.include_router(profiles_v1_router)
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


def resolve_tls_config(cfg: Settings) -> tuple[str | None, str | None]:
    """Resolve optional TLS certificate and private key paths from settings."""
    if cfg.ssl_certfile is not None and cfg.ssl_keyfile is not None:
        if not cfg.ssl_certfile.exists():
            raise FileNotFoundError(f"SSL certificate not found: {cfg.ssl_certfile}")
        if not cfg.ssl_keyfile.exists():
            raise FileNotFoundError(f"SSL key not found: {cfg.ssl_keyfile}")
        return str(cfg.ssl_certfile), str(cfg.ssl_keyfile)
    if cfg.https_self_signed:
        cert_path, key_path = ensure_self_signed_cert(cfg.resolved_cert_dir())
        return str(cert_path), str(key_path)
    return None, None


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="rt95-remote",
        description="RT95 / AT-778UV Remote Transceiver Control & WebRTC Audio Server",
    )
    parser.add_argument("--host", default=None, help="Bind address (overrides HOST)")
    parser.add_argument("--port", type=int, default=None, help="TCP port (overrides PORT)")
    parser.add_argument(
        "--mock",
        action="store_true",
        default=False,
        help="Run with MOCK_HARDWARE=true (hardware-free PC test mode)",
    )
    parser.add_argument(
        "--no-mock-audio",
        action="store_true",
        default=False,
        help="Use real/local soundcard input (e.g. Stereomix / VB-Cable) even in --mock mode",
    )
    parser.add_argument(
        "--audio-input-device",
        default=None,
        help="Audio input device name or index (e.g. 'Stereomix')",
    )
    parser.add_argument(
        "--audio-output-device",
        default=None,
        help="Audio output device name, index, or 'null' to disable local TX playback",
    )
    parser.add_argument(
        "--openwebrx-url",
        default=None,
        help="Live OpenWebRX WebSocket URL for RX audio testing (e.g. wss://openwebrx.example.org/ws/)",
    )
    parser.add_argument("--openwebrx-profile", default=None, help="Optional OpenWebRX profile ID")
    parser.add_argument("--openwebrx-mod", default=None, help="OpenWebRX modulation (nfm/am/lsb/usb)")
    parser.add_argument("--openwebrx-offset", type=int, default=None, help="OpenWebRX offset in Hz")
    parser.add_argument(
        "--ssl-certfile",
        type=Path,
        default=None,
        help="Path to TLS certificate PEM file (overrides SSL_CERTFILE)",
    )
    parser.add_argument(
        "--ssl-keyfile",
        type=Path,
        default=None,
        help="Path to TLS private key PEM file (overrides SSL_KEYFILE)",
    )
    parser.add_argument(
        "--https-self-signed",
        action="store_true",
        default=False,
        help="Enable local HTTPS with an auto-generated, cached self-signed SAN certificate",
    )
    parser.add_argument(
        "--rigctld-enable",
        action="store_true",
        default=False,
        help="Enable built-in Hamlib rigctld-compatible TCP proxy server (for WSJT-X/Direwolf/FLDIGI)",
    )
    parser.add_argument(
        "--rigctld-host",
        default=None,
        help="Bind host for built-in rigctld server (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--rigctld-port",
        type=int,
        default=None,
        help="TCP port for built-in rigctld server (default: 4532)",
    )
    return parser.parse_args(argv)


def cli(argv: list[str] | None = None) -> None:
    """Run the RT95 Remote FastAPI server via Uvicorn."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    )
    args = _parse_cli_args(argv)
    base_cfg = get_settings()
    overrides: dict[str, object] = {}
    if args.host is not None:
        overrides["host"] = args.host
    if args.port is not None:
        overrides["port"] = args.port
    if args.mock:
        overrides["mock_hardware"] = True
    if args.no_mock_audio:
        overrides["mock_audio"] = False
    if args.audio_input_device is not None:
        overrides["audio_input_device"] = args.audio_input_device
    if args.audio_output_device is not None:
        overrides["audio_output_device"] = args.audio_output_device
    if args.openwebrx_url is not None:
        overrides["openwebrx_url"] = args.openwebrx_url
    if args.openwebrx_profile is not None:
        overrides["openwebrx_profile"] = args.openwebrx_profile
    if args.openwebrx_mod is not None:
        overrides["openwebrx_mod"] = args.openwebrx_mod
    if args.openwebrx_offset is not None:
        overrides["openwebrx_offset_hz"] = args.openwebrx_offset
    if args.ssl_certfile is not None:
        overrides["ssl_certfile"] = args.ssl_certfile
    if args.ssl_keyfile is not None:
        overrides["ssl_keyfile"] = args.ssl_keyfile
    if args.https_self_signed:
        overrides["https_self_signed"] = True
    if args.rigctld_enable:
        overrides["rigctld_enabled"] = True
    if args.rigctld_host is not None:
        overrides["rigctld_host"] = args.rigctld_host
    if args.rigctld_port is not None:
        overrides["rigctld_port"] = args.rigctld_port

    cfg = base_cfg.model_copy(update=overrides) if overrides else base_cfg
    # Re-validate cross-field settings (e.g. ssl_certfile + ssl_keyfile pair)
    cfg = Settings.model_validate(cfg.model_dump())

    ssl_certfile, ssl_keyfile = resolve_tls_config(cfg)
    is_https = bool(ssl_certfile and ssl_keyfile)
    urls = format_startup_urls(cfg.host, cfg.port, https=is_https)

    logger.info("RT95 Remote reachable at: %s", " | ".join(urls))
    if is_https and cfg.https_self_signed and cfg.ssl_certfile is None:
        logger.info("Using local self-signed TLS cert: %s", ssl_certfile)

    app = create_app(cfg, install_signals=True)
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
    )


if __name__ == "__main__":
    cli()
