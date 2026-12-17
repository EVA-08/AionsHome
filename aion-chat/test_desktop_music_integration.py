"""Server music-card desktop handoff integration tests (#152)."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

import capabilities
import desktop_presence
from desktop_presence import DesktopPresenceManager
from ws import manager as ws_manager


class _FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, text: str):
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
    capabilities.set_capability_enabled("desktop_presence", True)
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    monkeypatch.setattr(desktop_presence, "desktop_presence_mgr", mgr)
    return mgr


def _run(coro):
    return asyncio.run(coro)


def test_publish_music_cards_marks_desktop_handled(monkeypatch):
    import services.chat_commands as chat_commands

    maybe = AsyncMock(return_value=True)
    monkeypatch.setattr(chat_commands, "maybe_play_desktop_music", maybe)
    monkeypatch.setattr(chat_commands, "music_sys_msg", AsyncMock())
    broadcast = AsyncMock()
    monkeypatch.setattr(chat_commands.manager, "broadcast", broadcast)
    queue: asyncio.Queue = asyncio.Queue()
    cards = [{"id": 7, "name": "歌", "artist": "人"}]
    _run(chat_commands.publish_music_cards(queue, "conv-1", "ai-1", cards))
    data = _run(queue.get())
    assert data["desktop_handled"] is True
    assert data["autoplay"] is False
    assert data["cards"] == cards
    event = broadcast.await_args.args[0]
    assert event["type"] == "music"
    assert event["data"]["desktop_handled"] is True
    assert event["data"]["autoplay"] is False
    maybe.assert_awaited_once_with(cards[0], actor="aion", source="music_cmd")


def test_publish_music_cards_offline_keeps_autoplay_path(monkeypatch):
    import services.chat_commands as chat_commands

    maybe = AsyncMock(return_value=False)
    monkeypatch.setattr(chat_commands, "maybe_play_desktop_music", maybe)
    monkeypatch.setattr(chat_commands, "music_sys_msg", AsyncMock())
    broadcast = AsyncMock()
    monkeypatch.setattr(chat_commands.manager, "broadcast", broadcast)
    queue: asyncio.Queue = asyncio.Queue()
    cards = [{"id": 8, "name": "歌2", "artist": "人2"}]
    _run(chat_commands.publish_music_cards(queue, "conv-1", "ai-1", cards))
    data = _run(queue.get())
    assert data["desktop_handled"] is False
    assert data["autoplay"] is True
    broadcast_data = broadcast.await_args.args[0]["data"]
    assert broadcast_data["desktop_handled"] is False
    assert broadcast_data["autoplay"] is True


def test_chatroom_music_block_sets_desktop_handled_and_autoplay(
    isolated_mgr, desktop_ws, monkeypatch
):
    from services import chatroom_turn_commands as chatroom

    async def passthrough(text, *args, **kwargs):
        return text

    async def no_list(*args, **kwargs):
        return ("", []) if False else []

    async def no_lounge(text, *args, **kwargs):
        return text, []

    async def no_wechat(text, *args, **kwargs):
        return text, []

    async def no_luckin(text, *args, **kwargs):
        return text, []

    async def fake_maybe(song, **kwargs):
        return True

    async def no_supervision(text, *args, **kwargs):
        return text, None

    monkeypatch.setattr(chatroom, "queue_app_supervision_reply_command", no_supervision)
    monkeypatch.setattr(chatroom, "broadcast_app_supervision_command", AsyncMock())
    monkeypatch.setattr(chatroom, "handle_lounge_visit_commands", no_lounge)
    monkeypatch.setattr(chatroom, "process_wechat_outbound_commands", no_wechat)
    monkeypatch.setattr(chatroom, "process_pat_commands", passthrough)
    monkeypatch.setattr(chatroom, "process_rps_commands", passthrough)
    monkeypatch.setattr(chatroom, "process_game_invites", passthrough)
    monkeypatch.setattr(chatroom, "process_ambience_commands", passthrough)
    monkeypatch.setattr(chatroom, "process_desktop_commands", passthrough)
    monkeypatch.setattr(chatroom, "process_compositions", passthrough)
    monkeypatch.setattr(chatroom, "process_band_vibration", passthrough)
    monkeypatch.setattr(chatroom, "process_hug_pillow_commands", passthrough)
    monkeypatch.setattr(chatroom, "process_schedule_commands", passthrough)
    monkeypatch.setattr(chatroom, "_process_home_commands", passthrough)
    monkeypatch.setattr(chatroom, "handle_luckin_commands", no_luckin)
    monkeypatch.setattr(chatroom, "process_widget_control_commands", passthrough)
    monkeypatch.setattr(chatroom, "_chatroom_sys_msg", AsyncMock(return_value={"id": "sys"}))
    monkeypatch.setattr(chatroom, "record_music_request", AsyncMock())
    monkeypatch.setattr(chatroom, "maybe_play_desktop_music", fake_maybe, raising=False)
    broadcast = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast", broadcast)
    import music

    monkeypatch.setattr(
        music,
        "search_songs",
        lambda keyword, limit=5: [{"id": 5566, "name": "晴天", "artist": "周杰伦"}],
    )
    monkeypatch.setattr(music, "get_audio_url", lambda song_id: "https://audio.example/5566.mp3")

    queue: asyncio.Queue = asyncio.Queue()
    cleaned, triggered = _run(
        chatroom._process_chatroom_commands(
            "给你听[音乐] [MUSIC:晴天 周杰伦]",
            "room-1",
            "aion",
            "cm-1",
            queue,
            user_text="hi",
        )
    )
    assert "晴天" not in cleaned
    assert triggered["music_cards"][0]["id"] == 5566
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    music_event = next(e for e in events if e.get("type") == "music")
    assert music_event["desktop_handled"] is True
    assert music_event["autoplay"] is False
    broadcast_event = broadcast.await_args.args[0]
    assert broadcast_event["type"] == "music"
    assert broadcast_event["data"]["source"] == "chatroom"
    assert broadcast_event["data"]["desktop_handled"] is True
    assert broadcast_event["data"]["autoplay"] is False


def test_schedule_music_helpers_and_broadcast(monkeypatch):
    import schedule

    monkeypatch.setattr(
        schedule,
        "search_songs",
        lambda keyword, limit=5: [{"id": 5566, "name": "晴天", "artist": "周杰伦"}],
        raising=False,
    )
    monkeypatch.setattr(
        schedule,
        "get_audio_url",
        lambda song_id: "https://audio.example/5566.mp3",
        raising=False,
    )
    cleaned, cards, atts = _run(
        schedule.extract_background_music("去听听 [MUSIC:晴天 周杰伦]")
    )
    assert cleaned == "去听听"
    assert cards[0]["id"] == 5566
    assert cards[0]["audio_url"] == "https://audio.example/5566.mp3"
    assert atts == [{"type": "music", "name": "晴天", "artist": "周杰伦", "id": 5566}]

    maybe = AsyncMock(return_value=True)
    monkeypatch.setattr(schedule, "maybe_play_desktop_music", maybe, raising=False)
    broadcast = AsyncMock()
    monkeypatch.setattr(schedule.manager, "broadcast", broadcast)
    _run(
        schedule.broadcast_background_music(
            cards, ai_msg_id="msg-bg", sender="connor", is_chatroom=True
        )
    )
    event = broadcast.await_args.args[0]
    assert event["type"] == "music"
    assert event["data"]["source"] == "chatroom"
    assert event["data"]["desktop_handled"] is True
    assert event["data"]["autoplay"] is False
    maybe.assert_awaited_once_with(cards[0], actor="connor", source="music_cmd")


def test_schedule_music_helpers_degrade_without_music_group(monkeypatch):
    import schedule

    def broken(*args, **kwargs):
        raise ImportError("pyncm missing")

    monkeypatch.setattr(schedule, "search_songs", broken, raising=False)
    cleaned, cards, atts = _run(
        schedule.extract_background_music("想听 [MUSIC:晴天] 呀")
    )
    assert cleaned == "想听  呀" or cleaned == "想听 呀"
    assert cards == []
    assert atts == []


def test_schedule_ability_uses_build_music_ability_text():
    from pathlib import Path

    source = (Path(__file__).resolve().parent / "schedule.py").read_text(encoding="utf-8")
    assert "build_music_ability_text" in source
    assert "系统自动展示播放卡片并自动播放" not in source
    assert "extract_background_music" in source
    assert "broadcast_background_music" in source


def test_background_prompt_wiring_covers_music_and_desktop_paths():
    from pathlib import Path

    root = Path(__file__).resolve().parent
    planner = (root / "autonomy" / "planner.py").read_text(encoding="utf-8")
    integration = (root / "autonomy" / "integration.py").read_text(encoding="utf-8")
    actions = (root / "autonomy" / "actions.py").read_text(encoding="utf-8")
    camera = "\n".join(
        (root / "camera" / n).read_text(encoding="utf-8")
        for n in ("wake.py", "wake_core.py")
    )
    location = (root / "location.py").read_text(encoding="utf-8")
    assert "build_music_ability_text" in planner
    assert "maybe_play_desktop_music" in integration
    assert "extract_background_music" in actions
    assert "MUSIC_CMD_PATTERN" in actions
    assert "extract_background_music" in camera
    assert "broadcast_background_music" in camera
    assert "extract_background_music" in location
    assert "broadcast_background_music" in location


def test_autonomy_private_message_resolves_music_and_desktop_play(
    isolated_mgr, desktop_ws, monkeypatch
):
    import autonomy
    import database
    import schedule

    _run(database.init_db())
    monkeypatch.setattr(autonomy, "_latest_conversation", AsyncMock(return_value=("conv-auto", "m")))
    monkeypatch.setattr("routes.files.export_conversation", AsyncMock())
    monkeypatch.setattr(
        schedule,
        "search_songs",
        lambda keyword, limit=5: [{"id": 5566, "name": "晴天", "artist": "周杰伦"}],
        raising=False,
    )
    monkeypatch.setattr(
        schedule,
        "get_audio_url",
        lambda song_id: "https://audio.example/5566.mp3",
        raising=False,
    )
    broadcast = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast", broadcast)

    saved = _run(
        autonomy._save_aion_private_message(
            "听歌 [MUSIC:晴天 周杰伦]", auto_tts=False, model_key="m"
        )
    )
    assert saved["content"] == "听歌"
    assert any(a.get("type") == "music" for a in saved["attachments"])
    events = [call.args[0] for call in broadcast.await_args_list if call.args]
    assert any(e.get("type") == "msg_created" for e in events)
    music_events = [e for e in events if e.get("type") == "music"]
    assert music_events and music_events[-1]["data"]["desktop_handled"] is True
    assert music_events[-1]["data"]["autoplay"] is False
    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["action"] == "netease_play"
    assert cmd["song_id"] == 5566


def test_autonomy_chatroom_message_resolves_music_and_desktop_play(
    isolated_mgr, desktop_ws, monkeypatch
):
    import autonomy
    import schedule

    saved_calls = []

    async def fake_save(room_id, sender, content, **kwargs):
        saved_calls.append((room_id, sender, content, kwargs))
        return {"id": "cm_auto_music", "room_id": room_id, "sender": sender, "content": content}

    monkeypatch.setattr("services.chatroom_ai_turns._save_msg", fake_save)
    monkeypatch.setattr(
        schedule,
        "search_songs",
        lambda keyword, limit=5: [{"id": 5566, "name": "晴天", "artist": "周杰伦"}],
        raising=False,
    )
    monkeypatch.setattr(
        schedule,
        "get_audio_url",
        lambda song_id: "https://audio.example/5566.mp3",
        raising=False,
    )
    broadcast = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast", broadcast)
    saved = _run(
        autonomy._save_autonomy_chatroom_message(
            "r1", "aion", "来一首 [MUSIC:晴天 周杰伦]"
        )
    )
    assert saved["content"] == "来一首"
    kwargs = saved_calls[-1][3]
    assert any(a.get("type") == "music" for a in kwargs.get("attachments", []))
    music_events = [
        call.args[0]
        for call in broadcast.await_args_list
        if call.args and call.args[0].get("type") == "music"
    ]
    assert len(music_events) == 1
    assert music_events[0]["data"]["source"] == "chatroom"
    assert music_events[0]["data"]["desktop_handled"] is True
    assert music_events[0]["data"]["autoplay"] is False


def test_run_role_chat_strips_desktop_and_music_tags(monkeypatch):
    import autonomy
    from autonomy import actions

    captured = {}

    async def fake_save(room_id, sender, content, **kwargs):
        return {"id": "cm_saved"}

    async def fake_load(room_id, limit):
        return ({"context_minutes": 30}, [])

    async def fake_reply_aion(room_id, msgs, context_limit, message, model, queue, **kwargs):
        captured["message"] = message

    async def fake_model():
        return ("m", False)

    async def fake_event(*args, **kwargs):
        return {"id": "ev"}

    monkeypatch.setattr(actions, "_save_autonomy_chatroom_message", fake_save)
    monkeypatch.setattr("services.chatroom_ai_turns._load_room_and_messages", fake_load)
    monkeypatch.setattr("services.chatroom_ai_turns._reply_aion", fake_reply_aion)
    monkeypatch.setattr(autonomy, "_resolve_autonomy_aion_model", fake_model)
    monkeypatch.setattr(actions, "append_idle_event", fake_event)

    _run(
        actions._run_role_chat(
            "connor",
            {
                "room_id": "r1",
                "message": "你好[桌面互动:弹板|去喝水][MUSIC:晴天 周杰伦]",
            },
        )
    )
    assert captured["message"] == "你好"


def test_location_and_camera_music_paths_use_schedule_helpers():
    from pathlib import Path

    root = Path(__file__).resolve().parent
    location = (root / "location.py").read_text(encoding="utf-8")
    assert "extract_background_music(full_text)" in location
    assert "broadcast_background_music(" in location
    assert "att_json" in location
    wake = (root / "camera" / "wake.py").read_text(encoding="utf-8")
    wake_core = (root / "camera" / "wake_core.py").read_text(encoding="utf-8")
    assert "extract_background_music(full_text)" in wake
    assert "broadcast_background_music(" in wake
    assert "extract_background_music(full_text)" in wake_core
    assert "broadcast_background_music(" in wake_core
