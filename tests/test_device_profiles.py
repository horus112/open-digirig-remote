"""Tests for modular HAL backends, device profile CRUD, hardware probe, and live profile switching."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from remote.config import Settings
from remote.core.watchdog import PttWatchdog
from remote.hal.audio_real import AudioReal, _resolve_device
from remote.hal.backends import (
    AudioLevelCosBackend,
    CatPttBackend,
    Cm108HidPttBackend,
    HamlibCatBackend,
    NoneCatBackend,
    NoneCosBackend,
    SerialControlLinePttBackend,
    SerialCtsCosBackend,
    SwappablePttProxy,
    UnsupportedCapabilityError,
    VoxPttBackend,
)
from remote.hal.gpio_mock import GpioMock
from remote.hal.interfaces import AudioLevel, HalError
from remote.hal.probe import probe_hardware
from remote.main import create_app

# ---------------------------------------------------------------------------
# 1. Modular HAL Backend Unit Tests (with deterministic stubs)
# ---------------------------------------------------------------------------


class _FakeRigctldSocket:
    """In-memory stub simulating a Hamlib `rigctld` TCP server."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.closed = False
        self.freq_hz = 7_074_000
        self.mode = "PKTUSB"
        self.passband = 2800
        self.ptt = 0
        self.strength = -12.0
        self._rx_buf = io.StringIO()

    def settimeout(self, _timeout: float) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        cmd = data.decode("utf-8").strip()
        self.commands.append(cmd)
        if cmd == "_":
            resp = "Icom IC-7300\n"
        elif cmd == "f":
            resp = f"{self.freq_hz}\n"
        elif cmd.startswith("F "):
            self.freq_hz = int(cmd.split()[1])
            resp = "RPRT 0\n"
        elif cmd == "m":
            resp = f"{self.mode}\n{self.passband}\n"
        elif cmd.startswith("M "):
            parts = cmd.split()
            self.mode = parts[1]
            self.passband = int(parts[2])
            resp = "RPRT 0\n"
        elif cmd == "t":
            resp = f"{self.ptt}\n"
        elif cmd.startswith("T "):
            self.ptt = int(cmd.split()[1])
            resp = "RPRT 0\n"
        elif cmd == "l STRENGTH":
            resp = f"{self.strength}\n"
        elif cmd == "get_dcd":
            resp = "1\n"
        elif cmd.startswith(("L ", "C ", "R ", "O ", "V ", "set_ctcss_sql", "D ", "set_dcs_sql")):
            resp = "RPRT 0\n"
        else:
            resp = "RPRT -1\n"
        pos = self._rx_buf.tell()
        self._rx_buf.seek(0, io.SEEK_END)
        self._rx_buf.write(resp)
        self._rx_buf.seek(pos)

    def makefile(self, *_args: Any, **_kwargs: Any) -> io.StringIO:
        return self._rx_buf

    def close(self) -> None:
        self.closed = True


class _FakeSerialPort:
    def __init__(self, port: str) -> None:
        self.port = port
        self.rts = False
        self.dtr = False
        self.cts = False
        self.closed = False
        self.rts_history: list[bool] = []
        self.dtr_history: list[bool] = []

    @property
    def rts(self) -> bool:
        return self._rts

    @rts.setter
    def rts(self, value: bool) -> None:
        self._rts = bool(value)
        if hasattr(self, "rts_history"):
            self.rts_history.append(self._rts)

    @property
    def dtr(self) -> bool:
        return self._dtr

    @dtr.setter
    def dtr(self, value: bool) -> None:
        self._dtr = bool(value)
        if hasattr(self, "dtr_history"):
            self.dtr_history.append(self._dtr)

    def close(self) -> None:
        self.closed = True


class _FakeHidDevice:
    def __init__(self) -> None:
        self.reports: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> int:
        self.reports.append(bytes(data))
        return len(data)

    def close(self) -> None:
        self.closed = True


def test_hamlib_cat_and_cat_ptt_backend_with_rigctld_stub() -> None:
    fake_sock = _FakeRigctldSocket()
    cat = HamlibCatBackend(
        host="127.0.0.1",
        port=4532,
        socket_factory=lambda _addr, _timeout: fake_sock,
    )
    ptt = CatPttBackend(cat)

    cat.connect()
    ptt.setup()
    try:
        assert cat.identify()["model"] == "Icom IC-7300"
        snap = cat.get_snapshot()
        assert snap.frequency_hz == 7_074_000
        assert snap.cos_a is True
        assert cat.get_s_meter_db() == -12.0

        cat.set_frequency(14_074_000)
        cat.set_mode("USB", 2700)
        cat.set_power("high")
        cat.set_ctcss(885, rx=False)
        assert fake_sock.freq_hz == 14_074_000
        assert fake_sock.mode == "USB"

        # CAT PTT control
        ptt.set_ptt(True)
        assert ptt.get_ptt() is True
        assert fake_sock.ptt == 1
        assert cat.get_cat_ptt() is True

        ptt.set_ptt(False)
        assert ptt.get_ptt() is False
        assert fake_sock.ptt == 0

        # Assert PTT then verify close() forces T 0 failsafe
        ptt.set_ptt(True)
        assert fake_sock.ptt == 1
    finally:
        ptt.cleanup()
        cat.close()

    assert fake_sock.ptt == 0
    assert fake_sock.closed is True


