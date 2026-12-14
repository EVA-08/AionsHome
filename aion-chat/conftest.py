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
from types import ModuleType

import pytest


_SESSION_DATA_DIR = Path(tempfile.mkdtemp(prefix=f"aionshome-tests-{os.getpid()}-"))

# Set unconditionally: a polluted shell must not redirect tests at real data.
os.environ["AIONSHOME_DATA_DIR"] = str(_SESSION_DATA_DIR)
atexit.register(shutil.rmtree, _SESSION_DATA_DIR, ignore_errors=True)

# Every data root this conftest has produced: the session root plus each
# per-test root. Modules imported before a fixture may hold a ``Path`` derived
# from any of these, so rebinding scans for values under all of them.
_TRACKED_DATA_ROOTS: set[Path] = {_SESSION_DATA_DIR.resolve()}


# Module identity -> whether the module belongs to this project. Cache both
# answers: re-resolving every stdlib/site-packages module is the cost we are
# avoiding. The object map keeps ids unique (a collected module's id could
# otherwise be reused).
_PROJECT_MODULE_CACHE: dict[int, bool] = {}
_PROJECT_MODULE_OBJECTS: dict[int, ModuleType] = {}


def _project_modules(base_dir: Path):
    """Yield already-imported production modules that live in this tree.

    Test modules are skipped: they may intentionally snapshot the previous
    path for comparison, and rebinding those snapshots would defeat the test.
    Results are cached by module identity, so the teardown hook pays only for
    modules imported since the previous scan.
    """
    base_dir = base_dir.resolve()
    live: list[ModuleType] = []
    for module in list(sys.modules.values()):
        if module is None:
            continue
        live.append(module)
        module_id = id(module)
        if module_id in _PROJECT_MODULE_CACHE:
            continue
        module_file = getattr(module, "__file__", None)
        if not module_file:
            is_project = False
        else:
            name = getattr(module, "__name__", "") or ""
            is_test = name == "conftest" or name.split(".")[-1].startswith("test_")
            if is_test:
                is_project = False
            else:
                try:
                    path = Path(module_file).resolve()
                except OSError:
                    is_project = False
                else:
                    is_project = path == base_dir or base_dir in path.parents
        _PROJECT_MODULE_CACHE[module_id] = is_project
        _PROJECT_MODULE_OBJECTS[module_id] = module

    live_ids = {id(module) for module in live}
    for stale_id in set(_PROJECT_MODULE_CACHE) - live_ids:
        _PROJECT_MODULE_CACHE.pop(stale_id, None)
        _PROJECT_MODULE_OBJECTS.pop(stale_id, None)
    return (module for module in live if _PROJECT_MODULE_CACHE[id(module)])


def _relative_under_tracked_root(path: Path) -> Path | None:
    """Return ``path`` relative to a tracked data root, or ``None``."""
    try:
        resolved = path.resolve()
    except OSError:
        return None
    for tracked in _TRACKED_DATA_ROOTS:
        try:
            return resolved.relative_to(tracked)
        except ValueError:
            continue
    return None


