"""Acceptance tests for the temporary data-directory seam (#14).

These tests must pass because ``conftest.py`` points ``AIONSHOME_DATA_DIR`` at a
session-scoped temporary directory before any project module is imported.
"""

import asyncio
import importlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

import activity  # imported before isolated_data_dir runs; derived path must move
import config
import database


LIVE_DATA_DIR = (Path(config.__file__).resolve().parent / "data").resolve()
SESSION_DATA_DIR = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
_FIRST_ISOLATED_ROOT: Path | None = None


def _file_state(path: Path):
    return (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None


def test_data_dir_comes_from_environment_and_not_live_data():
    assert Path(config.DATA_DIR).resolve() == Path(
        os.environ["AIONSHOME_DATA_DIR"]
    ).resolve()
    assert Path(config.DATA_DIR).resolve() != LIVE_DATA_DIR
    assert Path(config.LIVE_DATA_DIR).resolve() == LIVE_DATA_DIR


@pytest.mark.parametrize(
    ("attribute", "relative"),
    [
        ("DB_PATH", "chat.db"),
        ("SETTINGS_PATH", "settings.json"),
        ("CONFIG_PATH", "config.json"),
        ("SECRETS_PATH", "secrets.json"),
        ("XHS_LITE_RUNTIME_PATH", "xhs_lite_runtime.json"),
        ("WORLDBOOK_PATH", "worldbook.json"),
        ("UPLOADS_DIR", "uploads"),
        ("ALBUM_DIR", "album"),
        ("ALBUM_IMAGES_DIR", "album/images"),
        ("CHATS_DIR", "chats"),
        ("INDEX_PATH", "chats/_index.json"),
        ("TTS_CACHE_DIR", "tts_cache"),
        ("IMAGE_ANCHORS_DIR", "image_anchors"),
        ("IMAGE_STUDIO_DIR", "image_studio"),
        ("SCREENSHOTS_DIR", "screenshots"),
        ("SONGS_DIR", "songs"),
        ("MONITOR_LOGS_DIR", "monitor_logs"),
        ("EXPRESSIVE_VOICE_DIR", "voice_keepsakes"),
        ("THEATER_TTS_CACHE_DIR", "theater_tts_cache"),
        ("DIARY_TTS_CACHE_DIR", "diary_tts_cache"),
        ("ANTIGRAVITY_MODELS_PATH", "antigravity_models.json"),
        ("DEFAULT_ROUTINE_PATH", "default_routine.json"),
        ("CHAT_STATUS_PATH", "chat_status.json"),
        ("CAM_CONFIG_PATH", "cam_config.json"),
        ("DIGEST_ANCHOR_PATH", "digest_anchor.json"),
    ],
)
def test_every_derived_path_lives_under_the_data_dir(attribute, relative):
    data_dir = Path(config.DATA_DIR).resolve()
    derived = Path(getattr(config, attribute)).resolve()

    assert derived == (data_dir / relative).resolve()
    assert data_dir == derived or data_dir in derived.parents


def test_test_database_directory_keeps_the_isolation_prefix():
    assert "aionshome-tests-" in str(config.DB_PATH.parent).lower()


def test_settings_write_lands_only_in_the_temp_data_dir(isolated_data_dir):
    live_config = LIVE_DATA_DIR / "config.json"
    live_secrets = LIVE_DATA_DIR / "secrets.json"
    before = (_file_state(live_config), _file_state(live_secrets))

    config.apply_settings({"gemini_key": "isolation-probe", "temperature": 0.4})

    root = Path(config.DATA_DIR).resolve()
    secrets_raw = json.loads(
        (root / "secrets.json").read_text(encoding="utf-8")
    )
    config_raw = json.loads((root / "config.json").read_text(encoding="utf-8"))
    assert secrets_raw["secrets"]["gemini_key"] == "isolation-probe"
    assert config_raw["core"]["temperature"] == 0.4
    # Runtime never creates the legacy file.
    assert not (root / "settings.json").exists()
    assert (_file_state(live_config), _file_state(live_secrets)) == before


def test_database_init_creates_only_the_temp_database():
    live_db = LIVE_DATA_DIR / "chat.db"
    before = _file_state(live_db)

    asyncio.run(database.init_db())

    assert Path(database.DB_PATH).resolve() == Path(config.DB_PATH).resolve()
    assert Path(config.DB_PATH).is_file()
    with sqlite3.connect(config.DB_PATH) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"conversations", "messages"} <= tables
    assert _file_state(live_db) == before


