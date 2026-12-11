"""QQ credentials resolved through the config facade (#45 / #47).

App ids and per-actor secrets live in ``config.json`` / ``secrets.json``.
The legacy ``qq_social/credentials.json`` is never read at runtime; the
one-time import script is the only legacy entry point.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

ACTORS = ("aion", "connor")


def load_credentials(
    directory: str | Path | None = None, *, refresh: bool = False
) -> dict[str, Any]:
    """Return ``{actor: {app_id, secret}}`` from the config store.

    ``directory`` is retained for call-site compatibility but is not read;
    credentials only come from the store facade.
    """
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
    return credentials


def has_credentials(directory: str | Path | None = None) -> bool:
    return bool(load_credentials(directory))