def _rebind_data_paths(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point config and every already-imported project module at ``root``.

    Path constants are bound at import, so monkeypatching only ``config`` would
    leave ``from config import DB_PATH`` imports stale. Rebind every project
    module attribute that still holds an old path (or the old SETTINGS dict).
    Derived paths such as ``activity.ACTIVITY_LOGS_DIR`` are also moved: any
    ``Path`` resolving under a previously tracked data root is re-anchored to
    the same relative suffix under ``root``.

    Remaining limitation: only module attributes that are ``Path`` objects are
    scanned. Paths cached inside objects (or stored as strings) are not
    rebound. A module first imported *after* a fixture's setup binds to the
    then-current (already isolated) root, but moves to a stable root only when
    a later ``isolated_data_dir`` fixture runs.
    """
    import config

    root = Path(root).resolve()
    # Seed with the root config resolved before this rebind, in case it differs
    # from conftest's session directory (for example a caller override).
    _TRACKED_DATA_ROOTS.add(Path(config.DATA_DIR).resolve())

    old_paths = {
        name: Path(getattr(config, name)) for name in config.DATA_PATH_NAMES
    }
    new_paths = config.data_paths_for(root)

    monkeypatch.setenv("AIONSHOME_DATA_DIR", str(root))
    for name, path in new_paths.items():
        monkeypatch.setattr(config, name, path)
    for name in config._DATA_DIR_NAMES:
        new_paths[name].mkdir(parents=True, exist_ok=True)

    # The fresh root has no config.json/secrets.json, so the store resolves to
    # code defaults and refreshes the one read-only view in place. No legacy
    # settings.json is created or read.
    config.reload_settings()

    replacements = {old_paths[name]: path for name, path in new_paths.items()}
    base_dir = Path(config.BASE_DIR)
    for module in _project_modules(base_dir):
        for attribute, value in list(vars(module).items()):
            if isinstance(value, Path):
                if value in replacements:
                    monkeypatch.setattr(
                        module, attribute, replacements[value], raising=False
                    )
                    continue
                suffix = _relative_under_tracked_root(value)
                if suffix is None:
                    continue
                target = root / suffix
                # Mirror import-time behaviour for derived directories such as
                # ``activity_logs``: writers may open() without mkdir().
                try:
                    if value.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
                monkeypatch.setattr(module, attribute, target, raising=False)
            elif attribute == "SETTINGS" and value is not config.SETTINGS:
                # A module imported before a rebind may still hold an older
                # view object; point it at the stable live view.
                monkeypatch.setattr(module, attribute, config.SETTINGS, raising=False)

    _TRACKED_DATA_ROOTS.add(root)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Re-point every module's ``SETTINGS`` attribute at the live view.

    The view object identity is stable, but a test may still have replaced a
    module attribute. Restoring it keeps later tests reading the same object.
    """
    yield
    import config

    current = config.SETTINGS
    for module in _project_modules(Path(config.BASE_DIR)):
        if "SETTINGS" in vars(module) and vars(module)["SETTINGS"] is not current:
            setattr(module, "SETTINGS", current)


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
    """Seed the real store through the facade for the per-test data root."""
    import config

    values = {"gemini_key": "isolation-gemini-key-1234"}
    config.apply_settings(values)
    config.reload_settings()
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


# ── Main-path smoke (#19) ────────────────────────────────────────────────────
#
# All external provider entry points used by the smoke are replaced here. When
# P3 introduces a provider registry, only these patch targets need to move.

SMOKE_TOP_LEVEL_SECRET = "SMOKE_GEMINI_SECRET_1234567890"
SMOKE_SHORT_SECRET = "zq1"
# Exactly 8 characters: first4 + last4 would reproduce the raw value, so the
# endpoint must use the fixed ``****`` mask instead (#20 boundary case).
SMOKE_EIGHT_SECRET = "8CHARSEC"
SMOKE_IMAGE_SECRET = "SMOKE_IMAGE_SECRET_1234567890"
SMOKE_ROUTE_SECRET = "SMOKE_ROUTE_SECRET_1234567890"

SMOKE_REPLY_CHUNKS = ("这是", "一次", "冒烟测试回复。")
SMOKE_TTS_BYTES = b"ID3SMOKE-MP3-BYTES"
SMOKE_IMAGE_FILENAME = "album/smoke.png"


def smoke_settings_seed() -> dict:
    """Known settings written into the isolated data root for the smoke.

    Ticket #20 (settings masking) extends the smoke assertions for these
    values; keeping the seed here means the raw secrets and the structures
    that carry them never have to be duplicated in the test.
    """
    return {
        "gemini_key": SMOKE_TOP_LEVEL_SECRET,
        # Short secret: the mask must hide it too instead of echoing it.
        "siliconflow_key": SMOKE_SHORT_SECRET,
        # Boundary length: must collapse to the fixed mask, never itself.
        "tavily_api_key": SMOKE_EIGHT_SECRET,
        "image_gen_provider": "existing",
        "image_gen_api_presets": [
            {
                "id": "smoke",
                "name": "Smoke",
                "base_url": "https://img.invalid/v1",
                "api_key": SMOKE_IMAGE_SECRET,
                "model": "smoke-image",
            }
        ],
        "image_gen_active_preset_id": "smoke",
        "custom_model_routes": [
            {
                "id": "smoke_route",
                "name": "Smoke",
                "base_url": "https://relay.invalid/v1",
                "api_key": SMOKE_ROUTE_SECRET,
                "models": [{"key": "Smoke Model", "model": "smoke-model"}],
            }
        ],
    }


@pytest.fixture
def smoke_settings(isolated_data_dir: Path) -> dict:
    """Seed known settings (including secrets) into the real store."""
    import config

    values = smoke_settings_seed()
    config.apply_settings(values)
    config.reload_settings()
    return values


class SmokeFakeProviders:
    """Deterministic fakes plus call counters for the main-path smoke."""

    def __init__(self) -> None:
        self.chat_calls = 0
        self.tts_calls = 0
        self.image_calls = 0
        self.embedding_calls = 0
        self.reply_chunks = SMOKE_REPLY_CHUNKS
        self.tts_bytes = SMOKE_TTS_BYTES
        self.image_filename = SMOKE_IMAGE_FILENAME

    @property
    def reply_text(self) -> str:
        return "".join(self.reply_chunks)


@pytest.fixture
def smoke_fake_providers(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> SmokeFakeProviders:
    """Replace every external provider with a deterministic fake.

    Centralised patch points (P3 changes only these):
      * ``services.chat_history.stream_ai``     - read-stamp chat model stream
      * ``routes.settings._request_tts_audio`` - TTS synthesis
      * ``image_gen.generate_chat_image``      - image generation
      * ``routes.memory_library.get_embedding`` - memory embeddings (the only
        write contract; the legacy /api/memories write routes are gone)
    """
    import image_gen
    from routes import memory_library as memory_library_routes
    from routes import settings as settings_routes
    from services import chat_edit_resend as chat_edit_resend_service
    from services import chat_generation as chat_generation_service
    from services import chat_history as chat_history_service
    from services import chat_send as chat_send_service

    fakes = SmokeFakeProviders()

    async def fake_stream_ai(
        messages,
        model_key,
        meta=None,
        temperature=None,
        max_tokens=None,
        cancel_event=None,
        **kwargs,
    ):
        fakes.chat_calls += 1
        for chunk in fakes.reply_chunks:
            yield chunk

    async def fake_tts(text, voice, *, seq=None):
        fakes.tts_calls += 1
        return fakes.tts_bytes

    async def fake_generate_chat_image(
        prompt,
        is_selfie=False,
        source_identity="",
        *,
        on_prepared=None,
        user_references=None,
    ):
        fakes.image_calls += 1
        return fakes.image_filename

    async def fake_get_embedding(text):
        fakes.embedding_calls += 1
        return None

    # Centralised provider patch points. ``send``, regenerate, edit-resend and
    # the read-stamp acknowledgement all generate in their services.
    monkeypatch.setattr(chat_send_service, "stream_ai", fake_stream_ai)
    monkeypatch.setattr(chat_generation_service, "stream_ai", fake_stream_ai)
    monkeypatch.setattr(chat_edit_resend_service, "stream_ai", fake_stream_ai)
    monkeypatch.setattr(chat_history_service, "stream_ai", fake_stream_ai)
    monkeypatch.setattr(settings_routes, "_request_tts_audio", fake_tts)
    monkeypatch.setattr(image_gen, "generate_chat_image", fake_generate_chat_image)
    monkeypatch.setattr(memory_library_routes, "get_embedding", fake_get_embedding)
    return fakes


@pytest.fixture
def smoke_app(isolated_data_dir: Path, smoke_settings: dict):
    """The real app at the HTTP boundary: explicit schema, no lifespan."""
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