def test_upload_probe_lands_only_in_the_temp_data_dir():
    live_uploads = LIVE_DATA_DIR / "uploads"
    before = sorted(path.name for path in live_uploads.iterdir()) if live_uploads.exists() else []

    probe = Path(config.UPLOADS_DIR) / "isolation-probe.txt"
    probe.write_text("probe", encoding="utf-8")

    assert probe.resolve().is_relative_to(Path(config.DATA_DIR).resolve())
    after = sorted(path.name for path in live_uploads.iterdir()) if live_uploads.exists() else []
    assert after == before


def test_isolated_data_dir_fixture_rebinds_all_data_paths(isolated_data_dir):
    root = Path(isolated_data_dir).resolve()

    assert root != SESSION_DATA_DIR
    assert Path(config.DATA_DIR).resolve() == root
    assert Path(os.environ["AIONSHOME_DATA_DIR"]).resolve() == root
    for name in config.DATA_PATH_NAMES:
        assert Path(getattr(config, name)).resolve().is_relative_to(root)

    config.apply_settings({"gemini_key": "per-test"})
    assert (root / "secrets.json").is_file()
    assert not (root / "settings.json").exists()

    assert Path(database.DB_PATH).resolve() == root / "chat.db"
    asyncio.run(database.init_db())
    assert (root / "chat.db").is_file()


@pytest.mark.parametrize(
    ("module_name", "attribute"),
    [
        ("antigravity_cli", "CHAT_WORKSPACE"),
        ("home_assistant_events", "EVENT_CONFIG_PATH"),
        ("home_assistant_events", "EVENT_LOG_PATH"),
        ("mcp_servers.home_assistant_server", "ALIASES_PATH"),
        ("routes.homecoming", "RETURN_QUARANTINE_ROOT"),
        ("qq_social.worker", "DIRECTORY"),
        ("qq_social.media", "DIRECTORY"),
        ("qq_social_process", "DIRECTORY"),
        ("intimacy_skill", "_STATE_PATH"),
    ],
)
def test_module_level_data_paths_follow_the_temp_root(module_name, attribute):
    module = importlib.import_module(module_name)
    path = Path(getattr(module, attribute)).resolve()

    assert path.is_relative_to(Path(config.DATA_DIR).resolve())
    assert not path.is_relative_to(LIVE_DATA_DIR)


def test_qq_media_attachment_lookup_uses_the_temp_root():
    from chat_runtime import _resolve_attachment_path

    path = _resolve_attachment_path("/qq-media/test.jpg")

    assert path is not None
    assert Path(path).resolve().is_relative_to(Path(config.DATA_DIR).resolve())


def test_isolated_data_dir_rebinds_derived_module_paths(isolated_data_dir):
    global _FIRST_ISOLATED_ROOT

    root = Path(isolated_data_dir).resolve()
    _FIRST_ISOLATED_ROOT = root

    assert Path(activity.ACTIVITY_LOGS_DIR).resolve() == root / "activity_logs"


def test_derived_module_paths_move_to_the_next_isolated_root(isolated_data_dir):
    root = Path(isolated_data_dir).resolve()
    moved = Path(activity.ACTIVITY_LOGS_DIR).resolve()

    assert moved == root / "activity_logs"
    assert moved != SESSION_DATA_DIR
    if _FIRST_ISOLATED_ROOT is not None:
        assert root != _FIRST_ISOLATED_ROOT
        assert moved != _FIRST_ISOLATED_ROOT / "activity_logs"


def test_seeded_settings_fixture_writes_into_the_isolated_root(
    seeded_settings, isolated_data_dir
):
    secrets_raw = json.loads(
        (Path(isolated_data_dir) / "secrets.json").read_text(encoding="utf-8")
    )

    assert secrets_raw["secrets"]["gemini_key"] == seeded_settings["gemini_key"]
    # The shared view is secret-free; only get_secret resolves values.
    assert "gemini_key" not in config.SETTINGS
    assert config.get_secret("gemini_key") == seeded_settings["gemini_key"]
    assert config.get_key("gemini") == seeded_settings["gemini_key"]


