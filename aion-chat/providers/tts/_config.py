"""Read-only snapshot helpers shared by TTS adapters."""

from __future__ import annotations

from typing import Any, Mapping


def nested(snapshot: Mapping[str, Any] | None, *path: str, default: Any = None) -> Any:
    value: Any = snapshot or {}
    for key in path:
        if not isinstance(value, Mapping):
            return default
        value = value.get(key)
    return default if value is None else value


def enabled(snapshot: Mapping[str, Any] | None, *path: str) -> bool:
    return bool(nested(snapshot, *path, "enabled", default=False))
