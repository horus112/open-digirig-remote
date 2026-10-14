"""The 200 memory channels: rows decoded from records, and the CSV cache."""

from __future__ import annotations

import csv
import time
from pathlib import Path
from typing import Callable, Optional

from at778 import radio as r

TITLE = "# at778 channel cache"
COLUMNS = ("number", "name", "hz", "offset_hz", "duplex", "power",
           "bandwidth_hz", "tx_mode", "tx_tone", "tx_invert",
           "rx_mode", "rx_tone", "rx_invert", "tone_squelch", "scan")
META_KEYS = ("port", "model", "version", "band", "occupied", "scan", "read")
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def tone(rec: bytes, rx: bool) -> dict:
    mode = r.TONE_MODES.get(r.record_tone_mode(rec, rx))
    dcs = r.record_dcs(rec, rx)
    return {"mode": mode,
            "tone": r.record_ctcss(rec, rx) if dcs is None else dcs["code"],
            "invert": bool(dcs["invert"]) if dcs else False}


def tones(rec: bytes) -> Optional[dict]:
    tx, rx = tone(rec, False), tone(rec, True)
    if tx["mode"] in (None, "off") and rx["mode"] in (None, "off"):
        return None
    return {"tx": tx, "rx": rx, "squelch": r.record_tone_squelch(rec)}


def row(number: int, rec: bytes, scan: bool) -> dict:
    return {"number": number, "occupied": True, "scan_enabled": scan,
            "name": r.record_name(rec),
            "hz": r.record_freq(rec, r.REC_FREQ),
            "offset_hz": r.record_freq(rec, r.REC_OFFSET),
            "duplex": r.record_duplex(rec),
            "power": r.record_power(rec),
            "bandwidth_hz": r.record_bandwidth(rec),
            "tone": tones(rec)}


def meta(port: str, ident: dict, band: int, occupied: bytes,
         scan: bytes) -> dict:
    return {"port": port, "model": ident.get("model", ""),
            "version": ident.get("version", ""), "band": str(band),
            "occupied": occupied.hex(), "scan": scan.hex(),
            "read": time.strftime(STAMP, time.gmtime())}


def matches(cached: dict, port: str, ident: dict, band: int, occupied: bytes,
            scan: bytes) -> bool:
    return (cached.get("port") == port
            and cached.get("model") == ident.get("model")
            and cached.get("version") == ident.get("version")
            and cached.get("band") == str(band)
            and cached.get("occupied") == occupied.hex()
            and cached.get("scan") == scan.hex())


def cached_numbers(cached: dict) -> Optional[list]:
    """The channels the cache's own occupied bitmap claims, or None if it is not one."""
    try:
        return r.bitmap_channels(bytes.fromhex(cached.get("occupied", "")))
    except (ValueError, IndexError):
        return None


def payload(source: str, cached: dict, rows: list,
            error: Optional[str] = None) -> dict:
    return {"source": source, "read_at": cached.get("read"),
            "occupied_count": len(rows), "channels": rows,
            "cache_error": error}


def _columns(item: dict) -> dict:
    out = {"number": item["number"], "name": item["name"] or "",
           "hz": item["hz"], "offset_hz": item["offset_hz"],
           "duplex": item["duplex"], "power": item["power"],
           "bandwidth_hz": item["bandwidth_hz"],
           "scan": int(item["scan_enabled"])}
    shape = item["tone"] or {}
    for side in ("tx", "rx"):
        part = shape.get(side) or {}
        out[f"{side}_mode"] = part.get("mode") or ""
        out[f"{side}_tone"] = part.get("tone")
        out[f"{side}_invert"] = int(bool(part.get("invert")))
    out["tone_squelch"] = int(bool(shape.get("squelch")))
    return out


def _number(text: str) -> Optional[int]:
    return int(text) if text not in ("", "None") else None


def _row(item: dict) -> dict:
    sides = {}
    for side in ("tx", "rx"):
        sides[side] = {"mode": item[f"{side}_mode"] or None,
                       "tone": _number(item[f"{side}_tone"]),
                       "invert": item[f"{side}_invert"] == "1"}
    shape = None
    if any(sides[side]["mode"] not in (None, "off") for side in sides):
        shape = {**sides, "squelch": item["tone_squelch"] == "1"}
    return {"number": int(item["number"]), "occupied": True,
            "scan_enabled": item["scan"] == "1",
            "name": item["name"] or None,
            "hz": _number(item["hz"]), "offset_hz": _number(item["offset_hz"]),
            "duplex": item["duplex"] or None, "power": item["power"] or None,
            "bandwidth_hz": _number(item["bandwidth_hz"]), "tone": shape}


def write_cache(path, cached: dict, rows: list) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".new")
    try:
        with partial.open("w", newline="") as handle:
            handle.write(f"{TITLE}\n")
            for key in META_KEYS:
                handle.write(f"# {key}={cached[key]}\n")
            out = csv.DictWriter(handle, COLUMNS)
            out.writeheader()
            for item in rows:
                out.writerow(_columns(item))
        partial.replace(path)
    except OSError:
        partial.unlink(missing_ok=True)
        raise


def read_cache(path) -> Optional[tuple[dict, list]]:
    try:
        text = Path(path).read_text()
    except (OSError, ValueError):
        return None
    lines = text.splitlines()
    if not lines or lines[0].strip() != TITLE:
        return None
    cached = {}
    while len(lines) > 1 and lines[1].startswith("#"):
        key, _, value = lines.pop(1).lstrip("# ").partition("=")
        cached[key] = value
    if any(key not in cached for key in META_KEYS):
        return None
    try:
        rows = [_row(item) for item in csv.DictReader(lines[1:])]
    except (KeyError, TypeError, ValueError, csv.Error):
        return None
    if [item["number"] for item in rows] != cached_numbers(cached):
        return None
    return cached, rows


def load(rig: r.Radio, port: str, path,
         progress: Optional[Callable[[int, int, Optional[dict]], None]] = None,
         force: bool = False) -> dict:
    ident = rig.identify()
    band = rig.read_block(r.ADDR_LIVE)[r.LIVE_BAND]
    occupied = rig.bitmap(r.ADDR_OCCUPIED)
    scan = rig.bitmap(r.ADDR_SCAN_LIST)
    kept = None if force else read_cache(path)
    if kept is not None and matches(kept[0], port, ident, band, occupied, scan):
        return payload("cache", *kept)
    numbers = r.bitmap_channels(occupied)
    rows = []
    if progress is not None:
        progress(0, len(numbers), None)
    for done, number in enumerate(numbers, 1):
        rows.append(row(number, rig.channel_record(number),
                        r.channel_bit(scan, number)))
        if progress is not None:
            progress(done, len(numbers), rows[-1])
    cached = meta(port, ident, band, occupied, scan)
    try:
        write_cache(path, cached, rows)
    except OSError as exc:
        return payload("radio", cached, rows, str(exc))
    return payload("radio", cached, rows)