def test_none_cat_backend_allows_audio_ptt_only_and_rejects_vfo_tuning() -> None:
    cat = NoneCatBackend(model_name="Baofeng UV-5R (Audio+PTT)")
    cat.connect()
    assert cat.health().connected is True
    snap = cat.get_snapshot()
    assert snap.model == "Baofeng UV-5R (Audio+PTT)"
    assert snap.vfo is True
    assert snap.frequency_hz is None

    with pytest.raises(UnsupportedCapabilityError):
        cat.set_frequency(145_500_000)
    with pytest.raises(UnsupportedCapabilityError):
        cat.set_power("high")
    cat.close()


def test_serial_rts_and_dtr_ptt_backends_respect_polarity_and_failsafe() -> None:
    ports: list[_FakeSerialPort] = []

    def _factory(port: str) -> _FakeSerialPort:
        sp = _FakeSerialPort(port)
        ports.append(sp)
        return sp

    # Normal RTS (e.g. Digirig Mobile)
    rts_ptt = SerialControlLinePttBackend(port="COM4", line="rts", invert=False, serial_factory=_factory)
    with pytest.raises(HalError):
        rts_ptt.set_ptt(True)  # Must fail before setup()

    rts_ptt.setup()
    assert ports[0].rts is False
    rts_ptt.set_ptt(True)
    assert rts_ptt.get_ptt() is True
    assert ports[0].rts is True
    rts_ptt.cleanup()
    assert rts_ptt.get_ptt() is False
    assert ports[0].rts is False
    assert ports[0].closed is True

    # Inverted DTR (Active-Low)
    dtr_ptt = SerialControlLinePttBackend(port="COM5", line="dtr", invert=True, serial_factory=_factory)
    dtr_ptt.setup()
    assert ports[1].dtr is True  # Inactive -> physical HIGH when inverted
    dtr_ptt.set_ptt(True)
    assert ports[1].dtr is False  # Active -> physical LOW when inverted
    dtr_ptt.cleanup()
    assert ports[1].dtr is True
    assert ports[1].closed is True


def test_cm108_hid_ptt_backend_reports_and_failsafe() -> None:
    fake_hid = _FakeHidDevice()
    ptt = Cm108HidPttBackend(
        vid=0x0D8C,
        pid=0x000C,
        gpio_pin=3,  # bit 2 -> mask 0x04
        invert=False,
        hid_factory=lambda **_kw: fake_hid,
    )
    ptt.setup()
    assert fake_hid.reports[-1] == bytes([0x00, 0x00, 0x00, 0x04, 0x00])

    ptt.set_ptt(True)
    assert ptt.get_ptt() is True
    assert fake_hid.reports[-1] == bytes([0x00, 0x00, 0x04, 0x04, 0x00])

    ptt.cleanup()
    assert ptt.get_ptt() is False
    assert fake_hid.reports[-1] == bytes([0x00, 0x00, 0x00, 0x04, 0x00])
    assert fake_hid.closed is True


def test_cos_backends_audio_level_hysteresis_and_serial_cts() -> None:
    cur_rms = -60.0
    audio_cos = AudioLevelCosBackend(
        lambda: AudioLevel(rms_db=cur_rms, peak_db=cur_rms),
        threshold_dbfs=-40.0,
        hysteresis_db=3.0,
    )
    assert audio_cos.is_cos_open() is False
    cur_rms = -38.0
    assert audio_cos.is_cos_open() is True
    # Hysteresis keeps COS open until below -43 dBFS
    cur_rms = -42.0
    assert audio_cos.is_cos_open() is True
    cur_rms = -44.0
    assert audio_cos.is_cos_open() is False

    fake_ser = _FakeSerialPort("COM9")
    cts_cos = SerialCtsCosBackend(port="COM9", invert=False, serial_factory=lambda _p: fake_ser)
    cts_cos.setup()
    assert cts_cos.is_cos_open() is False
    fake_ser.cts = True
    assert cts_cos.is_cos_open() is True
    cts_cos.cleanup()
    assert fake_ser.closed is True
    assert NoneCosBackend().is_cos_open() is False


