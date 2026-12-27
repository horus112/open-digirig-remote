"""Host hardware discovery (`GET /api/hardware/probe`) for serial ports, audio, and drivers."""

from __future__ import annotations

import importlib.util
import logging
import platform
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _module_available(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def probe_serial_ports() -> list[dict[str, Any]]:
    """Enumerate available serial ports, preferring persistent `/dev/serial/by-id/*` on Linux."""
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 1. Linux persistent by-id symlinks (survive USB re-enumeration on Raspberry Pi)
    by_id_dir = Path("/dev/serial/by-id")
    if by_id_dir.is_dir():
        for entry in sorted(by_id_dir.iterdir()):
            try:
                resolved = str(entry.resolve())
            except OSError:
                resolved = ""
            path_str = str(entry)
            seen.add(path_str)
            if resolved:
                seen.add(resolved)
            results.append(
                {
                    "device": path_str,
                    "resolved_device": resolved or path_str,
                    "description": entry.name,
                    "hwid": "by-id",
                    "persistent": True,
                }
            )

    # 2. Cross-platform pyserial enumeration (COM* on Windows, /dev/ttyUSB* on Linux)
    try:
        from serial.tools import list_ports  # type: ignore[import-untyped]

        for port in sorted(list_ports.comports(), key=lambda p: p.device):
            if port.device in seen:
                continue
            seen.add(port.device)
            results.append(
                {
                    "device": port.device,
                    "resolved_device": port.device,
                    "description": port.description or port.device,
                    "hwid": port.hwid or "",
                    "persistent": False,
                }
            )
    except Exception:
        logger.debug("Serial port enumeration failed", exc_info=True)

    return results


def probe_audio_devices() -> dict[str, Any]:
    """Enumerate available host audio input and output devices with stable name IDs."""
    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []
    available = False
    error: str | None = None

    try:
        import sounddevice as sd  # type: ignore[import-not-found]

        available = True
        hostapis = sd.query_hostapis()
        for idx, dev in enumerate(sd.query_devices()):
            name = str(dev.get("name", f"Device {idx}")).strip()
            api_idx = int(dev.get("hostapi", 0))
            api_name = (
                str(hostapis[api_idx].get("name", ""))
                if 0 <= api_idx < len(hostapis)
                else ""
            )
            max_in = int(dev.get("max_input_channels", 0))
            max_out = int(dev.get("max_output_channels", 0))
            sr = float(dev.get("default_samplerate", 48000.0))
            entry = {
                "index": idx,
                "id": name,  # Stable name preferred over volatile integer index
                "name": name,
                "hostapi": api_name,
                "max_input_channels": max_in,
                "max_output_channels": max_out,
                "default_samplerate": round(sr),
            }
            if max_in > 0:
                inputs.append(entry)
            if max_out > 0:
                outputs.append(entry)
    except Exception as exc:  # noqa: BLE001
        error = str(exc)

    return {
        "available": available,
        "error": error,
        "inputs": inputs,
        "outputs": outputs,
    }


def probe_drivers() -> dict[str, list[dict[str, Any]]]:
    """Report supported CAT, PTT, and COS drivers with local runtime availability."""
    has_serial = _module_available("serial")
    has_gpiod = _module_available("gpiod")
    has_hid = _module_available("hid")
    is_linux = platform.system().lower() == "linux"
    has_gpio_chip = is_linux and Path("/dev/gpiochip0").exists()
    rpi_gpio_ready = has_gpiod and has_gpio_chip
    if not is_linux:
        rpi_gpio_reason: str | None = "Nur auf Linux/Raspberry Pi mit gpiod verfügbar"
    elif not has_gpiod:
        rpi_gpio_reason = "gpiod nicht installiert (pip install .[pi])"
    elif not has_gpio_chip:
        rpi_gpio_reason = "Kein GPIO-Chip (/dev/gpiochip0) vorhanden"
    else:
        rpi_gpio_reason = None

    cat_drivers = [
        {
            "id": "rt95_micbus",
            "label": "Retevis RT95 / AT-778UV (Mic-Bus)",
            "available": has_serial,
            "reason": None if has_serial else "pyserial nicht installiert",
        },
        {
            "id": "hamlib",
            "label": "Hamlib (rigctld TCP)",
            "available": True,
            "reason": None,
        },
        {
            "id": "icom_civ",
            "label": "Icom CI-V Direkt (IC-7300 / IC-705 / IC-9700)",
            "available": has_serial,
            "reason": None if has_serial else "pyserial nicht installiert",
        },
        {
            "id": "none",
            "label": "Kein CAT (Audio + PTT)",
            "available": True,
            "reason": None,
        },
    ]

    ptt_drivers = [
        {
            "id": "rpi_gpio",
            "label": "Raspberry Pi GPIO (Optokoppler)",
            "available": rpi_gpio_ready,
            "reason": rpi_gpio_reason,
        },
        {
            "id": "cat",
            "label": "CAT-PTT (über aktives CAT-Backend)",
            "available": True,
            "reason": None,
        },
        {
            "id": "serial_rts",
            "label": "USB-Serial RTS (z. B. Digirig Mobile)",
            "available": has_serial,
            "reason": None if has_serial else "pyserial nicht installiert",
        },
        {
            "id": "serial_dtr",
            "label": "USB-Serial DTR",
            "available": has_serial,
            "reason": None if has_serial else "pyserial nicht installiert",
        },
        {
            "id": "cm108_hid",
            "label": "CM108 / AIOC USB-HID GPIO",
            "available": has_hid,
            "reason": None if has_hid else "hidapi nicht installiert (pip install hidapi)",
        },
        {
            "id": "vox",
            "label": "VOX (SignaLink USB / Audio-gesteuert, keine PTT-Leitung)",
            "available": True,
            "reason": None,
        },
        {
            "id": "mock",
            "label": "Mock-PTT (Testbetrieb)",
            "available": True,
            "reason": None,
        },
    ]

    cos_drivers = [
        {"id": "cat_poll", "label": "CAT-Status (Polling)", "available": True, "reason": None},
        {
            "id": "rpi_gpio",
            "label": "Raspberry Pi GPIO Eingang",
            "available": rpi_gpio_ready,
            "reason": rpi_gpio_reason,
        },
        {
            "id": "serial_cts",
            "label": "USB-Serial CTS",
            "available": has_serial,
            "reason": None if has_serial else "pyserial nicht installiert",
        },
        {
            "id": "audio_level",
            "label": "Audio-Pegel (Software-Squelch)",
            "available": True,
            "reason": None,
        },
        {"id": "none", "label": "Kein COS", "available": True, "reason": None},
    ]

    return {
        "cat": cat_drivers,
        "ptt": ptt_drivers,
        "cos": cos_drivers,
    }


def probe_hardware() -> dict[str, Any]:
    """Return full hardware probe payload for `GET /api/hardware/probe`."""
    return {
        "platform": platform.system(),
        "serial_ports": probe_serial_ports(),
        "audio": probe_audio_devices(),
        "drivers": probe_drivers(),
    }
