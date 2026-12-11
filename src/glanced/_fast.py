"""Optional native Rust acceleration (PyO3 `_fast_native.so`) for Glance.

Loaded directly from beside this module when built locally (see README.md).
Falls back transparently to the pure-Python/NumPy implementations whenever the
extension is not present or ``GLANCE_DISABLE_NATIVE=1`` is set.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
from pathlib import Path
from typing import Any


def _load_native() -> Any:
    if os.environ.get("GLANCE_DISABLE_NATIVE"):
        return None
    so_path = Path(__file__).resolve().parent / "_fast_native.so"
    if not so_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_loader(
            "_fast_native",
            importlib.machinery.ExtensionFileLoader("_fast_native", str(so_path)),
        )
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


_NATIVE = _load_native()


def native() -> Any:
    """Return the loaded native module, or None when disabled/unavailable."""
    if _NATIVE is None or os.environ.get("GLANCE_DISABLE_NATIVE"):
        return None
    return _NATIVE
