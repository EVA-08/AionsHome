"""Neutral Codex CLI discovery shared by provider adapters.

The providers layer must never import the business layer, but the Flow AI
adapter still needs the same Codex script and home resolution as the chat
runtime.  This module owns that discovery so adapters can find the CLI without
reaching back into the business chat runtime / ``ai_runtime``.

Discovery is import-safe: importing this module only imports the standard
library.  ``find_codex_script`` performs the project-local and ``npm root -g``
lookups when it is called, never at import time.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

__all__ = ["codex_home", "codex_paths", "find_codex_script"]

#: The ``aion-chat`` directory; its parent is the repository root that holds
#: the optional project-local ``Connor-Codex`` install.
_PACKAGE_DIR = Path(__file__).resolve().parent.parent


def find_codex_script(source_dir: Path | str | None = None) -> str | None:
    """Locate the Codex CLI script (project-local install first, then npm global).

    ``source_dir`` follows the historical ``ai_runtime.find_codex_script``
    contract: it is a directory whose parent holds ``Connor-Codex``.  It
    defaults to the ``aion-chat`` directory, so the default lookup is the
    repository-local install at ``<repo>/Connor-Codex/...``.
    """
    source = Path(source_dir) if source_dir is not None else _PACKAGE_DIR
    local = (
        source.parent
        / "Connor-Codex"
        / "node_modules"
        / "@openai"
        / "codex"
        / "bin"
        / "codex.js"
    )
    if local.exists():
        return str(local)
    try:
        npm_root = subprocess.check_output(
            ["npm", "root", "-g"],
            encoding="utf-8",
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        script = Path(npm_root) / "@openai" / "codex" / "bin" / "codex.js"
        if script.exists():
            return str(script)
    except Exception:
        pass
    return None


def codex_home() -> str:
    """Return the Codex home directory (``CODEX_HOME`` or ``~/.codex``)."""
    return os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")


def codex_paths() -> tuple[str, str | None]:
    """Return ``(codex_home, codex_script)``, discovering the script now."""
    return codex_home(), find_codex_script()
