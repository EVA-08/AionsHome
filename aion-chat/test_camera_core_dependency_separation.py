"""Subprocess import guards for the camera dependency boundary (#94).

The camera capability is optional: without ``cv2`` the core application must
still import, and the pure camera surface (``CAM_CHECK_CMD``, monitor result /
prompt types, sentinel decisions) must import without ``cv2`` or ``numpy``.

Each check runs in a fresh interpreter whose ``sys.meta_path`` refuses the
optional packages, so it observes the real missing-dependency path instead of
whatever this test process happens to have imported already.  Importing the
core application must leave the camera monitor idle: no capture loop starts
until startup or an explicit camera action asks for one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Decode child output deterministically regardless of the Windows console code
# page (harnesses may preset PYTHONIOENCODING to utf-8:surrogateescape).
_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}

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
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(
        f"subprocess produced no report\nstdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    )


class CameraPureSurfaceWithoutOptionalDependenciesTests(unittest.TestCase):
    def test_pure_surface_imports_and_decides_without_cv2_or_numpy(self):
        body = """
        import json
        import sys

        from camera import (
            CAM_CHECK_CMD,
            MonitorImageResult,
            MonitorPromptContext,
            PHONE_CAMERA_NO_IMAGE_CONTEXT,
            build_monitor_layout_guidance,
            build_sentinel_dispatch_policy,
            normalize_sentinel_wake_target,
            parse_sentinel_dispatch,
            resolve_sentinel_wake_targets,
        )
        from camera.monitor import cam as monitor_cam

        dispatch = parse_sentinel_dispatch(
            {
                "call_core": True,
                "wake_target": "connor",
                "wake_reason": "她在找第二 AI",
                "wake_confidence": "HIGH",
            },
            "smart",
        )
        report = {
            "cmd": CAM_CHECK_CMD,
            "image_result_jpeg": MonitorImageResult(
                status="ready", source="camera"
            ).jpeg,
            "prompt_attachment": MonitorPromptContext(
                image_result=MonitorImageResult(status="unavailable", source="device")
            ).prompt_attachment,
            "no_image_context_is_text": isinstance(PHONE_CAMERA_NO_IMAGE_CONTEXT, str),
            "legacy_target": normalize_sentinel_wake_target("aion"),
            "both_targets": resolve_sentinel_wake_targets(True, "smart", "both"),
            "dispatch_target": dispatch["sentinel_wake_target"],
            "dispatch_targets": dispatch["final_wake_targets"],
            "dispatch_confidence": dispatch["wake_confidence"],
            "layout_mentions_camera": "CAMERA VIEW"
            in build_monitor_layout_guidance(False),
            "policy_mentions_targets": "main_ai" in build_sentinel_dispatch_policy(
                user_name="小月", ai_name="Aion", connor_name="Connor"
            ),
            "cv2_loaded": "cv2" in sys.modules,
            "numpy_loaded": "numpy" in sys.modules,
            "capture_loop_started": bool(
                monitor_cam.monitoring or monitor_cam.running
            ),
        }
        print(json.dumps(report, ensure_ascii=False))
        """
        process = _run_blocked(("cv2", "numpy"), body)

        self.assertEqual(0, process.returncode, process.stderr)
        report = _report(process)
        self.assertEqual("[CAM_CHECK]", report["cmd"])
        self.assertIsNone(report["image_result_jpeg"])
        self.assertEqual("", report["prompt_attachment"])
        self.assertTrue(report["no_image_context_is_text"])
        self.assertEqual("main_ai", report["legacy_target"])
        self.assertEqual(["aion", "connor"], report["both_targets"])
        self.assertEqual("second_ai", report["dispatch_target"])
        self.assertEqual(["connor"], report["dispatch_targets"])
        self.assertEqual("high", report["dispatch_confidence"])
        self.assertTrue(report["layout_mentions_camera"])
        self.assertTrue(report["policy_mentions_targets"])
        self.assertFalse(report["cv2_loaded"])
        self.assertFalse(report["numpy_loaded"])
        self.assertFalse(report["capture_loop_started"])


class CoreServicesWithoutCv2Tests(unittest.TestCase):
    CORE_MODULES = (
        "camera",
        "capabilities",
        "schedule",
        "autonomy",
        "location",
        "services.chat_context",
        "services.chat_history",
        "services.chat_send",
        "services.chatroom_ai_turns",
        "services.chatroom_ambient_voice",
        "services.chatroom_regeneration",
        "services.chatroom_turn_commands",
        "services.chatroom_turn_followups",
        "routes.cam",
        "routes.phone_camera",
        "main",
    )

    def test_core_services_import_without_cv2_and_start_no_capture_loop(self):
        body = """
        import json
        import sys

        for name in {modules!r}:
            __import__(name)

        from camera.monitor import cam as monitor_cam

        report = {{
            "cv2_loaded": "cv2" in sys.modules,
            "capture_loop_started": bool(
                monitor_cam.monitoring or monitor_cam.running
            ),
        }}
        print(json.dumps(report))
        """.format(modules=list(self.CORE_MODULES))
        process = _run_blocked(("cv2",), body)

        self.assertEqual(0, process.returncode, process.stderr)
        report = _report(process)
        self.assertFalse(report["cv2_loaded"])
        self.assertFalse(report["capture_loop_started"])


if __name__ == "__main__":
    unittest.main()
