"""Integration tests for the built-in Hamlib `rigctld`-compatible TCP proxy server.

Uses real local TCP sockets on OS-assigned ephemeral port `0` alongside FastAPI's
WebSocket & REST stack to verify protocol compliance (`+` extended responses),
central PTT watchdog locking, disconnect failsafe, Web-UI emergency stop, and
behavior on CAT-less (`driver='none'`) profiles.
"""

from __future__ import annotations

import socket
import time
from pathlib import Path

from fastapi.testclient import TestClient

from remote.config import Settings
from remote.main import create_app


class _TcpRigctlClient:
    """Minimal synchronous line-oriented TCP client talking to our built-in rigctld server."""

    def __init__(self, host: str, port: int, timeout: float = 3.0) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.rfile = self.sock.makefile("r", encoding="utf-8", newline="\n")

    def send_raw(self, line: str) -> None:
        self.sock.sendall((line + "\n").encode("utf-8"))

    def cmd_lines(self, line: str, count: int) -> list[str]:
        self.send_raw(line)
        return [self.rfile.readline().rstrip("\r\n") for _ in range(count)]

    def cmd_extended(self, line: str) -> list[str]:
        """Send a `+`-prefixed Extended Response command and read until `RPRT <code>`."""
        assert line.startswith("+")
        self.send_raw(line)
        out: list[str] = []
        while True:
            ln = self.rfile.readline()
            if not ln:
                raise EOFError("rigctld closed connection unexpectedly")
            stripped = ln.rstrip("\r\n")
            out.append(stripped)
            if stripped.startswith("RPRT "):
                return out

    def close(self) -> None:
        try:
            self.rfile.close()
        finally:
            self.sock.close()


