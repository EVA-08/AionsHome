"""The camera group is assembled only when ``cv2`` / ``numpy`` exist (#103).

Two externally observable seams:

* **Conditional assembly** — ``main`` builds the core app without importing the
  camera routes or starting the monitor loop when the group is missing.  The
  camera and phone-camera APIs are absent (404), while a core endpoint and the
  shared dependency status keep working.
* **Readable degradation** — the monitor capture entry points return a
  ``MonitorImageResult`` / ``MonitorPromptContext`` carrying the shared Chinese
  "未安装" reason instead of raising ``ImportError``, so chat, schedules and
  autonomy can finish the turn.

The missing-dependency path runs in a fresh interpreter whose ``sys.meta_path``
refuses the camera group's modules (``cv2``; ``numpy`` stays installed because
the core voice module imports it), matching the subprocess seam used by
``test_camera_core_dependency_separation.py``.  The full-install path uses the
real ``app_client`` fixture and skips when the camera group is not installed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent

# Decode child output deterministically regardless of the Windows console code
# page (harnesses may preset PYTHONIOENCODING to utf-8:surrogateescape).
_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}

CAMERA_BLOCKED = ("cv2",)
CAMERA_GROUP_MODULES = ("cv2", "numpy")
CAMERA_INSTALL = "python -m pip install -r aion-chat/requirements-optional/camera.txt"

_PREAMBLE = """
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


def _run_blocked(blocked: tuple[str, ...], body: str) -> subprocess.CompletedProcess:
    preamble = _PREAMBLE.replace("__BLOCKED__", repr(list(blocked)))
    script = preamble + textwrap.dedent(body)
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_SUBPROCESS_ENV,
        timeout=60,
    )


