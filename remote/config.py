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
    auth_token: str | None = Field(default=None)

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
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
