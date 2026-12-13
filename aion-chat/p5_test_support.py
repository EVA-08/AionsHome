"""Shared subprocess scaffolding for the P5 dependency-boundary tests.

Every optional-group test runs a fresh interpreter with a ``sys.meta_path``
finder that refuses the optional modules, then observes the child's JSON
report.  Keeping the blocker, the deterministic IO encoding and the runner in
one place means the eight P5 modules cannot drift apart (#92).

This module is test support only; no production code imports it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent

#: Decode child output deterministically regardless of the Windows console code
#: page (harnesses may preset ``PYTHONIOENCODING`` to ``utf-8:surrogateescape``).
SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}

#: Every optional group's import names, as top-level packages.  The finder
#: matches ``fullname.split(".", 1)[0]``, so ``google`` covers ``google.auth``
#: and ``numpy`` is shared by the voice and camera groups.
OPTIONAL_GROUP_MODULES = (
    # voice
    "sounddevice",
    "webrtcvad",
    "numpy",
    "edge_tts",
    # camera
    "cv2",
    # reading
    "ebooklib",
    "bs4",
    "docx",
    # music
    "pyncm",
    # finance
    "akshare",
    "chinese_calendar",
    # mcp
    "mcp",
    # google
    "google",
)

BLOCKER_PREAMBLE = """
import importlib.abc
import sys


class _BlockOptionalDependencies(importlib.abc.MetaPathFinder):
    def __init__(self, blocked):
        self._blocked = set(blocked)

    def find_spec(self, fullname, path=None, target=None):
        top_level = fullname.split(".", 1)[0]
        if top_level in self._blocked:
            raise ModuleNotFoundError(
                f"No module named {top_level!r}", name=top_level
            )
        return None


sys.meta_path.insert(0, _BlockOptionalDependencies(__BLOCKED__))
"""


def run_blocked(
    blocked: tuple[str, ...],
    body: str,
    *,
    root: Path = ROOT,
    timeout: float = 60,
) -> subprocess.CompletedProcess:
    """Run ``body`` in a child interpreter whose optional imports are refused."""
    preamble = BLOCKER_PREAMBLE.replace("__BLOCKED__", repr(list(blocked)))
    script = preamble + textwrap.dedent(body)
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=SUBPROCESS_ENV,
        timeout=timeout,
    )


def report(
    process: subprocess.CompletedProcess, *, marker: str = "REPORT "
) -> dict:
    """Parse the last JSON report line emitted by the child.

    ``marker`` is the line prefix; an empty marker accepts a bare JSON object,
    which is how the camera/MCP/reading tests print their report.
    """
    for line in reversed(process.stdout.splitlines()):
        line = line.strip()
        if marker:
            if line.startswith(marker):
                return json.loads(line[len(marker):])
        elif line.startswith("{"):
            return json.loads(line)
    raise AssertionError(
        "subprocess produced no report\n"
        f"stdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    )
