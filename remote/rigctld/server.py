"""Built-in asynchronous Hamlib `rigctld`-compatible TCP server (proxy).

Allows external Digimode applications (WSJT-X, Direwolf, FLDIGI, Winlink/VARA) to
connect via "Hamlib NET rigctl" simultaneously alongside the Web-UI without serial
or PTT port conflicts. All radio and PTT commands flow strictly through
`TransceiverService` and the central OS `PttWatchdog`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shlex
from typing import TYPE_CHECKING, Any

from remote.core.service import TxActiveError
from remote.core.watchdog import PttDeniedError
from remote.hal.backends import UnsupportedCapabilityError
from remote.hal.interfaces import HalError, MemoryModeError, RadioError, UnsupportedDuplexError

if TYPE_CHECKING:
    from remote.core.service import TransceiverService

logger = logging.getLogger(__name__)

# Standard Hamlib error codes (rig.h)
RIG_OK = 0
RIG_EINVAL = -1
RIG_ENIMPL = -4
RIG_ETIMEOUT = -5
RIG_EIO = -6
RIG_ENAVAIL = -11

# Bitmask for FM/USB/LSB/CW/AM/PKTUSB/PKTFM modes in Hamlib dump_state
_DEFAULT_MODE_MASK = 0x2F


def _split_tokens(raw_cmd: str) -> list[str]:
    try:
        return shlex.split(raw_cmd)
    except ValueError:
        return raw_cmd.split()


class RigctldServer:
    """Multi-client `asyncio` TCP server speaking the Hamlib `rigctld` protocol."""

    def __init__(
        self,
        service: TransceiverService,
        *,
        host: str = "127.0.0.1",
        port: int = 4532,
        enabled: bool = True,
    ) -> None:
        self._service = service
        self._host = host
        self._configured_port = int(port)
        self._bound_port: int = int(port)
        self._enabled = bool(enabled)

        self._server: asyncio.AbstractServer | None = None
        self._client_seq: int = 0
        self._clients: dict[str, asyncio.StreamWriter] = {}
        self._heartbeat_tasks: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._bound_port

    def connected_clients_count(self) -> int:
        return len(self._clients)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "running": self.running,
            "host": self._host,
            "port": self._bound_port,
            "connected_clients": len(self._clients),
        }

    async def start(self) -> None:
        """Start listening on configured TCP host/port (supports ephemeral port 0)."""
        if not self._enabled or self._server is not None:
            return
        server = await asyncio.start_server(
            self._handle_client,
            host=self._host,
            port=self._configured_port,
        )
        self._server = server
        sockets = server.sockets or []
        if sockets:
            sockname = sockets[0].getsockname()
            if isinstance(sockname, tuple) and len(sockname) >= 2:
                self._bound_port = int(sockname[1])
        logger.info(
            "Built-in rigctld TCP proxy listening on %s:%d",
            self._host,
            self._bound_port,
        )

    async def stop(self) -> None:
        """Stop server, close all clients, and guarantee all rigctld PTT locks are dropped."""
        server = self._server
        self._server = None
        if server is not None:
            server.close()

        async with self._lock:
            client_ids = list(self._clients.keys())
            writers = list(self._clients.values())
            hb_tasks = list(self._heartbeat_tasks.values())
            self._clients.clear()
            self._heartbeat_tasks.clear()

        for task in hb_tasks:
            task.cancel()
        for task in hb_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

        for cid in client_ids:
            with contextlib.suppress(Exception):
                self._service.watchdog.on_client_disconnect(cid)

        for writer in writers:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

        if server is not None:
            with contextlib.suppress(Exception):
                await server.wait_closed()

    async def _broadcast_status(self) -> None:
        with contextlib.suppress(Exception):
            await self._service.broadcast("rigctld.status", self.status())

    def _start_ptt_heartbeat(self, client_id: str) -> None:
        self._stop_ptt_heartbeat(client_id)
        interval_s = max(
            0.05,
            (self._service.settings.ptt_heartbeat_interval_ms / 1000.0) * 0.45,
        )

        async def _hb_loop() -> None:
            seq = 0
            try:
                while client_id in self._clients:
                    await asyncio.sleep(interval_s)
                    if client_id not in self._clients:
                        break
                    if self._service.watchdog.owner_client_id() != client_id:
                        break
                    seq += 1
                    try:
                        self._service.ptt_heartbeat(client_id, seq=seq)
                    except PttDeniedError:
                        break
            finally:
                if self._heartbeat_tasks.get(client_id) is asyncio.current_task():
                    self._heartbeat_tasks.pop(client_id, None)

        self._heartbeat_tasks[client_id] = asyncio.create_task(
            _hb_loop(),
            name=f"rigctld-ptt-hb-{client_id}",
        )

    def _stop_ptt_heartbeat(self, client_id: str) -> None:
        task = self._heartbeat_tasks.pop(client_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        if isinstance(peer, tuple) and len(peer) >= 2:
            peer_label = f"{peer[0]}:{peer[1]}"
        else:
            peer_label = "unknown"

        async with self._lock:
            self._client_seq += 1
            client_id = f"rigctld:{peer_label}"
            if client_id in self._clients:
                client_id = f"rigctld:{peer_label}#{self._client_seq}"
            self._clients[client_id] = writer

        logger.info("rigctld client connected: %s (total=%d)", client_id, len(self._clients))
        await self._broadcast_status()

        try:
            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                response, should_close = await self._process_line(client_id, line)
                if response:
                    writer.write(response.encode("utf-8"))
                    await writer.drain()
                if should_close:
                    break
        except (ConnectionResetError, BrokenPipeError, OSError):
            logger.debug("rigctld client connection reset: %s", client_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in rigctld client %s", client_id)
        finally:
            # CRITICAL SAFETY: stop heartbeat & drop PTT immediately on any disconnect!
            self._stop_ptt_heartbeat(client_id)
            async with self._lock:
                self._clients.pop(client_id, None)
            with contextlib.suppress(Exception):
                self._service.watchdog.on_client_disconnect(client_id)
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
            logger.info("rigctld client disconnected: %s (total=%d)", client_id, len(self._clients))
            await self._broadcast_status()

    # ------------------------------------------------------------------
    # Protocol parser & command dispatcher
    # ------------------------------------------------------------------

    async def _process_line(self, client_id: str, line: str) -> tuple[str, bool]:
        """Parse one `rigctld` command line (standard or `+` extended response)."""
        extended = False
        sep = "\n"
        cmd_text = line

        # Hamlib Extended Response Protocol prefix (`+` = newline sep; `;`, `,`, `|` custom sep)
        if cmd_text and cmd_text[0] in ("+", ";", ",", "|"):
            extended = True
            sep = "\n" if cmd_text[0] == "+" else cmd_text[0]
            cmd_text = cmd_text[1:].strip()

        if not cmd_text:
            return "", False

        tokens = _split_tokens(cmd_text)
        if not tokens:
            return "", False

        raw_op = tokens[0]
        args = tokens[1:]

        if raw_op in ("q", "Q", "\\quit"):
            return "", True

        canonical, ext_header_args, getter_pairs, rprt = await self._dispatch(
            client_id, raw_op, args
        )

        if extended:
            header = f"{canonical}: {ext_header_args}" if ext_header_args else f"{canonical}:"
            parts = [header]
            if rprt == RIG_OK:
                for key, val in getter_pairs:
                    parts.append(f"{key}: {val}" if key else str(val))
            parts.append(f"RPRT {rprt}")
            return sep.join(parts) + "\n", False

        # Standard (non-extended) response format
        if rprt != RIG_OK:
            return f"RPRT {rprt}\n", False
        if getter_pairs:
            return "\n".join(str(val) for _key, val in getter_pairs) + "\n", False
        return f"RPRT {RIG_OK}\n", False

    def _active_caps(self) -> Any:
        return self._service.get_active_device_profile().capabilities

    def _active_cat_driver(self) -> str:
        return self._service.get_active_device_profile().cat.driver

    def _format_dump_state(self) -> list[tuple[str, str]]:
        """Build Hamlib-compatible `\\dump_state` lines for WSJT-X / `netrigctl` handshake."""
        caps = self._active_caps()
        bands = caps.band_limits or [(136_000_000, 174_000_000), (400_000_000, 490_000_000)]

        lines: list[str] = [
            "0",  # rigctld protocol version 0 (universal netrigctl compatibility)
            "2",  # model = RIG_MODEL_NETRIGCTL
            "2",  # ITU region 2
        ]
        # RX frequency ranges
        for lo, hi in bands:
            lines.append(f"{float(lo):.6f} {float(hi):.6f} 0x{_DEFAULT_MODE_MASK:x} -1 -1 0x3 0x1")
        lines.append("0 0 0 0 0 0 0")
        # TX frequency ranges
        for lo, hi in bands:
            lines.append(
                f"{float(lo):.6f} {float(hi):.6f} 0x{_DEFAULT_MODE_MASK:x} 5000 25000 0x3 0x1"
            )
        lines.append("0 0 0 0 0 0 0")
        # Tuning steps
        lines.append(f"0x{_DEFAULT_MODE_MASK:x} 10")
        lines.append("0 0")
        # Filters
        lines.append(f"0x{_DEFAULT_MODE_MASK:x} 12500")
        lines.append(f"0x{_DEFAULT_MODE_MASK:x} 25000")
        lines.append("0 0")
        # RIT, XIT, IFSHIFT, announces, preamp, attenuator
        lines.extend(["0", "0", "0", "0", "0", "0"])
        # get_func, set_func, get_level (STRENGTH), set_level, get_parm, set_parm
        lines.extend(["0x0", "0x0", "0x40000000", "0x0", "0x0", "0x0"])
        return [("", line) for line in lines]

    def _format_dump_caps(self) -> list[tuple[str, str]]:
        profile = self._service.get_active_device_profile()
        caps = profile.capabilities
        return [
            ("Caps dump for model", "2"),
            ("Model name", profile.name),
            ("Mfg name", "RT95-Universal-DigiRig"),
            ("CAT driver", profile.cat.driver),
            ("PTT driver", profile.ptt.driver),
            ("Can set Frequency", "Y" if caps.vfo_tune else "N"),
            ("Can get Frequency", "Y" if caps.vfo_tune else "N"),
            ("Can set PTT", "Y"),
            ("Can get PTT", "Y"),
            ("Can set Power", "Y" if caps.power_control else "N"),
            ("Can set CTCSS", "Y" if caps.ctcss else "N"),
        ]

    async def _dispatch(
        self,
        client_id: str,
        raw_op: str,
        args: list[str],
    ) -> tuple[str, str, list[tuple[str, str]], int]:
        """Execute one parsed command against `TransceiverService` and return Hamlib tuples."""
        op = raw_op.lstrip("\\") if raw_op.startswith("\\") else raw_op
        arg_str = " ".join(args)

        try:
            # --- Handshake & Metadata ---
            if op == "dump_state":
                return "dump_state", "", self._format_dump_state(), RIG_OK

            if op == "dump_caps":
                return "dump_caps", "", self._format_dump_caps(), RIG_OK

            if op == "chk_vfo":
                return "chk_vfo", "", [("CHKVFO", "0")], RIG_OK

            if op in ("1", "get_powerstat"):
                return "get_powerstat", "", [("Power Status", "1")], RIG_OK

            # --- PTT (always routed strictly through central PttWatchdog, even with CAT=none!) ---
            if op in ("t", "get_ptt"):
                ptt_val = "1" if self._service.watchdog.is_tx_active() else "0"
                return "get_ptt", "", [("PTT", ptt_val)], RIG_OK

            if op in ("T", "set_ptt"):
                if not args:
                    return "set_ptt", "", [], RIG_EINVAL
                try:
                    req_ptt = int(args[0])
                except ValueError:
                    return "set_ptt", arg_str, [], RIG_EINVAL
                if req_ptt not in (0, 1, 2, 3):
                    return "set_ptt", arg_str, [], RIG_EINVAL

                if req_ptt != 0:
                    # Idempotent acquire if this client already owns PTT
                    if self._service.watchdog.owner_client_id() == client_id:
                        self._service.ptt_heartbeat(client_id)
                        self._start_ptt_heartbeat(client_id)
                        return "set_ptt", arg_str, [], RIG_OK
                    self._service.ptt_acquire(client_id)
                    self._start_ptt_heartbeat(client_id)
                    return "set_ptt", arg_str, [], RIG_OK

                # Release PTT (T 0)
                self._stop_ptt_heartbeat(client_id)
                owner = self._service.watchdog.owner_client_id()
                if owner is None:
                    return "set_ptt", arg_str, [], RIG_OK
                self._service.ptt_release(client_id)
                return "set_ptt", arg_str, [], RIG_OK

            # --- Frequency ---
            if op in ("f", "get_freq"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "get_freq", "", [], RIG_ENAVAIL
                radio = self._service.state.as_dict()
                freq = radio.get("frequency_hz")
                if freq is None:
                    radio = await self._service.refresh_snapshot(broadcast_delta=False)
                    freq = radio.get("frequency_hz")
                if freq is None:
                    return "get_freq", "", [], RIG_ENAVAIL
                return "get_freq", "", [("Frequency", str(int(freq)))], RIG_OK

            if op in ("F", "set_freq"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "set_freq", arg_str, [], RIG_ENAVAIL
                if not args:
                    return "set_freq", "", [], RIG_EINVAL
                try:
                    hz = round(float(args[0]))
                except ValueError:
                    return "set_freq", arg_str, [], RIG_EINVAL
                await self._service.set_frequency(hz)
                return "set_freq", arg_str, [], RIG_OK

            # --- Mode & Passband ---
            if op in ("m", "get_mode"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "get_mode", "", [], RIG_ENAVAIL
                mode_name, pb_hz = self._service.get_current_mode_and_passband()
                return (
                    "get_mode",
                    "",
                    [("Mode", mode_name), ("Passband", str(int(pb_hz)))],
                    RIG_OK,
                )

            if op in ("M", "set_mode"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "set_mode", arg_str, [], RIG_ENAVAIL
                if not args:
                    return "set_mode", "", [], RIG_EINVAL
                mode_name = args[0].upper()
                pb_hz = 0
                if len(args) >= 2:
                    try:
                        pb_hz = int(float(args[1]))
                    except ValueError:
                        return "set_mode", arg_str, [], RIG_EINVAL
                await self._service.set_mode(mode_name, pb_hz)
                return "set_mode", arg_str, [], RIG_OK

            # --- VFO & Split ---
            if op in ("v", "get_vfo"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "get_vfo", "", [], RIG_ENAVAIL
                slot = self._service.state.as_dict().get("slot", "A")
                vfo_name = "VFOB" if slot == "B" else "VFOA"
                return "get_vfo", "", [("VFO", vfo_name)], RIG_OK

            if op in ("V", "set_vfo"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "set_vfo", arg_str, [], RIG_ENAVAIL
                if not args:
                    return "set_vfo", "", [], RIG_EINVAL
                vfo_arg = args[0].upper()
                if vfo_arg in ("VFOA", "A", "MAIN"):
                    await self._service.select_slot("A")
                    return "set_vfo", arg_str, [], RIG_OK
                if vfo_arg in ("VFOB", "B", "SUB"):
                    await self._service.select_slot("B")
                    return "set_vfo", arg_str, [], RIG_OK
                return "set_vfo", arg_str, [], RIG_EINVAL

            if op in ("s", "get_split_vfo"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "get_split_vfo", "", [], RIG_ENAVAIL
                radio = self._service.state.as_dict()
                offset_hz = int(radio.get("offset_hz") or 0)
                split_flag = "1" if offset_hz > 0 else "0"
                slot = radio.get("slot", "A")
                tx_vfo = "VFOB" if slot == "B" else "VFOA"
                return (
                    "get_split_vfo",
                    "",
                    [("Split", split_flag), ("TX VFO", tx_vfo)],
                    RIG_OK,
                )

            if op in ("S", "set_split_vfo"):
                if not self._active_caps().vfo_tune or self._active_cat_driver() == "none":
                    return "set_split_vfo", arg_str, [], RIG_ENAVAIL
                if not args:
                    return "set_split_vfo", "", [], RIG_EINVAL
                try:
                    split_on = int(args[0]) != 0
                except ValueError:
                    return "set_split_vfo", arg_str, [], RIG_EINVAL
                if not split_on:
                    await self._service.set_offset(0, "simplex")
                    return "set_split_vfo", arg_str, [], RIG_OK
                return "set_split_vfo", arg_str, [], RIG_ENAVAIL

            # --- S-Meter / Level ---
            if op in ("l", "get_level"):
                if not args:
                    return "get_level", "", [], RIG_EINVAL
                lvl_name = args[0].upper()
                if lvl_name == "STRENGTH":
                    strength = self._service.get_s_meter_db()
                    return "get_level", lvl_name, [("", f"{round(strength)}")], RIG_OK
                if lvl_name == "SQL":
                    sql = int(self._service.state.as_dict().get("squelch") or 0)
                    return "get_level", lvl_name, [("", f"{sql / 9.0:.2f}")], RIG_OK
                if lvl_name == "AF":
                    vol = int(self._service.state.as_dict().get("volume") or 18)
                    return "get_level", lvl_name, [("", f"{vol / 36.0:.2f}")], RIG_OK
                return "get_level", lvl_name, [], RIG_ENAVAIL

            return op, arg_str, [], RIG_ENIMPL

        except UnsupportedCapabilityError:
            return op, arg_str, [], RIG_ENAVAIL
        except (PttDeniedError, TxActiveError, MemoryModeError, UnsupportedDuplexError, ValueError):
            return op, arg_str, [], RIG_EINVAL
        except (RadioError, HalError, OSError):
            return op, arg_str, [], RIG_EIO