def test_settings_view_is_read_only():
    for mutation in (
        lambda: config.SETTINGS.__setitem__("temperature", 9.9),
        lambda: config.SETTINGS.update({"temperature": 9.9}),
        lambda: config.SETTINGS.clear(),
        lambda: config.SETTINGS.pop("temperature", None),
        lambda: config.SETTINGS.setdefault("temperature", 9.9),
    ):
        with pytest.raises(TypeError):
            mutation()


def test_settings_view_never_contains_secret_values(isolated_data_dir):
    marker = "VIEW-MUST-NOT-LEAK-0123456789"
    config.apply_settings(
        {
            "gemini_key": marker,
            "image_gen_api_presets": [
                {
                    "id": "leak-check",
                    "name": "Leak",
                    "base_url": "https://img.invalid/v1",
                    "model": "m",
                    "api_key": "PRESET-MUST-NOT-LEAK-0123456789",
                }
            ],
        }
    )
    view = {**config.SETTINGS}
    serialized = json.dumps(view, ensure_ascii=False)
    assert marker not in serialized
    assert "PRESET-MUST-NOT-LEAK-0123456789" not in serialized
    assert "api_key" not in json.dumps(view["image_gen_api_presets"], ensure_ascii=False)
    # Mapping operations consumers rely on keep working.
    assert set(view) == set(config.SETTINGS.keys())
    assert list(config.SETTINGS.values()) == list(view.values())
    assert dict(config.SETTINGS.items()) == view
    assert len(config.SETTINGS) == len(view)
    assert config.SETTINGS.get("image_gen_provider") == "existing"
    assert dict(config.SETTINGS.copy()) == view


def test_runtime_ignores_a_legacy_settings_json_marker(isolated_data_dir):
    marker = "LEGACY-MARKER-MUST-IGNORE-0123456789"
    Path(config.SETTINGS_PATH).write_text(
        json.dumps({"gemini_key": marker, "temperature": 0.11}),
        encoding="utf-8",
    )

    loaded = config.reload_settings()

    assert config.get_secret("gemini_key") == ""
    assert loaded.get("temperature") != 0.11
    assert marker not in json.dumps({**config.SETTINGS}, ensure_ascii=False)


def test_runtime_ignores_other_legacy_config_files(isolated_data_dir):
    root = Path(isolated_data_dir)
    marker = "LEGACY-FILE-MARKER-0123456789"
    for name in (
        "location_config.json",
        "xhs_lite_config.json",
        "home_assistant_mcp.json",
        "mcp_servers.json",
    ):
        (root / name).write_text(
            json.dumps(
                {
                    "enabled": True,
                    "amap_key": marker,
                    "cookie": marker,
                    "ha_token": marker,
                    "url": marker,
                    "servers": [{"id": "legacy", "headers": {"Authorization": marker}}],
                }
            ),
            encoding="utf-8",
        )
    (root / "qq_social").mkdir(exist_ok=True)
    (root / "qq_social" / "credentials.json").write_text(
        json.dumps({"aion": {"app_id": "1", "secret": marker}}),
        encoding="utf-8",
    )

    config.reload_settings()

    assert config.get_secret("integrations.location.amap_key") == ""
    assert config.get_secret("integrations.xhs.cookie") == ""
    assert config.get_secret("integrations.home_assistant.token") == ""
    assert config.get_secret("integrations.qq.app_secret") == ""
    assert config.get_integration("location")["enabled"] is False
    assert config.config_snapshot()["integrations"]["mcp"]["servers"] == []
    assert config.get_secret("amap_key") == ""
    from qq_social.credentials import load_credentials

    assert load_credentials(root / "qq_social") == {}
    # Detection still sees them (existence only), but no value was consumed.
    assert config.legacy_import_detected() is True


def test_app_client_fixture_serves_requests_on_the_isolated_database(
    app_client, isolated_data_dir
):
    assert (Path(isolated_data_dir) / "chat.db").is_file()
    # No imported legacy config: the app starts with defaults + new files only.
    assert not (Path(isolated_data_dir) / "settings.json").exists()

    response = app_client.get("/api/settings")

    assert response.status_code == 200
    assert isinstance(response.json(), dict)


def test_project_module_scan_reuses_cached_modules(monkeypatch):
    """The teardown scan must not re-resolve every module after every test."""
    import conftest

    base_dir = Path(config.BASE_DIR)
    list(conftest._project_modules(base_dir))  # warm the cache

    calls = 0
    original_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting_resolve)
    modules = list(conftest._project_modules(base_dir))

    assert modules
    assert calls <= 1, f"cached scan resolved {calls} paths"
