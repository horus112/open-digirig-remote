"""Tests for SQLite channel database, validation, filtering, and JSON/CHIRP import/export."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from remote.storage import ChannelCreate, ChannelRepository, ChannelUpdate, Database


def test_channel_crud_and_persistence(tmp_path: Path) -> None:
    db_file = tmp_path / "subdir" / "channels.db"
    db = Database(db_file)
    db.connect()
    repo = ChannelRepository(db)

    created = repo.create_channel(
        ChannelCreate(
            name="DB0XYZ 70cm",
            group="Relais Lokal",
            rx_hz=438_825_000,
            offset_hz=7_600_000,
            duplex="-",
            bandwidth_hz=12500,
            power="medium",
            tx_tone_mode="ctcss",
            tx_ctcss_tenths=1230,
            notes="Echolink aktiv",
            favorite=True,
            sort_order=10,
        )
    )
    assert created.id > 0
    assert created.name == "DB0XYZ 70cm"
    assert created.tx_ctcss_tenths == 1230
    assert created.favorite is True

    # Update partial fields
    updated = repo.update_channel(
        created.id,
        ChannelUpdate(power="high", rx_tone_mode="ctcss", rx_ctcss_tenths=1230),
    )
    assert updated is not None
    assert updated.power == "high"
    assert updated.rx_tone_mode == "ctcss"
    assert updated.rx_ctcss_tenths == 1230

    # Reopen from disk to prove SQLite persistence
    db.close()
    db2 = Database(db_file)
    db2.connect()
    repo2 = ChannelRepository(db2)
    loaded = repo2.get_channel(created.id)
    assert loaded is not None
    assert loaded.name == "DB0XYZ 70cm"
    assert loaded.power == "high"

    assert repo2.delete_channel(created.id) is True
    assert repo2.delete_channel(created.id) is False
    assert repo2.get_channel(created.id) is None
    db2.close()


def test_channel_validation_enforces_rt95_and_v1_duplex_rules() -> None:
    # Positive duplex rejected by v1 Literal["simplex", "-"]
    with pytest.raises(ValidationError):
        ChannelCreate(name="Bad+", rx_hz=145_600_000, offset_hz=600_000, duplex="+")  # type: ignore[arg-type]

    # Simplex with non-zero offset rejected
    with pytest.raises(ValidationError):
        ChannelCreate(name="BadSimplex", rx_hz=145_500_000, offset_hz=600_000, duplex="simplex")

    # Non-10Hz grid rejected
    with pytest.raises(ValidationError):
        ChannelCreate(name="BadGrid", rx_hz=145_500_005)

    # Invalid CTCSS tone rejected
    with pytest.raises(ValidationError):
        ChannelCreate(
            name="BadTone",
            rx_hz=145_500_000,
            tx_tone_mode="ctcss",
            tx_ctcss_tenths=999,
        )

    # Invalid octal DCS code rejected
    with pytest.raises(ValidationError):
        ChannelCreate(
            name="BadDCS",
            rx_hz=145_500_000,
            tx_tone_mode="dcs",
            tx_dcs_code=888,
        )

    # Zero offset automatically normalizes duplex to simplex
    ch = ChannelCreate(name="Simplex", rx_hz=145_500_000, offset_hz=0, duplex="-")
    assert ch.duplex == "simplex"


def test_channel_search_group_band_and_favorites_filters() -> None:
    db = Database(":memory:")
    db.connect()
    repo = ChannelRepository(db)

    repo.create_channel(
        ChannelCreate(
            name="Anruf 2m",
            group="Simplex",
            rx_hz=145_500_000,
            favorite=True,
            sort_order=1,
        )
    )
    repo.create_channel(
        ChannelCreate(
            name="DB0ABC 2m",
            group="Relais",
            rx_hz=145_750_000,
            offset_hz=600_000,
            duplex="-",
            sort_order=2,
        )
    )
    repo.create_channel(
        ChannelCreate(
            name="DB0XYZ 70cm",
            group="Relais",
            rx_hz=438_825_000,
            offset_hz=7_600_000,
            duplex="-",
            notes="Echolink",
            favorite=True,
            sort_order=3,
        )
    )

    assert len(repo.list_channels(band="2m")) == 2
    assert len(repo.list_channels(band="70cm")) == 1
    assert len(repo.list_channels(group="Relais")) == 2
    assert len(repo.list_channels(favorites_only=True)) == 2
    assert [c.name for c in repo.list_channels(q="Echolink")] == ["DB0XYZ 70cm"]

    with pytest.raises(ValueError, match="band"):
        repo.list_channels(band="6m")

    db.close()


def test_json_and_chirp_csv_import_export_roundtrip() -> None:
    db = Database(":memory:")
    db.connect()
    repo = ChannelRepository(db)

    # JSON import with 2 valid rows + 1 invalid (+ duplex)
    res_json = repo.import_json(
        [
            {
                "name": "Anruf 2m",
                "rx_hz": 145_500_000,
                "offset_hz": 0,
                "duplex": "simplex",
            },
            {
                "name": "DB0TEST",
                "rx_hz": 438_900_000,
                "offset_hz": 7_600_000,
                "duplex": "-",
                "tx_tone_mode": "ctcss",
                "tx_ctcss_tenths": 885,
            },
            {
                "name": "Unsupported Plus",
                "rx_hz": 444_000_000,
                "offset_hz": 5_000_000,
                "duplex": "+",
            },
        ]
    )
    assert res_json.imported == 2
    assert res_json.skipped == 1
    assert len(res_json.errors) == 1

    exported_json = repo.export_json()
    assert len(exported_json) == 2

    # Export CHIRP CSV and re-import with replace=True
    csv_text = repo.export_chirp_csv()
    assert "DB0TEST" in csv_text
    assert "438.900000" in csv_text

    # Add an extra unsupported '+' row to verify graceful skip
    csv_with_plus = (
        csv_text
        + "3,US_RPT,444.500000,+,5.000000,Tone,88.5,88.5,023,NN,FM,12.50,Skip me\n"
    )
    res_csv = repo.import_chirp_csv(csv_with_plus, replace=True)
    assert res_csv.imported == 2
    assert res_csv.skipped == 1
    assert "not supported in v1" in res_csv.errors[0]

    reloaded = repo.list_channels()
    assert len(reloaded) == 2
    assert reloaded[1].name == "DB0TEST"
    assert reloaded[1].rx_hz == 438_900_000
    assert reloaded[1].offset_hz == 7_600_000
    assert reloaded[1].duplex == "-"
    assert reloaded[1].tx_tone_mode == "ctcss"
    assert reloaded[1].tx_ctcss_tenths == 885

    db.close()
