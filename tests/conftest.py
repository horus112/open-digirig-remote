"""Shared pytest fixtures for RT95 / AT-778UV Remote tests."""

from __future__ import annotations

import pytest

from remote.config import Settings
from remote.hal import HardwareBundle, create_hardware


@pytest.fixture
def mock_settings() -> Settings:
    """Default mock-mode settings safe for hardware-free local testing."""
    return Settings(
        mock_hardware=True,
        gpio_pulse_ms=60,
        serial_write_interval_s=0.05,
    )


@pytest.fixture
def mock_hardware(mock_settings: Settings) -> HardwareBundle:
    """Connected mock HardwareBundle with guaranteed fail-safe cleanup."""
    bundle = create_hardware(mock_settings)
    bundle.setup()
    try:
        yield bundle
    finally:
        bundle.close()
