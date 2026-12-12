"""Compatibility shim for the pre-package module.

The implementation lives in :mod:`autonomy.state` since P4-T09 and this shim
keeps existing imports working until the old path is removed (#74).

Forwarding is lazy on purpose: importing ``autonomy.state`` initializes the
``autonomy`` package, and several package dependencies import names from this
shim. A module-level star import would therefore run before those names exist.
"""

from __future__ import annotations

import importlib
from typing import Any


def _state_module():
    return importlib.import_module("autonomy.state")


def __getattr__(name: str) -> Any:
    return getattr(_state_module(), name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_state_module())))
