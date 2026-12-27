"""Thread-safe SQLite database connection and schema management."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 2

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT 'Allgemein',
    rx_hz INTEGER NOT NULL,
    offset_hz INTEGER NOT NULL DEFAULT 0,
    duplex TEXT NOT NULL DEFAULT 'simplex',
    bandwidth_hz INTEGER NOT NULL DEFAULT 12500,
    power TEXT NOT NULL DEFAULT 'medium',
    tx_tone_mode TEXT NOT NULL DEFAULT 'off',
    tx_ctcss_tenths INTEGER,
    tx_dcs_code INTEGER,
    tx_dcs_invert INTEGER NOT NULL DEFAULT 0,
    rx_tone_mode TEXT NOT NULL DEFAULT 'off',
    rx_ctcss_tenths INTEGER,
    rx_dcs_code INTEGER,
    rx_dcs_invert INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    favorite INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_channels_group ON channels (group_name);
CREATE INDEX IF NOT EXISTS idx_channels_favorite ON channels (favorite);
CREATE INDEX IF NOT EXISTS idx_channels_sort ON channels (sort_order, id);
CREATE INDEX IF NOT EXISTS idx_channels_rx_hz ON channels (rx_hz);

CREATE TABLE IF NOT EXISTS device_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    is_default INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_profiles_active ON device_profiles (is_active);
"""


class Database:
    """SQLite database wrapper supporting file-backed and `:memory:` storage."""

    def __init__(self, path: Path | str) -> None:
        self._path = str(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            if self._path != ":memory:":
                db_path = Path(self._path)
                db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            if self._path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(_SCHEMA_SQL)
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.commit()
            self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._conn is None:
                self.connect()
            assert self._conn is not None
            try:
                yield self._conn
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
