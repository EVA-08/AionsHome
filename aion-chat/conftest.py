"""Session-wide test isolation for all data paths.

pytest imports this conftest before collecting test modules, so the environment
variable is set before any project module (notably ``config``) is imported.
Every test in this tree therefore reads and writes a session-scoped temporary
directory instead of the checked-in ``aion-chat/data/``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest


_SESSION_DATA_DIR = Path(tempfile.mkdtemp(prefix=f"aionshome-tests-{os.getpid()}-"))

# Set unconditionally: a polluted shell must not redirect tests at real data.
os.environ["AIONSHOME_DATA_DIR"] = str(_SESSION_DATA_DIR)
atexit.register(shutil.rmtree, _SESSION_DATA_DIR, ignore_errors=True)


@pytest.fixture(scope="session")
def data_dir() -> Path:
    """The session-scoped temporary data root used by every test."""
    import config

    return Path(config.DATA_DIR)
