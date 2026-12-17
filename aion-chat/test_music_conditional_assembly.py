"""Music and song-request routes are assembled only with the music group (#102).

The music dependency group owns ``pyncm``.  Core services must be importable
without it, the NetEase-backed HTTP routes must be absent (HTTP 404) when the
group is missing, and every ``[MUSIC:...]`` call site must degrade to "no
cards" instead of failing the enclosing chat / autonomy / schedule turn.

The missing-dependency path runs in a fresh interpreter whose ``sys.meta_path``
refuses ``pyncm`` (the same subprocess seam as the finance pilot).  The
full-install path uses the real ``app_client`` fixture and skips when ``pyncm``
is genuinely not installed.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import subprocess
import sys

import pytest

from p5_test_support import (
    ROOT,
    SUBPROCESS_ENV,
    report as read_report,
    run_blocked,
)

pytestmark = pytest.mark.unit

MUSIC_MODULES = ("pyncm",)


def _music_log_lines(process: subprocess.CompletedProcess) -> list[str]:
    return [
        line
        for line in process.stderr.splitlines()
        if "缺少依赖组：音乐" in line
    ]


class TestMissingMusicGroup:
    """Core install with ``pyncm`` blocked."""

    def test_core_starts_music_routes_absent_and_reports_once(self):
        body = """
        import json
        import sys

        import main
        from fastapi.testclient import TestClient

        client = TestClient(main.app)

        settings = client.get("/api/settings")
        search = client.get("/api/music/search", params={"q": "晴天"})
        detail = client.get("/api/music/detail/1")
        play = client.post("/api/music/play", json={"keyword": "晴天"})
        stream = client.get("/api/music/stream/1")
        station_api = client.get("/api/music-station/tracks")
        station_page = client.get("/music-station")
        box_page = client.get("/music-box")
        desktop_status = client.get("/api/desktop-presence/status")
        desktop_yield = client.post(
            "/api/desktop-presence/music/yield", json={"source": "chat"}
        )

        # Later traffic must not repeat the startup line.
        client.get("/api/settings")
        client.get("/api/music/search", params={"q": "晴天"})

        payload = settings.json()
        print("REPORT " + json.dumps({
            "settings_status": settings.status_code,
            "search_status": search.status_code,
            "detail_status": detail.status_code,
            "play_status": play.status_code,
            "stream_status": stream.status_code,
            "station_api_status": station_api.status_code,
            "station_page_status": station_page.status_code,
            "box_page_status": box_page.status_code,
            "desktop_status": desktop_status.status_code,
            "desktop_yield_status": desktop_yield.status_code,
            "desktop_online": desktop_status.json().get("online"),
            "music": payload["dependencies"]["music"],
            "netease": payload["integrations"]["netease"],
            "pyncm_loaded": "pyncm" in sys.modules,
            "music_loaded": "music" in sys.modules,
            "routes_music_loaded": "routes.music" in sys.modules,
            "routes_music_station_loaded": "routes.music_station" in sys.modules,
        }))
        """
        process = run_blocked(MUSIC_MODULES, body)

        assert process.returncode == 0, process.stderr
        report = read_report(process)

        # The core app imported and a core endpoint answered.
        assert report["settings_status"] == 200
        # Desktop presence routes stay registered without the optional music group.
        assert report["desktop_status"] == 200
        assert report["desktop_yield_status"] == 200
        assert report["desktop_online"] is False

        # Missing group => every NetEase / 点歌台 route is not registered.
        for key in (
            "search_status",
            "detail_status",
            "play_status",
            "stream_status",
            "station_api_status",
            "station_page_status",
            "box_page_status",
        ):
            assert report[key] == 404, key

        # The shared dependency table still reports what is missing and how to fix it.
        music = report["music"]
        assert music["installed"] is False
        assert music["missing_modules"] == ["pyncm"]
        assert music["install"] == (
            "python -m pip install -r aion-chat/requirements-optional/music.txt"
        )
        assert music["reason"] == "缺少依赖组：音乐（pyncm）"

        # The NetEase integration reuses the shared group reason.
        netease = report["netease"]
        assert netease["enabled"] is True
        assert netease["ready"] is False
        assert netease["reason"] == "缺少依赖组：音乐（pyncm）"

        # Neither the optional package nor the music modules were imported.
        assert report["pyncm_loaded"] is False
        assert report["music_loaded"] is False
        assert report["routes_music_loaded"] is False
        assert report["routes_music_station_loaded"] is False

        # Exactly one startup line, even after further requests.
        log_lines = _music_log_lines(process)
        assert len(log_lines) == 1, process.stderr
        assert "pyncm" in log_lines[0]
        assert "python -m pip install -r aion-chat/requirements-optional/music.txt" in log_lines[0]


class TestSongRequestDegrades:
    """The ``[MUSIC:...]`` action skips instead of failing the turn."""

    def test_private_chat_music_action_returns_no_cards(self):
        body = """
        import asyncio
        import json

        from services.chat_commands import search_music_commands

        text, matches, cards = asyncio.run(
            search_music_commands("想听 [MUSIC:晴天] 谢谢")
        )
        print("REPORT " + json.dumps({
            "text": text,
            "matches": matches,
            "cards": cards,
        }))
        """
        process = run_blocked(MUSIC_MODULES, body)

        assert process.returncode == 0, process.stderr
        report = read_report(process)
        assert report["cards"] == []
        assert report["matches"] == ["晴天"]
        # The tag is still stripped so raw command syntax does not leak.
        assert "[MUSIC:" not in report["text"]

    def test_schedule_music_action_degrades(self):
        body = """
        import asyncio
        import json

        import schedule

        # Importing schedule must not require pyncm, and its command pattern
        # still parses (the surrounding turn skips resolving cards).
        matches = schedule.MUSIC_CMD_PATTERN.findall("听 [MUSIC:晴天]")
        print("REPORT " + json.dumps({"matches": matches}))
        """
        process = run_blocked(MUSIC_MODULES, body)

        assert process.returncode == 0, process.stderr
        assert read_report(process)["matches"] == ["晴天"]

    def test_date_theater_music_action_returns_no_cards(self):
        body = """
        import json

        from routes.date_theater import _resolve_music_cards

        print("REPORT " + json.dumps({"cards": _resolve_music_cards(["晴天"])}))
        """
        process = run_blocked(MUSIC_MODULES, body)

        assert process.returncode == 0, process.stderr
        assert read_report(process)["cards"] == []


class TestAssemblySeam:
    """Music uses the reusable conditional-assembly seam from #97."""

    def test_music_pattern_is_one_shared_definition(self):
        import context_builder
        import schedule
        from routes import music as music_routes
        from services import chat_commands

        assert (
            schedule.MUSIC_CMD_PATTERN
            is chat_commands.MUSIC_CMD_PATTERN
            is music_routes.MUSIC_CMD_PATTERN
            is context_builder.MUSIC_CMD_PATTERN
        )

    def test_music_has_one_assembly_entry(self):
        import dependency_groups
        import optional_assembly

        assert set(optional_assembly.GROUP_ASSEMBLIES) <= set(
            dependency_groups.GROUPS_BY_ID
        )
        music = optional_assembly.GROUP_ASSEMBLIES["music"]
        assert music.group_id == "music"
        assert callable(music.register)

    def test_selection_skips_missing_music_and_keeps_installed(self):
        import optional_assembly

        active, missing = optional_assembly.select_group_assemblies(
            find_spec=lambda name: None if name in MUSIC_MODULES else object()
        )

        assert "music" not in {assembly.group_id for assembly in active}
        assert missing["music"] == MUSIC_MODULES

        installed, no_missing = optional_assembly.select_group_assemblies(
            find_spec=lambda _name: object()
        )
        assert "music" in {assembly.group_id for assembly in installed}
        assert no_missing == {}


class TestFullInstall:
    def test_music_routes_and_pages_stay_registered(self, app_client):
        if any(importlib.util.find_spec(name) is None for name in MUSIC_MODULES):
            pytest.skip("music dependency group is not installed")

        paths = {getattr(route, "path", "") for route in app_client.app.routes}
        assert "/api/music/search" in paths
        assert "/api/music/detail/{song_id}" in paths
        assert "/api/music/play" in paths
        assert "/api/music/stream/{song_id}" in paths
        assert "/api/music-station/tracks" in paths
        assert "/music-station" in paths
        assert "/music-box" in paths


def test_music_module_has_no_top_level_pyncm_imports():
    """Structural guard: ``pyncm`` is imported at each call site only."""

    tree = ast.parse((ROOT / "music.py").read_text(encoding="utf-8"))
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module.split(".")[0])

    assert "pyncm" not in top_level_imports


def test_importing_main_does_not_load_pyncm():
    """Even a full install must not import ``pyncm`` at startup."""

    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import main; print('pyncm' in sys.modules)",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=SUBPROCESS_ENV,
        timeout=60,
    )

    assert process.returncode == 0, process.stderr
    assert process.stdout.strip().endswith("False"), process.stdout
