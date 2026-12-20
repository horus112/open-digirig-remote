"""Compatibility loader for the existing `console/at778/radio.py` library.

Ensures `at778.radio` can be imported cleanly without modifying or duplicating
the original repository files under `console/`.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONSOLE_DIR = _REPO_ROOT / "console"

if _CONSOLE_DIR.is_dir() and str(_CONSOLE_DIR) not in sys.path:
    sys.path.insert(0, str(_CONSOLE_DIR))

from at778 import radio as at778_radio

__all__ = ["at778_radio"]
