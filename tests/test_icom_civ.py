"""Unit and integration tests for native Icom CI-V CAT & 0x27 Spectrum Scope backend."""

from __future__ import annotations

import asyncio
import base64
import queue
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from remote.config import Settings
from remote.hal.icom_civ import (
    CIV_OK,
    DEFAULT_CONTROLLER_ADDR,
    DEFAULT_IC7300_ADDR,
    SPECTRUM_NUM_BINS,
    CivSpectrumAssembler,
    IcomCivCatBackend,
    MockIcomCivCatBackend,
    build_civ_frame,
    decode_bcd_freq,
    decode_bcd_u16,
    decode_smeter_raw,
    decode_swr_raw,
    encode_bcd_freq,
    encode_bcd_ref_level,
    encode_bcd_u16,
    parse_civ_frames,
)
from remote.hal.interfaces import RadioError
from remote.main import create_app


class _FakeCivSerial:
    """In-memory serial transceiver emulator speaking Icom IC-7300 CI-V."""

    def __init__(self, civ_addr: int = DEFAULT_IC7300_ADDR) -> None:
        self.civ_addr = civ_addr
        self.tx_frames: list[tuple[int, bytes]] = []
        self._rx_queue: queue.Queue[bytes] = queue.Queue()
        self._closed = False
        self.freq_hz = 14_200_000
        self.mode_byte = 0x01  # USB
        self.fil_byte = 0x02
        self.ptt = 0
        self.atu = 0
        self.rf_power_raw = 128
        self.smeter_raw = 120  # S9 -> 0 dB
        self.swr_raw = 48  # 1.5 SWR
        self.preamp = 0
        self.att = 0
        self.nb = 0
        self.nr = 0
        self.split = 0

    @property
    def in_waiting(self) -> int:
        return 64 if not self._rx_queue.empty() else 0

    def push_raw(self, data: bytes) -> None:
        self._rx_queue.put(data)

    def write(self, raw: bytes) -> int:
        buf = bytearray(raw)
        # Simulate CI-V half-duplex echo + transceiver response
        self._rx_queue.put(raw)
        for _to, from_addr, cmd, payload in parse_civ_frames(buf):
            self.tx_frames.append((cmd, payload))
            resp = self._handle_cmd(from_addr, cmd, payload)
            if resp is not None:
                self._rx_queue.put(resp)
        return len(raw)

    def _reply(self, to_addr: int, cmd: int, payload: bytes = b"") -> bytes:
        return build_civ_frame(to_addr, self.civ_addr, cmd, payload)

    def _handle_cmd(self, to_addr: int, cmd: int, payload: bytes) -> bytes | None:
        if cmd == 0x03:
            return self._reply(to_addr, 0x03, encode_bcd_freq(self.freq_hz))
        if cmd == 0x05 and len(payload) >= 5:
            self.freq_hz = decode_bcd_freq(payload[:5])
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x04:
            return self._reply(to_addr, 0x04, bytes([self.mode_byte, self.fil_byte]))
        if cmd == 0x26 and len(payload) >= 4:
            self.mode_byte = payload[1]
            self.fil_byte = payload[3]
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x1C and payload == b"\x00":
            return self._reply(to_addr, 0x1C, bytes([0x00, self.ptt]))
        if cmd == 0x1C and len(payload) == 2 and payload[0] == 0x00:
            self.ptt = payload[1]
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x1C and payload == b"\x01":
            return self._reply(to_addr, 0x1C, bytes([0x01, self.atu]))
        if cmd == 0x1C and len(payload) == 2 and payload[0] == 0x01:
            if payload[1] == 0x02:
                self.atu = 1
                self.swr_raw = 20  # ~1.21 SWR after tune
            else:
                self.atu = payload[1]
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x14 and payload == b"\x0a":
            return self._reply(to_addr, 0x14, b"\x0a" + encode_bcd_u16(self.rf_power_raw))
        if cmd == 0x14 and len(payload) == 3 and payload[0] == 0x0A:
            self.rf_power_raw = decode_bcd_u16(payload[1:3])
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x15 and payload == b"\x01":
            return self._reply(to_addr, 0x15, b"\x01\x01")
        if cmd == 0x15 and payload == b"\x02":
            return self._reply(to_addr, 0x15, b"\x02" + encode_bcd_u16(self.smeter_raw))
        if cmd == 0x15 and payload == b"\x12":
            return self._reply(to_addr, 0x15, b"\x12" + encode_bcd_u16(self.swr_raw))
        if cmd == 0x16 and len(payload) == 2:
            if payload[0] == 0x02:
                self.preamp = payload[1]
            elif payload[0] == 0x22:
                self.nb = payload[1]
            elif payload[0] == 0x40:
                self.nr = payload[1]
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x11 and len(payload) == 1:
            self.att = payload[0]
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x07:
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x0F and len(payload) == 1:
            self.split = payload[0]
            return self._reply(to_addr, CIV_OK)
        if cmd == 0x27:
            return self._reply(to_addr, CIV_OK)
        return self._reply(to_addr, CIV_OK)

    def read(self, _size: int = 64) -> bytes:
        if self._closed:
            return b""
        try:
            return self._rx_queue.get(timeout=0.03)
        except queue.Empty:
            return b""

    def close(self) -> None:
        self._closed = True