def test_audio_real_channel_selection_and_stable_device_name_resolution() -> None:
    # Verify stereo left/right extraction and TX stereo channel formatting
    stereo_in = np.array([[1000, -2000], [3000, -4000]], dtype="<i2")
    a_left = AudioReal(channel_mode="left")
    a_right = AudioReal(channel_mode="right")
    a_mono = AudioReal(channel_mode="mono")

    assert a_left._extract_rx_channel(stereo_in).tolist() == [1000, 3000]
    assert a_right._extract_rx_channel(stereo_in).tolist() == [-2000, -4000]
    assert a_mono._extract_rx_channel(stereo_in).tolist() == [-500, -500]

    mono_tx = np.array([1234, -5678], dtype="<i2").tobytes()
    out_left = np.frombuffer(a_left._format_tx_frame(mono_tx), dtype="<i2").reshape(-1, 2)
    out_right = np.frombuffer(a_right._format_tx_frame(mono_tx), dtype="<i2").reshape(-1, 2)
    assert out_left.tolist() == [[1234, 0], [-5678, 0]]
    assert out_right.tolist() == [[0, 1234], [0, -5678]]

    # Verify exact device name takes precedence over partial match or index
    class _FakeSd:
        @staticmethod
        def query_devices() -> list[dict[str, Any]]:
            return [
                {"name": "USB PnP Sound Device Extended", "max_input_channels": 1, "max_output_channels": 1},
                {"name": "USB PnP Sound Device", "max_input_channels": 1, "max_output_channels": 1},
            ]

    assert _resolve_device(_FakeSd, "USB PnP Sound Device", is_input=True) == 1
    assert _resolve_device(_FakeSd, "Extended", is_input=True) == 0


def test_swappable_ptt_proxy_forces_old_and_new_ptt_off_on_swap() -> None:
    g1 = GpioMock()
    g1.setup()
    g2 = GpioMock()
    g2.setup()
    proxy = SwappablePttProxy(g1)

    proxy.set_ptt(True)
    assert g1.get_ptt() is True
    assert proxy.get_ptt() is True

    g2.set_ptt(True)
    proxy.swap(g2)
    assert g1.get_ptt() is False
    assert g2.get_ptt() is False
    assert proxy.get_ptt() is False


# ---------------------------------------------------------------------------
# 2. Profile CRUD REST API, Hardware Probe & Fail-Safe Live Switching
# ---------------------------------------------------------------------------


