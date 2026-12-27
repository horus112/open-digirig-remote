"""Unit and integration tests for ATU, RX-Filter passband, extended HF CAT controls, and waterfall asset."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from remote.config import Settings
from remote.hal.backends import HamlibCatBackend, MockHamlibCatBackend
from remote.main import create_app


class _ExtendedRigctldFakeSocket:
    """In-memory rigctld TCP stub supporting ATU, passband, RF power, PRE/ATT, NB/NR, VFO & SWR."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self._buf = io.StringIO()
        self.freq_a = 14_200_000
        self.freq_b = 7_074_000
        self.mode = "USB"
        self.passband = 2400
        self.tuner = 0
        self.rfpower = 0.5
        self.preamp = 0
        self.att = 0
        self.nb = 0
        self.nr = 0
        self.split = 0
        self.swr = 2.4
        self.closed = False

    def settimeout(self, _t: float) -> None:
        pass

    def makefile(self, *_args: Any, **_kwargs: Any) -> io.StringIO:
        return self._buf

    def sendall(self, data: bytes) -> None:
        cmd = data.decode("utf-8").strip()
        self.commands.append(cmd)
        if cmd == "_":
            resp = "IC-7300 Stub\n"
        elif cmd == "f":
            resp = f"{self.freq_a}\n"
        elif cmd == "m":
            resp = f"{self.mode}\n{self.passband}\n"
        elif cmd.startswith("M "):
            parts = cmd.split()
            self.mode = parts[1]
            self.passband = int(parts[2]) if len(parts) > 2 and int(parts[2]) > 0 else self.passband
            resp = "RPRT 0\n"
        elif cmd.startswith("U TUNER "):
            self.tuner = int(cmd.split()[2])
            resp = "RPRT 0\n"
        elif cmd == "u TUNER":
            resp = f"{self.tuner}\n"
        elif cmd == "G TUNE":
            self.tuner = 1
            self.swr = 1.2
            resp = "RPRT 0\n"
        elif cmd == "l SWR":
            resp = f"{self.swr:.2f}\n"
        elif cmd.startswith("L RFPOWER "):
            self.rfpower = float(cmd.split()[2])
            resp = "RPRT 0\n"
        elif cmd == "l RFPOWER":
            resp = f"{self.rfpower:.2f}\n"
        elif cmd.startswith("L PREAMP "):
            self.preamp = int(cmd.split()[2])
            resp = "RPRT 0\n"
        elif cmd.startswith("L ATT "):
            self.att = int(cmd.split()[2])
            resp = "RPRT 0\n"
        elif cmd.startswith("U NB "):
            self.nb = int(cmd.split()[2])
            resp = "RPRT 0\n"
        elif cmd.startswith("U NR "):
            self.nr = int(cmd.split()[2])
            resp = "RPRT 0\n"
        elif cmd == "G XCHG":
            self.freq_a, self.freq_b = self.freq_b, self.freq_a
            resp = "RPRT 0\n"
        elif cmd == "G CPY":
            self.freq_b = self.freq_a
            resp = "RPRT 0\n"
        elif cmd.startswith("S "):
            self.split = int(cmd.split()[1])
            resp = "RPRT 0\n"
        elif cmd == "l STRENGTH":
            resp = "-12\n"
        elif cmd == "get_dcd":
            resp = "0\n"
        else:
            resp = "RPRT 0\n"

        pos = self._buf.tell()
        self._buf.seek(0, io.SEEK_END)
        self._buf.write(resp)
        self._buf.seek(pos)

    def close(self) -> None:
        self.closed = True


def _ws_wait_req(ws: Any, req_id: str) -> dict[str, Any]:
    for _ in range(25):
        msg = ws.receive_json()
        if msg.get("req_id") == req_id:
            return msg
    raise AssertionError(f"Did not receive response for req_id={req_id!r}")


def test_hamlib_cat_backend_extended_atu_filter_rfpower_preamp_nb_split_swr() -> None:
    fake = _ExtendedRigctldFakeSocket()
    cat = HamlibCatBackend(
        host="127.0.0.1",
        port=4532,
        socket_factory=lambda _addr, _timeout: fake,
    )
    cat.connect()
    try:
        cat.set_mode("USB", 2400)
        cat.set_passband(1800)
        assert "M USB 1800" in fake.commands
        assert fake.mode == "USB"
        assert fake.passband == 1800

        cat.set_atu(True)
        assert "U TUNER 1" in fake.commands
        assert cat.get_atu() is True

        swr_after = cat.start_atu_tune()
        assert "G TUNE" in fake.commands
        assert "l SWR" in fake.commands
        assert swr_after == 1.2

        cat.set_rf_power_percent(75)
        assert "L RFPOWER 0.75" in fake.commands
        assert cat.get_rf_power_percent() == 75

        cat.set_preamp(True)
        cat.set_att(True)
        cat.set_nb(True)
        cat.set_nr(True)
        assert "L PREAMP 10" in fake.commands
        assert "L ATT 12" in fake.commands
        assert "U NB 1" in fake.commands
        assert "U NR 1" in fake.commands

        cat.vfo_swap()
        assert "G XCHG" in fake.commands
        assert fake.freq_a == 7_074_000

        cat.vfo_copy()
        assert "G CPY" in fake.commands
        assert fake.freq_b == fake.freq_a

        cat.set_split(True)
        assert "S 1 VFOB" in fake.commands

        ext = cat.get_extended_state()
        assert ext["passband_hz"] == 1800
        assert ext["atu_enabled"] is True
        assert ext["rf_power_percent"] == 75
        assert ext["preamp"] is True
        assert ext["att"] is True
        assert ext["nb"] is True
        assert ext["nr"] is True
        assert ext["split"] is True
        assert ext["swr"] == 1.2
    finally:
        cat.close()