def _report(process: subprocess.CompletedProcess) -> dict:
    for line in reversed(process.stdout.splitlines()):
        line = line.strip()
        if line.startswith("REPORT "):
            return json.loads(line[len("REPORT "):])
    raise AssertionError(
        f"subprocess produced no report\nstdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    )


def _camera_log_lines(process: subprocess.CompletedProcess) -> list[str]:
    return [
        line
        for line in process.stderr.splitlines()
        if "缺少依赖组：摄像头" in line
    ]


class TestMissingCameraGroup:
    """Core install with ``cv2`` blocked (numpy stays for the core import chain)."""

    def test_core_starts_camera_routes_absent_and_reports_once(self):
        body = """
        import json
        import sys

        import main
        from fastapi.testclient import TestClient

        client = TestClient(main.app)

        settings = client.get("/api/settings")
        cam_status = client.get("/api/cam/status")
        cam_logs = client.get("/api/cam/logs")
        phone_status = client.get("/api/phone-camera/status")
        camera_page = client.get("/camera")
        monitor_logs_page = client.get("/monitor-logs")

        # Later traffic must not repeat the startup line.
        client.get("/api/settings")
        client.get("/api/cam/status")

        camera = settings.json()["dependencies"]["camera"]
        print("REPORT " + json.dumps({
            "settings_status": settings.status_code,
            "cam_status": cam_status.status_code,
            "cam_logs": cam_logs.status_code,
            "phone_status": phone_status.status_code,
            "camera_page": camera_page.status_code,
            "monitor_logs_page": monitor_logs_page.status_code,
            "camera": camera,
            "cv2_loaded": "cv2" in sys.modules,
            "monitor_loop_started": __import__("camera").cam.monitoring,
        }))
        """
        process = _run_blocked(CAMERA_BLOCKED, body)

        assert process.returncode == 0, process.stderr
        report = _report(process)

        # A core endpoint answered, so the app imported and assembled.
        assert report["settings_status"] == 200
        # Missing group => camera, phone-camera and monitor-log APIs/pages absent.
        assert report["cam_status"] == 404
        assert report["cam_logs"] == 404
        assert report["phone_status"] == 404
        assert report["camera_page"] == 404
        assert report["monitor_logs_page"] == 404

        # The shared dependency table reports the missing modules and fix.
        camera = report["camera"]
        assert camera["installed"] is False
        assert camera["missing_modules"] == ["cv2"]
        assert camera["install"] == CAMERA_INSTALL
        assert camera["reason"] == "缺少依赖组：摄像头（cv2）"

        # Neither the optional package nor the monitor loop was started.
        assert report["cv2_loaded"] is False
        assert report["monitor_loop_started"] is False

        # Exactly one startup line, even after further requests.
        log_lines = _camera_log_lines(process)
        assert len(log_lines) == 1, process.stderr
        assert "cv2" in log_lines[0]
        assert CAMERA_INSTALL in log_lines[0]


class TestReadableDegradationWithoutCameraGroup:
    def test_monitor_capture_returns_not_installed_result(self):
        body = """
        import asyncio
        import json
        import sys

        from camera import (
            acquire_monitor_image,
            acquire_monitor_image_sync,
            acquire_prompt_monitor_context,
            cam,
        )

        result = asyncio.run(acquire_monitor_image("ai_cam_check"))
        sync_result = acquire_monitor_image_sync("sentinel_patrol")
        context = asyncio.run(
            acquire_prompt_monitor_context(
                "autonomy_wake",
                alert_content="自主醒来查看实时情况",
            )
        )
        cam.start_monitoring()

        print("REPORT " + json.dumps({
            "status": result.status,
            "error": result.error,
            "no_image_context": result.no_image_context,
            "jpeg": result.jpeg,
            "sync_status": sync_result.status,
            "sync_error": sync_result.error,
            "prompt_status": context.image_result.status,
            "prompt_error": context.image_result.error,
            "prompt_attachment": context.prompt_attachment,
            "snapshot_attachment": context.snapshot_attachment,
            "monitor_after_start": cam.monitoring,
            "cv2_loaded": "cv2" in sys.modules,
        }))
        """
        process = _run_blocked(CAMERA_BLOCKED, body)

        assert process.returncode == 0, process.stderr
        report = _report(process)

        for status in (report["status"], report["sync_status"], report["prompt_status"]):
            assert status == "unavailable"

        for error in (report["error"], report["sync_error"], report["prompt_error"]):
            assert "缺少依赖组：摄像头" in error
            assert "cv2" in error

        # The model-facing text is readable and states what is missing.
        assert "缺少依赖组：摄像头" in report["no_image_context"]
        assert CAMERA_INSTALL not in report["no_image_context"]

        assert report["jpeg"] is None
        assert report["prompt_attachment"] == ""
        assert report["snapshot_attachment"] is None
        assert report["monitor_after_start"] is False
        assert report["cv2_loaded"] is False


class TestAssemblySeam:
    """The camera group follows the reusable ``optional_assembly`` seam."""

    def test_camera_hooks_follow_the_shared_seam(self):
        import dependency_groups
        import optional_assembly

        assert set(optional_assembly.GROUP_ASSEMBLIES) <= set(
            dependency_groups.GROUPS_BY_ID
        )
        camera = optional_assembly.GROUP_ASSEMBLIES["camera"]
        assert camera.group_id == "camera"
        assert callable(camera.register)
        assert callable(camera.start)
        assert callable(camera.stop)

    def test_selection_skips_camera_when_the_group_is_missing(self):
        import optional_assembly

        active, missing = optional_assembly.select_group_assemblies(
            find_spec=lambda name: None if name in CAMERA_GROUP_MODULES else object()
        )

        assert "camera" not in {assembly.group_id for assembly in active}
        assert missing["camera"] == CAMERA_GROUP_MODULES

        installed, no_missing = optional_assembly.select_group_assemblies(
            find_spec=lambda _name: object()
        )
        assert "camera" in {assembly.group_id for assembly in installed}
        assert no_missing == {}

    def test_missing_camera_group_never_calls_the_start_hook(self, monkeypatch):
        import optional_assembly

        started: list[object] = []
        fake = optional_assembly.GroupAssembly(
            group_id="camera",
            register=None,
            start=lambda loop, app: started.append(loop),
            stop=None,
        )
        monkeypatch.setattr(
            optional_assembly, "GROUP_ASSEMBLIES", {"camera": fake}
        )

        class _SilentLogger:
            def warning(self, *args) -> None:
                pass

        assembled = optional_assembly.assemble_optional_groups(
            object(),
            find_spec=lambda name: None if name in CAMERA_GROUP_MODULES else object(),
            logger=_SilentLogger(),
        )
        assembled.start(object())

        assert assembled.is_ready("camera") is False
        assert started == []

        present = optional_assembly.assemble_optional_groups(
            object(),
            find_spec=lambda _name: object(),
            logger=_SilentLogger(),
        )
        loop = object()
        present.start(loop)
        assert started == [loop]

    def test_camera_start_hook_keeps_the_installed_monitor_lifecycle(self, monkeypatch):
        import camera
        import config
        import optional_assembly

        events: list[object] = []

        class _FakeCam:
            running = False

            def set_event_loop(self, loop):
                events.append(("set_event_loop", loop))

            def open_camera(self, index):
                events.append(("open_camera", index))
                return True

            def open_esp32(self):
                events.append(("open_esp32",))
                return True

            def start_monitoring(self):
                events.append(("start_monitoring",))

            def close_camera(self):
                events.append(("close_camera",))

        fake_cam = _FakeCam()
        monkeypatch.setattr(camera, "cam", fake_cam)
        monkeypatch.setattr(
            config,
            "load_cam_config",
            lambda: {
                "monitor_enabled": True,
                "active_source": "local",
                "camera_index": 2,
            },
        )

        loop = object()
        optional_assembly._start_camera(loop, None)
        optional_assembly._stop_camera()

        assert events == [
            ("set_event_loop", loop),
            ("open_camera", 2),
            ("start_monitoring",),
            ("close_camera",),
        ]

        events.clear()
        monkeypatch.setattr(
            config,
            "load_cam_config",
            lambda: {"monitor_enabled": False, "active_source": "local"},
        )
        optional_assembly._start_camera(loop, None)
        assert events == [("set_event_loop", loop)]


class TestFullInstall:
    def test_camera_routes_and_pages_stay_registered(self, app_client):
        if any(importlib.util.find_spec(name) is None for name in CAMERA_GROUP_MODULES):
            pytest.skip("camera dependency group is not installed")

        assert app_client.get("/api/cam/status").status_code == 200
        assert app_client.get("/api/cam/logs").status_code == 200
        assert app_client.get("/api/phone-camera/status").status_code == 200
        assert app_client.get("/camera").status_code == 200
        assert app_client.get("/monitor-logs").status_code == 200
