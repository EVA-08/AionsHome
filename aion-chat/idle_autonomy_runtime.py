"""Runtime-only idle autonomy scheduling state.

``idle_autonomy_next_delay_minutes`` and ``idle_autonomy_last_actor`` describe
what the scheduler is doing right now; they are not user configuration and must
never be persisted into ``config.json`` (#46). They live in a small atomic JSON
file derived from ``DATA_DIR`` instead.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

import config

_WRITE_LOCK = threading.Lock()


def state_path() -> Path:
    """Resolve the runtime file from the current ``DATA_DIR``."""
    return Path(config.IDLE_AUTONOMY_STATE_PATH)


def load_state() -> dict[str, Any]:
    path = state_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(data: dict[str, Any]) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _update(**values: Any) -> None:
    with _WRITE_LOCK:
        state = load_state()
        state.update(values)
        _write_state(state)


def get_next_delay_minutes() -> int:
    try:
        return int(load_state().get("next_delay_minutes") or 0)
    except (TypeError, ValueError):
        return 0


def set_next_delay_minutes(value: int) -> None:
    _update(next_delay_minutes=max(0, int(value or 0)))


def get_last_actor() -> str:
    return str(load_state().get("last_actor") or "").strip().lower()


def set_last_actor(actor: str) -> None:
    _update(last_actor=str(actor or "").strip().lower())
