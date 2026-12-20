"""Pydantic models and validation for stored radio channels / repeaters."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from remote.hal._at778_compat import at778_radio as r

VALID_BANDWIDTHS = frozenset(r.BANDWIDTH_CODES.keys())
VALID_POWERS = frozenset(r.POWER_CODES.keys())
VALID_CTCSS = frozenset(r.CTCSS_TONES)


def _validate_tone(
    direction: str,
    mode: str,
    ctcss_tenths: int | None,
    dcs_code: int | None,
) -> None:
    if mode == "off":
        return
    if mode == "ctcss":
        if ctcss_tenths is None:
            raise ValueError(f"{direction}_ctcss_tenths is required when {direction}_tone_mode='ctcss'")
        if ctcss_tenths not in VALID_CTCSS:
            raise ValueError(f"{ctcss_tenths / 10:.1f} Hz is not a valid RT95/AT-778UV CTCSS tone")
        return
    if mode == "dcs":
        if dcs_code is None:
            raise ValueError(f"{direction}_dcs_code is required when {direction}_tone_mode='dcs'")
        r.dcs_to_wire(dcs_code)


class ChannelBase(BaseModel):
    """Shared validated fields for a repeater or simplex channel."""

    name: str = Field(..., min_length=1, max_length=64)
    group: str = Field(default="Allgemein", max_length=64)
    rx_hz: int = Field(..., gt=0, lt=r.MAX_FREQ)
    offset_hz: int = Field(default=0, ge=0, lt=r.MAX_FREQ)
    duplex: Literal["simplex", "-"] = Field(default="simplex")
    bandwidth_hz: int = Field(default=12500)
    power: Literal["low", "medium", "high"] = Field(default="medium")
    tx_tone_mode: Literal["off", "ctcss", "dcs"] = Field(default="off")
    tx_ctcss_tenths: int | None = Field(default=None)
    tx_dcs_code: int | None = Field(default=None)
    tx_dcs_invert: bool = Field(default=False)
    rx_tone_mode: Literal["off", "ctcss", "dcs"] = Field(default="off")
    rx_ctcss_tenths: int | None = Field(default=None)
    rx_dcs_code: int | None = Field(default=None)
    rx_dcs_invert: bool = Field(default=False)
    notes: str = Field(default="", max_length=500)
    favorite: bool = Field(default=False)
    sort_order: int = Field(default=0)

    @field_validator("name", "group")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("rx_hz", "offset_hz")
    @classmethod
    def _check_ten_hz_grid(cls, value: int) -> int:
        if value % 10 != 0:
            raise ValueError(f"{value} Hz must be a multiple of 10 Hz")
        return value

    @field_validator("bandwidth_hz")
    @classmethod
    def _check_bandwidth(cls, value: int) -> int:
        if value not in VALID_BANDWIDTHS:
            raise ValueError(f"bandwidth_hz must be one of {sorted(VALID_BANDWIDTHS)}")
        return value

    @model_validator(mode="after")
    def _check_cross_fields(self) -> ChannelBase:
        # Normalize simplex / negative duplex consistency for v1 policy.
        if self.offset_hz == 0:
            self.duplex = "simplex"
        elif self.duplex == "simplex":
            raise ValueError("duplex='simplex' requires offset_hz == 0 (use duplex='-' for repeaters)")

        _validate_tone("tx", self.tx_tone_mode, self.tx_ctcss_tenths, self.tx_dcs_code)
        _validate_tone("rx", self.rx_tone_mode, self.rx_ctcss_tenths, self.rx_dcs_code)

        if self.tx_tone_mode != "ctcss":
            self.tx_ctcss_tenths = None
        if self.tx_tone_mode != "dcs":
            self.tx_dcs_code = None
            self.tx_dcs_invert = False
        if self.rx_tone_mode != "ctcss":
            self.rx_ctcss_tenths = None
        if self.rx_tone_mode != "dcs":
            self.rx_dcs_code = None
            self.rx_dcs_invert = False
        return self


class ChannelCreate(ChannelBase):
    """Payload to create a new channel."""


class ChannelUpdate(BaseModel):
    """Partial or full update payload for an existing channel."""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    group: str | None = Field(default=None, max_length=64)
    rx_hz: int | None = Field(default=None, gt=0, lt=r.MAX_FREQ)
    offset_hz: int | None = Field(default=None, ge=0, lt=r.MAX_FREQ)
    duplex: Literal["simplex", "-"] | None = Field(default=None)
    bandwidth_hz: int | None = Field(default=None)
    power: Literal["low", "medium", "high"] | None = Field(default=None)
    tx_tone_mode: Literal["off", "ctcss", "dcs"] | None = Field(default=None)
    tx_ctcss_tenths: int | None = Field(default=None)
    tx_dcs_code: int | None = Field(default=None)
    tx_dcs_invert: bool | None = Field(default=None)
    rx_tone_mode: Literal["off", "ctcss", "dcs"] | None = Field(default=None)
    rx_ctcss_tenths: int | None = Field(default=None)
    rx_dcs_code: int | None = Field(default=None)
    rx_dcs_invert: bool | None = Field(default=None)
    notes: str | None = Field(default=None, max_length=500)
    favorite: bool | None = Field(default=None)
    sort_order: int | None = Field(default=None)


class Channel(ChannelBase):
    """Stored channel record returned by the API."""

    id: int
    created_at: str
    updated_at: str


class ChannelImportRequest(BaseModel):
    """Payload for bulk JSON or CHIRP CSV import."""

    format: Literal["json", "chirp_csv"] = "json"
    replace: bool = False
    channels: list[dict] | None = None
    csv_text: str | None = None


class ChannelImportResult(BaseModel):
    """Summary returned after a channel import."""

    imported: int
    skipped: int
    errors: list[str] = Field(default_factory=list)
