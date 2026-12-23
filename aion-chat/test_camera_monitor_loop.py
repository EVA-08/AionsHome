"""Characterization tests for the camera monitor loop public seams.

These lock the externally observable behavior of the monitor lifecycle before
the code moves from ``camera.legacy`` into ``camera.monitor`` / ``camera.capture``: automatic
interval, quiet-hours gating, start/stop/reset semantics, capture cadence per
source, and the bounded screenshot pool. They go through the package root
(``camera.CameraMonitor`` / ``camera.cam``) so they stay valid across the move.
"""

import importlib
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import camera


def _defining_module(method):
    """The module that actually defines ``method`` (a re-export is not a seam)."""
    return importlib.import_module(method.__module__)


class MonitorIntervalTests(unittest.TestCase):
    def setUp(self):
        self.monitor = camera.CameraMonitor()
        self.module = _defining_module(camera.CameraMonitor._random_interval_seconds)

    def test_interval_multiplies_sampled_minutes_by_sixty(self):
        with (
            patch.object(self.monitor, "cfg", {"auto_interval_min": 2, "auto_interval_max": 4}),
            patch.object(self.module.random, "randint", return_value=3) as randint,
        ):
            self.assertEqual(180, self.monitor._random_interval_seconds())

        randint.assert_called_once_with(2, 4)

    def test_interval_clamps_low_and_inverted_bounds(self):
        with (
            patch.object(self.monitor, "cfg", {"auto_interval_min": 0, "auto_interval_max": 0}),
            patch.object(self.module.random, "randint", return_value=1) as randint,
        ):
            self.assertEqual(60, self.monitor._random_interval_seconds())
        randint.assert_called_once_with(1, 1)

        with (
            patch.object(self.monitor, "cfg", {"auto_interval_min": 5, "auto_interval_max": 2}),
            patch.object(self.module.random, "randint", return_value=5) as randint,
        ):
            self.assertEqual(300, self.monitor._random_interval_seconds())
        randint.assert_called_once_with(5, 5)


class QuietHoursTests(unittest.TestCase):
    def setUp(self):
        self.monitor = camera.CameraMonitor()
        self.module = _defining_module(camera.CameraMonitor._is_quiet_hours)

    def _is_quiet(self, *, enabled, start, end, hour, minute):
        cfg = {
            "quiet_hours_enabled": enabled,
            "quiet_hours_start": start,
            "quiet_hours_end": end,
        }
        with (
            patch.object(self.monitor, "cfg", cfg),
            patch.object(
                self.module.time,
                "localtime",
                return_value=SimpleNamespace(tm_hour=hour, tm_min=minute),
            ),
        ):
            return self.monitor._is_quiet_hours()

    def test_disabled_flag_never_quiet(self):
        self.assertFalse(
            self._is_quiet(enabled=False, start="00:00", end="23:59", hour=12, minute=0)
        )

    def test_same_day_window_is_start_inclusive_end_exclusive(self):
        self.assertTrue(
            self._is_quiet(enabled=True, start="09:00", end="18:00", hour=9, minute=0)
        )
        self.assertTrue(
            self._is_quiet(enabled=True, start="09:00", end="18:00", hour=17, minute=59)
        )
        self.assertFalse(
            self._is_quiet(enabled=True, start="09:00", end="18:00", hour=18, minute=0)
        )
        self.assertFalse(
            self._is_quiet(enabled=True, start="09:00", end="18:00", hour=8, minute=59)
        )

    def test_window_across_midnight(self):
        self.assertTrue(
            self._is_quiet(enabled=True, start="23:00", end="07:00", hour=23, minute=0)
        )
        self.assertTrue(
            self._is_quiet(enabled=True, start="23:00", end="07:00", hour=0, minute=0)
        )
        self.assertTrue(
            self._is_quiet(enabled=True, start="23:00", end="07:00", hour=6, minute=59)
        )
        self.assertFalse(
            self._is_quiet(enabled=True, start="23:00", end="07:00", hour=7, minute=0)
        )
        self.assertFalse(
            self._is_quiet(enabled=True, start="23:00", end="07:00", hour=12, minute=0)
        )

    def test_invalid_time_value_fails_open(self):
        self.assertFalse(
            self._is_quiet(enabled=True, start="not-a-time", end="07:00", hour=0, minute=30)
        )


class MonitorLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.monitor = camera.CameraMonitor()
        self.module = _defining_module(camera.CameraMonitor.start_monitoring)

    def test_start_is_idempotent_and_persists_enabled_state(self):
        thread = MagicMock()
        with (
            patch.object(self.monitor, "cfg", {}),
            patch.object(self.module, "save_cam_config") as save_cam_config,
            patch.object(self.module.threading, "Thread", return_value=thread) as thread_cls,
            patch.object(self.monitor, "_random_interval_seconds", return_value=600),
        ):
            before = time.time()
            self.monitor.start_monitoring()

            self.assertTrue(self.monitor.monitoring)
            self.assertTrue(self.monitor.cfg["monitor_enabled"])
            self.assertGreaterEqual(self.monitor._next_capture_at, before + 600)
            self.assertIs(self.monitor._monitor_thread, thread)
            thread_cls.assert_called_once()
            self.assertEqual(self.monitor._monitor_loop, thread_cls.call_args.kwargs["target"])
            self.assertTrue(thread_cls.call_args.kwargs["daemon"])
            thread.start.assert_called_once()
            save_cam_config.assert_called_once_with(self.monitor.cfg)

            thread_cls.reset_mock()
            thread.start.reset_mock()
            save_cam_config.reset_mock()
            self.monitor.start_monitoring()

            thread_cls.assert_not_called()
            thread.start.assert_not_called()
            save_cam_config.assert_not_called()

    def test_stop_clears_timer_and_persists_disabled_state(self):
        with (
            patch.object(self.monitor, "cfg", {"monitor_enabled": True}),
            patch.object(self.module, "save_cam_config") as save_cam_config,
        ):
            self.monitor.monitoring = True
            self.monitor._next_capture_at = 123.0
            self.monitor.stop_monitoring()

            self.assertFalse(self.monitor.monitoring)
            self.assertEqual(0, self.monitor._next_capture_at)
            self.assertFalse(self.monitor.cfg["monitor_enabled"])
            save_cam_config.assert_called_once_with(self.monitor.cfg)

    def test_reset_patrol_timer_only_rearms_while_monitoring(self):
        with (
            patch.object(self.monitor, "cfg", {}),
            patch.object(self.monitor, "_random_interval_seconds", return_value=600),
        ):
            self.monitor.monitoring = False
            self.monitor._next_capture_at = 42.0
            self.monitor.reset_patrol_timer()
            self.assertEqual(42.0, self.monitor._next_capture_at)

            self.monitor.monitoring = True
            before = time.time()
            self.monitor.reset_patrol_timer()
            self.assertGreaterEqual(self.monitor._next_capture_at, before + 600)


class MonitorLoopCadenceTests(unittest.TestCase):
    def setUp(self):
        self.monitor = camera.CameraMonitor()
        self.monitor._loop = None  # no event loop in these unit checks
        self.monitor.monitoring = True
        self.monitor._next_capture_at = 0

    def test_due_local_capture_rearms_interval_and_attempts_screenshot(self):
        self.monitor.cfg = {"active_source": "local"}
        captured = []

        def save_screenshot(*, phone_screen_after=None):
            captured.append(phone_screen_after)
            self.monitor.monitoring = False  # one pass is enough
            return None

        before = time.time()
        with (
            patch.object(self.monitor, "_random_interval_seconds", return_value=600),
            patch.object(self.monitor, "get_capture_jpegs", return_value=(None, None)),
            patch.object(self.monitor, "save_screenshot", side_effect=save_screenshot),
        ):
            self.monitor._monitor_loop()

        self.assertEqual(1, len(captured))
        self.assertIsNotNone(captured[0])
        self.assertGreaterEqual(self.monitor._next_capture_at, before + 600)

    def test_quiet_hours_skip_capture_but_still_rearm_interval(self):
        self.monitor.cfg = {"active_source": "local"}
        quiet_calls = []

        def is_quiet_hours():
            quiet_calls.append(1)
            self.monitor.monitoring = False  # one pass is enough
            return True

        before = time.time()
        with (
            patch.object(self.monitor, "_random_interval_seconds", return_value=600),
            patch.object(self.monitor, "_is_quiet_hours", side_effect=is_quiet_hours),
            patch.object(
                self.monitor,
                "get_capture_jpegs",
                side_effect=AssertionError("quiet hours must not capture"),
            ),
            patch.object(
                self.monitor,
                "save_screenshot",
                side_effect=AssertionError("quiet hours must not capture"),
            ),
        ):
            self.monitor._monitor_loop()

        self.assertEqual(1, len(quiet_calls))
        self.assertGreaterEqual(self.monitor._next_capture_at, before + 600)

    def test_phone_source_requests_fresh_capture_instead_of_compositing(self):
        self.monitor.cfg = {"active_source": "phone"}
        result = camera.MonitorImageResult(
            status="timeout",
            source="phone",
            request_id="req-1",
            error="capture_timeout",
        )

        def acquire(scope, should_continue=None):
            self.monitor.monitoring = False  # one pass is enough
            return result

        with (
            patch.object(self.monitor, "_random_interval_seconds", return_value=600),
            patch.object(self.monitor, "_is_quiet_hours", return_value=False),
            patch.object(camera.wake, "acquire_monitor_image_sync", side_effect=acquire) as acquire_mock,
            patch.object(
                self.monitor,
                "get_capture_jpegs",
                side_effect=AssertionError("phone source must not composite"),
            ),
        ):
            self.monitor._monitor_loop()

        acquire_mock.assert_called_once()
        self.assertEqual("sentinel_patrol", acquire_mock.call_args.args[0])


