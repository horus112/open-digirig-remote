"""Integration tests for FastAPI REST endpoints, WebSocket hub, and PTT failsafes."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from remote.config import Settings
from remote.core.tls import ensure_self_signed_cert, format_startup_urls
from remote.hal.radio_mock import RadioMock
from remote.main import create_app, resolve_tls_config


def _make_test_app(
    tmp_path: Path,
    *,
    auth_token: str | None = None,
    heartbeat_interval_ms: int = 100,
    heartbeat_timeout_ms: int = 300,
    max_duration_s: int = 5,
    lockout_cooldown_s: float = 0.15,
):
    settings = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        gpio_pulse_ms=60,
        ptt_heartbeat_interval_ms=heartbeat_interval_ms,
        ptt_heartbeat_timeout_ms=heartbeat_timeout_ms,
        ptt_max_duration_s=max_duration_s,
        ptt_lockout_cooldown_s=lockout_cooldown_s,
        auth_token=auth_token,
    )
    return create_app(
        settings,
        enable_poller=False,
        install_signals=False,
        watchdog_check_interval_s=0.015,
    )


def _recv_until_type(ws: Any, expected_type: str, max_messages: int = 10) -> dict[str, Any]:
    for _ in range(max_messages):
        msg = ws.receive_json()
        if msg.get("type") == expected_type:
            return msg
    raise AssertionError(f"did not receive message of type {expected_type!r}")


# ---------------------------------------------------------------------------
# REST API Tests
# ---------------------------------------------------------------------------


def test_rest_health_config_state_and_channel_tune_lifecycle(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        r_health = client.get("/api/v1/health")
        assert r_health.status_code == 200
        health = r_health.json()
        assert health["ok"] is True
        assert health["hardware_mode"] == "mock"
        assert health["gpio"]["ptt_active"] is False

        r_cfg = client.get("/api/v1/config")
        assert r_cfg.status_code == 200
        cfg = r_cfg.json()
        assert cfg["mock_hardware"] is True
        assert cfg["supported_duplex"] == ["simplex", "-"]
        assert 885 in cfg["ctcss_tones_tenths"]

        # Create channel
        r_create = client.post(
            "/api/v1/channels",
            json={
                "name": "DB0XYZ 70cm",
                "group": "Relais",
                "rx_hz": 438_825_000,
                "offset_hz": 7_600_000,
                "duplex": "-",
                "bandwidth_hz": 12500,
                "power": "high",
                "tx_tone_mode": "ctcss",
                "tx_ctcss_tenths": 1230,
                "rx_tone_mode": "dcs",
                "rx_dcs_code": 23,
                "rx_dcs_invert": True,
                "favorite": True,
            },
        )
        assert r_create.status_code == 201
        ch = r_create.json()
        ch_id = ch["id"]

        # Tune channel atomically onto mock radio VFO
        r_tune = client.post(f"/api/v1/channels/{ch_id}/tune")
        assert r_tune.status_code == 200
        radio = r_tune.json()["radio"]
        assert radio["frequency_hz"] == 438_825_000
        assert radio["offset_hz"] == 7_600_000
        assert radio["duplex"] == "-"
        assert radio["power"] == "high"
        assert radio["tx_tone"]["mode"] == "ctcss"
        assert radio["tx_tone"]["ctcss_tenths"] == 1230
        assert radio["rx_tone"]["mode"] == "dcs"
        assert radio["rx_tone"]["dcs_code"] == 23
        assert radio["rx_tone"]["dcs_invert"] is True

        # State reflects active_channel_id
        r_state = client.get("/api/v1/state")
        assert r_state.status_code == 200
        assert r_state.json()["active_channel_id"] == ch_id

        # Export JSON & CSV
        r_exp_json = client.get("/api/v1/channels/export?format=json")
        assert r_exp_json.status_code == 200
        assert len(r_exp_json.json()["channels"]) == 1

        r_exp_csv = client.get("/api/v1/channels/export?format=csv")
        assert r_exp_csv.status_code == 200
        assert "DB0XYZ 70cm" in r_exp_csv.text

        # Update and Delete
        r_upd = client.put(f"/api/v1/channels/{ch_id}", json={"power": "low"})
        assert r_upd.status_code == 200
        assert r_upd.json()["power"] == "low"

        r_del = client.delete(f"/api/v1/channels/{ch_id}")
        assert r_del.status_code == 204
        assert client.get(f"/api/v1/channels/{ch_id}").status_code == 404


def test_auth_token_protects_rest_and_websocket(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path, auth_token="super-secret-73")
    with TestClient(app) as client:
        # Health stays reachable for liveness probes
        assert client.get("/api/v1/health").status_code == 200

        # Protected REST rejected without token
        assert client.get("/api/v1/state").status_code == 401
        assert client.get("/api/v1/state", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/api/v1/state", headers={"Authorization": "Bearer super-secret-73"}).status_code == 200
        assert client.get("/api/v1/config", headers={"X-Auth-Token": "super-secret-73"}).status_code == 200

        # WebSocket rejected without valid token
        with pytest.raises(Exception), client.websocket_connect("/ws/control"):  # noqa: B017
            pass

        # WebSocket accepted with query token
        with client.websocket_connect("/ws/control?token=super-secret-73") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "state.full"
            assert msg["payload"]["client_id"].startswith("c-")


# ---------------------------------------------------------------------------
# WebSocket Control, Interlocks & Watchdog Integration Tests
# ---------------------------------------------------------------------------


def test_ws_radio_controls_gpio_pulse_and_memory_guard(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client, client.websocket_connect("/ws/control") as ws:
        initial = ws.receive_json()
        assert initial["type"] == "state.full"
        assert initial["payload"]["radio"]["frequency_hz"] == 145_500_000

        # Ping/Pong
        ws.send_json({"type": "ping", "payload": {"ts": 12345}, "req_id": "p1"})
        pong = _recv_until_type(ws, "pong")
        assert pong["req_id"] == "p1"
        assert pong["payload"]["ts"] == 12345

        # Set frequency & offset
        ws.send_json({"type": "radio.set_freq", "payload": {"hz": 145_750_000}, "req_id": "f1"})
        ack = _recv_until_type(ws, "cmd.ack")
        assert ack["req_id"] == "f1"
        assert ack["payload"]["radio"]["frequency_hz"] == 145_750_000

        # Unsupported '+' duplex rejected with clear error code
        ws.send_json(
            {"type": "radio.set_offset", "payload": {"hz": 600_000, "duplex": "+"}, "req_id": "o1"}
        )
        err = _recv_until_type(ws, "cmd.error")
        assert err["req_id"] == "o1"
        assert err["payload"]["code"] == "UNSUPPORTED_DUPLEX"

        # GPIO UP pulse nudges mock VFO by +12.5 kHz
        ws.send_json({"type": "gpio.pulse", "payload": {"button": "up"}, "req_id": "u1"})
        ack_up = _recv_until_type(ws, "cmd.ack")
        assert ack_up["req_id"] == "u1"
        assert ack_up["payload"]["radio"]["frequency_hz"] == 145_762_500

        # Switch mock radio to memory mode -> frequency write must return MEMORY_MODE
        mock_radio = app.state.hardware.radio
        assert isinstance(mock_radio, RadioMock)
        mock_radio.set_mock_vfo_mode(False, channel=12)
        ws.send_json({"type": "radio.set_freq", "payload": {"hz": 145_500_000}, "req_id": "m1"})
        err_mem = _recv_until_type(ws, "cmd.error")
        assert err_mem["req_id"] == "m1"
        assert err_mem["payload"]["code"] == "MEMORY_MODE"


def test_ws_ptt_multi_client_interlocks_and_emergency_stop(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/control") as ws1,
        client.websocket_connect("/ws/control") as ws2,
    ):
        ws1.receive_json()  # state.full
        ws2.receive_json()  # state.full

        # Client 1 acquires PTT
        ws1.send_json({"type": "ptt.acquire", "req_id": "ptt1"})
        ack1 = _recv_until_type(ws1, "cmd.ack")
        assert ack1["payload"]["ptt"]["active"] is True
        assert app.state.hardware.gpio.get_ptt() is True

        # While TX active, radio tuning and UP/DOWN pulse are blocked
        ws1.send_json({"type": "radio.set_freq", "payload": {"hz": 145_600_000}, "req_id": "blk1"})
        err_blk = _recv_until_type(ws1, "cmd.error")
        assert err_blk["payload"]["code"] == "TX_ACTIVE"

        ws1.send_json({"type": "gpio.pulse", "payload": {"button": "up"}, "req_id": "blk2"})
        err_blk2 = _recv_until_type(ws1, "cmd.error")
        assert err_blk2["payload"]["code"] == "TX_ACTIVE"

        # Client 2 cannot acquire PTT
        ws2.send_json({"type": "ptt.acquire", "req_id": "ptt2"})
        err_busy = _recv_until_type(ws2, "cmd.error")
        assert err_busy["req_id"] == "ptt2"
        assert err_busy["payload"]["code"] == "TX_BUSY"

        # Client 2 triggers emergency_stop -> drops GPIO 17 LOW immediately
        ws2.send_json({"type": "ptt.emergency_stop", "req_id": "emg1"})
        ack_emg = _recv_until_type(ws2, "cmd.ack")
        assert ack_emg["payload"]["ptt"]["active"] is False
        assert app.state.hardware.gpio.get_ptt() is False


def test_ws_disconnect_immediately_drops_ptt(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/control") as ws:
            ws.receive_json()  # state.full
            ws.send_json({"type": "ptt.acquire", "req_id": "a1"})
            ack = _recv_until_type(ws, "cmd.ack")
            assert ack["payload"]["ptt"]["active"] is True
            assert app.state.hardware.gpio.get_ptt() is True
            # Abrupt context exit closes WebSocket without ptt.release

        # Wait briefly for server finally block to run
        deadline = time.monotonic() + 1.0
        while app.state.hardware.gpio.get_ptt() and time.monotonic() < deadline:
            time.sleep(0.01)

        assert app.state.hardware.gpio.get_ptt() is False
        assert app.state.watchdog.is_tx_active() is False


def test_ws_missing_heartbeat_triggers_watchdog_forced_off(tmp_path: Path) -> None:
    app = _make_test_app(
        tmp_path,
        heartbeat_interval_ms=100,
        heartbeat_timeout_ms=300,
        max_duration_s=5,
    )
    with TestClient(app) as client, client.websocket_connect("/ws/control") as ws:
        ws.receive_json()  # state.full
        ws.send_json({"type": "ptt.acquire", "req_id": "hb1"})
        ack = _recv_until_type(ws, "cmd.ack")
        assert ack["payload"]["ptt"]["active"] is True
        assert app.state.hardware.gpio.get_ptt() is True

        # Do NOT send heartbeats -> watchdog OS thread drops PTT and pushes ptt.forced_off
        forced_msg = _recv_until_type(ws, "ptt.forced_off", max_messages=10)
        assert forced_msg["payload"]["reason"] == "heartbeat_timeout"
        assert app.state.hardware.gpio.get_ptt() is False


def test_web_ui_static_assets_and_mock_cos_endpoint(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        r_index = client.get("/")
        assert r_index.status_code == 200
        assert "RT95 / AT-778UV" in r_index.text
        assert "./js/app.js" in r_index.text

        for asset in (
            "/css/styles.css",
            "/js/app.js",
            "/js/calibration.js",
            "/js/ws-client.js",
            "/js/webrtc-client.js",
            "/js/meter.js",
            "/js/channels.js",
        ):
            resp = client.get(asset)
            assert resp.status_code == 200, f"expected 200 for {asset}"

        # Mock COS helper toggles carrier state in mock mode
        r_cos = client.post("/api/v1/mock/cos", json={"active": True})
        assert r_cos.status_code == 200
        assert r_cos.json()["mock_cos"] is True
        assert client.get("/api/v1/state").json()["radio"]["cos_a"] is True

        r_cos_off = client.post("/api/v1/mock/cos", json={"active": False})
        assert r_cos_off.status_code == 200
        assert client.get("/api/v1/state").json()["radio"]["cos_a"] is False


def test_https_self_signed_cert_generation_caching_and_config(tmp_path: Path) -> None:
    from cryptography import x509

    # 1. Partial SSL cert/key settings rejected
    with pytest.raises(ValueError, match="ssl_certfile"):
        Settings(ssl_certfile=tmp_path / "only.crt")

    # 2. Self-signed cert generation includes localhost, 127.0.0.1, and custom LAN IP SAN
    cert_dir = tmp_path / "certs"
    cert_path, key_path = ensure_self_signed_cert(cert_dir, extra_ips=["192.168.99.42"])
    assert cert_path.exists()
    assert key_path.exists()

    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns_names = set(san.get_values_for_type(x509.DNSName))
    ip_addrs = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    assert "localhost" in dns_names
    assert "127.0.0.1" in ip_addrs
    assert "192.168.99.42" in ip_addrs

    # 3. Second call reuses cached certificate (same serial number)
    cert_path2, key_path2 = ensure_self_signed_cert(cert_dir, extra_ips=["192.168.99.42"])
    assert cert_path2 == cert_path
    assert key_path2 == key_path
    cert2 = x509.load_pem_x509_certificate(cert_path2.read_bytes())
    assert cert2.serial_number == cert.serial_number

    # 4. resolve_tls_config honors https_self_signed=True and startup URL formatting
    cfg = Settings(
        mock_hardware=True,
        database_path=tmp_path / "channels.db",
        https_self_signed=True,
    )
    resolved_cert, resolved_key = resolve_tls_config(cfg)
    assert resolved_cert is not None and Path(resolved_cert).exists()
    assert resolved_key is not None and Path(resolved_key).exists()

    urls = format_startup_urls("0.0.0.0", 8443, https=True)
    assert urls[0] == "https://localhost:8443/"
    assert all(u.startswith("https://") for u in urls)
