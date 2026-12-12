"""Core install acceptance with every optional dependency group missing (#106).

This is the stage-level acceptance check for the core installation path.  A
fresh interpreter installs a ``sys.meta_path`` finder that refuses *every*
optional-group module (including the shared ``numpy``) and then imports
``main``.  The externally observable contract:

* the core application imports and builds ``app``;
* core endpoints answer 200, while every conditionally-registered optional
  route/page is absent (HTTP 404);
* MCP-backed routes stay registered and an MCP call answers with the shared
  Chinese "not ready" reason instead of a traceback;
* ``GET /api/settings`` reports all seven optional groups as ``installed:
  false`` with the complete missing-module list, the correct requirement file
  and install command;
* startup logs exactly one line per missing group (the existing one-time
  ``optional_assembly`` seam) and later requests never repeat them;
* optional background work (fund scheduler, camera monitor, voice wake) did not
  start.

The subprocess inherits the test session's isolated ``AIONSHOME_DATA_DIR`` and
never touches the network.  It is part of the default suite and must finish
well inside the 60 s per-test timeout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent

# Every optional group's import names, expressed as top-level packages because
# the finder matches ``fullname.split(".", 1)[0]``.  ``google`` blocks the
# ``google.auth`` group module; ``numpy`` is shared by voice and camera.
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
    # google (covers google.auth)
    "google",
)

# Expected values straight from the single dependency-group table contract.
EXPECTED_OPTIONAL_GROUPS = {
    "voice": {
        "display_name": "语音",
        "missing_modules": ["sounddevice", "webrtcvad", "numpy", "edge_tts"],
    },
    "camera": {
        "display_name": "摄像头",
        "missing_modules": ["cv2", "numpy"],
    },
    "reading": {
        "display_name": "阅读",
        "missing_modules": ["ebooklib", "bs4", "docx"],
    },
    "music": {
        "display_name": "音乐",
        "missing_modules": ["pyncm"],
    },
    "finance": {
        "display_name": "基金",
        "missing_modules": ["akshare", "chinese_calendar"],
    },
    "mcp": {
        "display_name": "MCP",
        "missing_modules": ["mcp"],
    },
    "google": {
        "display_name": "Google 登录",
        "missing_modules": ["google.auth"],
    },
}

# Conditionally-registered optional HTTP surface: every one must be absent.
OPTIONAL_ROUTES = {
    "fund_api": "/api/fund/config",
    "fund_page": "/fund",
    "cam_api": "/api/cam/status",
    "cam_page": "/camera",
    "monitor_logs_page": "/monitor-logs",
    "phone_camera_api": "/api/phone-camera/status",
    "books_api": "/api/books",
    "reading_page": "/reading",
    "music_search_api": "/api/music/search",
    "music_station_api": "/api/music-station/tracks",
    "music_station_page": "/music-station",
    "music_box_page": "/music-box",
    "voice_wake_status": "/api/voice/status",
    "voice_wake_toggle": "/api/voice/toggle",
}

# MCP has no conditional routes: keep serving them and fail calls readably.
MCP_ROUTES = (
    "/api/playground/servers",
    "/api/playground/connect",
    "/api/lounge-friends",
)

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


# Force the child's stdout/stderr to UTF-8 regardless of the Windows console
# code page; the parent then decodes deterministically.  Some harnesses preset
# ``PYTHONIOENCODING`` to ``utf-8:surrogateescape``; pinning it here keeps the
# test stable in both cases.
_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


def _run_all_blocked(body: str) -> subprocess.CompletedProcess:
    preamble = _PREAMBLE.replace(
        "__BLOCKED__", repr(list(OPTIONAL_GROUP_MODULES))
    )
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
            return json.loads(line[len("REPORT ") :])
    raise AssertionError(
        "subprocess produced no report\n"
        f"stdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    )


def _startup_lines(process: subprocess.CompletedProcess) -> list[str]:
    """Lines emitted by the one-time ``optional_assembly`` startup seam.

    Other code (for example the MCP-backed playground call) can also mention
    "缺少依赖组"; only the startup seam appends the install command.
    """
    return [
        line
        for line in process.stderr.splitlines()
        if "缺少依赖组：" in line and "安装命令：" in line
    ]


class TestCoreInstallWithEveryOptionalGroupMissing:
    """One subprocess exercises the whole core-install contract."""

    def test_core_starts_with_only_core_routes_and_reports_every_group(self):
        body = """
        import asyncio
        import json
        import sys

        import database
        from fastapi.testclient import TestClient

        # The subprocess inherits the session's isolated data root.  Initialize
        # the schema so a memory core route can answer without lifespan.
        asyncio.run(database.init_db())

        import main

        app = main.app
        client = TestClient(app)

        settings = client.get("/api/settings")
        memories = client.get("/api/memories")
        asr = client.post(
            "/api/voice/transcribe",
            files={"file": ("voice.webm", b"", "audio/webm")},
        )

        optional_statuses = {
            label: client.get(path, params=params).status_code
            for label, (path, params) in __OPTIONAL_ROUTES__.items()
        }
        # The toggle is a POST route; assert it is absent without changing state.
        optional_statuses["voice_wake_toggle"] = client.post(
            "/api/voice/toggle", json={"enabled": False}
        ).status_code

        paths = {route.path for route in app.routes}
        mcp_registered = {path: path in paths for path in __MCP_ROUTES__}
        mcp_call = client.post(
            "/api/playground/connect", json={"server": "not-configured"}
        )

        # Running the lifespan start hooks must not start optional background
        # work when every group is missing.
        loop = asyncio.new_event_loop()
        main.assembled_groups.start(loop)
        loop.close()

        from camera import cam as camera_monitor

        dependencies = settings.json()["dependencies"]
        print("REPORT " + json.dumps({
            "settings_status": settings.status_code,
            "memories_status": memories.status_code,
            "asr_status": asr.status_code,
            "asr_body": asr.json(),
            "optional_statuses": optional_statuses,
            "mcp_registered": mcp_registered,
            "mcp_call_status": mcp_call.status_code,
            "mcp_call_body": mcp_call.json(),
            "dependencies": dependencies,
            "active_groups": [a.group_id for a in main.assembled_groups.active],
            "missing_groups": sorted(main.assembled_groups.missing),
            "fund_loaded": "fund" in sys.modules,
            "camera_monitoring": bool(camera_monitor.monitoring),
            "camera_running": bool(camera_monitor.running),
            "voice_enabled": bool(main.voice.enabled),
            "voice_thread_alive": bool(
                main.voice._thread and main.voice._thread.is_alive()
            ),
            "optional_loaded": {
                name: name in sys.modules for name in __BLOCKED_MODULES__
            },
        }, ensure_ascii=False))
        """.replace(
            "__OPTIONAL_ROUTES__", repr({
                label: (path, {"q": "x"} if path == "/api/music/search" else None)
                for label, path in OPTIONAL_ROUTES.items()
                if path != "/api/voice/toggle"
            })
        ).replace(
            "__MCP_ROUTES__", repr(list(MCP_ROUTES))
        ).replace(
            "__BLOCKED_MODULES__", repr(list(OPTIONAL_GROUP_MODULES))
        )

        process = _run_all_blocked(body)

        assert process.returncode == 0, process.stderr
        report = _report(process)

        # 1. Core import and build succeeded; core endpoints answer.
        assert report["settings_status"] == 200
        assert report["memories_status"] == 200
        # ASR is a core route and stays registered (empty upload is a handled
        # error, never a 404).
        assert report["asr_status"] != 404, report["asr_body"]
        assert "text" in report["asr_body"]

        # 2. Every conditionally-registered optional route/page is absent.
        assert report["optional_statuses"] == {
            label: 404 for label in OPTIONAL_ROUTES
        }

        # 3. MCP-backed routes stay registered; calls report the shared reason.
        assert report["mcp_registered"] == {path: True for path in MCP_ROUTES}
        assert report["mcp_call_status"] == 200
        mcp_body = report["mcp_call_body"]
        assert mcp_body["ok"] is False
        assert mcp_body["error"] == "缺少依赖组：MCP（mcp）"
        assert "Traceback" not in json.dumps(mcp_body, ensure_ascii=False)

        # 4. Every optional group reports installed: false with complete detail.
        dependencies = report["dependencies"]
        assert set(dependencies) == {"core"} | set(EXPECTED_OPTIONAL_GROUPS)
        assert dependencies["core"]["installed"] is True
        for group_id, expected in EXPECTED_OPTIONAL_GROUPS.items():
            status = dependencies[group_id]
            requirement_file = f"requirements-optional/{group_id}.txt"
            assert status["installed"] is False, group_id
            assert status["missing_modules"] == expected["missing_modules"], group_id
            assert status["requirement_file"] == requirement_file, group_id
            assert status["install"] == (
                "python -m pip install -r aion-chat/" + requirement_file
            ), group_id
            assert status["display_name"] == expected["display_name"], group_id
            assert status["reason"] == (
                f"缺少依赖组：{expected['display_name']}"
                f"（{'、'.join(expected['missing_modules'])}）"
            ), group_id

        # 5. No assembly hook ran, and optional background work stayed idle.
        assert report["active_groups"] == []
        assert report["missing_groups"] == sorted(EXPECTED_OPTIONAL_GROUPS)
        assert report["fund_loaded"] is False
        assert report["camera_monitoring"] is False
        assert report["camera_running"] is False
        assert report["voice_enabled"] is False
        assert report["voice_thread_alive"] is False
        assert report["optional_loaded"] == {
            module: False for module in OPTIONAL_GROUP_MODULES
        }

        # 6. Exactly one startup line per missing optional group, no repeats
        #    after the later requests above.
        log_lines = _startup_lines(process)
        assert len(log_lines) == len(EXPECTED_OPTIONAL_GROUPS), process.stderr
        for group_id, expected in EXPECTED_OPTIONAL_GROUPS.items():
            group_lines = [
                line for line in log_lines if expected["display_name"] in line
            ]
            assert len(group_lines) == 1, (group_id, log_lines)
            line = group_lines[0]
            for module in expected["missing_modules"]:
                assert module in line, (group_id, module, line)
            assert (
                f"python -m pip install -r aion-chat/"
                f"requirements-optional/{group_id}.txt"
            ) in line
