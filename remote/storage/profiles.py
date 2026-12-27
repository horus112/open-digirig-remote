"""Device profile Pydantic schemas and SQLite repository (`device_profiles` table).

Each profile describes a complete transceiver & interface setup across four modular
subsystems (CAT, PTT, COS, Audio) plus a `capabilities` block driving dynamic UI
adaptation. A default Retevis RT95 / AT-778UV profile is automatically provisioned
so existing installations continue working with zero breaking changes.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Literal

from pydantic import BaseModel, Field

from remote.config import Settings
from remote.storage.database import Database

CatDriver = Literal["rt95_micbus", "hamlib", "icom_civ", "none"]
PttDriver = Literal["rpi_gpio", "cat", "serial_rts", "serial_dtr", "cm108_hid", "vox", "mock"]
CosDriver = Literal["cat_poll", "rpi_gpio", "serial_cts", "audio_level", "none"]
AudioChannelMode = Literal["mono", "left", "right"]
DspProfileName = Literal["voice", "digimodes"]


class ProfileCapabilities(BaseModel):
    """Feature capability flags used by the backend and Web-UI."""

    vfo_tune: bool = True
    band_limits: list[tuple[int, int]] = Field(
        default_factory=lambda: [(136_000_000, 174_000_000), (400_000_000, 490_000_000)]
    )
    modes: list[str] = Field(default_factory=lambda: ["FM", "NFM"])
    s_meter: bool = False
    ctcss: bool = True
    power_control: bool = True
    up_down_gpio: bool = True
    offset: bool = True
    bandwidth: bool = True
    volume_control: bool = True
    squelch_control: bool = True
    dual_vfo: bool = True
    # Extended HF / all-mode CAT capabilities (default False for RT95 & no-CAT profiles)
    atu: bool = False
    rx_filter: bool = False
    rf_power_slider: bool = False
    preamp_att: bool = False
    nb_nr: bool = False
    split: bool = False
    swr_meter: bool = False
    rf_spectrum: bool = False


class CatConfig(BaseModel):
    """CAT subsystem configuration."""

    driver: CatDriver = "rt95_micbus"
    serial_port: str = "/dev/ttyUSB0"
    baudrate: int = Field(default=9600, ge=1200, le=921600)
    rigctld_host: str = "127.0.0.1"
    rigctld_port: int = Field(default=4532, ge=1, le=65535)
    rig_model: int | None = None
    civ_address: int = Field(default=0x94, ge=0x01, le=0xEF)
    scope_enabled: bool = True
    timeout_s: float = Field(default=0.6, gt=0.05, le=10.0)
    retries: int = Field(default=4, ge=1, le=10)
    write_interval_s: float = Field(default=0.5, ge=0.0, le=5.0)


class PttConfig(BaseModel):
    """PTT subsystem configuration."""

    driver: PttDriver = "rpi_gpio"
    gpio_chip: str = "/dev/gpiochip0"
    gpio_ptt_pin: int = Field(default=17, ge=0, le=27)
    gpio_up_pin: int = Field(default=27, ge=0, le=27)
    gpio_down_pin: int = Field(default=22, ge=0, le=27)
    gpio_pulse_ms: int = Field(default=120, ge=50, le=500)
    serial_port: str = ""
    invert: bool = False
    hid_vid: int = Field(default=0x0D8C, ge=0, le=0xFFFF)
    hid_pid: int = Field(default=0x000C, ge=0, le=0xFFFF)
    hid_path: str | None = None
    cm108_gpio_pin: int = Field(default=3, ge=1, le=4)


class CosConfig(BaseModel):
    """COS / squelch detection subsystem configuration."""

    driver: CosDriver = "cat_poll"
    gpio_chip: str = "/dev/gpiochip0"
    gpio_pin: int = Field(default=23, ge=0, le=27)
    serial_port: str = ""
    invert: bool = False
    audio_threshold_dbfs: float = Field(default=-40.0, ge=-80.0, le=-5.0)


class AudioProfileConfig(BaseModel):
    """Audio routing & profile-default gain/DSP preferences."""

    input_device: str | None = None
    output_device: str | None = None
    channel_mode: AudioChannelMode = "mono"
    sample_rate: int = Field(default=48000, ge=8000, le=96000)
    frame_ms: int = Field(default=20, ge=10, le=60)
    rx_gain_db: float = Field(default=0.0, ge=-24.0, le=12.0)
    tx_gain_db: float = Field(default=0.0, ge=-30.0, le=12.0)
    default_dsp_profile: DspProfileName = "voice"


class _StoredProfileConfig(BaseModel):
    """Internal JSON payload stored in `device_profiles.config_json`."""

    cat: CatConfig = Field(default_factory=CatConfig)
    ptt: PttConfig = Field(default_factory=PttConfig)
    cos: CosConfig = Field(default_factory=CosConfig)
    audio: AudioProfileConfig = Field(default_factory=AudioProfileConfig)
    capabilities: ProfileCapabilities = Field(default_factory=ProfileCapabilities)


class DeviceProfileBase(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=250)
    cat: CatConfig = Field(default_factory=CatConfig)
    ptt: PttConfig = Field(default_factory=PttConfig)
    cos: CosConfig = Field(default_factory=CosConfig)
    audio: AudioProfileConfig = Field(default_factory=AudioProfileConfig)
    capabilities: ProfileCapabilities = Field(default_factory=ProfileCapabilities)


class DeviceProfileCreate(DeviceProfileBase):
    """Payload for `POST /api/profiles`."""


class DeviceProfileUpdate(BaseModel):
    """Partial or full update payload for `PUT /api/profiles/{id}`."""

    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=250)
    cat: CatConfig | None = None
    ptt: PttConfig | None = None
    cos: CosConfig | None = None
    audio: AudioProfileConfig | None = None
    capabilities: ProfileCapabilities | None = None


class DeviceProfile(DeviceProfileBase):
    """Persisted device profile returned by REST & WebSocket APIs."""

    id: int
    is_default: bool = False
    is_active: bool = False
    created_at: str = ""
    updated_at: str = ""


def build_default_rt95_profile(settings: Settings | None = None) -> DeviceProfileCreate:
    """Create the factory default Retevis RT95 / AT-778UV profile from current Settings."""
    cfg = settings or Settings()
    return DeviceProfileCreate(
        name="Retevis RT95 / AT-778UV (Standard)",
        description="1-Kabel-RJ45-Lösung (Mic-Bus CAT + Optokoppler GPIO + USB-Soundkarte)",
        cat=CatConfig(
            driver="rt95_micbus",
            serial_port=cfg.serial_port,
            timeout_s=cfg.serial_timeout_s,
            retries=cfg.serial_retries,
            write_interval_s=cfg.serial_write_interval_s,
        ),
        ptt=PttConfig(
            driver="mock" if cfg.mock_hardware else "rpi_gpio",
            gpio_chip=cfg.gpio_chip,
            gpio_ptt_pin=cfg.gpio_ptt_pin,
            gpio_up_pin=cfg.gpio_up_pin,
            gpio_down_pin=cfg.gpio_down_pin,
            gpio_pulse_ms=cfg.gpio_pulse_ms,
        ),
        cos=CosConfig(driver="cat_poll"),
        audio=AudioProfileConfig(
            input_device=cfg.audio_input_device,
            output_device=cfg.audio_output_device,
            channel_mode="mono",
            sample_rate=cfg.audio_sample_rate,
            frame_ms=cfg.audio_frame_ms,
            rx_gain_db=0.0,
            tx_gain_db=0.0,
            default_dsp_profile="voice",
        ),
        capabilities=ProfileCapabilities(
            vfo_tune=True,
            band_limits=[(136_000_000, 174_000_000), (400_000_000, 490_000_000)],
            modes=["FM", "NFM"],
            s_meter=False,
            ctcss=True,
            power_control=True,
            up_down_gpio=True,
            offset=True,
            bandwidth=True,
            volume_control=True,
            squelch_control=True,
            dual_vfo=True,
        ),
    )


def _row_to_profile(row: sqlite3.Row) -> DeviceProfile:
    raw_cfg = json.loads(row["config_json"])
    stored = _StoredProfileConfig.model_validate(raw_cfg)
    return DeviceProfile(
        id=int(row["id"]),
        name=str(row["name"]),
        description=str(row["description"]),
        is_default=bool(row["is_default"]),
        is_active=bool(row["is_active"]),
        cat=stored.cat,
        ptt=stored.ptt,
        cos=stored.cos,
        audio=stored.audio,
        capabilities=stored.capabilities,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class ProfileRepository:
    """SQLite CRUD repository for configurable transceiver/interface profiles."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def ensure_default_profile(self, settings: Settings | None = None) -> DeviceProfile:
        """Guarantee at least one profile exists (RT95 default) and exactly one is active."""
        existing = self.list_profiles()
        if not existing:
            default_spec = build_default_rt95_profile(settings)
            return self._insert_profile(default_spec, is_default=True, is_active=True)

        active = next((p for p in existing if p.is_active), None)
        if active is None:
            return self.set_active_profile(existing[0].id)
        return active

    def _insert_profile(
        self,
        payload: DeviceProfileCreate,
        *,
        is_default: bool = False,
        is_active: bool = False,
    ) -> DeviceProfile:
        stored = _StoredProfileConfig(
            cat=payload.cat,
            ptt=payload.ptt,
            cos=payload.cos,
            audio=payload.audio,
            capabilities=payload.capabilities,
        )
        cfg_json = stored.model_dump_json()
        with self._db.transaction() as conn:
            if is_active:
                conn.execute("UPDATE device_profiles SET is_active = 0")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO device_profiles (name, description, is_default, is_active, config_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        payload.name.strip(),
                        payload.description.strip(),
                        1 if is_default else 0,
                        1 if is_active else 0,
                        cfg_json,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Ein Geräteprofil mit dem Namen '{payload.name}' existiert bereits.") from exc
            row = conn.execute(
                "SELECT * FROM device_profiles WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            assert row is not None
            return _row_to_profile(row)

    def list_profiles(self) -> list[DeviceProfile]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM device_profiles ORDER BY is_default DESC, id ASC"
            ).fetchall()
            return [_row_to_profile(r) for r in rows]

    def get_profile(self, profile_id: int) -> DeviceProfile | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM device_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            return _row_to_profile(row) if row is not None else None

    def get_active_profile(self) -> DeviceProfile | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM device_profiles WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            return _row_to_profile(row) if row is not None else None

    def create_profile(self, payload: DeviceProfileCreate) -> DeviceProfile:
        return self._insert_profile(payload, is_default=False, is_active=False)

    def update_profile(self, profile_id: int, payload: DeviceProfileUpdate) -> DeviceProfile | None:
        existing = self.get_profile(profile_id)
        if existing is None:
            return None

        merged: dict[str, Any] = {
            "name": payload.name.strip() if payload.name is not None else existing.name,
            "description": (
                payload.description.strip()
                if payload.description is not None
                else existing.description
            ),
            "cat": payload.cat if payload.cat is not None else existing.cat,
            "ptt": payload.ptt if payload.ptt is not None else existing.ptt,
            "cos": payload.cos if payload.cos is not None else existing.cos,
            "audio": payload.audio if payload.audio is not None else existing.audio,
            "capabilities": (
                payload.capabilities
                if payload.capabilities is not None
                else existing.capabilities
            ),
        }
        stored = _StoredProfileConfig(
            cat=merged["cat"],
            ptt=merged["ptt"],
            cos=merged["cos"],
            audio=merged["audio"],
            capabilities=merged["capabilities"],
        )
        with self._db.transaction() as conn:
            try:
                conn.execute(
                    """
                    UPDATE device_profiles
                    SET name = ?, description = ?, config_json = ?,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                    WHERE id = ?
                    """,
                    (merged["name"], merged["description"], stored.model_dump_json(), profile_id),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    f"Ein Geräteprofil mit dem Namen '{merged['name']}' existiert bereits."
                ) from exc
            row = conn.execute(
                "SELECT * FROM device_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            assert row is not None
            return _row_to_profile(row)

    def set_active_profile(self, profile_id: int) -> DeviceProfile:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM device_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Geräteprofil {profile_id} nicht gefunden")
            conn.execute("UPDATE device_profiles SET is_active = 0")
            conn.execute(
                """
                UPDATE device_profiles
                SET is_active = 1, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                WHERE id = ?
                """,
                (profile_id,),
            )
            updated = conn.execute(
                "SELECT * FROM device_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            assert updated is not None
            return _row_to_profile(updated)

    def delete_profile(self, profile_id: int) -> bool:
        existing = self.get_profile(profile_id)
        if existing is None:
            return False
        if existing.is_active:
            raise ValueError(
                "Das aktuell aktive Geräteprofil kann nicht gelöscht werden. "
                "Bitte zuerst ein anderes Profil aktivieren."
            )
        all_profiles = self.list_profiles()
        if len(all_profiles) <= 1:
            raise ValueError("Das letzte verbleibende Geräteprofil kann nicht gelöscht werden.")
        with self._db.transaction() as conn:
            cur = conn.execute("DELETE FROM device_profiles WHERE id = ?", (profile_id,))
            return cur.rowcount > 0
