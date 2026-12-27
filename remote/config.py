"""Application settings loaded from environment variables or `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuration for the RT95 / AT-778UV remote control backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Hardware mode
    mock_hardware: bool = Field(
        default=False,
        description="Run with full in-memory Radio/GPIO/Audio mocks instead of physical hardware.",
    )
    mock_audio: bool | None = Field(
        default=None,
        description="Override audio mock independently (False = real/Stereomix audio with mock Radio/GPIO).",
    )
    openwebrx_url: str | None = Field(
        default=None,
        description="Optional live OpenWebRX WebSocket URL (e.g. wss://openwebrx.example.org/ws/) as RX test source.",
    )
    openwebrx_profile: str | None = Field(default=None)
    openwebrx_mod: str = Field(default="nfm")
    openwebrx_offset_hz: int = Field(default=0)

    # Serial mic bus (original USB programming cable, RJ45 pin 8 / pin 1)
    serial_port: str = Field(default="/dev/ttyUSB0")
    serial_timeout_s: float = Field(default=0.6, gt=0.05, le=5.0)
    serial_retries: int = Field(default=4, ge=1, le=10)
    serial_write_interval_s: float = Field(default=0.5, ge=0.0, le=5.0)

    # GPIO (Active-High on Pi -> Optocoupler PC847/PC817 -> Active-Low on RT95)
    gpio_chip: str = Field(default="/dev/gpiochip0")
    gpio_ptt_pin: int = Field(default=17, ge=0, le=27)
    gpio_up_pin: int = Field(default=27, ge=0, le=27)
    gpio_down_pin: int = Field(default=22, ge=0, le=27)
    gpio_pulse_ms: int = Field(default=120, ge=50, le=500)

    # PTT Watchdog (safety-critical)
    ptt_heartbeat_interval_ms: int = Field(default=1000, ge=100, le=5000)
    ptt_heartbeat_timeout_ms: int = Field(default=2500, ge=300, le=15000)
    ptt_max_duration_s: int = Field(default=180, ge=5, le=600)
    ptt_lockout_cooldown_s: float = Field(default=2.0, ge=0.0, le=30.0)

    # Audio (USB soundcard, e.g. C-Media CM108)
    audio_input_device: str | None = Field(default=None)
    audio_output_device: str | None = Field(default=None)
    audio_sample_rate: int = Field(default=48000, ge=8000, le=96000)
    audio_frame_ms: int = Field(default=20, ge=10, le=60)
    webrtc_ice_servers: str = Field(
        default="",
        description="Comma-separated STUN/TURN URLs (leave empty for local LAN/VPN host ICE).",
    )

    # Server & persistence
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8080, ge=1, le=65535)
    database_path: Path = Field(default=Path("./data/channels.db"))
    audio_settings_path: Path | None = Field(default=None)
    auth_token: str | None = Field(default=None)

    # Optional local HTTPS / TLS (required for browser microphone over LAN IP / iOS Safari)
    ssl_certfile: Path | None = Field(default=None)
    ssl_keyfile: Path | None = Field(default=None)
    https_self_signed: bool = Field(
        default=False,
        description="Auto-generate and cache a local self-signed SAN certificate for HTTPS.",
    )

    # Built-in Hamlib rigctld-compatible TCP proxy server (for WSJT-X, Direwolf, FLDIGI, Winlink)
    rigctld_enabled: bool = Field(
        default=False,
        description="Enable built-in Hamlib rigctld-compatible TCP server sharing HAL & PTT watchdog.",
    )
    rigctld_host: str = Field(
        default="127.0.0.1",
        description="Bind address for built-in rigctld TCP server (default 127.0.0.1 for safety).",
    )
    rigctld_port: int = Field(
        default=4532,
        ge=0,
        le=65535,
        description="TCP port for built-in rigctld server (0 = OS ephemeral port for tests).",
    )

    def resolved_audio_settings_path(self) -> Path | None:
        if self.audio_settings_path is not None:
            return self.audio_settings_path
        if str(self.database_path) == ":memory:":
            return None
        return self.database_path.parent / "audio_settings.json"

    def resolved_cert_dir(self) -> Path:
        if str(self.database_path) == ":memory:":
            return Path("./data/certs")
        return self.database_path.parent / "certs"

    def parsed_ice_servers(self) -> list[str]:
        return [u.strip() for u in self.webrtc_ice_servers.split(",") if u.strip()]

    @model_validator(mode="after")
    def _validate_consistency(self) -> Settings:
        if self.ptt_heartbeat_timeout_ms <= self.ptt_heartbeat_interval_ms:
            raise ValueError(
                "ptt_heartbeat_timeout_ms must be greater than ptt_heartbeat_interval_ms"
            )
        pins = {self.gpio_ptt_pin, self.gpio_up_pin, self.gpio_down_pin}
        if len(pins) != 3:
            raise ValueError("GPIO pins for PTT, UP, and DOWN must all be distinct")
        if bool(self.ssl_certfile) != bool(self.ssl_keyfile):
            raise ValueError("ssl_certfile and ssl_keyfile must both be set together")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
