"""CRUD, filtering, and JSON / CHIRP-CSV import/export for stored channels."""

from __future__ import annotations

import csv
import io
import sqlite3
from typing import Any

from pydantic import ValidationError

from remote.storage.database import Database
from remote.storage.models import (
    Channel,
    ChannelCreate,
    ChannelImportResult,
    ChannelUpdate,
)

BAND_RANGES: dict[str, tuple[int, int]] = {
    "2m": (136_000_000, 174_000_000),
    "70cm": (400_000_000, 490_000_000),
}

CHIRP_CSV_HEADER = (
    "Location",
    "Name",
    "Frequency",
    "Duplex",
    "Offset",
    "Tone",
    "rToneFreq",
    "cToneFreq",
    "DtcsCode",
    "DtcsPolarity",
    "Mode",
    "TStep",
    "Comment",
)


def _row_to_channel(row: sqlite3.Row) -> Channel:
    return Channel(
        id=int(row["id"]),
        name=str(row["name"]),
        group=str(row["group_name"]),
        rx_hz=int(row["rx_hz"]),
        offset_hz=int(row["offset_hz"]),
        duplex=str(row["duplex"]),  # type: ignore[arg-type]
        bandwidth_hz=int(row["bandwidth_hz"]),
        power=str(row["power"]),  # type: ignore[arg-type]
        tx_tone_mode=str(row["tx_tone_mode"]),  # type: ignore[arg-type]
        tx_ctcss_tenths=row["tx_ctcss_tenths"],
        tx_dcs_code=row["tx_dcs_code"],
        tx_dcs_invert=bool(row["tx_dcs_invert"]),
        rx_tone_mode=str(row["rx_tone_mode"]),  # type: ignore[arg-type]
        rx_ctcss_tenths=row["rx_ctcss_tenths"],
        rx_dcs_code=row["rx_dcs_code"],
        rx_dcs_invert=bool(row["rx_dcs_invert"]),
        notes=str(row["notes"]),
        favorite=bool(row["favorite"]),
        sort_order=int(row["sort_order"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _mhz_str_to_hz(raw: str) -> int:
    """Convert MHz string (e.g. '438.825000') to 10-Hz-rounded integer Hz."""
    hz = round(float(raw.strip()) * 1_000_000)
    return int(round(hz / 10.0) * 10)


def _parse_chirp_row(row: dict[str, str], index: int) -> ChannelCreate:
    name = (row.get("Name") or "").strip() or f"CH {index}"
    rx_hz = _mhz_str_to_hz(row["Frequency"])

    raw_duplex = (row.get("Duplex") or "").strip()
    raw_offset = (row.get("Offset") or "0").strip()
    offset_hz = _mhz_str_to_hz(raw_offset) if raw_offset else 0

    if raw_duplex in ("+", "split", "off"):
        raise ValueError(f"Duplex '{raw_duplex}' is not supported in v1")
    if raw_duplex == "-":
        duplex = "-" if offset_hz > 0 else "simplex"
    elif raw_duplex in ("", "simplex"):
        duplex = "simplex"
        offset_hz = 0
    else:
        raise ValueError(f"Unknown CHIRP duplex value '{raw_duplex}'")

    mode = (row.get("Mode") or "FM").strip().upper()
    bandwidth_hz = 12500 if mode in ("NFM", "FMN") else 25000

    tone_flag = (row.get("Tone") or "").strip().upper()
    polarity = (row.get("DtcsPolarity") or "NN").strip().upper()
    tx_invert = len(polarity) >= 1 and polarity[0] == "R"
    rx_invert = len(polarity) >= 2 and polarity[1] == "R"

    tx_tone_mode = "off"
    tx_ctcss_tenths: int | None = None
    tx_dcs_code: int | None = None
    rx_tone_mode = "off"
    rx_ctcss_tenths: int | None = None
    rx_dcs_code: int | None = None

    if tone_flag == "TONE":
        tx_tone_mode = "ctcss"
        tx_ctcss_tenths = round(float(row.get("rToneFreq") or "88.5") * 10)
    elif tone_flag == "TSQL":
        ctcss_val = round(float(row.get("cToneFreq") or row.get("rToneFreq") or "88.5") * 10)
        tx_tone_mode = "ctcss"
        tx_ctcss_tenths = ctcss_val
        rx_tone_mode = "ctcss"
        rx_ctcss_tenths = ctcss_val
    elif tone_flag == "DTCS":
        dcs_val = int((row.get("DtcsCode") or "23").strip())
        tx_tone_mode = "dcs"
        tx_dcs_code = dcs_val
        rx_tone_mode = "dcs"
        rx_dcs_code = dcs_val

    comment = (row.get("Comment") or "").strip()
    return ChannelCreate(
        name=name,
        group="CHIRP Import",
        rx_hz=rx_hz,
        offset_hz=offset_hz,
        duplex=duplex,  # type: ignore[arg-type]
        bandwidth_hz=bandwidth_hz,
        power="medium",
        tx_tone_mode=tx_tone_mode,  # type: ignore[arg-type]
        tx_ctcss_tenths=tx_ctcss_tenths,
        tx_dcs_code=tx_dcs_code,
        tx_dcs_invert=tx_invert,
        rx_tone_mode=rx_tone_mode,  # type: ignore[arg-type]
        rx_ctcss_tenths=rx_ctcss_tenths,
        rx_dcs_code=rx_dcs_code,
        rx_dcs_invert=rx_invert,
        notes=comment,
        sort_order=index,
    )


class ChannelRepository:
    """Repository providing CRUD, search, and import/export on SQLite channels."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def list_channels(
        self,
        *,
        q: str | None = None,
        group: str | None = None,
        band: str | None = None,
        favorites_only: bool = False,
    ) -> list[Channel]:
        clauses: list[str] = []
        params: list[Any] = []

        if q:
            like = f"%{q.strip()}%"
            clauses.append("(name LIKE ? OR group_name LIKE ? OR notes LIKE ?)")
            params.extend([like, like, like])
        if group:
            clauses.append("group_name = ?")
            params.append(group.strip())
        if band:
            band_key = band.strip().lower()
            if band_key not in BAND_RANGES:
                raise ValueError(f"band must be one of {sorted(BAND_RANGES)}")
            lo, hi = BAND_RANGES[band_key]
            clauses.append("rx_hz BETWEEN ? AND ?")
            params.extend([lo, hi])
        if favorites_only:
            clauses.append("favorite = 1")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM channels {where} ORDER BY sort_order ASC, id ASC"
        with self._db.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_channel(row) for row in rows]

    def get_channel(self, channel_id: int) -> Channel | None:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        return _row_to_channel(row) if row is not None else None

    def create_channel(self, data: ChannelCreate) -> Channel:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO channels (
                    name, group_name, rx_hz, offset_hz, duplex, bandwidth_hz, power,
                    tx_tone_mode, tx_ctcss_tenths, tx_dcs_code, tx_dcs_invert,
                    rx_tone_mode, rx_ctcss_tenths, rx_dcs_code, rx_dcs_invert,
                    notes, favorite, sort_order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.name,
                    data.group,
                    data.rx_hz,
                    data.offset_hz,
                    data.duplex,
                    data.bandwidth_hz,
                    data.power,
                    data.tx_tone_mode,
                    data.tx_ctcss_tenths,
                    data.tx_dcs_code,
                    int(data.tx_dcs_invert),
                    data.rx_tone_mode,
                    data.rx_ctcss_tenths,
                    data.rx_dcs_code,
                    int(data.rx_dcs_invert),
                    data.notes,
                    int(data.favorite),
                    data.sort_order,
                ),
            )
            new_id = int(cursor.lastrowid or 0)
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (new_id,)).fetchone()
        assert row is not None
        return _row_to_channel(row)

    def update_channel(self, channel_id: int, patch: ChannelUpdate) -> Channel | None:
        existing = self.get_channel(channel_id)
        if existing is None:
            return None

        merged_dict = existing.model_dump(exclude={"id", "created_at", "updated_at"})
        updates = patch.model_dump(exclude_unset=True)
        merged_dict.update(updates)
        # Re-validate merged channel against full domain rules.
        validated = ChannelCreate.model_validate(merged_dict)

        with self._db.transaction() as conn:
            conn.execute(
                """
                UPDATE channels SET
                    name = ?, group_name = ?, rx_hz = ?, offset_hz = ?, duplex = ?,
                    bandwidth_hz = ?, power = ?,
                    tx_tone_mode = ?, tx_ctcss_tenths = ?, tx_dcs_code = ?, tx_dcs_invert = ?,
                    rx_tone_mode = ?, rx_ctcss_tenths = ?, rx_dcs_code = ?, rx_dcs_invert = ?,
                    notes = ?, favorite = ?, sort_order = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                WHERE id = ?
                """,
                (
                    validated.name,
                    validated.group,
                    validated.rx_hz,
                    validated.offset_hz,
                    validated.duplex,
                    validated.bandwidth_hz,
                    validated.power,
                    validated.tx_tone_mode,
                    validated.tx_ctcss_tenths,
                    validated.tx_dcs_code,
                    int(validated.tx_dcs_invert),
                    validated.rx_tone_mode,
                    validated.rx_ctcss_tenths,
                    validated.rx_dcs_code,
                    int(validated.rx_dcs_invert),
                    validated.notes,
                    int(validated.favorite),
                    validated.sort_order,
                    channel_id,
                ),
            )
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        return _row_to_channel(row) if row is not None else None

    def delete_channel(self, channel_id: int) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
            return cursor.rowcount > 0

    def clear_all(self) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM channels")

    def export_json(self) -> list[dict[str, Any]]:
        return [
            ch.model_dump(exclude={"id", "created_at", "updated_at"})
            for ch in self.list_channels()
        ]

    def import_json(self, items: list[dict[str, Any]], *, replace: bool = False) -> ChannelImportResult:
        validated_items: list[ChannelCreate] = []
        errors: list[str] = []
        for idx, raw in enumerate(items, 1):
            try:
                validated_items.append(ChannelCreate.model_validate(raw))
            except (ValidationError, ValueError) as exc:
                errors.append(f"Row {idx}: {exc}")

        if replace and validated_items:
            self.clear_all()
        for item in validated_items:
            self.create_channel(item)
        return ChannelImportResult(
            imported=len(validated_items),
            skipped=len(errors),
            errors=errors,
        )

    def export_chirp_csv(self) -> str:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=CHIRP_CSV_HEADER)
        writer.writeheader()
        for idx, ch in enumerate(self.list_channels(), 1):
            tone_flag = ""
            r_tone = "88.5"
            c_tone = "88.5"
            dcs_code = "023"
            polarity = "NN"
            if ch.tx_tone_mode == "ctcss" and ch.rx_tone_mode == "ctcss":
                tone_flag = "TSQL"
                r_tone = f"{(ch.tx_ctcss_tenths or 885) / 10:.1f}"
                c_tone = f"{(ch.rx_ctcss_tenths or 885) / 10:.1f}"
            elif ch.tx_tone_mode == "ctcss":
                tone_flag = "Tone"
                r_tone = f"{(ch.tx_ctcss_tenths or 885) / 10:.1f}"
            elif ch.tx_tone_mode == "dcs":
                tone_flag = "DTCS"
                dcs_code = f"{ch.tx_dcs_code or 23:03d}"
                polarity = ("R" if ch.tx_dcs_invert else "N") + (
                    "R" if ch.rx_dcs_invert else "N"
                )

            writer.writerow(
                {
                    "Location": idx,
                    "Name": ch.name,
                    "Frequency": f"{ch.rx_hz / 1_000_000:.6f}",
                    "Duplex": "-" if ch.duplex == "-" else "",
                    "Offset": f"{ch.offset_hz / 1_000_000:.6f}",
                    "Tone": tone_flag,
                    "rToneFreq": r_tone,
                    "cToneFreq": c_tone,
                    "DtcsCode": dcs_code,
                    "DtcsPolarity": polarity,
                    "Mode": "NFM" if ch.bandwidth_hz <= 12500 else "FM",
                    "TStep": "12.50",
                    "Comment": ch.notes,
                }
            )
        return buf.getvalue()

    def import_chirp_csv(self, csv_text: str, *, replace: bool = False) -> ChannelImportResult:
        reader = csv.DictReader(io.StringIO(csv_text))
        validated_items: list[ChannelCreate] = []
        errors: list[str] = []
        for idx, row in enumerate(reader, 1):
            try:
                validated_items.append(_parse_chirp_row(row, idx))
            except (KeyError, ValueError, ValidationError) as exc:
                errors.append(f"CSV line {idx}: {exc}")

        if replace and validated_items:
            self.clear_all()
        for item in validated_items:
            self.create_channel(item)
        return ChannelImportResult(
            imported=len(validated_items),
            skipped=len(errors),
            errors=errors,
        )