def test_mock_hamlib_cat_backend_passband_defaults_atu_swr_and_vfo_ops() -> None:
    cat = MockHamlibCatBackend(
        model_name="IC-7300 Mock",
        modes=["USB", "LSB", "DATA-U", "CW", "AM", "FM"],
        band_limits=[(7_000_000, 7_200_000), (14_000_000, 14_350_000)],
    )
    cat.connect()
    try:
        # Mode-dependent default passbands
        cat.set_mode("USB")
        assert cat.get_extended_state()["passband_hz"] == 2400
        cat.set_mode("CW")
        assert cat.get_extended_state()["passband_hz"] == 500
        cat.set_mode("AM")
        assert cat.get_extended_state()["passband_hz"] == 6000
        cat.set_mode("FM")
        assert cat.get_extended_state()["passband_hz"] == 12000

        # Custom passband does not alter mode
        cat.set_mode("USB")
        cat.set_passband(1800)
        assert cat.get_extended_state()["passband_hz"] == 1800
        assert cat._mode == "USB"

        # Realistic SWR before (2.4) and after (1.2) ATU tune
        assert cat.get_swr() == 2.4
        assert cat.get_atu() is False
        swr = cat.start_atu_tune()
        assert swr == 1.2
        assert cat.get_atu() is True
        cat.set_atu(False)
        assert cat.get_swr() == 2.4

        # VFO swap & copy
        cat.set_frequency(14_250_000)
        cat.select_slot("B")
        cat.set_frequency(7_100_000)
        cat.select_slot("A")
        assert cat.get_snapshot().frequency_hz == 14_250_000
        cat.vfo_swap()
        assert cat.get_snapshot().frequency_hz == 7_100_000
        cat.vfo_copy()
        cat.select_slot("B")
        assert cat.get_snapshot().frequency_hz == 7_100_000
    finally:
        cat.close()