def test_profiles_crud_and_hardware_probe_rest_api(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # 1. Default RT95 profile automatically provisioned & active
        res = client.get("/api/profiles")
        assert res.status_code == 200
        profiles = res.json()
        assert len(profiles) == 1
        rt95 = profiles[0]
        assert rt95["is_default"] is True
        assert rt95["is_active"] is True
        assert rt95["cat"]["driver"] == "rt95_micbus"
        assert rt95["capabilities"]["vfo_tune"] is True

        # 2. Create a new Digirig / No-CAT Audio+PTT profile
        create_payload = {
            "name": "Baofeng UV-5R (Audio+PTT)",
            "description": "Handfunkgerät ohne CAT mit Audio-Squelch",
            "cat": {"driver": "none"},
            "ptt": {"driver": "mock"},
            "cos": {"driver": "audio_level", "audio_threshold_dbfs": -38.0},
            "audio": {
                "channel_mode": "left",
                "sample_rate": 48000,
                "rx_gain_db": 3.0,
                "tx_gain_db": -4.0,
                "default_dsp_profile": "digimodes",
            },
            "capabilities": {
                "vfo_tune": False,
                "ctcss": False,
                "power_control": False,
                "up_down_gpio": False,
                "offset": False,
                "bandwidth": False,
                "volume_control": False,
                "squelch_control": False,
                "dual_vfo": False,
                "s_meter": False,
            },
        }
        created = client.post("/api/profiles", json=create_payload)
        assert created.status_code == 201, created.text
        prof_id = created.json()["id"]
        assert created.json()["is_active"] is False

        # Duplicate name rejected cleanly (409)
        dup = client.post("/api/profiles", json=create_payload)
        assert dup.status_code == 409

        # 3. Update profile
        upd = client.put(
            f"/api/profiles/{prof_id}",
            json={"description": "Aktualisiert für Fieldday"},
        )
        assert upd.status_code == 200
        assert upd.json()["description"] == "Aktualisiert für Fieldday"

        # Deleting currently active RT95 profile must be blocked (409)
        del_active = client.delete(f"/api/profiles/{rt95['id']}")
        assert del_active.status_code == 409

        # Deleting inactive profile succeeds (204)
        del_ok = client.delete(f"/api/profiles/{prof_id}")
        assert del_ok.status_code == 204
        assert client.get(f"/api/profiles/{prof_id}").status_code == 404

        # 4. Hardware probe endpoint returns expected structure
        probe_res = client.get("/api/hardware/probe")
        assert probe_res.status_code == 200
        probe_data = probe_res.json()
        assert "platform" in probe_data
        assert isinstance(probe_data["serial_ports"], list)
        assert "inputs" in probe_data["audio"] and "outputs" in probe_data["audio"]
        ptt_ids = {d["id"] for d in probe_data["drivers"]["ptt"]}
        assert {"rpi_gpio", "cat", "serial_rts", "serial_dtr", "cm108_hid", "mock"} <= ptt_ids
        assert probe_hardware()["platform"] == probe_data["platform"]


def test_live_profile_switch_forces_ptt_off_broadcasts_and_applies_audio_defaults(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
        ptt_lockout_cooldown_s=0.1,
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # Create second profile (Audio+PTT without CAT, Digimodes default, +4 dB RX gain)
        p2_resp = client.post(
            "/api/profiles",
            json={
                "name": "Digirig HF Digimodes",
                "cat": {"driver": "none"},
                "ptt": {"driver": "mock"},
                "cos": {"driver": "audio_level", "audio_threshold_dbfs": -35.0},
                "audio": {
                    "channel_mode": "mono",
                    "sample_rate": 48000,
                    "rx_gain_db": 4.0,
                    "tx_gain_db": -6.0,
                    "default_dsp_profile": "digimodes",
                },
                "capabilities": {
                    "vfo_tune": False,
                    "ctcss": False,
                    "power_control": False,
                    "up_down_gpio": False,
                },
            },
        )
        assert p2_resp.status_code == 201
        p2_id = p2_resp.json()["id"]

        old_hw = app.state.service.hardware
        old_ptt = old_hw.gpio

        with client.websocket_connect("/ws/control") as ws:
            initial = ws.receive_json()
            assert initial["type"] == "state.full"
            assert initial["payload"]["device_profile"]["cat"]["driver"] == "rt95_micbus"

            # Acquire live PTT right before switching profile!
            ws.send_json({"type": "ptt.acquire", "req_id": "tx-1"})
            ack_or_state = [ws.receive_json(), ws.receive_json()]
            assert any(m["type"] == "cmd.ack" and m.get("req_id") == "tx-1" for m in ack_or_state)
            assert app.state.watchdog.is_tx_active() is True
            assert old_ptt.get_ptt() is True

            # Trigger live profile switch while transmitting -> PTT MUST drop hard OFF!
            act_resp = client.post(f"/api/profiles/{p2_id}/activate")
            assert act_resp.status_code == 200, act_resp.text
            act_data = act_resp.json()
            assert act_data["ok"] is True
            assert act_data["profile"]["id"] == p2_id
            assert act_data["profile"]["is_active"] is True

            # Verify fail-safe PTT drop on BOTH old hardware and new hardware + watchdog
            assert old_ptt.get_ptt() is False
            assert app.state.watchdog.is_tx_active() is False
            assert app.state.ptt_proxy.get_ptt() is False
            assert app.state.service.hardware is not old_hw

            # Verify profile audio defaults applied automatically
            audio_state = client.get("/api/v1/audio/settings").json()
            assert audio_state["active_profile"] == "digimodes"
            assert audio_state["rx_gain_db"] == 4.0
            assert audio_state["tx_gain_db"] == -6.0

            # Verify WS client received forced_off + profile.activated + state.full
            seen_types: set[str] = set()
            for _ in range(8):
                msg = ws.receive_json()
                seen_types.add(msg["type"])
                if {"ptt.forced_off", "profile.activated", "state.full"} <= seen_types:
                    break
            assert "ptt.forced_off" in seen_types
            assert "profile.activated" in seen_types
            assert "state.full" in seen_types

            # Tuning VFO on CAT-less profile returns clean CAPABILITY_UNSUPPORTED error
            ws.send_json({"type": "radio.set_freq", "req_id": "f-1", "payload": {"hz": 145_500_000}})
            err_msg = ws.receive_json()
            while err_msg.get("req_id") != "f-1":
                err_msg = ws.receive_json()
            assert err_msg["type"] == "cmd.error"
            assert err_msg["payload"]["code"] == "CAPABILITY_UNSUPPORTED"


def test_failed_profile_activation_rolls_back_and_keeps_ptt_off(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        rt95_id = client.get("/api/profiles").json()[0]["id"]
        # Create Hamlib profile pointing at an unreachable port
        bad_resp = client.post(
            "/api/profiles",
            json={
                "name": "Unreachable Hamlib",
                "cat": {
                    "driver": "hamlib",
                    "rigctld_host": "127.0.0.1",
                    "rigctld_port": 1,
                    "timeout_s": 0.2,
                },
                "ptt": {"driver": "cat"},
                "cos": {"driver": "cat_poll"},
            },
        )
        assert bad_resp.status_code == 201
        bad_id = bad_resp.json()["id"]

        act = client.post(f"/api/profiles/{bad_id}/activate")
        assert act.status_code == 502
        assert "PTT sicher AUS" in act.json()["detail"]

        # Original RT95 profile remains active and PTT is OFF
        profiles = client.get("/api/profiles").json()
        active = next(p for p in profiles if p["is_active"])
        assert active["id"] == rt95_id
        assert app.state.ptt_proxy.get_ptt() is False


# ---------------------------------------------------------------------------
# 3. Profile Presets & Active Hardware Test Endpoints (CAT & 200 ms PTT)
# ---------------------------------------------------------------------------


def test_profile_presets_endpoint_returns_all_five_valid_templates(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        r_compat = client.get("/api/profiles/presets")
        r_v1 = client.get("/api/v1/profiles/presets")
        assert r_compat.status_code == 200
        assert r_v1.status_code == 200
        presets = r_compat.json()
        assert len(presets) >= 5

        by_id = {p["id"]: p["profile"] for p in presets}
        assert {
            "rt95_micbus",
            "icom_ic7300",
            "digirig_mobile",
            "aioc_cm108",
            "handheld_no_cat",
            "signalink_vox",
            "direct_usb_yaesu_kenwood",
        } <= set(by_id.keys())

        # Spot-check key preset specifications
        ic7300 = by_id["icom_ic7300"]
        assert ic7300["cat"]["driver"] == "hamlib"
        assert ic7300["ptt"]["driver"] == "cat"
        assert ic7300["cos"]["driver"] == "cat_poll"
        assert ic7300["capabilities"]["s_meter"] is True
        assert ic7300["capabilities"]["up_down_gpio"] is False
        assert {"USB", "LSB", "FM", "AM", "CW", "DATA-U", "DATA-L"} <= set(ic7300["capabilities"]["modes"])

        digirig = by_id["digirig_mobile"]
        assert digirig["cat"]["driver"] == "hamlib"
        assert digirig["ptt"]["driver"] == "serial_rts"
        assert digirig["ptt"]["invert"] is False
        assert digirig["cos"]["driver"] == "audio_level"
        assert digirig["audio"]["default_dsp_profile"] == "digimodes"

        aioc = by_id["aioc_cm108"]
        assert aioc["cat"]["driver"] == "none"
        assert aioc["ptt"]["driver"] == "cm108_hid"
        assert aioc["ptt"]["cm108_gpio_pin"] == 3
        assert aioc["capabilities"]["vfo_tune"] is False
        assert aioc["capabilities"]["ctcss"] is False
        assert aioc["capabilities"]["power_control"] is False

        ht = by_id["handheld_no_cat"]
        assert ht["cat"]["driver"] == "none"
        assert ht["ptt"]["driver"] == "rpi_gpio"
        assert ht["cos"]["driver"] == "audio_level"
        assert ht["audio"]["default_dsp_profile"] == "voice"
        assert ht["capabilities"]["vfo_tune"] is False

        signalink = by_id["signalink_vox"]
        assert signalink["cat"]["driver"] == "none"
        assert signalink["ptt"]["driver"] == "vox"
        assert signalink["cos"]["driver"] == "audio_level"
        assert signalink["audio"]["default_dsp_profile"] == "digimodes"
        assert signalink["capabilities"]["vfo_tune"] is False
        assert signalink["capabilities"]["ctcss"] is False
        assert signalink["capabilities"]["power_control"] is False

        yaesu = by_id["direct_usb_yaesu_kenwood"]
        assert yaesu["cat"]["driver"] == "hamlib"
        assert yaesu["ptt"]["driver"] == "cat"
        assert yaesu["cos"]["driver"] == "cat_poll"
        assert yaesu["audio"]["default_dsp_profile"] == "digimodes"
        assert yaesu["capabilities"]["s_meter"] is True
        assert yaesu["capabilities"]["up_down_gpio"] is False
        assert {"USB", "LSB", "FM", "AM", "CW", "DATA-USB", "DATA-LSB"} <= set(
            yaesu["capabilities"]["modes"]
        )

        # Verify a preset payload can be directly saved via POST /api/profiles
        saved = client.post("/api/profiles", json=ic7300)
        assert saved.status_code == 201, saved.text


def test_active_profile_cat_test_mock_success_and_cat_none_skipped(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # 1. Default RT95 mock profile -> CAT test succeeds with latency & frequency details
        res = client.post("/api/profiles/active/test/cat")
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["skipped"] is False
        assert data["latency_ms"] >= 0.0
        assert "MHz" in data["details"]

        # 2. Switch to CAT='none' profile -> CAT test returns clean skipped response
        created = client.post(
            "/api/profiles",
            json={
                "name": "No-CAT Test Profile",
                "cat": {"driver": "none"},
                "ptt": {"driver": "mock"},
                "cos": {"driver": "none"},
                "capabilities": {"vfo_tune": False},
            },
        )
        assert created.status_code == 201
        no_cat_id = created.json()["id"]
        assert client.post(f"/api/profiles/{no_cat_id}/activate").status_code == 200

        skipped = client.post("/api/v1/profiles/active/test/cat")
        assert skipped.status_code == 200
        sdata = skipped.json()
        assert sdata["ok"] is False
        assert sdata["skipped"] is True
        assert "Kein CAT-Treiber" in sdata["message"]


def test_active_profile_ptt_short_test_pulse_clamping_and_busy_conflict(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # 1. Normal 200 ms short PTT test pulse -> asserts & cleanly releases via PttWatchdog
        res = client.post("/api/profiles/active/test/ptt", json={"duration_ms": 200})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["ok"] is True
        assert data["duration_ms"] == 200
        assert app.state.watchdog.is_tx_active() is False
        assert app.state.ptt_proxy.get_ptt() is False

        # Verify GPIO mock recorded both PTT assert (True) and release (False)
        events = app.state.service.hardware.gpio.events
        ptt_states = [ev.active for ev in events if ev.button == "PTT"]
        assert True in ptt_states
        assert ptt_states[-1] is False

        # 2. Hard server-side clamping (50..500 ms)
        low = client.post("/api/profiles/active/test/ptt", json={"duration_ms": 10})
        assert low.status_code == 200
        assert low.json()["duration_ms"] == 50

        high = client.post("/api/profiles/active/test/ptt", json={"duration_ms": 9999})
        assert high.status_code == 200
        assert high.json()["duration_ms"] == 500
        assert app.state.watchdog.is_tx_active() is False

        # 3. Conflict (409) when TX is already held by another client (Web-UI)
        with client.websocket_connect("/ws/control") as ws:
            assert ws.receive_json()["type"] == "state.full"
            ws.send_json({"type": "ptt.acquire", "req_id": "hold-1"})
            ack = ws.receive_json()
            while ack.get("req_id") != "hold-1":
                ack = ws.receive_json()
            assert ack["type"] == "cmd.ack"
            assert app.state.watchdog.is_tx_active() is True

            conflict = client.post("/api/profiles/active/test/ptt", json={"duration_ms": 100})
            assert conflict.status_code == 409
            # Owner's PTT must remain completely untouched
            assert app.state.watchdog.is_tx_active() is True
            assert app.state.ptt_proxy.get_ptt() is True

            ws.send_json({"type": "ptt.release", "req_id": "hold-2"})
            ack2 = ws.receive_json()
            while ack2.get("req_id") != "hold-2":
                ack2 = ws.receive_json()
            assert ack2["type"] == "cmd.ack"
            assert app.state.watchdog.is_tx_active() is False


def test_vox_ptt_backend_with_watchdog_and_vox_ptt_test_skipped(tmp_path: Path) -> None:
    # 1. Direct VoxPttBackend + PttWatchdog integration (logical state & failsafe without HW pin)
    vox = VoxPttBackend()
    with pytest.raises(HalError):
        vox.set_ptt(True)  # Requires setup() first

    vox.setup()
    wd = PttWatchdog(vox, heartbeat_interval_ms=100, heartbeat_timeout_ms=300, max_duration_s=5.0)
    wd.start()
    try:
        wd.acquire("client-vox")
        assert wd.is_tx_active() is True
        assert vox.get_ptt() is True
        wd.release("client-vox")
        assert wd.is_tx_active() is False
        assert vox.get_ptt() is False
    finally:
        wd.stop()
        vox.cleanup()

    # 2. Probe lists `vox` as available and reports `rpi_gpio` safely without raising
    probe_data = probe_hardware()
    ptt_by_id = {d["id"]: d for d in probe_data["drivers"]["ptt"]}
    assert ptt_by_id["vox"]["available"] is True
    assert "available" in ptt_by_id["rpi_gpio"]

    # 3. End-to-end: activate SignaLink VOX profile -> POST /api/profiles/active/test/ptt returns skipped
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        presets = {p["id"]: p["profile"] for p in client.get("/api/profiles/presets").json()}
        created = client.post("/api/profiles", json=presets["signalink_vox"])
        assert created.status_code == 201
        vox_id = created.json()["id"]

        act = client.post(f"/api/profiles/{vox_id}/activate")
        assert act.status_code == 200
        assert isinstance(app.state.service.hardware.gpio, VoxPttBackend)

        res = client.post("/api/profiles/active/test/ptt", json={"duration_ms": 200})
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["skipped"] is True
        assert data["driver"] == "vox"
        assert "VOX-Modus aktiv" in data["message"]
        assert app.state.watchdog.is_tx_active() is False


def test_ic7300_preset_activation_exposes_full_capabilities_and_mode_band_control(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        presets = {p["id"]: p["profile"] for p in client.get("/api/profiles/presets").json()}
        ic7300_tpl = presets["icom_ic7300"]

        created = client.post("/api/profiles", json=ic7300_tpl)
        assert created.status_code == 201, created.text
        ic7300_id = created.json()["id"]

        with client.websocket_connect("/ws/control") as ws:
            assert ws.receive_json()["type"] == "state.full"

            act = client.post(f"/api/profiles/{ic7300_id}/activate")
            assert act.status_code == 200, act.text

            # Verify WS broadcast carries full IC-7300 capabilities
            activated_evt = None
            state_full_evt = None
            for _ in range(10):
                msg = ws.receive_json()
                if msg["type"] == "profile.activated":
                    activated_evt = msg["payload"]
                elif msg["type"] == "state.full":
                    state_full_evt = msg["payload"]
                if activated_evt and state_full_evt:
                    break
            assert activated_evt is not None
            assert state_full_evt is not None

            # Verify GET /api/status and state.full expose exact IC-7300 capabilities
            status_data = client.get("/api/status").json()
            for caps in (
                status_data["capabilities"],
                status_data["device_profile"]["capabilities"],
                activated_evt["capabilities"],
                state_full_evt["capabilities"],
            ):
                assert caps["vfo_tune"] is True
                assert caps["s_meter"] is True
                assert caps["power_control"] is True
                assert caps["ctcss"] is False
                assert caps["up_down_gpio"] is False
                assert caps["offset"] is False
                assert caps["bandwidth"] is False
                assert {"USB", "LSB", "DATA-U", "DATA-L", "CW", "FM", "AM"} <= set(caps["modes"])
                assert len(caps["band_limits"]) == 12  # 160m through 4m

            # Tune 40m band and switch to LSB + DATA-U over WebSocket
            ws.send_json({"type": "radio.set_freq", "req_id": "ic-f1", "payload": {"hz": 7_074_000}})
            ack_f = ws.receive_json()
            while ack_f.get("req_id") != "ic-f1":
                ack_f = ws.receive_json()
            assert ack_f["type"] == "cmd.ack"
            assert ack_f["payload"]["radio"]["frequency_hz"] == 7_074_000

            ws.send_json({"type": "radio.set_mode", "req_id": "ic-m1", "payload": {"mode": "DATA-U"}})
            ack_m = ws.receive_json()
            while ack_m.get("req_id") != "ic-m1":
                ack_m = ws.receive_json()
            assert ack_m["type"] == "cmd.ack"
            assert ack_m["payload"]["mode"] == "DATA-U"


def test_updating_active_profile_hot_syncs_mock_hamlib_modes_immediately(
    tmp_path: Path,
) -> None:
    """Editing the currently active Hamlib profile via PUT must immediately sync active modes."""
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # Simulate an older saved IC-7300 profile that only had FM/NFM modes
        created = client.post(
            "/api/profiles",
            json={
                "name": "Legacy IC-7300",
                "cat": {"driver": "hamlib", "rigctld_host": "127.0.0.1", "rigctld_port": 4532},
                "ptt": {"driver": "cat"},
                "cos": {"driver": "cat_poll"},
                "capabilities": {"vfo_tune": True, "modes": ["FM", "NFM"], "band_limits": []},
            },
        )
        assert created.status_code == 201
        prof_id = created.json()["id"]
        assert client.post(f"/api/profiles/{prof_id}/activate").status_code == 200

        # Update the active profile in-place with full IC-7300 preset capabilities
        presets = {p["id"]: p["profile"] for p in client.get("/api/profiles/presets").json()}
        ic7300_tpl = presets["icom_ic7300"]
        upd = client.put(f"/api/profiles/{prof_id}", json={"capabilities": ic7300_tpl["capabilities"]})
        assert upd.status_code == 200, upd.text

        # LSB must work immediately over WebSocket without restart or manual re-activate
        with client.websocket_connect("/ws/control") as ws:
            assert ws.receive_json()["type"] == "state.full"
            ws.send_json({"type": "radio.set_mode", "req_id": "hot-lsb", "payload": {"mode": "LSB"}})
            ack = ws.receive_json()
            while ack.get("req_id") != "hot-lsb":
                ack = ws.receive_json()
            assert ack["type"] == "cmd.ack"
            assert ack["payload"]["mode"] == "LSB"


def test_all_categorized_presets_are_valid_and_creatable_via_rest(tmp_path: Path) -> None:
    """Every preset from GET /api/profiles/presets must have valid category, blocks, caps, and POST cleanly."""
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
    )
    app = create_app(cfg, enable_poller=False)

    expected_ids = {
        # Icom
        "icom_ic7300_civ",
        "icom_ic7300",
        "icom_ic705_civ",
        "icom_ic9700_civ",
        "icom_ic7100",
        # Yaesu
        "yaesu_ft991a",
        "yaesu_ft710",
        "yaesu_ftdx10",
        "yaesu_ft891",
        "yaesu_ft817_818",
        # Xiegu
        "xiegu_g90",
        "xiegu_x6100",
        # Kenwood
        "kenwood_ts590",
        "kenwood_ts890",
        # QRP / Digimodes
        "qrplabs_qdx_qmx",
        "elecraft_kx2_kx3",
        # Interfaces & UKW
        "rt95_micbus",
        "digirig_mobile",
        "direct_usb_yaesu_kenwood",
        "signalink_vox",
        "aioc_cm108",
        "handheld_no_cat",
    }
    expected_categories = {
        "Icom (CI-V & Hamlib)",
        "Yaesu",
        "Xiegu",
        "Kenwood",
        "QRP / Digimodes",
        "Interfaces & UKW",
    }

    with TestClient(app) as client:
        resp = client.get("/api/profiles/presets")
        assert resp.status_code == 200
        presets = resp.json()

        ids = {p["id"] for p in presets}
        categories = {p["category"] for p in presets}
        assert expected_ids <= ids
        assert expected_categories <= categories
        assert len(ids) == len(presets), "Preset IDs must be unique"

        by_id = {p["id"]: p for p in presets}

        # Spot-check CI-V addresses, Hamlib models, bands & key capabilities
        assert by_id["icom_ic705_civ"]["profile"]["cat"]["civ_address"] == 0xA4
        assert by_id["icom_ic705_civ"]["profile"]["capabilities"]["rf_spectrum"] is True
        assert by_id["icom_ic705_civ"]["profile"]["capabilities"]["atu"] is False
        assert by_id["icom_ic9700_civ"]["profile"]["cat"]["civ_address"] == 0xA2
        assert len(by_id["icom_ic9700_civ"]["profile"]["capabilities"]["band_limits"]) == 3
        assert by_id["yaesu_ft991a"]["profile"]["cat"]["rig_model"] == 1035
        assert by_id["yaesu_ft991a"]["profile"]["capabilities"]["ctcss"] is True
        assert by_id["yaesu_ft710"]["profile"]["cat"]["rig_model"] == 1049
        assert by_id["yaesu_ftdx10"]["profile"]["cat"]["rig_model"] == 1042
        assert by_id["yaesu_ft891"]["profile"]["cat"]["rig_model"] == 1036
        assert by_id["yaesu_ft891"]["profile"]["capabilities"]["atu"] is False
        assert by_id["yaesu_ft817_818"]["profile"]["cat"]["rig_model"] == 1020
        assert by_id["xiegu_g90"]["profile"]["cat"]["rig_model"] == 3088
        assert by_id["xiegu_g90"]["profile"]["capabilities"]["modes"] == ["USB", "LSB", "CW", "AM", "FM"]
        assert by_id["xiegu_x6100"]["profile"]["cat"]["rig_model"] == 3087
        assert by_id["kenwood_ts590"]["profile"]["cat"]["rig_model"] == 2037
        assert by_id["kenwood_ts890"]["profile"]["cat"]["rig_model"] == 2041
        assert by_id["qrplabs_qdx_qmx"]["profile"]["cat"]["rig_model"] == 2014
        assert by_id["qrplabs_qdx_qmx"]["profile"]["capabilities"]["modes"] == ["USB", "CW"]
        assert by_id["qrplabs_qdx_qmx"]["profile"]["audio"]["default_dsp_profile"] == "digimodes"
        assert by_id["elecraft_kx2_kx3"]["profile"]["cat"]["rig_model"] == 2029
        assert by_id["elecraft_kx2_kx3"]["profile"]["capabilities"]["atu"] is True

        # Every single preset must validate & persist cleanly via POST /api/profiles
        for p in presets:
            assert p["id"]
            assert p["category"]
            assert p["label"]
            prof = p["profile"]
            assert prof["name"]
            for block in ("cat", "ptt", "cos", "audio", "capabilities"):
                assert isinstance(prof[block], dict)
            for lo, hi in prof["capabilities"]["band_limits"]:
                assert 0 < lo < hi
            created = client.post("/api/profiles", json=prof)
            assert created.status_code == 201, f"Preset {p['id']} failed POST: {created.text}"
            assert created.json()["name"] == prof["name"]