def _build_11_segment_scope_frames(
    *,
    center_hz: int = 7_100_000,
    half_span_hz: int = 50_000,
    mode_byte: int = 0x00,
    fill_bins: bytes | None = None,
) -> list[bytes]:
    """Generate 11 authentic IC-7300 `0x27 0x00` CI-V frames totaling 475 bins."""
    bins = fill_bins if fill_bins is not None else bytes((i % 161) for i in range(SPECTRUM_NUM_BINS))
    assert len(bins) == SPECTRUM_NUM_BINS

    def _bcd(n: int) -> int:
        return ((n // 10) << 4) | (n % 10)

    frames: list[bytes] = []
    # Segment 1: header (receiver=0x00, div=0x01, max=0x11, mode, freq1, freq2, out_of_range=0)
    seg1_payload = (
        bytes([0x00, 0x00, _bcd(1), _bcd(11), mode_byte])
        + encode_bcd_freq(center_hz)
        + encode_bcd_freq(half_span_hz)
        + bytes([0x00])
    )
    frames.append(build_civ_frame(DEFAULT_CONTROLLER_ADDR, DEFAULT_IC7300_ADDR, 0x27, seg1_payload))

    # Segments 2..10: 50 bytes each (450 bytes), Segment 11: 25 bytes -> 475 bytes total
    offset = 0
    for div in range(2, 12):
        chunk_len = 50 if div < 11 else 25
        seg_data = bytes([0x00, 0x00, _bcd(div), _bcd(11)]) + bins[offset : offset + chunk_len]
        offset += chunk_len
        frames.append(build_civ_frame(DEFAULT_CONTROLLER_ADDR, DEFAULT_IC7300_ADDR, 0x27, seg_data))
    return frames


# ---------------------------------------------------------------------------
# 1. Pure Codec & 0x27 Spectrum Assembly Unit Tests
# ---------------------------------------------------------------------------


def test_civ_bcd_frequency_and_level_codecs() -> None:
    # Exact IC-7300 BCD layout for 14.200000 MHz -> 00 00 20 14 00
    assert encode_bcd_freq(14_200_000) == bytes([0x00, 0x00, 0x20, 0x14, 0x00])
    assert decode_bcd_freq(bytes([0x00, 0x00, 0x20, 0x14, 0x00])) == 14_200_000

    for hz in (1_840_125, 7_074_000, 145_500_000, 433_925_000, 1_296_200_000):
        assert decode_bcd_freq(encode_bcd_freq(hz)) == hz

    assert encode_bcd_u16(255) == bytes([0x02, 0x55])
    assert decode_bcd_u16(bytes([0x02, 0x55])) == 255

    assert encode_bcd_ref_level(12.5) == bytes([0x12, 0x50, 0x00])
    assert encode_bcd_ref_level(-7.5) == bytes([0x07, 0x50, 0x01])

    assert decode_swr_raw(0) == 1.0
    assert decode_swr_raw(48) == 1.5
    assert decode_swr_raw(80) == 2.0
    assert decode_smeter_raw(120) == 0.0
    assert decode_smeter_raw(0) == -54.0


def test_civ_spectrum_assembler_11_segments_to_475_bins() -> None:
    expected_bins = bytes(min(160, (i * 3) % 170) for i in range(SPECTRUM_NUM_BINS))
    raw_frames = _build_11_segment_scope_frames(
        center_hz=7_100_000,
        half_span_hz=50_000,
        mode_byte=0x00,
        fill_bins=expected_bins,
    )

    assembler = CivSpectrumAssembler(ref_level_db=-5.0)
    assembled = None
    buf = bytearray(b"".join(raw_frames))
    for _to, _from, cmd, payload in parse_civ_frames(buf):
        assert cmd == 0x27
        assert payload[0] == 0x00
        assembled = assembler.feed_subcommand_data(payload[1:])

    assert assembled is not None
    assert assembled.mode == "center"
    assert assembled.center_hz == 7_100_000
    assert assembled.start_hz == 7_050_000
    assert assembled.end_hz == 7_150_000
    assert assembled.span_hz == 100_000
    assert assembled.ref_level_db == -5.0
    assert len(assembled.bins) == 475
    assert max(assembled.bins) <= 160
    assert assembled.bins == expected_bins

    ws_payload = assembled.to_ws_dict()
    assert ws_payload["num_bins"] == 475
    assert base64.b64decode(ws_payload["bins_b64"]) == expected_bins

    # Also verify Fixed/Edge mode (mode_byte=0x01)
    edge_frames = _build_11_segment_scope_frames(
        center_hz=7_000_000,  # lower edge
        half_span_hz=7_200_000,  # upper edge
        mode_byte=0x01,
        fill_bins=expected_bins,
    )
    edge_assembled = None
    for _to, _from, _cmd, payload in parse_civ_frames(bytearray(b"".join(edge_frames))):
        edge_assembled = assembler.feed_subcommand_data(payload[1:])
    assert edge_assembled is not None
    assert edge_assembled.mode == "fixed"
    assert edge_assembled.start_hz == 7_000_000
    assert edge_assembled.end_hz == 7_200_000
    assert edge_assembled.center_hz == 7_100_000
    assert edge_assembled.span_hz == 200_000


# ---------------------------------------------------------------------------
# 2. IcomCivCatBackend (Fake Serial) & MockIcomCivCatBackend Unit Tests
# ---------------------------------------------------------------------------


def test_icom_civ_cat_backend_full_commands_and_scope_stream() -> None:
    fake_ser = _FakeCivSerial()
    received_frames: list[dict[str, Any]] = []
    got_frame = threading.Event()

    def _on_scope(frame: dict[str, Any]) -> None:
        received_frames.append(frame)
        got_frame.set()

    cat = IcomCivCatBackend(
        serial_port="COM7",
        baudrate=115200,
        civ_address=0x94,
        scope_enabled=True,
        max_scope_fps=15.0,
        model_name="IC-7300 Test",
        serial_factory=lambda **_kw: fake_ser,
    )
    cat.set_spectrum_callback(_on_scope)
    cat.connect()
    try:
        # Startup enables Scope ON (0x27 0x10 0x01) and Scope Data Output ON (0x27 0x11 0x01)
        assert (0x27, b"\x10\x01") in fake_ser.tx_frames
        assert (0x27, b"\x11\x01") in fake_ser.tx_frames

        cat.set_frequency(7_074_000)
        assert fake_ser.freq_hz == 7_074_000

        cat.set_mode("DATA-U", 2400)
        assert fake_ser.mode_byte == 0x01
        assert fake_ser.fil_byte == 0x02

        cat.set_passband(500)
        assert fake_ser.fil_byte == 0x03

        cat.set_cat_ptt(True)
        assert fake_ser.ptt == 1
        assert cat.get_cat_ptt() is True
        cat.set_cat_ptt(False)
        assert fake_ser.ptt == 0

        cat.set_atu(True)
        assert fake_ser.atu == 1
        swr = cat.start_atu_tune()
        assert swr is not None and 1.0 <= swr <= 1.5

        cat.set_rf_power_percent(75)
        assert abs(cat.get_rf_power_percent() - 75) <= 1

        cat.set_preamp(True)
        cat.set_att(True)
        cat.set_nb(True)
        cat.set_nr(True)
        cat.set_split(True)
        assert fake_ser.preamp == 1
        assert fake_ser.att == 0x20
        assert fake_ser.nb == 1
        assert fake_ser.nr == 1
        assert fake_ser.split == 1

        assert cat.get_s_meter_db() == 0.0
        assert cat.set_spectrum_span(100_000) == 100_000
        assert cat.set_spectrum_ref_level(-5.0) == -5.0

        # Push 11 unsolicited spectrum frames from transceiver and verify callback receives 475 bins
        for raw_seg in _build_11_segment_scope_frames(center_hz=7_074_000, half_span_hz=100_000):
            fake_ser.push_raw(raw_seg)
        assert got_frame.wait(timeout=1.5), "Did not receive assembled 0x27 spectrum frame"
        assert received_frames[0]["num_bins"] == 475
        assert received_frames[0]["center_hz"] == 7_074_000
        assert received_frames[0]["span_hz"] == 200_000
    finally:
        cat.close()

    # Fail-safe close disables PTT and Scope Data Output
    assert fake_ser.ptt == 0
    assert (0x27, b"\x11\x00") in fake_ser.tx_frames


def test_icom_civ_auto_reconnects_and_sends_ptt_off_after_serial_drop() -> None:
    """Simulate Windows ClearCommError USB drop mid-TX and verify auto-reconnect unkeys PTT."""
    first_ser = _FakeCivSerial(civ_addr=0x94)
    second_ser = _FakeCivSerial(civ_addr=0x94)
    second_ser.ptt = 1  # Radio is still stuck in TX when USB re-enumerates
    open_calls = 0
    port_ready = threading.Event()

    def _factory(**_kw):
        nonlocal open_calls
        open_calls += 1
        if open_calls == 1:
            return first_ser
        if not port_ready.is_set():
            raise PermissionError(13, "ClearCommError failed")
        return second_ser

    cat = IcomCivCatBackend(
        serial_port="COM5",
        baudrate=115200,
        civ_address=0x94,
        scope_enabled=True,
        serial_factory=_factory,
        reconnect_interval_s=0.04,
    )
    cat.connect()
    try:
        cat.set_cat_ptt(True)
        assert first_ser.ptt == 1

        # Simulate USB/RF reset: dead handle raises PermissionError on read & write
        def _broken_io(*_args, **_kwargs):
            raise PermissionError(13, "ClearCommError failed")

        first_ser.read = _broken_io  # type: ignore[method-assign]
        first_ser.write = _broken_io  # type: ignore[method-assign]

        # Releasing PTT fails while port is mid-reset, arming reconnect PTT-OFF
        with pytest.raises(RadioError):
            cat.set_cat_ptt(False)

        # Windows finishes re-enumerating COM5 -> reader loop reconnects and unkeys immediately
        port_ready.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (
            second_ser.ptt != 0 or (0x27, b"\x11\x01") not in second_ser.tx_frames
        ):
            time.sleep(0.03)

        assert second_ser.ptt == 0, "Expected fail-safe CI-V PTT OFF immediately upon COM reconnect"
        assert (0x1C, b"\x00\x00") in second_ser.tx_frames
        assert (0x27, b"\x11\x01") in second_ser.tx_frames  # Scope auto-resumes too
    finally:
        cat.close()


def test_mock_icom_civ_backend_generates_animated_spectrum_and_shifts_with_vfo() -> None:
    cat = MockIcomCivCatBackend(
        model_name="IC-7300 CI-V Mock",
        modes=["USB", "LSB", "DATA-U", "CW", "FM", "AM"],
        band_limits=[(7_000_000, 7_200_000), (14_000_000, 14_350_000)],
        scope_fps=15.0,
    )
    cat.connect()
    try:
        cat.set_frequency(14_200_000)
        cat.set_mode("USB")
        assert cat.set_spectrum_span(50_000) == 50_000
        assert cat.set_spectrum_ref_level(3.0) == 3.0

        f1 = cat.generate_spectrum_frame(now_s=10.0)
        assert len(f1.bins) == 475
        assert f1.start_hz == 14_150_000
        assert f1.end_hz == 14_250_000

        # Tuning VFO +20 kHz must shift the spectrum window by +20 kHz
        cat.set_frequency(14_220_000)
        f2 = cat.generate_spectrum_frame(now_s=10.0)
        assert f2.start_hz == 14_170_000
        assert f2.end_hz == 14_270_000
        assert f1.bins != f2.bins

        # ATU tune drops mock SWR from 2.4 to 1.2
        assert cat.get_swr() == 2.4
        assert cat.start_atu_tune() == 1.2
    finally:
        cat.close()


# ---------------------------------------------------------------------------
# 3. End-to-End Profile Activation, WS Spectrum Stream & rigctld Compatibility
# ---------------------------------------------------------------------------


def test_ic7300_civ_preset_activation_ws_spectrum_stream_and_rigctld_compat(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
        rigctld_enabled=True,
        rigctld_host="127.0.0.1",
        rigctld_port=0,
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # 1. Verify icom_civ driver listed in hardware probe & icom_ic7300_civ preset exists
        probe = client.get("/api/hardware/probe").json()
        assert "icom_civ" in {d["id"] for d in probe["drivers"]["cat"]}

        presets = {p["id"]: p["profile"] for p in client.get("/api/profiles/presets").json()}
        assert "icom_ic7300_civ" in presets
        assert "icom_ic7300" in presets  # Legacy Hamlib preset preserved
        civ_tpl = presets["icom_ic7300_civ"]
        assert civ_tpl["cat"]["driver"] == "icom_civ"
        assert civ_tpl["cat"]["baudrate"] == 115200
        assert civ_tpl["cat"]["civ_address"] == 0x94
        assert civ_tpl["capabilities"]["rf_spectrum"] is True
        assert len(civ_tpl["capabilities"]["band_limits"]) == 12

        # 2. Create & activate CI-V profile
        created = client.post("/api/profiles", json=civ_tpl)
        assert created.status_code == 201, created.text
        civ_id = created.json()["id"]
        assert client.post(f"/api/profiles/{civ_id}/activate").status_code == 200

        status = client.get("/api/status").json()
        assert status["device_profile"]["cat_driver"] == "icom_civ"
        assert status["capabilities"]["rf_spectrum"] is True

        # 3. Connect WS and verify live spectrum.frame events + span/ref-level commands
        with client.websocket_connect("/ws/control") as ws:
            full = ws.receive_json()
            assert full["type"] == "state.full"
            assert full["payload"]["capabilities"]["rf_spectrum"] is True

            # Wait for a live 475-bin spectrum.frame broadcast from MockIcomCivCatBackend
            spec_frame = None
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                msg = ws.receive_json()
                if msg["type"] == "spectrum.frame":
                    spec_frame = msg["payload"]
                    break
            assert spec_frame is not None, "Expected live spectrum.frame over WebSocket"
            assert spec_frame["num_bins"] == 475
            assert len(base64.b64decode(spec_frame["bins_b64"])) == 475

            # Change span to +-100 kHz and ref-level to -4 dB
            ws.send_json({"type": "radio.set_spectrum_span", "req_id": "sp1", "payload": {"span_hz": 100_000}})
            while True:
                m = ws.receive_json()
                if m.get("req_id") == "sp1":
                    assert m["type"] == "cmd.ack"
                    assert m["payload"]["radio"]["spectrum_half_span_hz"] == 100_000
                    break

            ws.send_json({"type": "radio.set_spectrum_ref_level", "req_id": "rf1", "payload": {"ref_level_db": -4.0}})
            while True:
                m = ws.receive_json()
                if m.get("req_id") == "rf1":
                    assert m["type"] == "cmd.ack"
                    assert m["payload"]["radio"]["spectrum_ref_level_db"] == -4.0
                    break

        # 4. Verify built-in rigctld TCP proxy works seamlessly with active icom_civ profile
        rigctld_port = app.state.rigctld.port
        assert rigctld_port > 0

        async def _check_rigctld() -> tuple[str, str, str]:
            reader, writer = await asyncio.open_connection("127.0.0.1", rigctld_port)
            try:
                writer.write(b"F 7074000\n")
                await writer.drain()
                r_set = (await reader.readline()).decode().strip()

                writer.write(b"f\n")
                await writer.drain()
                r_freq = (await reader.readline()).decode().strip()

                writer.write(b"T 1\n")
                await writer.drain()
                r_ptt = (await reader.readline()).decode().strip()

                writer.write(b"T 0\nq\n")
                await writer.drain()
                return r_set, r_freq, r_ptt
            finally:
                writer.close()
                await writer.wait_closed()

        r_set, r_freq, r_ptt = asyncio.run(_check_rigctld())
        assert r_set == "RPRT 0"
        assert r_freq == "7074000"
        assert r_ptt == "RPRT 0"
