"""Thread-safe central state store and JSON serialization helpers."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any

from remote.hal.interfaces import AudioLevel, BusHealth, RadioSnapshot, RadioStatus, ToneState


def tone_to_dict(tone: ToneState) -> dict[str, Any]:
    return {
        "mode": tone.mode,
        "ctcss_tenths": tone.ctcss_tenths,
        "dcs_code": tone.dcs_code,
        "dcs_invert": tone.dcs_invert,
    }


def snapshot_to_dict(snap: RadioSnapshot) -> dict[str, Any]:
    return {
        "model": snap.model,
        "version": snap.version,
        "slot": snap.slot,
        "vfo": snap.vfo,
        "channel": snap.channel,
        "band_limit": snap.band_limit,
        "dual_watch": snap.dual_watch,
        "scanning": snap.scanning,
        "frequency_hz": snap.frequency_hz,
        "offset_hz": snap.offset_hz,
        "duplex": snap.duplex,
        "bandwidth_hz": snap.bandwidth_hz,
        "power": snap.power,
        "tx_tone": tone_to_dict(snap.tx_tone),
        "rx_tone": tone_to_dict(snap.rx_tone),
        "squelch": snap.squelch,
        "volume": snap.volume,
        "step_hz": snap.step_hz,
        "cos_a": snap.cos_a,
        "cos_b": snap.cos_b,
        "monitor": snap.monitor,
        "other_slot": snap.other_slot,
        "other_vfo": snap.other_vfo,
        "other_channel": snap.other_channel,
    }


def health_to_dict(health: BusHealth) -> dict[str, Any]:
    return {
        "connected": health.connected,
        "mock": health.mock,
        "consecutive_failures": health.consecutive_failures,
        "last_ok_at": health.last_ok_at,
        "last_error": health.last_error,
    }


def audio_level_to_dict(
    rx: AudioLevel, tx: AudioLevel, *, cos_open: bool
) -> dict[str, Any]:
    return {
        "rx_rms_db": rx.rms_db,
        "rx_peak_db": rx.peak_db,
        "rx_clipping": rx.clipping,
        "cos_open": cos_open,
        "tx_rms_db": tx.rms_db,
        "tx_peak_db": tx.peak_db,
        "tx_clipping": tx.clipping,
    }


class RadioStateStore:
    """Holds latest transceiver snapshot and computes minimal state deltas."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snapshot: RadioSnapshot | None = None
        self._last_dict: dict[str, Any] = {}
        self._active_channel_id: int | None = None

    @property
    def snapshot(self) -> RadioSnapshot | None:
        with self._lock:
            return self._snapshot

    @property
    def active_channel_id(self) -> int | None:
        with self._lock:
            return self._active_channel_id

    def set_active_channel_id(self, channel_id: int | None) -> bool:
        with self._lock:
            changed = self._active_channel_id != channel_id
            self._active_channel_id = channel_id
            return changed

    def is_vfo(self) -> bool:
        with self._lock:
            return bool(self._snapshot.vfo) if self._snapshot is not None else False

    def is_cos_open(self) -> bool:
        with self._lock:
            if self._snapshot is None:
                return False
            if self._snapshot.monitor:
                return True
            return (
                self._snapshot.cos_b
                if self._snapshot.slot == "B"
                else self._snapshot.cos_a
            )

    def update_snapshot(self, snap: RadioSnapshot) -> dict[str, Any]:
        """Store new snapshot and return dictionary of fields that changed."""
        new_dict = snapshot_to_dict(snap)
        with self._lock:
            delta = {
                k: v for k, v in new_dict.items() if self._last_dict.get(k) != v
            }
            self._snapshot = snap
            self._last_dict = new_dict
            return delta

    def update_status(self, status: RadioStatus) -> dict[str, Any]:
        """Merge fast status frame into cached snapshot and return changed fields."""
        with self._lock:
            if self._snapshot is None:
                return {}
            updated = replace(
                self._snapshot,
                cos_a=status.cos_a,
                cos_b=status.cos_b,
                monitor=status.monitor,
            )
            return self.update_snapshot(updated)

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_dict)