class ScreenshotPoolTests(unittest.TestCase):
    def test_cleanup_keeps_newest_captures_across_all_patterns(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = []
            for index, name in enumerate(
                ("cam_old.jpg", "monitor_middle.jpg", "phone_camera_new.jpg")
            ):
                path = root / name
                path.write_bytes(b"frame")
                os.utime(path, (1000 + index, 1000 + index))
                paths.append(path)

            with (
                patch.object(camera.capture, "SCREENSHOTS_DIR", root),
                patch.dict(camera.cam.cfg, {"max_screenshots": 2}),
            ):
                camera.cleanup_monitor_screenshots()

            self.assertFalse(paths[0].exists())
            self.assertTrue(paths[1].exists())
            self.assertTrue(paths[2].exists())

    def test_non_positive_limit_disables_cleanup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = []
            for index in range(3):
                path = root / f"cam_{index}.jpg"
                path.write_bytes(b"frame")
                os.utime(path, (1000 + index, 1000 + index))
                paths.append(path)

            with (
                patch.object(camera.capture, "SCREENSHOTS_DIR", root),
                patch.dict(camera.cam.cfg, {"max_screenshots": 0}),
            ):
                camera.cleanup_monitor_screenshots()

            self.assertTrue(all(path.exists() for path in paths))


class PreviewCameraReleaseTests(unittest.TestCase):
    def setUp(self):
        self.monitor = camera.CameraMonitor()

    def test_releases_local_preview_when_not_monitoring(self):
        self.monitor.cfg = {"active_source": "local"}
        self.monitor.running = True
        with patch.object(self.monitor, "_close_camera_internal") as close_internal:
            self.assertTrue(self.monitor.release_preview_camera())
        close_internal.assert_called_once_with()

    def test_keeps_camera_while_patrol_monitoring_is_enabled(self):
        self.monitor.cfg = {"active_source": "local"}
        self.monitor.running = True
        self.monitor.monitoring = True
        with patch.object(self.monitor, "_close_camera_internal") as close_internal:
            self.assertFalse(self.monitor.release_preview_camera())
        close_internal.assert_not_called()

    def test_does_not_release_phone_source_or_idle_local_camera(self):
        self.monitor.cfg = {"active_source": "phone"}
        self.monitor.running = True
        with patch.object(self.monitor, "_close_camera_internal") as close_internal:
            self.assertFalse(self.monitor.release_preview_camera())
        close_internal.assert_not_called()

        self.monitor.cfg = {"active_source": "local"}
        self.monitor.running = False
        with patch.object(self.monitor, "_close_camera_internal") as close_internal:
            self.assertFalse(self.monitor.release_preview_camera())
        close_internal.assert_not_called()

    def test_releases_esp32_preview_thread(self):
        self.monitor.cfg = {"active_source": "esp32"}
        self.monitor._esp32_running = True
        with patch.object(self.monitor, "close_esp32") as close_esp32:
            self.assertTrue(self.monitor.release_preview_camera())
        close_esp32.assert_called_once_with()


class PreviewCameraReleaseRouteTests(unittest.TestCase):
    def test_release_route_delegates_to_camera_monitor(self):
        import asyncio
        from routes import cam as cam_routes

        fake = MagicMock()
        fake.release_preview_camera.return_value = True
        with patch.object(cam_routes, "cam", fake):
            result = asyncio.run(cam_routes.cam_release())

        self.assertEqual({"ok": True, "released": True}, result)
        fake.release_preview_camera.assert_called_once_with()


class MonitorSingletonTests(unittest.TestCase):
    def test_package_root_and_legacy_share_one_monitor(self):
        self.assertIs(camera.cam, camera.monitor.cam)
        self.assertIsInstance(camera.cam, camera.CameraMonitor)


if __name__ == "__main__":
    unittest.main()
