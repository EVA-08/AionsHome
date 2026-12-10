"""Acceptance tests for the temporary data-directory seam (#14).

These tests must pass because ``conftest.py`` points ``AIONSHOME_DATA_DIR`` at a
session-scoped temporary directory before any project module is imported.
"""

import os
from pathlib import Path

import pytest

import config


LIVE_DATA_DIR = (Path(config.__file__).resolve().parent / "data").resolve()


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
