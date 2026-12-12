"""Characterization tests for the camera package-level public seams.

These exercise the names that must stay importable from ``camera`` before and
after the module-to-package split: the single ``cam`` singleton, monitor-log
read/write/cleanup, and the last-user-message time queries.
"""

import sqlite3
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import aiosqlite

import camera


class CameraPublicSurfaceTests(unittest.TestCase):
    def test_public_names_stay_importable_from_package_root(self):
        from camera import (  # noqa: F401
            CAM_CHECK_CMD,
            CameraMonitor,
            acquire_monitor_image,
            acquire_prompt_monitor_context,
            append_monitor_log,
            cam,
            cleanup_old_logs,
            detect_cameras,
            perform_cam_check,
            read_logs_since,
            read_monitor_logs,
        )

        self.assertIsInstance(cam, CameraMonitor)
        self.assertEqual("[CAM_CHECK]", CAM_CHECK_CMD)


class MonitorLogFileTests(unittest.TestCase):
    def test_append_and_read_logs_round_trip_unicode_entries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir)
            with patch.object(camera.logs, "MONITOR_LOGS_DIR", log_dir):
                camera.append_monitor_log(
                    {"timestamp": 100.0, "monitoringlog": "第一行"}
                )
                camera.append_monitor_log(
                    {"timestamp": 200.0, "monitoringlog": "second line"}
                )
                entries = camera.read_monitor_logs()

        self.assertEqual(
            [
                {"timestamp": 100.0, "monitoringlog": "第一行"},
                {"timestamp": 200.0, "monitoringlog": "second line"},
            ],
            entries,
        )

    def test_read_monitor_logs_for_missing_date_returns_empty_list(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(camera.logs, "MONITOR_LOGS_DIR", Path(tmpdir)):
                self.assertEqual([], camera.read_monitor_logs("2000-01-01"))

    def test_read_logs_since_filters_by_timestamp_and_file_date(self):
        now = time.time()
        since_ts = now - 3600
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir)
            today = time.strftime("%Y-%m-%d")
            today_path = log_dir / f"{today}.jsonl"
            today_path.write_text(
                '{"timestamp": %s}\n{"timestamp": %s}\nnot-json\n'
                % (now - 100, now - 7200),
                encoding="utf-8",
            )
            # A file dated before "since" is skipped even though its entry
            # timestamp looks recent (guards the filename-based shortcut).
            old_path = log_dir / "2000-01-01.jsonl"
            old_path.write_text(
                '{"timestamp": 9999999999.0}\n',
                encoding="utf-8",
            )
            with patch.object(camera.logs, "MONITOR_LOGS_DIR", log_dir):
                entries = camera.read_logs_since(since_ts)

        self.assertEqual(1, len(entries))
        self.assertEqual(now - 100, entries[0]["timestamp"])

    def test_cleanup_old_logs_keeps_recent_files_and_ignores_bad_names(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_dir = Path(tmpdir)
            old_path = log_dir / "2000-01-01.jsonl"
            old_path.write_text("{}\n", encoding="utf-8")
            today_path = log_dir / f"{time.strftime('%Y-%m-%d')}.jsonl"
            today_path.write_text("{}\n", encoding="utf-8")
            malformed_path = log_dir / "not-a-date.jsonl"
            malformed_path.write_text("{}\n", encoding="utf-8")
            with patch.object(camera.logs, "MONITOR_LOGS_DIR", log_dir):
                camera.cleanup_old_logs(keep_days=3)

            self.assertFalse(old_path.exists())
            self.assertTrue(today_path.exists())
            self.assertTrue(malformed_path.exists())


class LastUserMessageTimeTests(unittest.IsolatedAsyncioTestCase):
    def _make_db(self, path: Path) -> None:
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(
                "CREATE TABLE messages ("
                "id TEXT PRIMARY KEY, role TEXT NOT NULL, created_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO messages VALUES ('m1', 'user', 10.0)"
            )
            conn.execute(
                "INSERT INTO messages VALUES ('m2', 'user', 30.0)"
            )
            conn.execute(
                "INSERT INTO messages VALUES ('m3', 'assistant', 50.0)"
            )
            conn.commit()
        finally:
            conn.close()

    def test_sync_last_user_message_time_reads_latest_user_row(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "messages.db"
            self._make_db(db_path)
            with patch.object(camera.logs, "DB_PATH", db_path):
                self.assertEqual(30.0, camera.get_last_user_msg_time())

    async def test_async_last_user_message_time_reads_latest_user_row(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "messages.db"
            self._make_db(db_path)

            @asynccontextmanager
            async def get_db():
                async with aiosqlite.connect(db_path) as db:
                    yield db

            with patch.object(camera.logs, "get_db", side_effect=get_db):
                self.assertEqual(30.0, await camera.async_get_last_user_msg_time())


if __name__ == "__main__":
    unittest.main()
