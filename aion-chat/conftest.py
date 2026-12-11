"""Session-wide test isolation for all data paths.

pytest imports this conftest before collecting test modules, so the environment
variable is set before any project module (notably ``config``) is imported.
Every test in this tree therefore reads and writes a session-scoped temporary
directory instead of the checked-in ``aion-chat/data/``.
"""

from __future__ import annotations

import atexit
import json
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


def _project_modules(base_dir: Path):
    """Yield already-imported production modules that live in this tree.

    Test modules are skipped: they may intentionally snapshot the previous
    path for comparison, and rebinding those snapshots would defeat the test.
    """
    base_dir = base_dir.resolve()
    for module in list(sys.modules.values()):
        module_file = getattr(module, "__file__", None)
        if not module_file:
            continue
        name = getattr(module, "__name__", "") or ""
        if name == "conftest" or name.split(".")[-1].startswith("test_"):
            continue
        try:
            path = Path(module_file).resolve()
        except OSError:
            continue
        if path == base_dir or base_dir in path.parents:
            yield module


def _rebind_data_paths(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point config and every already-imported project module at ``root``.

    Path constants are bound at import, so monkeypatching only ``config`` would
    leave ``from config import DB_PATH`` imports stale. Rebind every project
    module attribute that still holds an old path (or the old SETTINGS dict).
    Module-level derived state (for example ``config.MODELS``) is not
    re-derived; use this fixture for fresh settings/DB/storage paths.
    """
    import config

    old_paths = {
        name: Path(getattr(config, name)) for name in config.DATA_PATH_NAMES
    }
    new_paths = config.data_paths_for(root)
    old_settings = config.SETTINGS

    monkeypatch.setenv("AIONSHOME_DATA_DIR", str(root))
    for name, path in new_paths.items():
        monkeypatch.setattr(config, name, path)
    for name in config._DATA_DIR_NAMES:
        new_paths[name].mkdir(parents=True, exist_ok=True)

    # Start from empty settings so per-test state never inherits real keys.
    new_paths["SETTINGS_PATH"].write_text("{}", encoding="utf-8")
    new_settings = config.load_settings()
    monkeypatch.setattr(config, "SETTINGS", new_settings)

    replacements = {old_paths[name]: path for name, path in new_paths.items()}
    base_dir = Path(config.BASE_DIR)
    for module in _project_modules(base_dir):
        for attribute, value in list(vars(module).items()):
            if isinstance(value, Path) and value in replacements:
                monkeypatch.setattr(module, attribute, replacements[value], raising=False)
            elif value is old_settings:
                monkeypatch.setattr(module, attribute, new_settings, raising=False)


@pytest.fixture(scope="session")
def data_dir() -> Path:
    """The session-scoped temporary data root used by every test."""
    import config

    return Path(config.DATA_DIR)


@pytest.fixture
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh data root for one test, with every data path rebound to it."""
    root = tmp_path / "data"
    _rebind_data_paths(root, monkeypatch)
    return root


@pytest.fixture
def seeded_settings(isolated_data_dir: Path) -> dict:
    """Write and expose an empty-ish settings seed for the per-test data root."""
    import config

    values = {"gemini_key": "isolation-gemini-key-1234"}
    config.save_settings(values)
    config.SETTINGS.clear()
    config.SETTINGS.update(values)
    return values


@pytest.fixture
def app_client(isolated_data_dir: Path):
    """A TestClient for the real app with the schema initialized in the temp DB.

    The client is *not* used as a context manager, so the application lifespan
    (cameras, schedules, QQ, background workers) does not run.
    """
    import asyncio

    import database
    from fastapi.testclient import TestClient

    asyncio.run(database.init_db())

    from main import app

    client = TestClient(app)
    try:
        yield client
    finally:
        client.close()
