"""QQ credentials resolved through the config facade (#45).

App ids and per-actor secrets live in ``config.json`` / ``secrets.json``.
``qq_social/credentials.json`` is only read as a legacy fallback during the
expand phase; it is never the source of truth.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ACTORS = ("aion", "connor")


def _credential_directory(directory: str | Path | None) -> Path:
    if directory is not None:
        return Path(directory)
    from config import DATA_DIR

    return Path(DATA_DIR) / "qq_social"


def load_credentials(
    directory: str | Path | None = None, *, refresh: bool = False
) -> dict[str, Any]:
    """Return ``{actor: {app_id, secret}}`` from the store, then legacy file."""
    import config

    if refresh:
        try:
            config.reload_settings()
        except Exception:
            pass

    section = config.get_integration("qq")
    app_ids = section.get("app_ids") if isinstance(section, dict) else {}
    if not isinstance(app_ids, dict):
        app_ids = {}

    credentials: dict[str, Any] = {}
    for actor in ACTORS:
        app_id = str(app_ids.get(actor) or "").strip()
        secret = str(
            config.get_secret(f"integrations.qq.app_ids.{actor}.app_secret")
            or config.get_secret("integrations.qq.app_secret")
            or ""
        ).strip()
        if app_id or secret:
            credentials[actor] = {"app_id": app_id, "secret": secret}
    if credentials:
        return credentials

    path = _credential_directory(directory) / "credentials.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def has_credentials(directory: str | Path | None = None) -> bool:
    return bool(load_credentials(directory))
