#!/usr/bin/env python3
"""REST control of one AT-778UV / RT95 over the mic bus."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from at778 import channels as ch
from at778 import radio as r

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
CACHE = HERE.parent / "cache" / "channels.csv"
MAX_BODY = 4096
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
PAGE_NAME = re.compile(r"[A-Za-z0-9_-]+\.html\Z")

STATUS_FRAME = "status"
FAST_PERIOD = 1.0
ROTATION_PERIOD = 0.8
HEALTH_FAILURES = 3
TIER_BUS = "bus"
TIER_STATUS = "status"
TIER_ROTATION = "rotation"

SCAN_UNKNOWN = "a scan on slot A sets no bit anywhere this bus can read"
NO_VM_KEY = ("no mic key is bound to V/M, so VFO and memory cannot be switched "
             "from this bus; assign one to a P key first")
STARTING = "Starting up: reading the radio's identity and live state"
READING_CHANNELS = "Reading the memory channels from the radio"
NO_CHANNELS = "the memory channels have not been read yet"
CHANNELS_FAILED = ("the memory channels could not be read: {error}. "
                   "POST /channels/refresh to try again")
NO_KEYS = "the mic key bindings have not been read yet"
BAND_PLAN_COLUMNS = ("name", "low_hz", "high_hz", "note")


class NotReady(Exception):
    pass


class Unsupported(Exception):
    pass


class TooFast(Exception):
    pass


class Busy(Exception):
    def __init__(self, state: dict):
        super().__init__(state["what"])
        self.state = state


class Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.items: dict[Any, tuple[Any, float]] = {}

    def put(self, key: Any, value: Any) -> None:
        with self.lock:
            self.items[key] = (value, time.monotonic())

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.items)


def take(items: dict, *keys: Any) -> tuple[list, float]:
    """Cached values, and the read time of the oldest of them."""
    if not all(key in items for key in keys):
        raise NotReady("the poller has not read that yet")
    got = [items[key] for key in keys]
    return [value for value, _ in got], min(at for _, at in got)


def age(read_at: float) -> float:
    return round(time.monotonic() - read_at, 2)


class Operation:
    def __init__(self, panel: "Panel", op: str, what: str,
                 total: Optional[int] = None):
        self.panel = panel
        self.at = time.monotonic()
        self.state = {"op": op, "what": what, "detail": None,
                      "done": 0, "total": total}
        panel.claim(self)

    def __enter__(self) -> "Operation":
        return self

    def __exit__(self, *exc) -> None:
        self.finish()

    def stage(self, what: str, total: Optional[int] = None) -> None:
        self.state = {**self.state, "what": what, "total": total,
                      "done": 0, "detail": None}

    def step(self, done: int, detail: Optional[str] = None) -> None:
        self.state = {**self.state, "done": done, "detail": detail}

    def snapshot(self) -> dict:
        return {**self.state, "started": round(time.monotonic() - self.at, 2)}

    def finish(self) -> None:
        self.panel.release(self)


class Panel:
    def __init__(self, rig: r.Radio, port: str = "", config: Optional[dict] = None):
        self.rig = rig
        self.port = port
        self.config = config or {}
        self.cache = Cache()
        self.ident: dict[str, Any] = {}
        self.keys: Optional[list] = None
        self.pollers: list = []
        self.channels: Optional[dict] = None
        self.channels_error: Optional[str] = None
        self.last_record: Optional[tuple] = None
        self.last_write = 0.0
        self.write_lock = threading.Lock()
        self.busy_lock = threading.Lock()
        self.operation: Optional[Operation] = None
        self.health_lock = threading.Lock()
        self.ok_at: Optional[float] = None
        self.failures: dict[str, int] = {}
        self.failure: Optional[str] = None
        rig.on_block = self.cache.put
        rig.on_param = self.wrote

    def claim(self, operation: Operation) -> None:
        with self.busy_lock:
            if self.operation is not None:
                raise Busy(self.operation.snapshot())
            self.operation = operation

    def release(self, operation: Operation) -> None:
        with self.busy_lock:
            if self.operation is operation:
                self.operation = None

    def busy(self) -> Optional[dict]:
        with self.busy_lock:
            return self.operation.snapshot() if self.operation else None

    def refuse_if_busy(self) -> None:
        state = self.busy()
        if state is not None:
            raise Busy(state)

    def worked(self, tier: str = TIER_BUS) -> None:
        with self.health_lock:
            self.ok_at = time.monotonic()
            self.failures[tier] = 0
            if not any(self.failures.values()):
                self.failure = None

    def failed(self, exc: Exception, tier: str = TIER_BUS) -> None:
        with self.health_lock:
            self.failures[tier] = self.failures.get(tier, 0) + 1
            self.failure = str(exc)

    def health(self) -> dict:
        with self.health_lock:
            worst = max(self.failures.values(), default=0)
            replied = self.ok_at is not None
            return {"ok": worst < HEALTH_FAILURES and (replied or worst == 0),
                    "failures": worst,
                    "last_reply": age(self.ok_at) if replied else None,
                    "error": self.failure}

    def bound(self, function: int) -> Optional[str]:
        for key in self.keys or ():
            if key["code"] == function:
                return key["key"]
        return None

    def wrote(self, sub: int) -> None:
        with self.write_lock:
            self.last_write = time.monotonic()

    def throttle(self) -> None:
        with self.write_lock:
            waited = time.monotonic() - self.last_write
            if waited < r.WRITE_INTERVAL:
                raise TooFast(f"the last write was {waited:.2f} s ago; 'D' writes "
                              f"reach the codeplug, so they are limited to one "
                              f"every {r.WRITE_INTERVAL:.1f} s")

    def state(self, items: Optional[dict] = None) -> tuple[dict, float]:
        items = self.cache.snapshot() if items is None else items
        (settings, live), read_at = take(items, r.ADDR_SETTINGS, r.ADDR_LIVE)
        return r.decode_live(settings, live), read_at

    def record(self, items: Optional[dict] = None) -> tuple[bytes, float]:
        items = self.cache.snapshot() if items is None else items
        try:
            state, read_at = self.state(items)
            addr, _ = r.record_addr(state)
            (low, high), record_at = take(items, addr, addr + r.BLOCK)
        except (NotReady, r.ProtocolError):
            if self.last_record is None:
                raise
            return self.last_record[:2]
        self.last_record = (low + high, min(read_at, record_at), record_at,
                            {"slot": state["slot"], "vfo": state["vfo"],
                             "channel": state["channel"]})
        return self.last_record[:2]

    def record_source(self) -> tuple[float, dict]:
        if self.last_record is None:
            raise NotReady("the poller has not read a record yet")
        return self.last_record[2], self.last_record[3]

    def settings(self, items: Optional[dict] = None) -> tuple[bytes, float]:
        items = self.cache.snapshot() if items is None else items
        (block,), read_at = take(items, r.ADDR_SETTINGS)
        return block, read_at


def poll_status(p: Panel) -> None:
    p.cache.put(STATUS_FRAME, p.rig.status())


def poll_settings(p: Panel) -> None:
    p.rig.read_block(r.ADDR_SETTINGS)


def poll_live(p: Panel) -> None:
    p.rig.read_block(r.ADDR_LIVE)


def poll_record_low(p: Panel) -> None:
    p.rig.read_block(r.record_addr(p.state()[0])[0])


def poll_record_high(p: Panel) -> None:
    p.rig.read_block(r.record_addr(p.state()[0])[0] + r.BLOCK)
    p.record()


ROTATION = (poll_settings, poll_live, poll_record_low, poll_record_high)


def refresh(p: Panel) -> None:
    for step in ROTATION:
        step(p)


class Poller(threading.Thread):
    def __init__(self, panel: Panel, period: float, steps: tuple,
                 tier: str = TIER_BUS):
        super().__init__(daemon=True)
        self.panel = panel
        self.period = period
        self.steps = steps
        self.tier = tier
        self.stop = threading.Event()

    def run(self) -> None:
        step = 0
        while not self.stop.wait(self.period):
            if self.panel.busy() is not None:
                continue
            try:
                self.steps[step % len(self.steps)](self.panel)
            except NotReady as exc:
                print(f"poll: {exc}", file=sys.stderr, flush=True)
            except (r.RadioError, OSError) as exc:
                self.panel.failed(exc, self.tier)
                print(f"poll: {exc}", file=sys.stderr, flush=True)
            else:
                self.panel.worked(self.tier)
            step += 1


def field(body: dict, name: str, kind: type) -> Any:
    if name not in body:
        raise ValueError(f"missing field {name!r}")
    value = body[name]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise ValueError(f"field {name!r} must be {kind.__name__}")
    return value


def nullable(body: dict, name: str, kind: type) -> Any:
    if name not in body:
        raise ValueError(f"missing field {name!r}; send null to turn it off")
    return None if body[name] is None else field(body, name, kind)


def flag(body: dict, name: str) -> bool:
    value = body.get(name, False)
    if not isinstance(value, bool):
        raise ValueError(f"field {name!r} must be true or false")
    return value


def get_status(p: Panel) -> dict:
    items = p.cache.snapshot()
    state, read_at = p.state(items)
    (settings,), settings_at = take(items, r.ADDR_SETTINGS)
    (live,), live_at = take(items, r.ADDR_LIVE)
    (frame,), frame_at = take(items, STATUS_FRAME)
    rec, record_at = p.record(items)
    blocks_at, record_for = p.record_source()
    step_code, step_hz = r.settings_step(settings)
    return {**p.ident, **state, **frame,
            "frequency": r.record_freq(rec, r.REC_FREQ),
            "name": None if record_for["vfo"] else r.record_name(rec),
            "record_for": record_for,
            "step_code": step_code, "step_hz": step_hz,
            "scan_reason": SCAN_UNKNOWN if state["scanning"] is None else None,
            "busy": p.busy(), "health": p.health(),
            "status_age": age(frame_at), "settings_age": age(settings_at),
            "live_age": age(live_at), "record_age": age(blocks_at),
            "age": age(min(read_at, frame_at, record_at))}


def get_frequency(p: Panel) -> dict:
    rec, read_at = p.record()
    return {"hz": r.record_freq(rec, r.REC_FREQ), "age": age(read_at)}


def set_frequency(p: Panel, body: dict) -> dict:
    p.rig.set_freq(field(body, "hz", int))
    return get_frequency(p)


def get_offset(p: Panel) -> dict:
    rec, read_at = p.record()
    return {"hz": r.record_freq(rec, r.REC_OFFSET),
            "duplex": r.record_duplex(rec), "age": age(read_at)}


def set_offset(p: Panel, body: dict) -> dict:
    p.rig.set_offset(field(body, "hz", int))
    return get_offset(p)


def get_squelch(p: Panel) -> dict:
    settings, read_at = p.settings()
    return {"level": settings[r.SET_SQUELCH], "b": settings[r.SET_SQUELCH_B],
            "age": age(read_at)}


def set_squelch(p: Panel, body: dict) -> dict:
    p.rig.set_squelch(field(body, "level", int))
    return get_squelch(p)


def get_volume(p: Panel) -> dict:
    settings, read_at = p.settings()
    return {"level": settings[r.SET_VOLUME], "age": age(read_at)}


def set_volume(p: Panel, body: dict) -> dict:
    p.rig.set_volume(field(body, "level", int))
    return get_volume(p)


def get_power(p: Panel) -> dict:
    rec, read_at = p.record()
    return {"level": r.record_power(rec), "age": age(read_at)}


def set_power(p: Panel, body: dict) -> dict:
    p.rig.set_power(field(body, "level", str))
    return get_power(p)


def get_bandwidth(p: Panel) -> dict:
    rec, read_at = p.record()
    return {"hz": r.record_bandwidth(rec), "age": age(read_at)}


def set_bandwidth(p: Panel, body: dict) -> dict:
    p.rig.set_bandwidth(field(body, "hz", int))
    return get_bandwidth(p)


def get_ctcss(p: Panel) -> dict:
    rec, read_at = p.record()
    return {"tx": r.record_ctcss(rec, False), "rx": r.record_ctcss(rec, True),
            "tx_mode": r.TONE_MODES.get(r.record_tone_mode(rec, False)),
            "rx_mode": r.TONE_MODES.get(r.record_tone_mode(rec, True)),
            "age": age(read_at)}


def set_ctcss(p: Panel, body: dict) -> dict:
    rx = flag(body, "rx")
    tone = nullable(body, "tone", int)
    if tone is None:
        p.rig.set_tone_off(rx=rx)
    else:
        p.rig.set_ctcss(tone, rx=rx)
    return get_ctcss(p)


def get_dcs(p: Panel) -> dict:
    rec, read_at = p.record()
    return {"tx": r.record_dcs(rec, False), "rx": r.record_dcs(rec, True),
            "age": age(read_at)}


def set_dcs(p: Panel, body: dict) -> dict:
    rx = flag(body, "rx")
    code = nullable(body, "code", int)
    if code is None:
        p.rig.set_tone_off(rx=rx)
    else:
        p.rig.set_dcs(code, rx=rx, invert=flag(body, "invert"))
    return get_dcs(p)


def get_slot(p: Panel) -> dict:
    state, read_at = p.state()
    return {"slot": state["slot"], "age": age(read_at)}


def set_slot(p: Panel, body: dict) -> dict:
    if "slot" in body:
        p.rig.select_slot(field(body, "slot", str))
    else:
        p.rig.toggle_slot()
    poll_live(p)
    return get_slot(p)


def get_mode(p: Panel) -> dict:
    state, read_at = p.state()
    return {"vfo": state["vfo"], "channel": state["channel"],
            "slot": state["slot"], "key": p.bound(r.FUNC_VM), "age": age(read_at)}


def set_mode(p: Panel, body: dict) -> dict:
    if p.keys is None:
        raise NotReady(NO_KEYS)
    key = p.bound(r.FUNC_VM)
    if key is None:
        raise Unsupported(NO_VM_KEY)
    if "vfo" not in body:
        raise ValueError("missing field 'vfo'")
    p.rig.set_vfo_mode(flag(body, "vfo"), key)
    return get_mode(p)


def get_keys(p: Panel) -> dict:
    if p.keys is None:
        raise NotReady(NO_KEYS)
    return {"keys": p.keys, "vm": p.bound(r.FUNC_VM), "scan": p.bound(r.FUNC_SCAN)}


def set_keys(p: Panel, body: dict) -> dict:
    if p.keys is None:
        raise NotReady(NO_KEYS)
    key = field(body, "key", str).upper()
    p.rig.press_pkey(key)
    poll_settings(p)
    poll_live(p)
    return {"pressed": key, **get_keys(p)}


def get_scan(p: Panel) -> dict:
    state, read_at = p.state()
    scanning = state["scanning"]
    return {"state": "unknown" if scanning is None else
                     ("scanning" if scanning else "idle"),
            "slot": state["slot"], "channel": state["scan_channel"],
            "reason": SCAN_UNKNOWN if scanning is None else None,
            "key": p.bound(r.FUNC_SCAN), "age": age(read_at)}


def get_channels(p: Panel) -> dict:
    if p.channels is None:
        raise NotReady(p.channels_error or NO_CHANNELS)
    return p.channels


def load_channels(p: Panel, operation: Operation, force: bool = False) -> None:
    def progress(done: int, total: int, item: Optional[dict]) -> None:
        if item is None:
            operation.stage(f"Reading {total} programmed memory channels "
                            f"from the radio", total)
        else:
            operation.step(done, f"channel {item['number']}, {done} of {total}")

    try:
        p.channels = ch.load(p.rig, p.port, p.config.get("channels") or CACHE,
                             progress, force)
        p.channels_error = None
        p.worked()
    except (r.RadioError, OSError) as exc:
        p.channels_error = CHANNELS_FAILED.format(error=exc)
        p.failed(exc)
        print(f"channels: {exc}", file=sys.stderr, flush=True)
    if p.channels is not None and p.channels["cache_error"]:
        print(f"channels: not cached: {p.channels['cache_error']}",
              file=sys.stderr, flush=True)


def refresh_channels(p: Panel, body: dict) -> dict:
    operation = Operation(p, "channels", READING_CHANNELS)
    threading.Thread(target=reload_channels, args=(p, operation),
                     daemon=True).start()
    return {"busy": p.busy()}


def reload_channels(p: Panel, operation: Operation) -> None:
    with operation:
        load_channels(p, operation, force=True)


def read_band_plan(path) -> list:
    name, low, high, note = BAND_PLAN_COLUMNS
    bands = []
    with open(path, newline="") as handle:
        rows = csv.DictReader(line for line in handle if not line.startswith("#"))
        for item in rows:
            if any(item.get(key) is None for key in (name, low, high)):
                raise ValueError(f"{path}: a row is missing {name}, {low}, {high}")
            bands.append({name: item[name], low: int(item[low]),
                          high: int(item[high]),
                          note: (item.get(note) or "").strip() or None})
    return bands


def get_bandplan(p: Panel) -> dict:
    path = p.config.get("bandplan")
    if not path:
        return {"source": None, "bands": [], "error": None}
    try:
        return {"source": str(path), "bands": read_band_plan(path), "error": None}
    except (OSError, ValueError, csv.Error) as exc:
        return {"source": str(path), "bands": [], "error": str(exc)}


def get_config(p: Panel) -> dict:
    return {"handle": p.config.get("handle"),
            "bandplan": p.config.get("bandplan"),
            "channels": str(p.config.get("channels") or ""),
            "port": p.port, **p.ident}


def get_health(p: Panel) -> dict:
    return {**p.health(), "busy": p.busy(),
            "channels": p.channels is not None,
            "channels_error": p.channels_error}


ROUTES = {
    "/status": (get_status, None),
    "/frequency": (get_frequency, set_frequency),
    "/offset": (get_offset, set_offset),
    "/squelch": (get_squelch, set_squelch),
    "/volume": (get_volume, set_volume),
    "/power": (get_power, set_power),
    "/bandwidth": (get_bandwidth, set_bandwidth),
    "/ctcss": (get_ctcss, set_ctcss),
    "/dcs": (get_dcs, set_dcs),
    "/slot": (get_slot, set_slot),
    "/mode": (get_mode, set_mode),
    "/keys": (get_keys, set_keys),
    "/scan": (get_scan, None),
    "/channels": (get_channels, None),
    "/channels/refresh": (None, refresh_channels),
    "/bandplan": (get_bandplan, None),
    "/config": (get_config, None),
    "/health": (get_health, None),
}

CODEPLUG_WRITES = frozenset({"/frequency", "/offset", "/squelch", "/volume",
                             "/power", "/bandwidth", "/ctcss", "/dcs"})


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "at778"

    def do_GET(self) -> None:
        if not self._local():
            return
        path = self.path.split("?")[0]
        if path == "/":
            self._page("index.html")
        elif path.endswith(".html"):
            self._page(path[1:])
        else:
            self._dispatch(0)

    def do_POST(self) -> None:
        if self._local():
            self._dispatch(1)

    def _local(self) -> bool:
        host = self.headers.get("Host", "")
        name = host if host.endswith("]") else host.rsplit(":", 1)[0]
        origin = self.headers.get("Origin")
        if name in LOCAL_HOSTS and origin in (None, f"http://{host}"):
            return True
        self.close_connection = True
        self._json(403, {"error": "this server answers same-origin localhost only"})
        return False

    def _dispatch(self, index: int) -> None:
        try:
            body = self._body()
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        path = self.path.split("?")[0]
        route = ROUTES.get(path)
        if route is None:
            self._json(404, {"error": "no such endpoint"})
            return
        handler = route[index]
        if handler is None:
            self._json(405, {"error": "method not allowed here"})
            return
        panel: Panel = self.server.panel
        try:
            if index:
                panel.refuse_if_busy()
                if path in CODEPLUG_WRITES:
                    panel.throttle()
                payload = handler(panel, body)
            else:
                payload = handler(panel)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except (r.MemoryModeError, Unsupported) as exc:
            self._json(409, {"error": str(exc)})
        except Busy as exc:
            self._json(423, {"error": str(exc), **exc.state})
        except TooFast as exc:
            self._json(429, {"error": str(exc)})
        except NotReady as exc:
            self._json(503, {"error": str(exc), "busy": panel.busy(),
                             "health": panel.health()})
        except r.RadioError as exc:
            self._json(502, {"error": str(exc)})
        except OSError as exc:
            self._json(502, {"error": f"serial port: {exc}"})
        except Exception as exc:
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
        else:
            self._json(200, payload)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self.close_connection = True
            raise ValueError("request body too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise ValueError("body must be sent as application/json")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"bad JSON: {exc}")
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def _json(self, code: int, payload: Optional[dict]) -> None:
        self._send(code, "application/json", json.dumps(payload).encode())

    def _page(self, name: str) -> None:
        if not PAGE_NAME.fullmatch(name):
            self._json(404, {"error": "pages are named .html and live in one"
                                      " directory; no path is accepted"})
            return
        try:
            body = (STATIC / name).read_bytes()
        except OSError:
            self._json(404, {"error": f"static/{name} is missing"})
            return
        self._send(200, "text/html; charset=utf-8", body)

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def connect(p: Panel) -> None:
    p.ident.update(p.rig.identify())
    p.keys = p.rig.key_bindings()
    poll_status(p)
    refresh(p)


def start(p: Panel) -> list:
    pollers = [Poller(p, FAST_PERIOD, (poll_status,), TIER_STATUS),
               Poller(p, ROTATION_PERIOD, ROTATION, TIER_ROTATION)]
    for poller in pollers:
        poller.start()
    return pollers


def stop(pollers: list) -> None:
    for poller in pollers:
        poller.stop.set()
    for poller in pollers:
        poller.join(timeout=2)


def startup(p: Panel, operation: Operation) -> None:
    try:
        with operation:
            connect(p)
            p.worked()
            load_channels(p, operation)
    except (r.RadioError, OSError) as exc:
        p.channels_error = CHANNELS_FAILED.format(error=exc)
        p.failed(exc)
        print(f"startup: {exc}", file=sys.stderr, flush=True)
    p.pollers = start(p)
    if p.ident:
        print(f"{p.ident['model']} {p.ident['version']} on {p.port}", flush=True)
    if p.keys:
        print("  mic keys: " + ", ".join(f"{k['key']} {k['label']}" for k in p.keys),
              flush=True)
    if p.channels is not None:
        print(f"  {p.channels['occupied_count']} memory channels from the "
              f"{p.channels['source']}", flush=True)


def options(argv: list) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m at778.server")
    parser.add_argument("port", help="serial port the radio's mic bus is on")
    parser.add_argument("listen", type=int, help="TCP port to serve on")
    parser.add_argument("--handle", default="",
                        help="operator handle, shown by clients")
    parser.add_argument("--bandplan",
                        help="band plan CSV; without one the plan is empty")
    parser.add_argument("--channels", default=str(CACHE),
                        help=f"channel cache CSV (default {CACHE})")
    return parser.parse_args(argv)


def main() -> None:
    opts = options(sys.argv[1:])
    try:
        server = ThreadingHTTPServer(("127.0.0.1", opts.listen), Handler)
    except OSError as exc:
        sys.exit(f"cannot listen on 127.0.0.1:{opts.listen}: {exc}")
    try:
        rig = r.Radio(opts.port)
    except OSError as exc:
        server.server_close()
        sys.exit(r.port_error(opts.port, exc))
    panel = Panel(rig, opts.port, {"handle": opts.handle,
                                   "bandplan": opts.bandplan,
                                   "channels": opts.channels})
    server.daemon_threads = True
    server.panel = panel
    print(f"http://127.0.0.1:{opts.listen}/ is answering; {opts.port} is starting",
          flush=True)
    threading.Thread(target=startup, daemon=True,
                     args=(panel, Operation(panel, "startup", STARTING))).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop(panel.pollers)
        server.server_close()
        rig.close()


if __name__ == "__main__":
    main()