def _wait_until(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_rigctld_standard_and_extended_commands_plus_status_and_ws_sync(tmp_path: Path) -> None:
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
        status_before = client.get("/api/status").json()
        assert status_before["rigctld"]["enabled"] is True
        assert status_before["rigctld"]["running"] is True
        assert status_before["rigctld"]["port"] > 0
        assert status_before["rigctld"]["connected_clients"] == 0

        port = status_before["rigctld"]["port"]
        with client.websocket_connect("/ws/control") as ws:
            full = ws.receive_json()
            assert full["type"] == "state.full"
            assert full["payload"]["rigctld"]["port"] == port

            tcp = _TcpRigctlClient("127.0.0.1", port)
            try:
                assert _wait_until(lambda: app.state.rigctld.connected_clients_count() == 1)
                status_conn = client.get("/api/v1/status").json()
                assert status_conn["rigctld"]["connected_clients"] == 1

                # Extended handshake commands used by WSJT-X
                chk = tcp.cmd_extended("+\\chk_vfo")
                assert chk == ["chk_vfo:", "CHKVFO: 0", "RPRT 0"]

                ds = tcp.cmd_extended("+\\dump_state")
                assert ds[0] == "dump_state:"
                assert ds[-1] == "RPRT 0"
                assert "0 0 0 0 0 0 0" in ds

                caps = tcp.cmd_extended("+\\dump_caps")
                assert caps[0] == "dump_caps:"
                assert caps[-1] == "RPRT 0"
                assert any("Can set PTT: Y" in ln for ln in caps)

                # Power status (`1`)
                assert tcp.cmd_lines("1", 1) == ["1"]

                # Standard & extended frequency get/set
                assert tcp.cmd_lines("F 145600000", 1) == ["RPRT 0"]
                assert tcp.cmd_lines("f", 1) == ["145600000"]

                ext_set = tcp.cmd_extended("+F 433500000")
                assert ext_set == ["set_freq: 433500000", "RPRT 0"]
                ext_get = tcp.cmd_extended("+f")
                assert ext_get == ["get_freq:", "Frequency: 433500000", "RPRT 0"]

                # Mode & passband (standard & extended)
                assert tcp.cmd_extended("+M NFM 12500")[-1] == "RPRT 0"
                ext_mode = tcp.cmd_extended("+m")
                assert ext_mode == ["get_mode:", "Mode: NFM", "Passband: 12500", "RPRT 0"]
                assert tcp.cmd_lines("M FM 25000", 1) == ["RPRT 0"]
                assert tcp.cmd_lines("m", 2) == ["FM", "25000"]

                # VFO, split & S-meter STRENGTH
                assert tcp.cmd_extended("+V VFOB")[-1] == "RPRT 0"
                assert tcp.cmd_extended("+v") == ["get_vfo:", "VFO: VFOB", "RPRT 0"]
                assert tcp.cmd_extended("+V VFOA")[-1] == "RPRT 0"
                assert tcp.cmd_extended("+s")[-1] == "RPRT 0"
                strength = tcp.cmd_extended("+l STRENGTH")
                assert strength[0] == "get_level: STRENGTH"
                assert strength[-1] == "RPRT 0"

                # PTT get/set via rigctld
                assert tcp.cmd_extended("+t") == ["get_ptt:", "PTT: 0", "RPRT 0"]
                assert tcp.cmd_extended("+T 1") == ["set_ptt: 1", "RPRT 0"]
                assert app.state.watchdog.is_tx_active() is True
                assert app.state.ptt_proxy.get_ptt() is True
                assert tcp.cmd_lines("t", 1) == ["1"]
                assert tcp.cmd_lines("T 0", 1) == ["RPRT 0"]
                assert app.state.watchdog.is_tx_active() is False

                # Verify Web-UI WebSocket client received live state & rigctld broadcasts
                seen_types: set[str] = set()
                for _ in range(15):
                    msg = ws.receive_json()
                    seen_types.add(msg["type"])
                    if {"rigctld.status", "state.delta", "ptt.state"} <= seen_types:
                        break
                assert "rigctld.status" in seen_types
                assert "state.delta" in seen_types
                assert "ptt.state" in seen_types

                # Graceful quit (`q`)
                tcp.send_raw("q")
            finally:
                tcp.close()

            assert _wait_until(lambda: app.state.rigctld.connected_clients_count() == 0)


def test_rigctld_ptt_watchdog_mutual_lock_and_heartbeat_keepalive(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
        ptt_heartbeat_interval_ms=150,
        ptt_heartbeat_timeout_ms=400,
        ptt_lockout_cooldown_s=0.1,
        rigctld_enabled=True,
        rigctld_host="127.0.0.1",
        rigctld_port=0,
    )
    app = create_app(cfg, enable_poller=False, watchdog_check_interval_s=0.02)

    with TestClient(app) as client:
        port = app.state.rigctld.port
        c1 = _TcpRigctlClient("127.0.0.1", port)
        c2 = _TcpRigctlClient("127.0.0.1", port)
        try:
            with client.websocket_connect("/ws/control") as ws:
                assert ws.receive_json()["type"] == "state.full"

                # 1. Web-UI acquires PTT -> rigctld T 1 must be cleanly rejected (RPRT -1)
                ws.send_json({"type": "ptt.acquire", "req_id": "web-1"})
                msgs = [ws.receive_json(), ws.receive_json()]
                assert any(m["type"] == "cmd.ack" and m.get("req_id") == "web-1" for m in msgs)
                assert c1.cmd_lines("T 1", 1) == ["RPRT -1"]
                # Connection remains alive after rejection
                assert c1.cmd_lines("t", 1) == ["1"]

                # Web-UI releases PTT
                ws.send_json({"type": "ptt.release", "req_id": "web-2"})
                msgs = [ws.receive_json(), ws.receive_json()]
                assert any(m["type"] == "cmd.ack" and m.get("req_id") == "web-2" for m in msgs)
                assert app.state.watchdog.is_tx_active() is False

                # 2. rigctld client #1 acquires PTT -> Web-UI & client #2 are blocked
                assert c1.cmd_lines("T 1", 1) == ["RPRT 0"]
                assert app.state.watchdog.is_tx_active() is True
                assert c2.cmd_lines("T 1", 1) == ["RPRT -1"]
                assert c2.cmd_lines("T 0", 1) == ["RPRT -1"]  # Cannot release c1's lock!
                assert app.state.watchdog.is_tx_active() is True

                ws.send_json({"type": "ptt.acquire", "req_id": "web-3"})
                err = ws.receive_json()
                while err.get("req_id") != "web-3":
                    err = ws.receive_json()
                assert err["type"] == "cmd.error"
                assert err["payload"]["code"] == "TX_BUSY"

                # 3. Verify rigctld background heartbeat keeps PTT active past 400 ms timeout
                time.sleep(0.55)
                assert app.state.watchdog.is_tx_active() is True
                assert app.state.ptt_proxy.get_ptt() is True

                # Clean release by owner c1
                assert c1.cmd_lines("T 0", 1) == ["RPRT 0"]
                assert app.state.watchdog.is_tx_active() is False
        finally:
            c1.close()
            c2.close()


def test_rigctld_disconnect_failsafe_and_webui_emergency_stop(tmp_path: Path) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
        ptt_lockout_cooldown_s=0.1,
        rigctld_enabled=True,
        rigctld_host="127.0.0.1",
        rigctld_port=0,
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        port = app.state.rigctld.port

        # A. Abrupt TCP disconnect while holding T 1 MUST drop PTT immediately
        c_drop = _TcpRigctlClient("127.0.0.1", port)
        assert c_drop.cmd_lines("T 1", 1) == ["RPRT 0"]
        assert app.state.watchdog.is_tx_active() is True
        assert app.state.ptt_proxy.get_ptt() is True
        c_drop.close()

        assert _wait_until(lambda: not app.state.watchdog.is_tx_active(), timeout_s=1.5)
        assert app.state.ptt_proxy.get_ptt() is False
        assert _wait_until(lambda: app.state.rigctld.connected_clients_count() == 0)

        # B. Web-UI Emergency Stop immediately drops active rigctld PTT
        c_est = _TcpRigctlClient("127.0.0.1", port)
        try:
            assert c_est.cmd_lines("T 1", 1) == ["RPRT 0"]
            assert app.state.watchdog.is_tx_active() is True

            with client.websocket_connect("/ws/control") as ws:
                assert ws.receive_json()["type"] == "state.full"
                ws.send_json({"type": "ptt.emergency_stop", "req_id": "estop-1"})
                ack = ws.receive_json()
                while ack.get("req_id") != "estop-1":
                    ack = ws.receive_json()
                assert ack["type"] == "cmd.ack"

            assert app.state.watchdog.is_tx_active() is False
            assert app.state.ptt_proxy.get_ptt() is False
            assert c_est.cmd_lines("t", 1) == ["0"]
        finally:
            c_est.close()


def test_rigctld_with_cat_none_profile_returns_enavail_for_freq_but_allows_ptt(
    tmp_path: Path,
) -> None:
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        audio_settings_path=tmp_path / "audio_settings.json",
        ptt_lockout_cooldown_s=0.05,
        rigctld_enabled=True,
        rigctld_host="127.0.0.1",
        rigctld_port=0,
    )
    app = create_app(cfg, enable_poller=False)

    with TestClient(app) as client:
        # Create and activate a CAT-less Audio+PTT profile
        created = client.post(
            "/api/profiles",
            json={
                "name": "HT Audio+PTT (No CAT)",
                "cat": {"driver": "none"},
                "ptt": {"driver": "mock"},
                "cos": {"driver": "none"},
                "capabilities": {
                    "vfo_tune": False,
                    "ctcss": False,
                    "power_control": False,
                    "up_down_gpio": False,
                },
            },
        )
        assert created.status_code == 201
        no_cat_id = created.json()["id"]

        port = app.state.rigctld.port
        tcp = _TcpRigctlClient("127.0.0.1", port)
        try:
            # Key PTT before switching profile -> activation must drop PTT while keeping TCP open
            assert tcp.cmd_lines("T 1", 1) == ["RPRT 0"]
            assert app.state.watchdog.is_tx_active() is True

            act = client.post(f"/api/profiles/{no_cat_id}/activate")
            assert act.status_code == 200
            assert app.state.watchdog.is_tx_active() is False
            assert app.state.ptt_proxy.get_ptt() is False

            # Wait for brief lockout cooldown to clear
            time.sleep(0.1)

            # CAT commands must return Hamlib RIG_ENAVAIL (RPRT -11) without disconnecting!
            assert tcp.cmd_lines("f", 1) == ["RPRT -11"]
            assert tcp.cmd_extended("+f") == ["get_freq:", "RPRT -11"]
            assert tcp.cmd_lines("F 145500000", 1) == ["RPRT -11"]
            assert tcp.cmd_lines("m", 1) == ["RPRT -11"]
            assert tcp.cmd_lines("M FM 12500", 1) == ["RPRT -11"]

            # PTT must STILL work cleanly via the active PttBackend + central PttWatchdog!
            assert tcp.cmd_extended("+t") == ["get_ptt:", "PTT: 0", "RPRT 0"]
            assert tcp.cmd_extended("+T 1") == ["set_ptt: 1", "RPRT 0"]
            assert app.state.watchdog.is_tx_active() is True
            assert app.state.ptt_proxy.get_ptt() is True
            assert tcp.cmd_extended("+T 0") == ["set_ptt: 0", "RPRT 0"]
            assert app.state.watchdog.is_tx_active() is False
        finally:
            tcp.close()
