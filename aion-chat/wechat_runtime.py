"""Runtime state for the WeChat bridge, kept out of ``config.json``.

The WeChat transport is not configuration: routes, bindings, pending
handshakes/images, the last send record and mode sessions change while the
service runs and must survive a configuration save without landing in
``config.json`` (spec §2, #45).

State lives in ``DATA_DIR/wechat_runtime.json`` and is written through the
same-directory temporary file + :func:`os.replace` pattern used by the config
store. The public surface intentionally mirrors a plain mutable ``dict`` so the
existing ``wechat_bridge`` / ``wechat_mode`` helpers keep their
``settings: dict`` seam.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

__all__ = ["state", "save", "reload"]

_LOCK = threading.RLock()
_STATE: dict[str, Any] | None = None
_STATE_ROOT: str | None = None


def _runtime_path() -> Path:
    from config import WECHAT_RUNTIME_PATH

    return Path(WECHAT_RUNTIME_PATH)


def _read(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def state() -> dict[str, Any]:
    """Return the live runtime dict, reloading it when the data root changes."""
    global _STATE, _STATE_ROOT
    path = _runtime_path()
    root = str(path)
    with _LOCK:
        if _STATE is None or _STATE_ROOT != root:
            _STATE = _read(path)
            _STATE_ROOT = root
        return _STATE


def reload() -> dict[str, Any]:
    """Drop the in-memory copy and re-read the file (used by tests/workers)."""
    global _STATE, _STATE_ROOT
    path = _runtime_path()
    with _LOCK:
        _STATE = _read(path)
        _STATE_ROOT = str(path)
        return _STATE


def save(*args: Any, **kwargs: Any) -> None:
    """Atomically persist the live runtime dict.

    The OpenClaw runtime calls its persistence seam as ``save_runtime(state)``.
    That one positional argument is accepted only when it *is* the live dict
    returned by :func:`state`; a stale copy would silently write a different
    snapshot. Keyword arguments are never part of this contract.
    """
    global _STATE, _STATE_ROOT
    path = _runtime_path()
    with _LOCK:
        current = state()
        if args and (len(args) != 1 or args[0] is not current):
            raise TypeError(
                "wechat_runtime.save() only accepts the live runtime state"
            )
        if kwargs:
            raise TypeError("wechat_runtime.save() accepts no keyword arguments")
        _STATE_ROOT = str(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8")
        fd, temp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=".wechat_runtime.", suffix=".tmp"
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
