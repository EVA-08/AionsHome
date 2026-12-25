"""Desktop presence base slice (#148): capability, protocol, manager, routes and WS."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import capabilities
import desktop_presence
from desktop_presence import (
    DesktopPresenceManager,
    parse_desktop_command,
    resolve_shape_name,
)
from ws import ConnectionManager, manager as ws_manager


class _FakeWs:
    def __init__(self, *, fail: bool = False):
        self.sent: list[dict] = []
        self.fail = fail

    async def send_text(self, text: str):
        if self.fail:
            raise RuntimeError("socket closed")
        self.sent.append(json.loads(text))


@pytest.fixture(autouse=True)
def fake_freehand_doodle(monkeypatch):
    async def fake_generate(
        *,
        subject="",
        actor="aion",
        context_text="",
        canonical_shape="",
        preset_shapes=None,
        **kwargs,
    ):
        if canonical_shape and preset_shapes and canonical_shape in preset_shapes:
            return {
                "title": desktop_presence.SHAPE_LABELS.get(canonical_shape, canonical_shape),
                "strokes": preset_shapes[canonical_shape],
                "source": "fallback",
            }
        return {
            "title": subject or "随手涂鸦",
            "strokes": [[[0.2, 0.4], [0.5, 0.2], [0.8, 0.4]]],
            "source": "fallback",
        }

    monkeypatch.setattr("desktop_doodle_ai.generate_freehand_doodle", fake_generate)


@pytest.fixture
def desktop_ws():
    ws = _FakeWs()
    ws_manager.active.append(ws)
    ws_manager.set_desktop_state(ws, {"platform": "win32"})
    yield ws
    ws_manager.disconnect(ws)


@pytest.fixture
def route_client(tmp_path, monkeypatch):
    import routes.desktop_presence as route_module

    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    monkeypatch.setattr(route_module, "desktop_presence_mgr", mgr)
    app = FastAPI()
    app.include_router(route_module.router)
    client = TestClient(app)
    yield client, mgr
    client.close()


def _run(coro):
    return asyncio.run(coro)


# ── Capability / prompt ───────────────────────────────────────────────────────

def test_desktop_presence_capability_is_default_enabled_and_board_prompt(
    desktop_ws, isolated_data_dir
):
    item = capabilities.get_capability_def("desktop_presence")
    assert item is not None
    assert item.default_enabled is True
    assert capabilities.is_capability_enabled("desktop_presence") is True

    available, reason = capabilities.capability_available("desktop_presence")
    assert available is True
    assert reason == ""

    state = capabilities.capability_state(item)
    assert state["enabled"] is True
    assert state["available"] is True
    assert state["injected_now"] is True

    items = _run(capabilities.build_capability_prompt_items("小鬣狗"))
    matched = [entry for entry in items if "[桌面互动:" in entry]
    assert len(matched) == 1
    prompt = matched[0]
    assert len(prompt.splitlines()) <= 5
    assert "小鬣狗" in prompt
    assert "适用时机" in prompt
    assert "弹板" in prompt
    assert "休息" in prompt
    assert "涂鸦:" in prompt
    assert "[桌面互动:涂鸦|" in prompt
    assert "任意想画的画面" in prompt
    assert "实时手绘" in prompt
    assert "[桌面互动:抢鼠标|" in prompt
    assert "拉拽/拔河" in prompt
    assert "只移动不点击" in prompt
    assert "Esc" in prompt
    # NetEase action owned by #152 must not be advertised yet.
    assert "[桌面互动:放歌" not in prompt

    excluded = _run(
        capabilities.build_capability_prompt_items(
            "小鬣狗", excluded_capabilities={"desktop_presence"}
        )
    )
    assert not any("[桌面互动:" in entry for entry in excluded)


def test_desktop_presence_capability_toggle_and_offline_availability(
    desktop_ws, isolated_data_dir
):
    from routes.capabilities import update_capability

    toggled = _run(
        capabilities.build_capability_prompt_items("小鬣狗")
    )
    assert any("[桌面互动:" in entry for entry in toggled)

    res = _run(
        update_capability(
            "desktop_presence",
            SimpleNamespace(enabled=False),
        )
    )
    assert res["ok"] is True
    assert res["capability"]["enabled"] is False
    assert res["capability"]["injected_now"] is False
    assert any(
        event.get("type") == "desktop_presence_toggled"
        and event["data"]["enabled"] is False
        for event in desktop_ws.sent
    )

    items_off = _run(capabilities.build_capability_prompt_items("小鬣狗"))
    assert not any("[桌面互动:" in entry for entry in items_off)

    # Enabled again, but offline -> unavailable and prompt hidden.
    capabilities.set_capability_enabled("desktop_presence", True)
    ws_manager.disconnect(desktop_ws)
    available, reason = capabilities.capability_available("desktop_presence")
    assert available is False
    assert "不在线" in reason
    items_offline = _run(capabilities.build_capability_prompt_items("小鬣狗"))
    assert not any("[桌面互动:" in entry for entry in items_offline)


# ── Command parsing / manager ─────────────────────────────────────────────────

def test_board_command_parser_supports_text_shape_and_rest_mode():
    parsed = parse_desktop_command("弹板|少喝冰的|涂鸦:狐狸")
    assert parsed == {
        "action": "board",
        "payload": {
            "text": "少喝冰的",
            "shape": "fox",
            "subject": "狐狸",
            "rest_mode": False,
            "rest_message": "",
        },
    }
    rest = parse_desktop_command("留言|去休息|休息:喝水活动两分钟")
    assert rest["action"] == "board"
    assert rest["payload"]["text"] == "去休息"
    assert rest["payload"]["rest_mode"] is True
    assert rest["payload"]["rest_message"] == "喝水活动两分钟"

    only_shape = parse_desktop_command("board|shape:star")
    assert only_shape["payload"]["shape"] == "star"
    assert only_shape["payload"]["subject"] == "star"
    assert only_shape["payload"]["text"] == ""

    only_rest = parse_desktop_command("弹板|休息:该起来活动了")
    assert only_rest["payload"]["rest_mode"] is True
    assert only_rest["payload"]["rest_message"] == "该起来活动了"
    assert only_rest["payload"]["text"] == "该起来活动了"
    assert only_rest["payload"]["subject"] == ""
    assert only_rest["payload"]["shape"] == ""

    assert parse_desktop_command("") is None
    assert parse_desktop_command("弹板") is None
    assert parse_desktop_command("放歌|稻香 周杰伦") == {"action": "netease_play", "payload": {"keyword": "稻香 周杰伦"}}
    tug = parse_desktop_command("抢鼠标|拔河|别熬夜")
    assert tug == {
        "action": "mouse_tug",
        "payload": {"mode": "tug_of_war", "message": "别熬夜"},
    }
    assert resolve_shape_name("狐狸") == "fox"
    assert resolve_shape_name("不存在的形状") == ""


def test_doodle_command_parser_supports_preset_aliases_and_text():
    assert parse_desktop_command("涂鸦|heart") == {
        "action": "doodle",
        "payload": {"subject": "heart", "shape": "heart", "text": ""},
    }
    assert parse_desktop_command("涂鸦") == {
        "action": "doodle",
        "payload": {"subject": "", "shape": "", "text": ""},
    }
    clock = parse_desktop_command("屏幕涂鸦|clock|去休息")
    assert clock["action"] == "doodle"
    assert clock["payload"] == {"subject": "clock", "shape": "clock", "text": "去休息"}

    alias = parse_desktop_command("画画|小狐狸|早点睡")
    assert alias["payload"] == {"subject": "小狐狸", "shape": "fox", "text": "早点睡"}

    # A freehand subject is kept verbatim when it is not a preset alias.
    text_only = parse_desktop_command("涂鸦|记得喝水")
    assert text_only["payload"] == {
        "subject": "记得喝水",
        "shape": "记得喝水",
        "text": "",
    }

    ambiguous = parse_desktop_command("doodle|开心点")
    assert ambiguous["payload"] == {"subject": "开心点", "shape": "开心点", "text": ""}

    for alias, canonical in (
        ("爱心", "heart"),
        ("星星", "star"),
        ("小猫", "cat"),
        ("波浪", "wave"),
        ("时钟", "clock"),
        ("箭头", "arrow"),
    ):
        parsed = parse_desktop_command(f"涂鸦|{alias}")
        assert parsed["payload"]["subject"] == alias
        assert parsed["payload"]["shape"] == canonical
        assert parsed["payload"]["text"] == ""


def test_manager_doodle_dispatch_duration_notice_and_toggle(
    desktop_ws, tmp_path, isolated_data_dir, monkeypatch
):
    monkeypatch.setattr(
        desktop_presence,
        "_actor_display_name",
        lambda actor: {"aion": "Aion", "connor": "Connor", "user": "User"}.get(
            actor, actor
        ),
    )
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    notices: list[str] = []

    async def save_notice(text: str):
        notices.append(text)

    cleaned = _run(
        mgr.process_commands(
            "看右下角 [桌面互动:涂鸦|clock|去休息][桌面互动:涂鸦|heart]",
            sender="connor",
            save_system_message=save_notice,
        )
    )
    assert cleaned == "看右下角"
    commands = [m for m in desktop_ws.sent if m.get("type") == "desktop_command"]
    assert len(commands) == 1
    cmd = commands[0]["data"]
    assert cmd["action"] == "doodle"
    assert cmd["actor"] == "connor"
    assert cmd["actor_name"] == "Connor"
    assert cmd["shape"] == "clock"
    assert cmd["text"] == "去休息"
    assert cmd["doodle_title"] == "时钟"
    assert cmd["strokes"] and isinstance(cmd["strokes"][0], dict)
    assert cmd["strokes"][0]["points"]
    assert cmd["color"] == desktop_presence.ACTOR_COLORS["connor"]
    assert cmd["duration_sec"] == 12.0
    assert len(notices) == 1
    assert "在电脑屏幕上画了个时钟" in notices[0]
    assert "去休息" in notices[0]

    # duration_sec is clamped into the 4..20s window, and shape aliases resolve.
    desktop_ws.sent.clear()
    long_res = _run(
        mgr.execute_action(
            "doodle",
            actor="aion",
            payload={"shape": "狐狸", "text": "早点睡", "duration_sec": 50},
        )
    )
    assert long_res["ok"] is True
    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["shape"] == "fox"
    assert cmd["duration_sec"] == 20.0
    assert cmd["color"] == desktop_presence.ACTOR_COLORS["aion"]

    desktop_ws.sent.clear()
    short_res = _run(
        mgr.execute_action(
            "doodle",
            actor="aion",
            payload={"shape": "不存在的形状", "text": "陪着我", "duration_sec": 1},
        )
    )
    assert short_res["ok"] is True
    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["shape"] == "不存在的形状"
    assert cmd["doodle_title"] == "不存在的形状"
    assert cmd["strokes"] and isinstance(cmd["strokes"][0], dict)
    assert cmd["text"] == "陪着我"
    assert cmd["duration_sec"] == 4.0

    # Action toggle off: stripped, no dispatch, no notice. Manual/force bypasses it.
    desktop_ws.sent.clear()
    notices.clear()
    mgr.save_config({"enabled_actions": {"doodle": False}})
    cleaned = _run(
        mgr.process_commands(
            "关掉[桌面互动:涂鸦|heart]", sender="aion", save_system_message=save_notice
        )
    )
    assert cleaned == "关掉"
    assert desktop_ws.sent == []
    assert notices == []
    forced = _run(
        mgr.execute_action(
            "doodle", actor="aion", payload={"shape": "star"}, force=True
        )
    )
    assert forced["ok"] is True
    assert any(
        m.get("type") == "desktop_command" and m["data"]["action"] == "doodle"
        for m in desktop_ws.sent
    )

    # Capability off / offline: command is stripped without dispatch or notice.
    mgr.save_config({"enabled_actions": {"doodle": True}})
    desktop_ws.sent.clear()
    notices.clear()
    capabilities.set_capability_enabled("desktop_presence", False)
    cleaned = _run(
        mgr.process_commands(
            "能力关[桌面互动:涂鸦|heart]", sender="aion", save_system_message=save_notice
        )
    )
    assert cleaned == "能力关"
    assert desktop_ws.sent == []
    assert notices == []
    capabilities.set_capability_enabled("desktop_presence", True)

    ws_manager.disconnect(desktop_ws)
    desktop_ws.sent.clear()
    cleaned = _run(
        mgr.process_commands(
            "离线[桌面互动:涂鸦|heart]", sender="aion", save_system_message=save_notice
        )
    )
    assert cleaned == "离线"
    assert desktop_ws.sent == []
    assert notices == []


def test_doodle_command_does_not_touch_doodle_board_store(
    desktop_ws, tmp_path, isolated_data_dir
):
    import doodle_board

    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    with patch.object(doodle_board.doodle_board_store, "add_item") as mock_add:
        _run(mgr.process_commands("[桌面互动:涂鸦|star|晚安]", sender="aion"))
    mock_add.assert_not_called()


def test_manager_board_action_dispatch_and_notice(
    desktop_ws, tmp_path, isolated_data_dir, monkeypatch
):
    monkeypatch.setattr(
        desktop_presence,
        "_actor_display_name",
        lambda actor: {"aion": "Aion", "connor": "Connor", "user": "User"}.get(
            actor, actor
        ),
    )
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    notices: list[str] = []

    async def save_notice(text: str):
        notices.append(text)

    cleaned = _run(
        mgr.process_commands(
            "给你留个言。[桌面互动：弹板|少喝冰的|涂鸦:狐狸][桌面互动:弹板|第二条]",
            sender="aion",
            save_system_message=save_notice,
        )
    )
    assert cleaned == "给你留个言。"
    commands = [m for m in desktop_ws.sent if m.get("type") == "desktop_command"]
    assert len(commands) == 1
    cmd = commands[0]["data"]
    assert cmd["action"] == "board"
    assert cmd["actor"] == "aion"
    assert cmd["entries"][0]["text"] == "少喝冰的"
    assert cmd["shape"] == "fox"
    assert cmd["doodle_title"] == "小狐狸"
    assert cmd["strokes"] and isinstance(cmd["strokes"][0], dict)
    assert cmd["rest_mode"] is False
    assert len(notices) == 1
    assert "在电脑屏幕上甩了大字" in notices[0]
    assert "少喝冰的" in notices[0]
    assert "小狐狸" in notices[0]

    desktop_ws.sent.clear()
    notices.clear()
    cleaned = _run(
        mgr.process_commands(
            "快去喝水。[桌面互动:弹板|去喝口水|休息:站起来活动两分钟]",
            sender="connor",
            save_system_message=save_notice,
        )
    )
    assert cleaned == "快去喝水。"
    cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert cmd["action"] == "board"
    assert cmd["rest_mode"] is True
    assert cmd["rest_message"] == "站起来活动两分钟"
    assert "Connor" in notices[-1]
    assert "弹了休息提醒" in notices[-1]
    assert "去喝口水" in notices[-1]


def test_manager_safely_skips_unimplemented_offline_disabled_and_wrong_sender(
    desktop_ws, tmp_path, isolated_data_dir
):
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    notices: list[str] = []

    async def save_notice(text: str):
        notices.append(text)

    # Unknown action: stripped, no dispatch, no notice.
    cleaned = _run(
        mgr.process_commands(
            "好呀[桌面互动:未知动作|参数]晚安", sender="aion", save_system_message=save_notice
        )
    )
    assert cleaned == "好呀晚安"
    assert desktop_ws.sent == []
    assert notices == []

    # Unknown action first is skipped; the first valid action still runs.
    desktop_ws.sent.clear()
    cleaned = _run(
        mgr.process_commands(
            "前文[桌面互动:未知动作|参数][桌面互动:弹板|去喝水]",
            sender="aion",
            save_system_message=save_notice,
        )
    )
    assert cleaned == "前文"
    assert len([m for m in desktop_ws.sent if m.get("type") == "desktop_command"]) == 1
    assert notices[-1].count("去喝水") == 1

    # Wrong sender: stripped but never executed.
    desktop_ws.sent.clear()
    notices.clear()
    cleaned = _run(
        mgr.process_commands(
            "你好[桌面互动:弹板|不该出现]", sender="user", save_system_message=save_notice
        )
    )
    assert cleaned == "你好"
    assert desktop_ws.sent == []
    assert notices == []

    # Capability disabled: stripped but never executed.
    capabilities.set_capability_enabled("desktop_presence", False)
    cleaned = _run(
        mgr.process_commands(
            "关掉[桌面互动:弹板|不该出现]", sender="aion", save_system_message=save_notice
        )
    )
    assert cleaned == "关掉"
    assert desktop_ws.sent == []
    assert notices == []
    capabilities.set_capability_enabled("desktop_presence", True)

    # Offline: stripped but never executed.
    ws_manager.disconnect(desktop_ws)
    desktop_ws.sent.clear()
    cleaned = _run(
        mgr.process_commands(
            "离线[桌面互动:弹板|不该出现]", sender="aion", save_system_message=save_notice
        )
    )
    assert cleaned == "离线"
    assert desktop_ws.sent == []
    assert notices == []


def test_manager_board_reply_records_event_and_forwards_strokes(
    desktop_ws, tmp_path, isolated_data_dir, monkeypatch
):
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    append = AsyncMock(return_value={"scope": "chatroom", "target_id": "r1", "msg_id": "m1"})
    monkeypatch.setattr(desktop_presence, "_append_board_reply_to_chat", append)

    res = _run(mgr.handle_board_reply(text="回来啦，看到你们画的小狐狸了", strokes=[{"points": [[0, 0], [1, 1]]}]))
    assert res["ok"] is True
    assert res["desktop_only"] is True
    assert res["chat"]["scope"] == "chatroom"
    append.assert_awaited_once()
    assert append.await_args.kwargs["has_strokes"] is True
    assert "回来啦" in mgr.recent_context_text()

    append.reset_mock()
    empty = _run(mgr.handle_board_reply(text="", strokes=[{"points": [[0, 0]]}]))
    assert empty["ok"] is True
    assert empty["desktop_only"] is True
    append.assert_not_awaited()


def test_board_reply_writes_latest_group_room_else_latest_private_conversation(
    isolated_data_dir,
):
    import database

    _run(database.init_db())

    async def seed():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
                ("conv-old", "旧私聊", "m", 1.0, 1.0),
            )
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
                ("conv-new", "新私聊", "m", 2.0, 2.0),
            )
            await db.execute(
                "INSERT INTO chatroom_rooms (id, title, type, created_at, updated_at) VALUES (?,?,?,?,?)",
                ("group-1", "群聊", "group", 3.0, 3.0),
            )
            await db.commit()

    _run(seed())
    broadcast = AsyncMock()
    with patch.object(ws_manager, "broadcast", broadcast):
        result = _run(desktop_presence._append_board_reply_to_chat("桌面回信", has_strokes=False))
    assert result["scope"] == "chatroom"
    assert result["target_id"] == "group-1"
    assert any(call.args[0].get("type") == "chatroom_msg_created" for call in broadcast.await_args_list)

    async def rows():
        async with database.get_db() as db:
            cur = await db.execute("SELECT sender, content, attachments FROM chatroom_messages")
            return await cur.fetchall()

    chat_rows = _run(rows())
    assert len(chat_rows) == 1
    assert chat_rows[0][0] == "user"
    assert chat_rows[0][1] == "桌面回信"
    assert json.loads(chat_rows[0][2]) == [
        {"type": "desktop_board_reply", "has_strokes": False}
    ]

    async def remove_group():
        async with database.get_db() as db:
            await db.execute("DELETE FROM chatroom_rooms")
            await db.commit()

    _run(remove_group())
    broadcast.reset_mock()
    with patch.object(ws_manager, "broadcast", broadcast):
        result = _run(desktop_presence._append_board_reply_to_chat("私聊回信", has_strokes=True))
    assert result["scope"] == "private"
    assert result["target_id"] == "conv-new"
    assert any(call.args[0].get("type") == "msg_created" for call in broadcast.await_args_list)

    async def private_rows():
        async with database.get_db() as db:
            cur = await db.execute(
                "SELECT conv_id, role, content, attachments FROM messages ORDER BY created_at"
            )
            return await cur.fetchall()

    private_rows = _run(private_rows())
    assert len(private_rows) == 1
    assert private_rows[0][0] == "conv-new"
    assert private_rows[0][1] == "user"
    assert "私聊回信" in private_rows[0][2]
    assert "涂鸦了一笔" in private_rows[0][2]
    assert json.loads(private_rows[0][3])[0]["has_strokes"] is True


def test_manager_heartbeat_recent_context_and_status_payload(
    desktop_ws, tmp_path, isolated_data_dir
):
    now = {"value": 1000.0}
    mgr = DesktopPresenceManager(
        state_path=tmp_path / "desktop_presence.json", clock=lambda: now["value"]
    )
    mgr.handle_heartbeat(
        {
            "idle_seconds": 5,
            "active_work_seconds": 80 * 60,
            "foreground_process": "Code.exe",
            "foreground_title": "work" * 80,
            "is_fullscreen": False,
            "cloudmusic_playing": False,
        }
    )
    assert mgr.telemetry["idle_seconds"] == 5.0
    assert mgr.telemetry["foreground_process"] == "Code.exe"
    assert len(mgr.telemetry["foreground_title"]) == 140
    assert mgr.telemetry["updated_at"] == 1000.0

    mgr._record_event("board", actor="aion", summary="Aion 在屏幕上弹了大字")
    ctx = mgr.recent_context_text()
    assert "近期桌面互动" in ctx
    assert "弹了大字" in ctx
    assert "连续在电脑前活跃约 80 分钟" in ctx

    # Freshness uses the injected clock (older than 30 minutes drops out).
    now["value"] = 3000.0
    assert "弹了大字" not in mgr.recent_context_text()

    status = mgr.status_payload()
    assert status["enabled"] is True
    assert status["online"] is True
    assert status["client"]["platform"] == "win32"
    assert status["config"]["enabled_actions"]["board"] is True
    assert status["telemetry"]["active_work_seconds"] == 4800.0
    assert status["recent_events"][-1]["summary"].endswith("弹了大字")

    ws_manager.disconnect(desktop_ws)
    assert mgr.status_payload()["online"] is False
    assert mgr.recent_context_text() == ""


def test_manager_state_path_is_resolved_lazily_under_data_dir(
    isolated_data_dir, tmp_path
):
    import config

    mgr = DesktopPresenceManager()
    mgr.save_config({"enabled_actions": {"board": False}})
    saved_path = config.DATA_DIR / "desktop_presence.json"
    assert saved_path.exists()
    stored = json.loads(saved_path.read_text(encoding="utf-8"))
    assert stored["enabled_actions"]["board"] is False
    # Writing is atomic and corrupt state falls back to defaults.
    saved_path.write_text("{broken", encoding="utf-8")
    assert mgr.get_config()["enabled_actions"]["board"] is True


def test_manager_has_no_automatic_background_triggers(tmp_path):
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    assert not hasattr(mgr, "start")
    assert not hasattr(mgr, "_loop")
    assert not hasattr(mgr, "tick_once")


def test_handle_heartbeat_and_rest_event_are_ignored_when_offline_or_invalid(
    tmp_path, isolated_data_dir, desktop_ws
):
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    mgr.handle_heartbeat("not-a-dict")
    assert mgr.telemetry["updated_at"] == 0.0

    res = _run(mgr.handle_desktop_event({"kind": "rest_accepted"}))
    assert res["ok"] is True
    assert mgr.recent_events[-1]["kind"] == "rest_accepted"
    assert "马上去歇会儿" in mgr.recent_events[-1]["summary"]

    # Mouse escape events are recorded as user reclaiming control.
    before = len(mgr.recent_events)
    res = _run(mgr.handle_desktop_event({"kind": "mouse_escaped"}))
    assert res["ok"] is True
    assert len(mgr.recent_events) == before + 1
    assert mgr.recent_events[-1]["kind"] == "mouse_escaped"
    assert "Esc" in mgr.recent_events[-1]["summary"]


# ── ConnectionManager desktop registry ────────────────────────────────────────

def test_connection_manager_desktop_registry_and_broadcast_cleanup():
    cm = ConnectionManager()
    first = _FakeWs()
    second = _FakeWs()
    dead = _FakeWs(fail=True)
    for ws in (first, second, dead):
        cm.active.append(ws)

    cm.set_desktop_state(first, {"platform": "win32", "version": 1})
    cm.set_desktop_state(second, {"platform": "win32", "version": 2})
    cm.set_desktop_state(dead, {"platform": "win32", "version": 3})
    assert cm.has_active_desktop() is True
    info = cm.desktop_client_info()
    assert info["version"] == 3

    # A disconnected desktop is no longer active or selected.
    cm.disconnect(dead)
    assert dead not in cm.desktop_clients
    assert cm.desktop_client_info()["version"] == 2

    sent = _run(cm.send_to_desktop({"type": "desktop_command", "data": {"action": "board"}}))
    assert sent == 2
    assert first.sent[-1]["data"]["action"] == "board"
    assert second.sent[-1]["data"]["action"] == "board"

    # A send failure drops the stale client so later broadcasts do not stall.
    cm.active.append(dead)
    cm.set_desktop_state(dead, {"platform": "win32", "version": 4})
    sent = _run(cm.send_to_desktop({"type": "desktop_command", "data": {"action": "board"}}))
    assert sent == 2
    assert dead not in cm.desktop_clients
    assert dead not in cm.active

    cm.disconnect(first)
    cm.disconnect(second)
    assert cm.has_active_desktop() is False
    assert _run(cm.send_to_desktop({"type": "ping"})) == 0


# ── HTTP routes ───────────────────────────────────────────────────────────────

def test_routes_status_config_and_trigger_board(
    route_client, desktop_ws, isolated_data_dir
):
    client, mgr = route_client
    status = client.get("/api/desktop-presence/status")
    assert status.status_code == 200
    payload = status.json()
    assert payload["online"] is True
    assert payload["enabled"] is True
    assert payload["client"]["platform"] == "win32"

    updated = client.put(
        "/api/desktop-presence/config",
        json={"enabled_actions": {"board": False}, "dnd_processes": [" Zoom.exe "]},
    )
    assert updated.status_code == 200
    cfg = updated.json()["config"]
    assert cfg["enabled_actions"]["board"] is False
    assert cfg["dnd_processes"] == ["zoom.exe"]
    assert any(
        event.get("type") == "desktop_presence_config_changed"
        for event in desktop_ws.sent
    )

    desktop_ws.sent.clear()
    # Manual trigger is forced even when the capability switch is off.
    capabilities.set_capability_enabled("desktop_presence", False)
    triggered = client.post(
        "/api/desktop-presence/trigger",
        json={
            "action": "board",
            "actor": "connor",
            "text": "去喝水",
            "duo_text": "我也来提醒一句",
            "shape": "狐狸",
            "rest_mode": True,
            "rest_message": "休息两分钟",
        },
    )
    assert triggered.status_code == 200
    body = triggered.json()
    assert body["ok"] is True
    assert body["delivered"] == 1
    cmd = next(
        m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command"
    )
    assert cmd["action"] == "board"
    assert cmd["shape"] == "fox"
    assert cmd["doodle_title"] == "小狐狸"
    assert cmd["rest_mode"] is True
    assert cmd["rest_message"] == "休息两分钟"
    assert [entry["actor"] for entry in cmd["entries"]] == ["aion", "connor"]
    assert [entry["text"] for entry in cmd["entries"]] == ["去喝水", "我也来提醒一句"]
    assert cmd["strokes"] and isinstance(cmd["strokes"][0], dict)


def test_routes_trigger_skips_unimplemented_and_offline_actions(route_client):
    client, mgr = route_client
    # No desktop registered -> offline skip without an error 400.
    offline = client.post("/api/desktop-presence/trigger", json={"action": "board", "text": "hi"})
    assert offline.status_code == 200
    assert offline.json()["ok"] is False
    assert offline.json()["skipped"] == "desktop_offline"

    ws = _FakeWs()
    ws_manager.active.append(ws)
    ws_manager.set_desktop_state(ws, {"platform": "win32"})
    try:
        unknown = client.post(
            "/api/desktop-presence/trigger", json={"action": "explode"}
        )
        assert unknown.status_code == 400
        assert ws.sent == []
    finally:
        ws_manager.disconnect(ws)


def test_routes_trigger_doodle_forwards_shape_text_and_duration(
    route_client, desktop_ws, isolated_data_dir
):
    client, mgr = route_client
    triggered = client.post(
        "/api/desktop-presence/trigger",
        json={
            "action": "doodle",
            "actor": "connor",
            "shape": "狐狸",
            "text": "记得喝水",
            "duration_sec": 7.5,
        },
    )
    assert triggered.status_code == 200
    body = triggered.json()
    assert body["ok"] is True
    assert body["delivered"] == 1
    assert body["action"] == "doodle"
    cmd = next(
        m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command"
    )
    assert cmd["action"] == "doodle"
    assert cmd["actor"] == "connor"
    assert cmd["shape"] == "fox"
    assert cmd["doodle_title"] == "小狐狸"
    assert cmd["text"] == "记得喝水"
    assert cmd["duration_sec"] == 7.5
    assert cmd["strokes"] and isinstance(cmd["strokes"][0], dict)

    # Missing duration uses default 12s; oversized duration is clamped to 20s.
    desktop_ws.sent.clear()
    defaulted = client.post(
        "/api/desktop-presence/trigger",
        json={"action": "doodle", "shape": "star", "text": "晚安"},
    )
    assert defaulted.status_code == 200
    cmd = next(
        m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command"
    )
    assert cmd["duration_sec"] == 12.0

    desktop_ws.sent.clear()
    clamped = client.post(
        "/api/desktop-presence/trigger",
        json={"action": "doodle", "shape": "heart", "duration_sec": 99},
    )
    assert clamped.status_code == 200
    cmd = next(
        m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command"
    )
    assert cmd["duration_sec"] == 20.0

    # Route config persists enabled_actions.doodle.
    updated = client.put(
        "/api/desktop-presence/config",
        json={"enabled_actions": {"doodle": False}},
    )
    assert updated.status_code == 200
    assert updated.json()["config"]["enabled_actions"]["doodle"] is False
    assert mgr.get_config()["enabled_actions"]["doodle"] is False


def test_route_board_reply_forwards_and_empty_text_is_safe(
    route_client, desktop_ws, isolated_data_dir, monkeypatch
):
    client, mgr = route_client
    append = AsyncMock(return_value={"scope": "private", "target_id": "c1", "msg_id": "m1"})
    monkeypatch.setattr(desktop_presence, "_append_board_reply_to_chat", append)

    response = client.post(
        "/api/desktop-presence/board-reply",
        json={"text": "回来啦", "strokes": [{"points": [[0.1, 0.2], [0.3, 0.4]]}]},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["desktop_only"] is True
    append.assert_awaited_once()
    assert append.await_args.args[0] == "回来啦"
    assert append.await_args.kwargs["has_strokes"] is True
    assert "回来啦" in mgr.recent_context_text()

    append.reset_mock()
    empty = client.post("/api/desktop-presence/board-reply", json={"text": "", "strokes": []})
    assert empty.status_code == 200
    assert empty.json()["ok"] is True
    assert empty.json()["desktop_only"] is True
    append.assert_not_awaited()


# ── WebSocket endpoint wiring ─────────────────────────────────────────────────

class _ScriptedWs:
    def __init__(self, messages: list[dict]):
        self.messages = [json.dumps(item, ensure_ascii=False) for item in messages]
        self.sent: list[dict] = []
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        from fastapi import WebSocketDisconnect

        if not self.messages:
            raise WebSocketDisconnect()
        return self.messages.pop(0)

    async def send_text(self, text: str):
        self.sent.append(json.loads(text))


def test_main_websocket_wires_desktop_state_heartbeat_event_and_capability_broadcast(
    isolated_data_dir, tmp_path, monkeypatch
):
    import main

    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    monkeypatch.setattr(main, "desktop_presence_mgr", mgr)
    broadcast = AsyncMock()
    monkeypatch.setattr(main.manager, "broadcast", broadcast)

    socket = _ScriptedWs(
        [
            {"type": "desktop_state", "enabled": True, "data": {"platform": "win32"}},
            {
                "type": "desktop_heartbeat",
                "data": {
                    "idle_seconds": 3,
                    "active_work_seconds": 120,
                    "foreground_process": "Code.exe",
                    "foreground_title": "repo",
                    "is_fullscreen": False,
                },
            },
            {"type": "desktop_event", "data": {"kind": "rest_accepted"}},
        ]
    )
    _run(main.websocket_endpoint(socket))

    assert socket.accepted is True
    assert mgr.telemetry["foreground_process"] == "Code.exe"
    assert mgr.telemetry["idle_seconds"] == 3.0
    assert any(event["kind"] == "rest_accepted" for event in mgr.recent_events)
    assert socket not in main.manager.desktop_clients
    assert socket not in main.manager.active

    # Connecting desktop receives the persisted quiet/DND config for tray sync.
    config_pushes = [
        event
        for event in socket.sent
        if event.get("type") == "desktop_presence_config_changed"
    ]
    assert len(config_pushes) == 1
    assert "quiet_until" in config_pushes[0]["data"]
    assert "dnd_processes" in config_pushes[0]["data"]

    capability_events = [
        call.args[0]
        for call in broadcast.await_args_list
        if call.args and call.args[0].get("type") == "capability_config_changed"
    ]
    assert len(capability_events) == 2
    assert all(
        event["data"] == {"key": "desktop_presence"} for event in capability_events
    )


# ── Command stripping across filters and context ─────────────────────────────

def test_tts_stream_and_search_filters_strip_desktop_commands():
    import tts
    import safe_live_stream
    import web_search
    from context_builder import strip_tool_commands

    assert tts._strip_tags("快去喝水！[桌面互动:抢鼠标|拔河|别熬夜了]") == "快去喝水！"
    assert tts._strip_tags("给你听歌[桌面互动:弹板|去休息") == "给你听歌"
    assert tts._strip_tags("晚安[桌面互动:涂鸦|star|早点睡]") == "晚安"
    assert tts._strip_tags("未完[桌面互动:涂鸦|heart") == "未完"

    sf = safe_live_stream.KnownCommandStreamFilter()
    out = (
        sf.feed("好的呀")
        + sf.feed("[桌面")
        + sf.feed("互动:弹板|去休息]")
        + sf.feed("早点睡")
        + sf.finish()[0]
    )
    assert out == "好的呀早点睡"

    sf_doodle = safe_live_stream.KnownCommandStreamFilter()
    out_doodle = (
        sf_doodle.feed("画好了")
        + sf_doodle.feed("[桌面互")
        + sf_doodle.feed("动:涂鸦|heart]")
        + sf_doodle.feed("看屏幕")
        + sf_doodle.finish()[0]
    )
    assert out_doodle == "画好了看屏幕"

    wf = web_search.WebCommandStreamFilter()
    wout = wf.feed("看屏幕") + wf.feed("[桌面互") + wf.feed("动:弹板|去休息]") + wf.flush()
    assert wout == "看屏幕"

    wf_doodle = web_search.WebCommandStreamFilter()
    wout_doodle = (
        wf_doodle.feed("找一下")
        + wf_doodle.feed("[桌面互动:涂鸦|")
        + wf_doodle.feed("clock]")
        + wf_doodle.flush()
    )
    assert wout_doodle == "找一下"

    assert strip_tool_commands("你好[桌面互动:弹板|去喝水]呀") == "你好呀"
    assert strip_tool_commands("[桌面互动：弹板|全角冒号]") == ""

    from services.chat_context import _visible_ai_text

    assert _visible_ai_text("正文[桌面互动:弹板|隐藏]结束") == "正文结束"


def test_wakeup_injection_helpers_respect_toggle_offline_and_dedup(
    desktop_ws, tmp_path, isolated_data_dir, monkeypatch
):
    mgr = DesktopPresenceManager(
        state_path=tmp_path / "desktop_presence.json", clock=lambda: 1000.0
    )
    monkeypatch.setattr(desktop_presence, "desktop_presence_mgr", mgr)
    mgr._record_event("board", actor="aion", summary="桌面弹了大字")
    mgr.handle_heartbeat({"idle_seconds": 5, "active_work_seconds": 100})

    messages = [
        {"role": "user", "content": "人设"},
        {"role": "user", "content": "[监控触发] 检查一下"},
    ]
    desktop_presence.inject_desktop_presence_ability(messages, "小鬣狗")
    assert len(messages) == 4
    assert messages[1]["role"] == "user"
    assert "[系统能力 - 桌面互动]" in messages[1]["content"]
    assert "[桌面互动:弹板" in messages[1]["content"]
    assert "桌面弹了大字" in messages[1]["content"]
    assert messages[2]["role"] == "assistant"

    desktop_presence.inject_desktop_presence_ability(messages, "小鬣狗")
    assert len(messages) == 4

    block = desktop_presence.build_desktop_presence_wakeup_block("小鬣狗")
    assert "桌面弹了大字" in block
    assert "小鬣狗" in block

    capabilities.set_capability_enabled("desktop_presence", False)
    msgs_off = [{"role": "user", "content": "触发"}]
    desktop_presence.inject_desktop_presence_ability(msgs_off, "小鬣狗")
    assert len(msgs_off) == 1
    assert desktop_presence.build_desktop_presence_wakeup_block("小鬣狗") == ""

    capabilities.set_capability_enabled("desktop_presence", True)
    ws_manager.disconnect(desktop_ws)
    msgs_offline = [{"role": "user", "content": "触发"}]
    desktop_presence.inject_desktop_presence_ability(msgs_offline, "小鬣狗")
    assert len(msgs_offline) == 1
    assert desktop_presence.build_desktop_presence_wakeup_block("小鬣狗") == ""


def test_context_builder_injects_recent_desktop_context_only_when_enabled_online(
    desktop_ws, tmp_path, isolated_data_dir, monkeypatch
):
    import context_builder

    mgr = DesktopPresenceManager(
        state_path=tmp_path / "desktop_presence.json", clock=lambda: 1000.0
    )
    monkeypatch.setattr(desktop_presence, "desktop_presence_mgr", mgr)
    mgr._record_event("board", actor="aion", summary="测试桌面惊喜")

    with patch("context_builder.get_active_schedules", new=AsyncMock(return_value=[])), \
         patch("context_builder.build_routine_prompt", new=AsyncMock(return_value="")):
        block = _run(context_builder.build_ability_block("小鬣狗"))
    assert "测试桌面惊喜" in block
    assert "[桌面互动:弹板" in block

    capabilities.set_capability_enabled("desktop_presence", False)
    with patch("context_builder.get_active_schedules", new=AsyncMock(return_value=[])), \
         patch("context_builder.build_routine_prompt", new=AsyncMock(return_value="")):
        block_off = _run(context_builder.build_ability_block("小鬣狗"))
    assert "测试桌面惊喜" not in block_off
    assert "[桌面互动:弹板" not in block_off


# ── Private reply paths / system notice helper ───────────────────────────────

@pytest.fixture
def desktop_session(isolated_data_dir, tmp_path, monkeypatch):
    mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
    monkeypatch.setattr(desktop_presence, "desktop_presence_mgr", mgr)
    ws = _FakeWs()
    ws_manager.active.append(ws)
    ws_manager.set_desktop_state(ws, {"platform": "win32"})
    yield mgr, ws
    ws_manager.disconnect(ws)


def _sse_events(raw: str) -> list[dict]:
    events = []
    for block in raw.split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        for line in block.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload:
                events.append(json.loads(payload))
    return events


def _fetchall(query: str, params: tuple = ()):
    import database

    async def run():
        async with database.get_db() as db:
            cursor = await db.execute(query, params)
            return await cursor.fetchall()

    return _run(run())


def _desktop_system_notice(conv_id: str, ai_msg_id: str) -> tuple[str, list[dict]]:
    rows = _fetchall(
        "SELECT role, content, attachments FROM messages WHERE conv_id=?",
        (conv_id,),
    )
    notices = []
    for role, content, attachments in rows:
        if role != "system":
            continue
        parsed = json.loads(attachments or "[]")
        if {"type": "system_notice_order", "after_msg_id": ai_msg_id} in parsed:
            notices.append((content, parsed))
    assert len(notices) == 1, rows
    content, parsed = notices[0]
    assert {"type": "system_model_context"} in parsed
    return content, parsed


def test_desktop_presence_sys_msg_persists_ordered_model_context(
    isolated_data_dir,
):
    import database
    from services.chat_commands import desktop_presence_sys_msg

    _run(database.init_db())
    broadcast = AsyncMock()
    with patch.object(ws_manager, "broadcast", broadcast):
        _run(desktop_presence_sys_msg("conv-1", "🖥️ 提示", after_msg_id="msg-ai"))
    rows = _fetchall(
        "SELECT role, content, attachments FROM messages WHERE conv_id=?",
        ("conv-1",),
    )
    assert len(rows) == 1
    assert rows[0][0] == "system"
    assert rows[0][1] == "🖥️ 提示"
    assert json.loads(rows[0][2]) == [
        {"type": "system_model_context"},
        {"type": "system_notice_order", "after_msg_id": "msg-ai"},
    ]
    event = broadcast.await_args.args[0]
    assert event["type"] == "msg_created"
    assert event["data"]["role"] == "system"


def test_private_send_executes_board_command_and_strips_visible_stream(
    smoke_app, smoke_fake_providers, desktop_session
):
    mgr, ws = desktop_session
    fakes = smoke_fake_providers
    fakes.reply_chunks = ("先去喝水。", "[桌面互动:弹板|快去喝水|涂鸦:fox]")
    created = smoke_app.post("/api/conversations", json={"title": "desktop-send"})
    assert created.status_code == 200
    conv_id = created.json()["id"]

    response = smoke_app.post(
        f"/api/conversations/{conv_id}/send",
        json={"content": "在吗", "fast_mode": True},
    )
    assert response.status_code == 200
    events = _sse_events(response.text)
    chunks = "".join(event["content"] for event in events if event.get("type") == "chunk")
    assert chunks == "先去喝水。"
    assert "[桌面互动" not in chunks

    start = next(event for event in events if event.get("type") == "start")
    ai_msg_id = start["id"]
    rows = _fetchall(
        "SELECT id, role, content FROM messages WHERE conv_id=?",
        (conv_id,),
    )
    assistant = next(row for row in rows if row[0] == ai_msg_id)
    assert assistant[1] == "assistant"
    assert assistant[2] == "先去喝水。"
    notice, _ = _desktop_system_notice(conv_id, ai_msg_id)
    assert "在电脑屏幕上甩了大字" in notice
    assert "快去喝水" in notice
    assert "小狐狸" in notice

    cmd = next(m["data"] for m in ws.sent if m.get("type") == "desktop_command")
    assert cmd["action"] == "board"
    assert cmd["entries"][0]["text"] == "快去喝水"
    assert cmd["shape"] == "fox"
    assert cmd["doodle_title"] == "小狐狸"
    assert cmd["strokes"] and isinstance(cmd["strokes"][0], dict)


def test_private_regenerate_edit_and_read_stamp_paths_process_desktop_commands(
    smoke_app, smoke_fake_providers, desktop_session
):
    _mgr, ws = desktop_session
    fakes = smoke_fake_providers
    conv_id = smoke_app.post("/api/conversations", json={"title": "desktop-paths"}).json()["id"]

    # Baseline send (no command) to get a user turn for edit-resend and an
    # assistant turn for regenerate.
    fakes.reply_chunks = ("旧回复。",)
    assert smoke_app.post(
        f"/api/conversations/{conv_id}/send",
        json={"content": "第一句", "fast_mode": True},
    ).status_code == 200
    rows = _fetchall(
        "SELECT id, role FROM messages WHERE conv_id=? ORDER BY rowid", (conv_id,)
    )
    user_msg_id = next(row[0] for row in rows if row[1] == "user")

    # Regenerate
    ws.sent.clear()
    fakes.reply_chunks = ("重新生成。", "[桌面互动:弹板|重新提醒]")
    response = smoke_app.post(
        f"/api/conversations/{conv_id}/regenerate",
        params={"context_limit": 10, "fast_mode": True},
    )
    assert response.status_code == 200
    events = _sse_events(response.text)
    regen_id = next(event["id"] for event in events if event.get("type") == "start")
    assert "".join(
        event["content"] for event in events if event.get("type") == "chunk"
    ) == "重新生成。"
    notice, _ = _desktop_system_notice(conv_id, regen_id)
    assert "重新提醒" in notice
    assert any(
        m.get("type") == "desktop_command" and m["data"]["entries"][0]["text"] == "重新提醒"
        for m in ws.sent
    )

    # Edit-resend
    ws.sent.clear()
    fakes.reply_chunks = ("编辑好了。", "[桌面互动:弹板|编辑提醒]")
    with patch("memory.get_embedding", AsyncMock(return_value=None)):
        response = smoke_app.post(
            f"/api/messages/{user_msg_id}/edit-resend",
            json={"content": "编辑后的第一句"},
        )
    assert response.status_code == 200
    events = _sse_events(response.text)
    edit_id = next(event["id"] for event in events if event.get("type") == "start")
    assert "".join(
        event["content"] for event in events if event.get("type") == "chunk"
    ) == "编辑好了。"
    notice, _ = _desktop_system_notice(conv_id, edit_id)
    assert "编辑提醒" in notice
    assert any(
        m.get("type") == "desktop_command" and m["data"]["entries"][0]["text"] == "编辑提醒"
        for m in ws.sent
    )

    # Read-stamp
    ws.sent.clear()
    import time

    stamp_id = "msg-stamp-target"
    _run_db_insert_assistant(conv_id, stamp_id, "晚安", time.time())
    fakes.reply_chunks = ("看到了。", "[桌面互动:弹板|已阅提醒]")
    response = smoke_app.post(
        f"/api/messages/{stamp_id}/user-read-stamp", json={}
    )
    assert response.status_code == 200
    events = _sse_events(response.text)
    stamp_ai_id = next(event["id"] for event in events if event.get("type") == "start")
    assert "".join(
        event["content"] for event in events if event.get("type") == "chunk"
    ) == "看到了。"
    notice, _ = _desktop_system_notice(conv_id, stamp_ai_id)
    assert "已阅提醒" in notice
    assert any(
        m.get("type") == "desktop_command" and m["data"]["entries"][0]["text"] == "已阅提醒"
        for m in ws.sent
    )


def _run_db_insert_assistant(conv_id: str, msg_id: str, content: str, created_at: float):
    import database

    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) "
                "VALUES (?,?,?,?,?,?)",
                (msg_id, conv_id, "assistant", content, created_at, "[]"),
            )
            await db.commit()

    _run(run())


# ── Chatroom / background / autonomy paths ───────────────────────────────────

def test_chatroom_commands_execute_board_and_emit_chatroom_system_notice(
    desktop_session, isolated_data_dir, monkeypatch
):
    mgr, ws = desktop_session
    from services import chatroom_turn_commands as chatroom

    async def passthrough(text, *args, **kwargs):
        return text

    notices: list[tuple] = []

    async def save_sys(room_id, text, _q, after_msg_id=None):
        notices.append((room_id, text, after_msg_id))

    async def no_lounge(text, *args, **kwargs):
        return text, []

    async def no_wechat(text, *args, **kwargs):
        return text, []

    monkeypatch.setattr(chatroom, "_chatroom_sys_msg", save_sys)
    monkeypatch.setattr(chatroom, "handle_lounge_visit_commands", no_lounge)
    monkeypatch.setattr(chatroom, "process_wechat_outbound_commands", no_wechat)
    monkeypatch.setattr(chatroom, "process_ambience_commands", passthrough)

    queue = asyncio.Queue()
    cleaned, triggered = _run(
        chatroom._process_chatroom_commands(
            "轮到你了。[桌面互动:弹板|群里提醒|涂鸦:heart]",
            "room-1",
            "aion",
            "cm-ai-1",
            queue,
            user_text="你好",
        )
    )
    assert cleaned == "轮到你了。"
    cmd = next(m["data"] for m in ws.sent if m.get("type") == "desktop_command")
    assert cmd["action"] == "board"
    assert cmd["actor"] == "aion"
    assert cmd["entries"][0]["text"] == "群里提醒"
    assert cmd["shape"] == "heart"
    assert notices == [
        (
            "room-1",
            "🖥️ Aion在电脑屏幕上甩了大字：「群里提醒」（附带爱心涂鸦）",
            "cm-ai-1",
        )
    ] or (
        notices
        and notices[0][0] == "room-1"
        and "群里提醒" in notices[0][1]
        and notices[0][2] == "cm-ai-1"
    )

    # Offline: the tag is stripped without dispatch or system notice.
    ws.sent.clear()
    notices.clear()
    ws_manager.disconnect(ws)
    cleaned, _ = _run(
        chatroom._process_chatroom_commands(
            "离线[桌面互动:弹板|不该出现]",
            "room-1",
            "aion",
            "cm-ai-2",
            queue,
            user_text="你好",
        )
    )
    assert cleaned == "离线"
    assert ws.sent == []
    assert notices == []


def test_background_reply_commands_execute_board_for_chatroom_and_private(
    desktop_session, isolated_data_dir, monkeypatch
):
    mgr, ws = desktop_session
    import schedule
    import services.chat_commands as chat_commands

    async def passthrough(text, *args, **kwargs):
        return text

    async def no_supervision(text, **kwargs):
        return text, None

    monkeypatch.setattr("svakom_ai.process_commands", passthrough)
    monkeypatch.setattr("services.chat_commands.process_home_commands", passthrough)
    monkeypatch.setattr(schedule, "_process_background_wechat_commands", passthrough)
    monkeypatch.setattr(schedule, "process_pat_commands", passthrough)
    monkeypatch.setattr(schedule, "process_rps_commands", passthrough)
    monkeypatch.setattr(schedule, "process_game_invites", passthrough)
    monkeypatch.setattr(schedule, "process_ambience_commands", passthrough)
    monkeypatch.setattr(schedule, "process_compositions", passthrough)
    monkeypatch.setattr(schedule, "process_band_vibration", passthrough)
    monkeypatch.setattr(schedule, "process_hug_pillow_commands", passthrough)
    monkeypatch.setattr(schedule, "process_schedule_commands", passthrough)
    monkeypatch.setattr("app_supervision_ai.queue_app_supervision_reply_command", no_supervision)
    monkeypatch.setattr("app_supervision_ai.broadcast_app_supervision_command", AsyncMock())
    monkeypatch.setattr("widget_control.process_widget_control_commands", passthrough)

    chatroom_notices = []

    async def save_chatroom_sys(room_id, text, after_msg_id=None):
        chatroom_notices.append((room_id, text, after_msg_id))

    monkeypatch.setattr(schedule, "_chatroom_sys_msg", save_chatroom_sys)
    cleaned = _run(
        schedule._process_background_reply_commands(
            "后台提醒。[桌面互动:弹板|后台弹板]",
            target={"type": "chatroom", "room_id": "room-1"},
            conv_id=None,
            sender="connor",
            ai_msg_id="msg-bg-1",
        )
    )
    assert cleaned == "后台提醒。"
    assert chatroom_notices
    assert chatroom_notices[0][0] == "room-1"
    assert "后台弹板" in chatroom_notices[0][1]
    assert chatroom_notices[0][2] == "msg-bg-1"
    assert any(
        m.get("type") == "desktop_command"
        and m["data"]["entries"][0]["text"] == "后台弹板"
        for m in ws.sent
    )

    ws.sent.clear()
    private_notices = []

    async def save_private_sys(conv_id, text, after_msg_id=None):
        private_notices.append((conv_id, text, after_msg_id))

    monkeypatch.setattr(chat_commands, "desktop_presence_sys_msg", save_private_sys)
    cleaned = _run(
        schedule._process_background_reply_commands(
            "私聊提醒。[桌面互动:弹板|位置提醒]",
            target={"type": "private"},
            conv_id="conv-1",
            sender="aion",
            ai_msg_id="msg-bg-2",
        )
    )
    assert cleaned == "私聊提醒。"
    assert private_notices
    assert private_notices[0][0] == "conv-1"
    assert "位置提醒" in private_notices[0][1]
    assert private_notices[0][2] == "msg-bg-2"
    assert any(
        m.get("type") == "desktop_command"
        and m["data"]["entries"][0]["text"] == "位置提醒"
        for m in ws.sent
    )


def test_autonomy_messages_execute_and_strip_desktop_commands(
    desktop_session, isolated_data_dir, monkeypatch
):
    import autonomy
    import schedule

    mgr, ws = desktop_session
    saved_calls = []

    async def fake_save(room_id, sender, content, **kwargs):
        saved_calls.append((room_id, sender, content, kwargs))
        return {"id": "cm_auto_1", "room_id": room_id, "sender": sender, "content": content}

    sys_calls = []

    async def fake_sys(room_id, content, after_msg_id=None):
        sys_calls.append((room_id, content, after_msg_id))

    monkeypatch.setattr(
        "services.chatroom_ai_turns._save_msg",
        AsyncMock(side_effect=fake_save),
    )
    monkeypatch.setattr(schedule, "_chatroom_sys_msg", fake_sys)
    saved = _run(
        autonomy._save_autonomy_chatroom_message(
            "r1", "aion", "休息一下 [桌面互动:弹板|快去喝水]"
        )
    )
    assert saved["content"] == "休息一下"
    assert saved_calls[-1][2] == "休息一下"
    assert sys_calls and "快去喝水" in sys_calls[-1][1]
    assert sys_calls[-1][2] == saved_calls[-1][3]["msg_id"]
    assert any(
        m.get("type") == "desktop_command"
        and m["data"]["entries"][0]["text"] == "快去喝水"
        for m in ws.sent
    )

    # Disabled capability: strip without executing or emitting a notice.
    ws.sent.clear()
    sys_calls.clear()
    capabilities.set_capability_enabled("desktop_presence", False)
    saved = _run(
        autonomy._save_autonomy_chatroom_message(
            "r1", "aion", "喝水 [桌面互动:弹板|快去喝水]"
        )
    )
    assert saved["content"] == "喝水"
    assert ws.sent == []
    assert sys_calls == []



def test_autonomy_private_message_executes_board_and_records_ordered_notice(
    desktop_session, isolated_data_dir, monkeypatch
):
    import autonomy
    import database

    _mgr, ws = desktop_session
    _run(database.init_db())

    async def fake_latest(*args, **kwargs):
        return ("conv-auto", "m")

    monkeypatch.setattr(autonomy, "_latest_conversation", fake_latest)
    monkeypatch.setattr("routes.files.export_conversation", AsyncMock())
    broadcast = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast", broadcast)

    saved = _run(
        autonomy._save_aion_private_message(
            "休息一下 [桌面互动:弹板|自主提醒]",
            auto_tts=False,
            model_key="m",
        )
    )
    assert saved["content"] == "休息一下"
    rows = _fetchall(
        "SELECT id, role, content, attachments FROM messages WHERE conv_id=?",
        ("conv-auto",),
    )
    assistant = next(row for row in rows if row[0] == saved["id"])
    assert assistant[1] == "assistant"
    assert assistant[2] == "休息一下"
    notice, attachments = _desktop_system_notice("conv-auto", saved["id"])
    assert "自主提醒" in notice
    assert {"type": "system_model_context"} in attachments
    assert any(
        m.get("type") == "desktop_command"
        and m["data"]["entries"][0]["text"] == "自主提醒"
        for m in ws.sent
    )

def test_background_prompt_wiring_mentions_desktop_ability():
    from pathlib import Path

    root = Path(__file__).resolve().parent
    schedule_source = (root / "schedule.py").read_text(encoding="utf-8")
    camera_source = "\n".join(
        (root / "camera" / name).read_text(encoding="utf-8")
        for name in ("wake.py", "wake_core.py")
    )
    location_source = (root / "location.py").read_text(encoding="utf-8")
    planner_source = (root / "autonomy" / "planner.py").read_text(encoding="utf-8")
    actions_source = (root / "autonomy" / "actions.py").read_text(encoding="utf-8")

    assert schedule_source.count("build_desktop_presence_wakeup_block(user_name)") >= 2
    assert "process_desktop_commands" in schedule_source
    assert camera_source.count("inject_desktop_presence_ability") >= 3
    assert "inject_desktop_presence_ability" in location_source
    assert "build_desktop_presence_wakeup_block" in planner_source
    assert "process_desktop_commands" in actions_source
    assert "DESKTOP_PRESENCE_CMD_PATTERN" in actions_source


# ── #151 mouse tug / quiet mode / DND protection ─────────────────────────────

def test_mouse_tug_parser_aliases_modes_and_message():
    parsed = parse_desktop_command("抢鼠标|拔河|别熬夜了")
    assert parsed == {
        "action": "mouse_tug",
        "payload": {"mode": "tug_of_war", "message": "别熬夜了"},
    }
    parsed = parse_desktop_command("抢鼠标|拉拽|休息一下")
    assert parsed == {
        "action": "mouse_tug",
        "payload": {"mode": "tug", "message": "休息一下"},
    }
    parsed = parse_desktop_command("mouse_tug|tug|stop")
    assert parsed["action"] == "mouse_tug"
    assert parsed["payload"]["mode"] == "tug"
    assert parsed["payload"]["message"] == "stop"

    # Mode tokens are not treated as message text; default mode is tug-of-war.
    parsed = parse_desktop_command("抢鼠标|一句短话")
    assert parsed["payload"] == {"mode": "tug_of_war", "message": "一句短话"}
    parsed = parse_desktop_command("拔河")
    assert parsed["action"] == "mouse_tug"
    assert parsed["payload"]["mode"] == "tug_of_war"
    assert parsed["payload"]["message"] == ""

    # Literal prompt notation "拉拽/拔河" is treated as the mode token.
    parsed = parse_desktop_command("抢鼠标|拉拽/拔河|短话")
    assert parsed["payload"] == {"mode": "tug_of_war", "message": "短话"}


def test_manager_mouse_tug_dispatch_notice_event_and_action_toggle(
    desktop_ws, tmp_path, isolated_data_dir
):
    async def _run_case():
        mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")
        mgr.handle_heartbeat(
            {
                "idle_seconds": 5,
                "active_work_seconds": 120,
                "foreground_process": "Code.exe",
                "is_fullscreen": False,
            }
        )
        notices: list[str] = []

        async def record_notice(text: str):
            notices.append(text)

        cleaned = await mgr.process_commands(
            "快去喝水[桌面互动:抢鼠标|拉拽|站起来活动两分钟]",
            sender="connor",
            save_system_message=record_notice,
        )
        assert cleaned == "快去喝水"
        cmd = next(
            m["data"]
            for m in desktop_ws.sent
            if m.get("type") == "desktop_command"
        )
        assert cmd["action"] == "mouse_tug"
        assert cmd["mode"] == "tug"
        assert cmd["actor"] == "connor"
        assert cmd["partner"] == "aion"
        assert cmd["message"] == "站起来活动两分钟"
        assert cmd["partner_message"]
        assert cmd["duration_sec"] == 8.5
        assert "轻轻拉走了" in notices[-1]
        assert "站起来活动两分钟" in notices[-1]
        assert mgr.recent_events[-1]["kind"] == "mouse_tug"

        # Duo tug-of-war defaults and duration clamp.
        desktop_ws.sent.clear()
        res = await mgr.execute_action(
            "mouse_tug",
            actor="aion",
            payload={"mode": "tug_of_war", "duration_sec": 99},
        )
        assert res["ok"] is True
        assert res["action"] == "mouse_tug"
        cmd = next(
            m["data"]
            for m in desktop_ws.sent
            if m.get("type") == "desktop_command"
        )
        assert cmd["mode"] == "tug_of_war"
        assert cmd["duration_sec"] == 12.0
        assert cmd["message"]
        res_short = await mgr.execute_action(
            "mouse_tug", payload={"mode": "bogus", "duration_sec": 0.1}
        )
        assert res_short["ok"] is True
        cmd = next(
            m["data"]
            for m in desktop_ws.sent[-1:]
            if m.get("type") == "desktop_command"
        )
        assert cmd["mode"] == "tug_of_war"
        assert cmd["duration_sec"] == 3.0

        # Per-action toggle disables mouse_tug without affecting board.
        mgr.save_config({"enabled_actions": {"mouse_tug": False}})
        desktop_ws.sent.clear()
        blocked = await mgr.execute_action("mouse_tug", payload={"mode": "tug"})
        assert blocked == {"ok": False, "skipped": "action_disabled"}
        board = await mgr.execute_action("board", payload={"text": "喝水"})
        assert board["ok"] is True

    _run(_run_case())


def test_manager_quiet_mode_suppression_expiry_events_and_status(
    desktop_ws, tmp_path, isolated_data_dir
):
    async def _run_case():
        now = {"value": 1000.0}
        mgr = DesktopPresenceManager(
            state_path=tmp_path / "desktop_presence.json",
            clock=lambda: now["value"],
        )
        capabilities.set_capability_enabled("desktop_presence", True)

        cfg = await mgr.set_quiet_mode(60)
        assert cfg["quiet_until"] == 4600.0
        assert mgr.get_config()["quiet_until"] == 4600.0
        assert any(
            m.get("type") == "desktop_command"
            and m["data"].get("action") == "stop_active"
            for m in desktop_ws.sent
        )
        assert any(
            m.get("type") == "desktop_presence_config_changed"
            for m in desktop_ws.sent
        )
        status = mgr.status_payload()
        assert status["quiet_active"] is True
        assert status["dnd_active"] is False
        assert status["config"]["quiet_until"] == 4600.0

        desktop_ws.sent.clear()
        blocked = await mgr.execute_action("board", payload={"text": "被压住"})
        assert blocked == {"ok": False, "skipped": "quiet_mode"}
        notices: list[str] = []

        async def record_notice(text: str):
            notices.append(text)

        cleaned = await mgr.process_commands(
            "你好[桌面互动:抢鼠标|拔河|别熬夜]",
            sender="aion",
            save_system_message=record_notice,
        )
        assert cleaned == "你好"
        assert desktop_ws.sent == []
        assert notices == []

        # Manual force trigger bypasses quiet mode for testing.
        forced = await mgr.execute_action(
            "board", payload={"text": "测试"}, source="manual", force=True
        )
        assert forced["ok"] is True

        # Expiry re-enables actions automatically using the injected clock.
        now["value"] = 4601.0
        status = mgr.status_payload()
        assert status["quiet_active"] is False
        desktop_ws.sent.clear()
        resumed = await mgr.execute_action("board", payload={"text": "恢复了"})
        assert resumed["ok"] is True

        # Desktop events enable/disable quiet and persist the config.
        desktop_ws.sent.clear()
        res = await mgr.handle_desktop_event({"kind": "quiet_enabled", "minutes": 30})
        assert res["ok"] is True
        assert mgr.get_config()["quiet_until"] == 4601.0 + 1800.0
        assert mgr.recent_events[-1]["kind"] == "quiet_enabled"
        assert mgr.status_payload()["quiet_active"] is True

        res = await mgr.handle_desktop_event({"kind": "quiet_disabled"})
        assert res["ok"] is True
        assert mgr.get_config()["quiet_until"] == 0.0
        assert mgr.recent_events[-1]["kind"] == "quiet_disabled"
        assert mgr.status_payload()["quiet_active"] is False

        # Clearing via API (0 minutes) persists and syncs config without stop_active.
        desktop_ws.sent.clear()
        cleared = await mgr.set_quiet_mode(0)
        assert cleared["quiet_until"] == 0.0
        assert not any(
            m.get("type") == "desktop_command"
            and m["data"].get("action") == "stop_active"
            for m in desktop_ws.sent
        )
        assert any(
            m.get("type") == "desktop_presence_config_changed"
            for m in desktop_ws.sent
        )

    _run(_run_case())


def test_manager_dnd_blocks_mouse_tug_only_and_reports_status(
    desktop_ws, tmp_path, isolated_data_dir
):
    async def _run_case():
        mgr = DesktopPresenceManager(state_path=tmp_path / "desktop_presence.json")

        # Configured meeting process blocks mouse tug but not board.
        mgr.handle_heartbeat(
            {
                "idle_seconds": 3,
                "active_work_seconds": 100,
                "foreground_process": "WeMeetApp.exe",
                "is_fullscreen": False,
            }
        )
        assert mgr.is_dnd_active() is True
        assert mgr.status_payload()["dnd_active"] is True
        desktop_ws.sent.clear()
        res_mouse = await mgr.execute_action(
            "mouse_tug", payload={"mode": "tug_of_war"}
        )
        assert res_mouse == {"ok": False, "skipped": "dnd_active"}
        assert desktop_ws.sent == []
        res_board = await mgr.execute_action("board", payload={"text": "开完会喝水"})
        assert res_board["ok"] is True

        # Fullscreen blocks mouse tug too.
        mgr.handle_heartbeat(
            {
                "idle_seconds": 3,
                "active_work_seconds": 100,
                "foreground_process": "game.exe",
                "is_fullscreen": True,
            }
        )
        assert mgr.is_dnd_active() is True
        res_mouse = await mgr.execute_action("mouse_tug")
        assert res_mouse["skipped"] == "dnd_active"

        # Custom DND list is normalized and case-insensitive.
        mgr.save_config({"dnd_processes": [" CustomMeet.EXE "]})
        mgr.handle_heartbeat(
            {
                "idle_seconds": 3,
                "active_work_seconds": 100,
                "foreground_process": "custommeet.exe",
                "is_fullscreen": False,
            }
        )
        assert mgr.is_dnd_active() is True
        assert (await mgr.execute_action("mouse_tug"))["skipped"] == "dnd_active"

        # Normal foreground process unblocks mouse tug.
        mgr.handle_heartbeat(
            {
                "idle_seconds": 3,
                "active_work_seconds": 100,
                "foreground_process": "Code.exe",
                "is_fullscreen": False,
            }
        )
        assert mgr.is_dnd_active() is False
        assert mgr.status_payload()["dnd_active"] is False
        res_mouse = await mgr.execute_action("mouse_tug", payload={"mode": "tug"})
        assert res_mouse["ok"] is True

    _run(_run_case())


def test_routes_quiet_endpoint_validation_clear_and_mouse_trigger(
    route_client, desktop_ws, isolated_data_dir
):
    import time

    client, mgr = route_client
    before = time.time()
    response = client.post("/api/desktop-presence/quiet", json={"minutes": 60})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    cfg = body["config"]
    assert cfg["quiet_until"] >= before + 60 * 60 - 5
    assert mgr.get_config()["quiet_until"] == cfg["quiet_until"]
    assert any(
        m.get("type") == "desktop_command"
        and m["data"].get("action") == "stop_active"
        for m in desktop_ws.sent
    )
    status = client.get("/api/desktop-presence/status").json()
    assert status["quiet_active"] is True
    assert status["config"]["quiet_until"] == cfg["quiet_until"]
    assert status["dnd_active"] is False

    # Validation rejects out-of-range minutes.
    assert (
        client.post("/api/desktop-presence/quiet", json={"minutes": 721}).status_code
        == 422
    )
    assert (
        client.post("/api/desktop-presence/quiet", json={"minutes": -1}).status_code
        == 422
    )

    # Quiet suppresses chat actions (no dispatch/notice) until cleared.
    desktop_ws.sent.clear()
    notices: list[str] = []

    async def record_notice(text: str):
        notices.append(text)

    cleaned = _run(
        mgr.process_commands(
            "在吗[桌面互动:弹板|该喝水了]",
            sender="aion",
            save_system_message=record_notice,
        )
    )
    assert cleaned == "在吗"
    assert desktop_ws.sent == []
    assert notices == []

    cleared = client.post("/api/desktop-presence/quiet", json={"minutes": 0})
    assert cleared.status_code == 200
    assert cleared.json()["config"]["quiet_until"] == 0.0
    assert client.get("/api/desktop-presence/status").json()["quiet_active"] is False

    # Manual trigger can still exercise mouse tug (force=True, online required).
    desktop_ws.sent.clear()
    triggered = client.post(
        "/api/desktop-presence/trigger",
        json={
            "action": "mouse_tug",
            "actor": "connor",
            "mode": "tug",
            "text": "先歇两分钟",
        },
    )
    assert triggered.status_code == 200
    result = triggered.json()
    assert result["ok"] is True
    assert result["delivered"] == 1
    cmd = next(
        m["data"]
        for m in desktop_ws.sent
        if m.get("type") == "desktop_command"
    )
    assert cmd["action"] == "mouse_tug"
    assert cmd["mode"] == "tug"
    assert cmd["message"] == "先歇两分钟"
    assert cmd["force"] is True

    # Config patch persists quiet_until / dnd_processes and syncs desktop.
    desktop_ws.sent.clear()
    patched = client.put(
        "/api/desktop-presence/config",
        json={"quiet_until": 12345.0, "dnd_processes": [" Meet.exe "]},
    )
    assert patched.status_code == 200
    cfg = patched.json()["config"]
    assert cfg["quiet_until"] == 12345.0
    assert cfg["dnd_processes"] == ["meet.exe"]
    assert any(
        m.get("type") == "desktop_presence_config_changed"
        for m in desktop_ws.sent
    )

def test_freehand_doodle_parsing_and_subject_flow(
    desktop_ws, tmp_path, isolated_data_dir, monkeypatch
):
    capabilities.set_capability_enabled("desktop_presence", True)
    assert resolve_shape_name("开心的小太阳") == ""
    assert resolve_shape_name("星巴克拿铁") == ""
    assert resolve_shape_name("狐狸") == "fox"

    calls: list[dict] = []

    async def recording_generate(
        *, subject="", actor="aion", context_text="", canonical_shape="", preset_shapes=None
    ):
        calls.append({"subject": subject, "actor": actor, "context": context_text})
        return {
            "title": subject or "随手涂鸦",
            "strokes": [[[0.2, 0.4], [0.5, 0.2], [0.8, 0.4]]],
            "source": "fake",
        }

    mgr = DesktopPresenceManager(
        state_path=tmp_path / "desktop_presence.json",
        doodle_generator=recording_generate,
    )
    monkeypatch.setattr(desktop_presence, "desktop_presence_mgr", mgr)
    notices: list[str] = []

    async def save_notice(text: str):
        notices.append(text)

    cleaned = _run(
        mgr.process_commands(
            "歇会儿 [桌面互动:弹板|喝口热茶|涂鸦:冒热气的抹茶拿铁]",
            sender="aion",
            save_system_message=save_notice,
        )
    )
    assert cleaned == "歇会儿"
    assert calls[-1]["subject"] == "冒热气的抹茶拿铁"
    board_cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert board_cmd["doodle_title"] == "冒热气的抹茶拿铁"
    assert isinstance(board_cmd["strokes"][0], dict)
    assert "冒热气的抹茶拿铁" in notices[-1]

    desktop_ws.sent.clear()
    notices.clear()
    calls.clear()
    cleaned = _run(
        mgr.process_commands(
            "送你 [桌面互动:涂鸦|一只戴墨镜的小鬣狗|快休息]",
            sender="connor",
            save_system_message=save_notice,
        )
    )
    assert cleaned == "送你"
    assert calls[-1]["subject"] == "一只戴墨镜的小鬣狗"
    doodle_cmd = next(m["data"] for m in desktop_ws.sent if m.get("type") == "desktop_command")
    assert doodle_cmd["doodle_title"] == "一只戴墨镜的小鬣狗"
    assert doodle_cmd["text"] == "快休息"
    assert "一只戴墨镜的小鬣狗" in notices[-1]
    assert "快休息" in notices[-1]