def test_ws_extended_hf_cat_controls_and_atu_watchdog_safety(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
        ptt_lockout_cooldown_s=0.3,
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # Waterfall JS asset must be served cleanly
        wf_resp = client.get("/js/waterfall.js")
        assert wf_resp.status_code == 200
        assert "AudioWaterfall" in wf_resp.text

        # Verify IC-7300 & Yaesu/Kenwood presets have all 7 HF CAT capability flags enabled
        presets = {p["id"]: p["profile"] for p in client.get("/api/profiles/presets").json()}
        for pid in ("icom_ic7300", "direct_usb_yaesu_kenwood"):
            caps = presets[pid]["capabilities"]
            for flag in ("atu", "rx_filter", "rf_power_slider", "preamp_att", "nb_nr", "split", "swr_meter"):
                assert caps[flag] is True, f"{pid} missing capability {flag}"

        # Create & activate IC-7300 profile
        created = client.post("/api/profiles", json=presets["icom_ic7300"])
        assert created.status_code == 201
        ic7300_id = created.json()["id"]
        assert client.post(f"/api/profiles/{ic7300_id}/activate").status_code == 200

        with client.websocket_connect("/ws/control") as ws:
            full = ws.receive_json()
            assert full["type"] == "state.full"
            assert full["payload"]["radio"]["swr"] == 2.4
            assert full["payload"]["radio"]["atu_enabled"] is False
            assert full["payload"]["radio"]["passband_hz"] == 2400

            # 1. Passband change without changing mode
            ws.send_json({"type": "radio.set_passband", "req_id": "pb1", "payload": {"passband_hz": 1800}})
            ack = _ws_wait_req(ws, "pb1")
            assert ack["type"] == "cmd.ack"
            assert ack["payload"]["passband_hz"] == 1800
            assert ack["payload"]["radio"]["passband_hz"] == 1800

            # 2. ATU toggle + ATU tune (SWR 2.4 -> 1.2)
            ws.send_json({"type": "radio.atu_toggle", "req_id": "atu1", "payload": {"enabled": True}})
            assert _ws_wait_req(ws, "atu1")["payload"]["radio"]["atu_enabled"] is True

            ws.send_json({"type": "radio.atu_tune", "req_id": "tune1", "payload": {}})
            tune_ack = _ws_wait_req(ws, "tune1")
            assert tune_ack["type"] == "cmd.ack"
            assert tune_ack["payload"]["radio"]["atu_enabled"] is True
            assert tune_ack["payload"]["radio"]["swr"] == 1.2

            # 3. RF Power slider, PRE/ATT, NB/NR, VFO Swap/Copy & Split
            ws.send_json({"type": "radio.set_rf_power", "req_id": "pwr1", "payload": {"percent": 35}})
            assert _ws_wait_req(ws, "pwr1")["payload"]["radio"]["rf_power_percent"] == 35

            ws.send_json({"type": "radio.set_preamp", "req_id": "pre1", "payload": {"enabled": True}})
            assert _ws_wait_req(ws, "pre1")["payload"]["radio"]["preamp"] is True

            ws.send_json({"type": "radio.set_att", "req_id": "att1", "payload": {"enabled": True}})
            assert _ws_wait_req(ws, "att1")["payload"]["radio"]["att"] is True

            ws.send_json({"type": "radio.set_nb", "req_id": "nb1", "payload": {"enabled": True}})
            assert _ws_wait_req(ws, "nb1")["payload"]["radio"]["nb"] is True

            ws.send_json({"type": "radio.set_nr", "req_id": "nr1", "payload": {"enabled": True}})
            assert _ws_wait_req(ws, "nr1")["payload"]["radio"]["nr"] is True

            ws.send_json({"type": "radio.vfo_swap", "req_id": "swap1", "payload": {}})
            assert _ws_wait_req(ws, "swap1")["type"] == "cmd.ack"

            ws.send_json({"type": "radio.vfo_copy", "req_id": "cpy1", "payload": {}})
            assert _ws_wait_req(ws, "cpy1")["type"] == "cmd.ack"

            ws.send_json({"type": "radio.set_split", "req_id": "spl1", "payload": {"enabled": True}})
            assert _ws_wait_req(ws, "spl1")["payload"]["radio"]["split"] is True

            # 4. Safety rule: ATU tune must be rejected while TX is active or during lockout
            ws.send_json({"type": "ptt.acquire", "req_id": "ptt1", "payload": {}})
            assert _ws_wait_req(ws, "ptt1")["type"] == "cmd.ack"

            ws.send_json({"type": "radio.atu_tune", "req_id": "tune_busy", "payload": {}})
            err_busy = _ws_wait_req(ws, "tune_busy")
            assert err_busy["type"] == "cmd.error"
            assert err_busy["payload"]["code"] == "TX_BUSY"

            ws.send_json({"type": "ptt.emergency_stop", "req_id": "estop1", "payload": {}})
            assert _ws_wait_req(ws, "estop1")["type"] == "cmd.ack"

            ws.send_json({"type": "radio.atu_tune", "req_id": "tune_lock", "payload": {}})
            err_lock = _ws_wait_req(ws, "tune_lock")
            assert err_lock["type"] == "cmd.error"
            assert err_lock["payload"]["code"] == "LOCKOUT"


def test_rt95_and_no_cat_profiles_keep_extended_hf_flags_disabled(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    hf_flags = ("atu", "rx_filter", "rf_power_slider", "preamp_att", "nb_nr", "split", "swr_meter")
    with TestClient(app) as client:
        # Default active RT95 profile must have all new HF flags False
        status = client.get("/api/status").json()
        for flag in hf_flags:
            assert status["capabilities"][flag] is False

        # RT95 and no-CAT presets must keep all new HF flags False
        presets = {p["id"]: p["profile"] for p in client.get("/api/profiles/presets").json()}
        for pid in ("rt95_micbus", "aioc_cm108", "handheld_no_cat", "signalink_vox"):
            for flag in hf_flags:
                assert presets[pid]["capabilities"][flag] is False

        # Extended HF commands must fail cleanly with CAPABILITY_UNSUPPORTED on RT95
        with client.websocket_connect("/ws/control") as ws:
            assert ws.receive_json()["type"] == "state.full"
            for idx, (cmd, payload) in enumerate(
                [
                    ("radio.atu_tune", {}),
                    ("radio.set_passband", {"passband_hz": 2400}),
                    ("radio.set_rf_power", {"percent": 50}),
                    ("radio.set_split", {"enabled": True}),
                ]
            ):
                req_id = f"rt95-err-{idx}"
                ws.send_json({"type": cmd, "req_id": req_id, "payload": payload})
                resp = _ws_wait_req(ws, req_id)
                assert resp["type"] == "cmd.error"
                assert resp["payload"]["code"] == "CAPABILITY_UNSUPPORTED"
