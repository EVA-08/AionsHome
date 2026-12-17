"""Desktop NetEase playback + web music mutex (#152) core tests.

All tests use fake WebSockets and monkeypatched search seams; no real
PowerShell/SMTC/process/audio is started.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import capabilities
import desktop_presence
from desktop_presence import DesktopPresenceManager, parse_desktop_command
from ws import manager as ws_manager


class _FakeWs:
    def __init__(self, *, fail: bool = False):
        self.sent: list[dict] = []
        self.fail = fail

    async def send_text(self, text: str):
        if self.fail:
            raise RuntimeError("socket closed")
        self.sent.append(json.loads(text))


@pytest.fixture
def desktop_ws():
    ws = _FakeWs()
    ws_manager.active.append(ws)
    ws_manager.set_desktop_state(ws, {"platform": "win32"})
    yield ws
    ws_manager.disconnect(ws)


@pytest.fixture
def isolated_mgr(tmp_path, isolated_data_dir, monkeypatch):
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    monkeypatch.setattr(desktop_presence, "desktop_presence_mgr", mgr)
    return mgr


def _run(coro):
    return asyncio.run(coro)


def test_netease_command_parser_aliases_and_keyword():
    parsed = parse_desktop_command("放歌|稻香 周杰伦")
    assert parsed == {
        "action": "netease_play",
        "payload": {"keyword": "稻香 周杰伦"},
    }
    assert parse_desktop_command("music|晴天 周杰伦")["payload"]["keyword"] == "晴天 周杰伦"
    assert parse_desktop_command("网易云|夜曲")["payload"]["keyword"] == "夜曲"
    assert parse_desktop_command("放歌") is None
    assert parse_desktop_command("放歌|  ") is None


def test_music_ability_text_hints_desktop_when_online(desktop_ws, isolated_data_dir, monkeypatch):
    capabilities.set_capability_enabled("music", True)
    capabilities.set_capability_enabled("desktop_presence", True)
    monkeypatch.setattr(capabilities, "_is_music_available", lambda: True)

    text = capabilities.build_music_ability_text()
    assert "电脑网易云" in text
    assert "[MUSIC:" in text

    items = _run(capabilities.build_capability_prompt_items("小鬣狗"))
    music_item = next(item for item in items if item.startswith("[MUSIC:"))
    assert "电脑网易云" in music_item

    # Desktop capability disabled -> plain web music prompt.
    capabilities.set_capability_enabled("desktop_presence", False)
    assert "电脑网易云" not in capabilities.build_music_ability_text()

    # Desktop online still advertises desktop playback even when optional music
    # dependencies are missing, because desktop playback can fall back to keyword.
    capabilities.set_capability_enabled("desktop_presence", True)
    monkeypatch.setattr(capabilities, "_is_music_available", lambda: False)
    text = capabilities.build_music_ability_text()
    assert "电脑网易云" in text
    assert "[MUSIC:" in text
    items = _run(capabilities.build_capability_prompt_items("小鬣狗"))
    music_item = next(item for item in items if item.startswith("[MUSIC:"))
    assert "电脑网易云" in music_item

    # Desktop capability disabled or offline without music dependencies ->
    # no music prompt at all.
    capabilities.set_capability_enabled("desktop_presence", False)
    assert capabilities.build_music_ability_text() == ""
    capabilities.set_capability_enabled("desktop_presence", True)
    ws_manager.disconnect(desktop_ws)
    assert capabilities.build_music_ability_text() == ""

    # Desktop offline with music available -> plain web prompt.
    monkeypatch.setattr(capabilities, "_is_music_available", lambda: True)
    text = capabilities.build_music_ability_text()
    assert "[MUSIC:" in text
    assert "电脑网易云" not in text

    # Music capability disabled suppresses the prompt even while desktop is online.
    ws_manager.active.append(desktop_ws)
    ws_manager.set_desktop_state(desktop_ws, {"platform": "win32"})
    capabilities.set_capability_enabled("music", False)
    assert capabilities.build_music_ability_text() == ""
    capabilities.set_capability_enabled("music", True)
    assert "电脑网易云" in capabilities.build_music_ability_text()

    excluded_items = _run(
        capabilities.build_capability_prompt_items(
            "小鬣狗", excluded_capabilities={"music"}
        )
    )
    assert not any(item.startswith("[MUSIC:") for item in excluded_items)
    ws_manager.disconnect(desktop_ws)


def test_maybe_play_music_card_uses_preset_song_and_broadcasts_takeover(
    desktop_ws, isolated_mgr, monkeypatch
):
    capabilities.set_capability_enabled("desktop_presence", True)
    monkeypatch.setattr(
        desktop_presence,
        "_actor_display_name",
        lambda actor: {"aion": "Aion", "connor": "Connor"}.get(actor, actor),
    )
    search = AsyncMock(side_effect=AssertionError("must not search preset song"))
    monkeypatch.setattr(desktop_presence, "search_songs", search, raising=False)
    broadcast = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast", broadcast)

    song = {"id": 108858, "name": "编号89757", "artist": "林俊杰"}
    handled = _run(isolated_mgr.maybe_play_music_card(song, actor="connor", source="music_cmd"))
    assert handled is True
    search.assert_not_called()

    takeovers = [
        call.args[0]
        for call in broadcast.await_args_list
        if call.args and call.args[0].get("type") == "desktop_music_takeover"
    ]
    assert len(takeovers) == 1
    assert takeovers[0]["data"]["actor"] == "connor"
    assert takeovers[0]["data"]["song"]["id"] == 108858
    assert takeovers[0]["data"]["song"]["name"] == "编号89757"

    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["action"] == "netease_play"
    assert cmd["song_id"] == 108858
    assert cmd["title"] == "编号89757"
    assert cmd["artist"] == "林俊杰"
    assert cmd["keyword"] == "编号89757 林俊杰"
    assert cmd["actor"] == "connor"

    status = isolated_mgr.status_payload()
    assert status["desktop_music_active"] is True
    assert status["last_desktop_song"]["id"] == 108858


def test_maybe_play_music_card_skips_when_disabled_offline_or_action_off(
    desktop_ws, isolated_mgr, monkeypatch
):
    capabilities.set_capability_enabled("desktop_presence", True)
    broadcast = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast", broadcast)
    song = {"id": 1, "name": "歌", "artist": "人"}

    isolated_mgr.save_config({"enabled_actions": {"netease": False}})
    assert _run(isolated_mgr.maybe_play_music_card(song)) is False
    assert desktop_ws.sent == []
    broadcast.assert_not_awaited()

    isolated_mgr.save_config({"enabled_actions": {"netease": True}})
    capabilities.set_capability_enabled("desktop_presence", False)
    assert _run(isolated_mgr.maybe_play_music_card(song)) is False
    assert desktop_ws.sent == []

    capabilities.set_capability_enabled("desktop_presence", True)
    ws_manager.disconnect(desktop_ws)
    assert _run(isolated_mgr.maybe_play_music_card(song)) is False
    assert broadcast.await_count == 0


def test_command_play_without_music_dependency_falls_back_to_keyword(
    desktop_ws, isolated_mgr, monkeypatch
):
    capabilities.set_capability_enabled("desktop_presence", True)

    def broken_search(*args, **kwargs):
        raise ImportError("pyncm missing")

    monkeypatch.setattr(desktop_presence, "search_songs", broken_search, raising=False)
    broadcast = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast", broadcast)
    notices: list[str] = []

    async def save_notice(text: str):
        notices.append(text)

    cleaned = _run(
        isolated_mgr.process_commands(
            "来听歌[桌面互动:放歌|稻香 周杰伦]",
            sender="aion",
            save_system_message=save_notice,
        )
    )
    assert cleaned == "来听歌"
    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["action"] == "netease_play"
    assert cmd["song_id"] is None
    assert cmd["keyword"] == "稻香 周杰伦"
    assert notices and "电脑网易云" in notices[-1]
    assert any(
        call.args[0].get("type") == "desktop_music_takeover"
        for call in broadcast.await_args_list
        if call.args
    )

    # With search available, the command resolves the top result.
    desktop_ws.sent.clear()
    notices.clear()
    monkeypatch.setattr(
        desktop_presence,
        "search_songs",
        lambda keyword, limit=3: [{"id": 186016, "name": "稻香", "artist": "周杰伦"}],
    )
    cleaned = _run(
        isolated_mgr.process_commands(
            "听[桌面互动:放歌|稻香]", sender="connor", save_system_message=save_notice
        )
    )
    assert cleaned == "听"
    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["song_id"] == 186016
    assert cmd["title"] == "稻香"
    assert cmd["artist"] == "周杰伦"


def test_manager_web_music_yield_pauses_desktop_and_status_exposes_fields(
    desktop_ws, isolated_mgr
):
    isolated_mgr.desktop_music_active = True
    isolated_mgr.last_desktop_song = {"id": 7, "name": "七号", "artist": "歌手"}

    res = _run(isolated_mgr.handle_web_music_playing(source="chat"))
    assert res["ok"] is True
    assert res["delivered"] == 1
    cmd = desktop_ws.sent[-1]["data"]
    assert cmd["action"] == "netease_pause"
    assert cmd["source"] == "chat"
    assert isolated_mgr.desktop_music_active is False
    status = isolated_mgr.status_payload()
    assert status["desktop_music_active"] is False
    assert status["last_desktop_song"]["id"] == 7


def test_routes_music_yield_and_trigger_netease_keyword(
    tmp_path, isolated_data_dir, desktop_ws, monkeypatch
):
    import routes.desktop_presence as route_module

    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    monkeypatch.setattr(route_module, "desktop_presence_mgr", mgr)
    monkeypatch.setattr(desktop_presence, "search_songs", lambda *a, **k: [], raising=False)
    app = FastAPI()
    app.include_router(route_module.router)
    client = TestClient(app)
    try:
        mgr.desktop_music_active = True
        yielded = client.post("/api/desktop-presence/music/yield", json={"source": "music_station"})
        assert yielded.status_code == 200
        assert yielded.json()["ok"] is True
        assert yielded.json()["delivered"] == 1
        assert desktop_ws.sent[-1]["data"]["action"] == "netease_pause"
        assert desktop_ws.sent[-1]["data"]["source"] == "music_station"
        assert mgr.desktop_music_active is False

        desktop_ws.sent.clear()
        triggered = client.post(
            "/api/desktop-presence/trigger",
            json={"action": "netease_play", "keyword": "晴天 周杰伦", "actor": "connor"},
        )
        assert triggered.status_code == 200
        assert triggered.json()["ok"] is True
        cmd = next(
            m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command"
        )
        assert cmd["action"] == "netease_play"
        assert cmd["keyword"] == "晴天 周杰伦"
        assert cmd["actor"] == "connor"

        status = client.get("/api/desktop-presence/status").json()
        assert "desktop_music_active" in status
        assert "last_desktop_song" in status
    finally:
        client.close()


def test_main_websocket_handles_web_music_playing(desktop_ws, isolated_mgr):
    import main

    class _ScriptedWs:
        def __init__(self, messages):
            self.messages = [json.dumps(item, ensure_ascii=False) for item in messages]
            self.accepted = False

        async def accept(self):
            self.accepted = True

        async def receive_text(self):
            from fastapi import WebSocketDisconnect

            if not self.messages:
                raise WebSocketDisconnect()
            return self.messages.pop(0)

        async def send_text(self, _text):
            pass

    isolated_mgr.desktop_music_active = True
    socket = _ScriptedWs(
        [{"type": "web_music_playing", "source": "chat"}]
    )
    broadcast = AsyncMock()
    with patch.object(main, "desktop_presence_mgr", isolated_mgr), \
         patch.object(main.manager, "broadcast", broadcast):
        _run(main.websocket_endpoint(socket))
    assert socket.accepted is True
    assert isolated_mgr.desktop_music_active is False
    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["action"] == "netease_pause"


def test_desktop_presence_has_no_top_level_music_or_pyncm_import():
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parent / "desktop_presence.py").read_text(encoding="utf-8"))
    top_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_imports.add(node.module.split(".")[0])
    assert "music" not in top_imports
    assert "pyncm" not in top_imports
