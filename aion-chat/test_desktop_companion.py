"""Pure/controller tests for the Windows desktop companion (#148 base slice).

No test here creates a Tk window, touches real win32 APIs, opens a network
connection or spawns a process.
"""

from __future__ import annotations

import asyncio
import json
import math
import queue
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import desktop_companion


def _run(coro):
    return asyncio.run(coro)


# ── Pure board helpers ───────────────────────────────────────────────────────

def test_board_geometry_centering_and_font_sizes():
    w, h, x, y = desktop_companion.compute_board_geometry(3440, 1440, 1.25)
    assert (w, h) == (925, 806)
    assert (x, y) == ((3440 - 925) // 2, (1440 - 806) // 2)

    w2, h2, x2, y2 = desktop_companion.compute_board_geometry(1920, 1080, 1.0)
    assert (w2, h2) == (740, 640)
    assert (x2, y2) == ((1920 - 740) // 2, (1080 - 640) // 2)

    assert desktop_companion.pick_graffiti_font_size("去喝水！", 1440) >= 48
    assert (
        desktop_companion.pick_graffiti_font_size("这是一句中等长度的提醒文案哦", 1440)
        >= 38
    )


def test_preset_shapes_densify_to_polyline_points():
    heart = desktop_companion.PRESET_SHAPES["heart"]
    wave = desktop_companion.PRESET_SHAPES["wave"]
    assert len(heart[0]) >= 12
    assert len(wave[0]) >= 12
    dense = desktop_companion.interpolate_polyline_points(
        heart,
        left=10.0,
        top=20.0,
        width=100.0,
        height=100.0,
        step_px=10.0,
    )
    assert len(dense) == 1
    assert len(dense[0]) > 15
    first_x, first_y = dense[0][0]
    assert 10.0 <= first_x <= 110.0
    assert 20.0 <= first_y <= 120.0


def test_board_entry_geometry_and_non_overlapping_stroke_box():
    for sw, sh in ((3440, 1440), (1920, 1080)):
        duo = desktop_companion.compute_graffiti_entry_centers(
            sw, sh, 2, has_strokes=True
        )
        assert len(duo) == 2
        for _cx, cy in duo:
            assert int(sh * 0.30) <= cy <= int(sh * 0.75)
        assert duo[1][1] > duo[0][1] + 150

        single_stroke = desktop_companion.compute_graffiti_entry_centers(
            sw, sh, 1, has_strokes=True
        )
        single_plain = desktop_companion.compute_graffiti_entry_centers(
            sw, sh, 1, has_strokes=False
        )
        single_rest = desktop_companion.compute_graffiti_entry_centers(
            sw, sh, 1, has_strokes=True, rest_mode=True
        )
        assert single_stroke[0][1] > single_plain[0][1]
        assert single_rest[0][1] > int(sh * 0.40)

    left, top, size = desktop_companion.compute_non_overlapping_doodle_box(
        3440,
        1440,
        content_top=680.0,
        content_bottom=820.0,
        bottom_limit=1300.0,
        preferred="above",
    )
    assert top + size <= 680.0 - 20.0 + 0.1
    assert top >= 48.0
    assert left == pytest.approx((3440 - size) / 2.0)

    _left2, top2, size2 = desktop_companion.compute_non_overlapping_doodle_box(
        1920,
        1080,
        content_top=140.0,
        content_bottom=300.0,
        bottom_limit=940.0,
        preferred="above",
    )
    assert top2 >= 300.0 + 20.0 - 0.1
    assert top2 + size2 <= 940.0 + 0.1


def test_board_entries_and_duo_board_merge():
    entries = desktop_companion._extract_board_entries(
        {"actor": "aion", "actor_name": "Aion", "text": "去喝水"}
    )
    assert entries == [{"actor": "aion", "name": "Aion", "text": "去喝水"}]
    assert desktop_companion._extract_board_entries(
        {"entries": [{"actor": "aion", "name": "Aion", "text": " "}, "bad"]}
    ) == []

    aion_cmd = {
        "action": "board",
        "actor": "aion",
        "actor_name": "Aion",
        "entries": [{"actor": "aion", "name": "Aion", "text": "少熬夜"}],
        "shape": "fox",
        "strokes": desktop_companion.PRESET_SHAPES["fox"],
        "rest_mode": False,
    }
    connor_text_only = {
        "action": "board",
        "actor": "connor",
        "actor_name": "Connor",
        "entries": [{"actor": "connor", "name": "Connor", "text": "喝口水再写"}],
        "shape": "",
        "strokes": [],
        "rest_mode": False,
    }
    merged = desktop_companion.merge_duo_board_cmd(aion_cmd, connor_text_only)
    assert merged is not None
    assert len(merged["entries"]) == 2
    assert merged["actor_name"] == "Aion & Connor"
    assert merged["shape"] == "fox"
    assert merged["stroke_actor"] == "aion"

    connor_with_heart = {
        **connor_text_only,
        "shape": "heart",
        "strokes": desktop_companion.PRESET_SHAPES["heart"],
    }
    merged_heart = desktop_companion.merge_duo_board_cmd(aion_cmd, connor_with_heart)
    assert merged_heart is not None
    assert merged_heart["shape"] == "heart"
    assert merged_heart["stroke_actor"] == "connor"

    assert desktop_companion.merge_duo_board_cmd(aion_cmd, aion_cmd) is None
    assert desktop_companion.merge_duo_board_cmd(merged, connor_text_only) is None
    assert (
        desktop_companion.merge_duo_board_cmd(
            aion_cmd, {**connor_text_only, "rest_mode": True}
        )
        is None
    )


# ── Sensor heartbeat ─────────────────────────────────────────────────────────

def test_desktop_sensor_accumulates_active_work_and_reports_return():
    clock = {"now": 0.0}
    idle = {"value": 1.0}
    foreground = {
        "value": {"process": "Code.exe", "title": "repo", "is_fullscreen": False}
    }
    sensor = desktop_companion.DesktopSensor(
        platform="test",
        idle_fn=lambda: idle["value"],
        foreground_fn=lambda: foreground["value"],
        clock=lambda: clock["now"],
    )

    payload, returned = sensor.sample()
    assert returned is False
    assert payload["active_work_seconds"] == 0.0
    assert payload["foreground_process"] == "Code.exe"

    clock["now"] = 10.0
    payload, returned = sensor.sample()
    assert returned is False
    assert payload["active_work_seconds"] == 10.0

    # Fullscreen pauses active-work accumulation.
    clock["now"] = 20.0
    foreground["value"] = {"process": "game.exe", "title": "Game", "is_fullscreen": True}
    payload, _ = sensor.sample()
    assert payload["is_fullscreen"] is True
    assert payload["active_work_seconds"] == 10.0

    # Idle away resets active work and marks the next return once.
    foreground["value"] = {"process": "Code.exe", "title": "repo", "is_fullscreen": False}
    clock["now"] = 30.0
    idle["value"] = 200.0
    payload, returned = sensor.sample()
    assert returned is False
    assert payload["active_work_seconds"] == 0.0

    clock["now"] = 35.0
    idle["value"] = 2.0
    payload, returned = sensor.sample()
    assert returned is True
    assert payload["active_work_seconds"] == 5.0

    clock["now"] = 40.0
    payload, returned = sensor.sample()
    assert returned is False
    assert payload["active_work_seconds"] == 10.0


# ── Server message controller ────────────────────────────────────────────────

def test_companion_controller_handles_board_and_doodle_messages_and_callbacks():
    shows: list[dict] = []
    doodles: list[dict] = []
    clears: list[bool] = []
    sent: list[dict] = []
    posted: list[tuple[str, dict]] = []

    controller = desktop_companion.CompanionController(
        on_show_board=lambda data: shows.append(data),
        on_show_doodle=lambda data: doodles.append(data),
        on_clear_board=lambda: clears.append(True),
        send_ws=lambda msg: sent.append(msg),
        http_post=lambda url, payload: posted.append((url, payload)),
        api_base="http://127.0.0.1:8080",
        platform="win32",
    )
    assert controller.state_payload() == {"platform": "win32", "cloudmusic": False}

    controller.handle_server_message(
        {
            "type": "desktop_command",
            "data": {
                "action": "board",
                "actor": "aion",
                "entries": [{"actor": "aion", "name": "Aion", "text": "去喝水"}],
            },
        }
    )
    assert len(shows) == 1
    assert shows[0]["entries"][0]["text"] == "去喝水"

    controller.handle_server_message(
        {
            "type": "desktop_command",
            "data": {
                "action": "doodle",
                "actor": "aion",
                "shape": "clock",
                "text": "去休息",
                "duration_sec": 8.5,
            },
        }
    )
    assert len(doodles) == 1
    assert doodles[0]["shape"] == "clock"
    assert doodles[0]["text"] == "去休息"
    assert doodles[0]["duration_sec"] == 8.5
    assert shows == [shows[0]]

    controller.handle_server_message({"type": "desktop_command", "data": {"action": "stop_active"}})
    assert clears == [True]

    # NetEase actions are owned by #152 and remain safely ignored.
    # mouse_tug is safely ignored when no MouseTugController is configured.
    shows.clear()
    doodles.clear()
    clears.clear()
    for action in ("mouse_tug",):        controller.handle_server_message(
            {"type": "desktop_command", "data": {"action": action}}
        )
    assert shows == []
    assert doodles == []
    assert clears == []

    controller.handle_server_message(
        {"type": "desktop_presence_toggled", "data": {"enabled": False}}
    )
    assert clears == [True]
    clears.clear()
    controller.handle_server_message(
        {"type": "desktop_presence_toggled", "data": {"enabled": True}}
    )
    assert clears == []

    controller.submit_board_reply("回来啦")
    assert posted[-1] == (
        "http://127.0.0.1:8080/api/desktop-presence/board-reply",
        {"text": "回来啦", "strokes": []},
    )

    controller.rest_accepted()
    assert sent[-1] == {"type": "desktop_event", "data": {"kind": "rest_accepted"}}

    controller.trigger_test_action("board")
    url, payload = posted[-1]
    assert url.endswith("/api/desktop-presence/trigger")
    assert payload["action"] == "board"
    assert payload["subject"] in {
        "冒热气的小咖啡杯",
        "戴墨镜的小鬣狗",
        "趴在键盘上的小猫",
        "飘着星星的弯月亮",
    }
    assert "text" in payload and "duo_text" in payload

    controller.trigger_test_action("rest_board")
    url, payload = posted[-1]
    assert payload["action"] == "board"
    assert payload["rest_mode"] is True
    assert payload["rest_message"]
    assert "text" in payload

    controller.trigger_test_action("doodle")
    url, payload = posted[-1]
    assert url.endswith("/api/desktop-presence/trigger")
    assert payload["action"] == "doodle"
    assert payload["subject"] == ""
    assert payload["text"]


# ── WebSocket connect, reconnect, outbox and heartbeat ───────────────────────

class _FakeSensor:
    def __init__(self, payloads):
        self.payloads = list(payloads)

    def sample(self):
        if len(self.payloads) > 1:
            return self.payloads.pop(0)
        return self.payloads[0]


class _FakeCompanionWs:
    def __init__(
        self,
        *,
        stop_event: asyncio.Event,
        fail_after_sends: int | None = None,
        stop_on_heartbeat: bool = True,
    ):
        self.stop_event = stop_event
        self.fail_after_sends = fail_after_sends
        self.stop_on_heartbeat = stop_on_heartbeat
        self.sent: list[dict] = []
        self.closed = asyncio.Event()

    async def send(self, text: str):
        if self.fail_after_sends is not None and len(self.sent) >= self.fail_after_sends:
            raise ConnectionError("socket closed")
        message = json.loads(text)
        self.sent.append(message)
        if self.stop_on_heartbeat and message.get("type") == "desktop_heartbeat":
            self.stop_event.set()

    def __aiter__(self):
        async def gen():
            await self.closed.wait()
            if False:  # pragma: no cover - keeps this an async generator
                yield ""

        return gen()

    async def close(self):
        self.closed.set()


class _FakeConnect:
    def __init__(self, ws):
        self.ws = ws
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        return self.ws

    async def __aexit__(self, *exc):
        self.exited = True
        return False


def test_websocket_client_reconnects_sends_state_outbox_and_heartbeat():
    stop_event = asyncio.Event()
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float):
        sleep_calls.append(delay)
        await asyncio.sleep(0)

    first_ws = _FakeCompanionWs(
        stop_event=stop_event, fail_after_sends=1, stop_on_heartbeat=False
    )
    second_ws = _FakeCompanionWs(stop_event=stop_event)
    connections = [_FakeConnect(first_ws), _FakeConnect(second_ws)]
    connect_calls: list[tuple] = []

    def fake_connect(url, **kwargs):
        connect_calls.append((url, kwargs))
        return connections.pop(0)

    outbox: queue.Queue = queue.Queue()
    outbox.put({"type": "desktop_event", "data": {"kind": "action_done", "summary": "x"}})
    received: list[dict] = []
    clock = {"now": 100.0}
    sensor = _FakeSensor(
        [
            ({"idle_seconds": 0, "active_work_seconds": 3}, True),
        ]
    )

    client = desktop_companion.DesktopWebSocketClient(
        url="ws://127.0.0.1:8080/ws",
        outbox=outbox,
        on_message=received.append,
        sensor=sensor,
        state_payload=lambda: {"platform": "win32"},
        connect=fake_connect,
        clock=lambda: clock["now"],
        sleep=fake_sleep,
        heartbeat_interval=10.0,
        reconnect_delay=4.0,
        poll_interval=0.2,
    )
    _run(client.run(stop_event))

    assert len(connect_calls) == 2
    assert connect_calls[0][0] == "ws://127.0.0.1:8080/ws"
    assert connections == []
    assert first_ws.sent and first_ws.sent[0]["type"] == "desktop_state"
    assert first_ws.sent[0]["data"] == {"platform": "win32"}
    assert first_ws.sent[0]["enabled"] is True

    # Second session sends state, drains the outbox, then handles return event.
    kinds = [message["type"] for message in second_ws.sent]
    assert kinds[:2] == ["desktop_state", "desktop_event"]
    assert second_ws.sent[1]["data"]["summary"] == "x"
    assert "desktop_heartbeat" in kinds
    assert second_ws.sent[-1] == {
        "type": "desktop_event",
        "data": {"kind": "user_returned"},
    }
    assert 4.0 in sleep_calls


def test_websocket_client_dispatches_incoming_server_messages():
    stop_event = asyncio.Event()
    received: list[dict] = []

    class _IncomingWs(_FakeCompanionWs):
        def __aiter__(self):
            async def gen():
                yield json.dumps(
                    {
                        "type": "desktop_command",
                        "data": {"action": "board", "text": "去喝水"},
                    }
                )
                await self.closed.wait()

            return gen()

    ws = _IncomingWs(stop_event=stop_event, stop_on_heartbeat=False)

    async def fake_sleep(delay: float):
        if received:
            stop_event.set()
        await asyncio.sleep(0)

    client = desktop_companion.DesktopWebSocketClient(
        url="ws://127.0.0.1:8080/ws",
        on_message=received.append,
        sensor=_FakeSensor([({}, False)]),
        state_payload=lambda: {"platform": "win32"},
        connect=lambda url, **kwargs: _FakeConnect(ws),
        sleep=fake_sleep,
    )
    _run(asyncio.wait_for(client.run(stop_event), timeout=2.0))
    assert received == [
        {"type": "desktop_command", "data": {"action": "board", "text": "去喝水"}}
    ]


# ── Single instance mutex / tray ─────────────────────────────────────────────

def test_single_instance_mutex_uses_injected_kernel_helpers():
    class _Kernel:
        def __init__(self, last_error: int):
            self.last_error = last_error
            self.calls: list[str] = []

        def CreateMutexW(self, _attrs, _owner, name):
            self.calls.append(name)
            return 4242

        def GetLastError(self):
            return self.last_error

    assert desktop_companion.acquire_single_instance_mutex(platform="linux") is None

    first = _Kernel(0)
    assert desktop_companion.acquire_single_instance_mutex(
        kernel32=first, platform="win32"
    ) == 4242
    assert first.calls and "AionsHome-DesktopCompanion" in first.calls[0]

    duplicate = _Kernel(183)
    assert (
        desktop_companion.acquire_single_instance_mutex(
            kernel32=duplicate, platform="win32"
        )
        is False
    )


def test_tray_menu_exposes_board_doodle_mouse_history_and_quiet_actions():
    calls: list[tuple] = []
    quiet_calls: list[bool] = []
    tray = desktop_companion.DesktopTrayIcon(
        on_open_board=lambda: calls.append(("open",)),
        on_clear_board=lambda: calls.append(("clear",)),
        on_test_action=lambda action: calls.append(("test", action)),
        on_toggle_quiet=lambda: quiet_calls.append(True),
        on_quit=lambda: calls.append(("quit",)),
        on_replay_latest=lambda: calls.append(("replay",)),
        on_open_history=lambda: calls.append(("history",)),
        get_history_count=lambda: 3,
    )
    items = tray.menu_items()
    labels = [label for _cmd, label in items if label]
    assert any("留言板" in label for label in labels)
    assert any("退出" in label for label in labels)
    assert any("网易云" in label for label in labels)
    assert any("涂鸦" in label for label in labels)
    assert any("重放" in label for label in labels)
    assert any("记录" in label and "3" in label for label in labels)
    assert any("抢鼠标" in label for label in labels)
    assert any("暂停 1 小时" in label for label in labels)

    tray.quiet_active = True
    quiet_label = next(label for _cmd, label in tray.menu_items() if label and "恢复互动" in label)
    assert "暂停" not in quiet_label
    tray.quiet_active = False

    commands = {label: cmd for cmd, label in items if label}
    open_cmd = next(cmd for label, cmd in commands.items() if "打开" in label)
    clear_cmd = next(cmd for label, cmd in commands.items() if "擦除" in label)
    test_cmd = next(cmd for label, cmd in commands.items() if "测试" in label and "留言板" in label)
    rest_cmd = next(cmd for label, cmd in commands.items() if "休息" in label)
    netease_cmd = next(cmd for label, cmd in commands.items() if "网易云" in label)
    doodle_cmd = next(cmd for label, cmd in commands.items() if "测试" in label and "涂鸦" in label)
    mouse_cmd = next(cmd for label, cmd in commands.items() if "测试" in label and "抢鼠标" in label)
    quiet_cmd = next(cmd for label, cmd in commands.items() if "暂停" in label)
    replay_cmd = next(cmd for label, cmd in commands.items() if "重放" in label)
    history_cmd = next(cmd for label, cmd in commands.items() if "记录" in label)
    quit_cmd = next(cmd for label, cmd in commands.items() if "退出" in label)

    tray.handle_command(open_cmd)
    tray.handle_command(clear_cmd)
    tray.handle_command(test_cmd)
    tray.handle_command(rest_cmd)
    tray.handle_command(netease_cmd)
    tray.handle_command(doodle_cmd)
    tray.handle_command(mouse_cmd)
    tray.handle_command(quiet_cmd)
    tray.handle_command(replay_cmd)
    tray.handle_command(history_cmd)
    tray.handle_command(quit_cmd)
    assert ("open",) in calls
    assert ("clear",) in calls
    assert ("test", "board") in calls
    assert ("test", "rest_board") in calls
    assert ("test", "netease_play") in calls
    assert ("test", "doodle") in calls
    assert ("test", "mouse_tug") in calls
    assert quiet_calls == [True]
    assert ("replay",) in calls
    assert ("history",) in calls
    assert ("quit",) in calls


# ── Doodle auto-clear / history / overlay controller (#150) ──────────────────

def test_graffiti_auto_clear_tracker_uses_injected_clock_and_idle_hold():
    clock = {"now": 100.0}
    tracker = desktop_companion.GraffitiAutoClearTracker(clock=lambda: clock["now"])

    tracker.arm(12.0, idle_seconds=0.0, hold_if_away=True)
    assert tracker.is_armed() is True
    assert tracker.waiting_for_return is False
    assert tracker.countdown_started_at == 100.0
    assert tracker.should_clear(idle_seconds=1.0) is False
    clock["now"] = 111.9
    assert tracker.should_clear(idle_seconds=1.0) is False
    clock["now"] = 112.0
    assert tracker.should_clear(idle_seconds=1.0) is True

    # Idle-away holds the countdown until the user comes back.
    clock["now"] = 200.0
    tracker.arm(20.0, idle_seconds=120.0, hold_if_away=True)
    assert tracker.waiting_for_return is True
    assert tracker.should_clear(idle_seconds=150.0, now=500.0) is False
    # User returns: a fresh 20s countdown starts, so it does not vanish instantly.
    assert tracker.should_clear(idle_seconds=1.0, now=505.0) is False
    assert tracker.waiting_for_return is False
    assert tracker.should_clear(idle_seconds=2.0, now=524.0) is False
    clock["now"] = 525.0
    assert tracker.should_clear(idle_seconds=2.0) is True

    # Extend via reset; disarm stops any pending clear.
    tracker.reset(30.0, now=600.0)
    assert tracker.should_clear(idle_seconds=0.5, now=625.0) is False
    assert tracker.should_clear(idle_seconds=0.5, now=630.0) is True
    tracker.disarm()
    assert tracker.is_armed() is False
    assert tracker.should_clear(idle_seconds=0.5, now=900.0) is False


def test_graffiti_history_store_persists_bounded_and_summarizes(tmp_path):
    hist_path = tmp_path / "desktop_graffiti_history.json"
    store = desktop_companion.GraffitiHistoryStore(hist_path, max_items=5)
    for idx in range(7):
        store.add(
            "board",
            {
                "actor": "aion" if idx % 2 == 0 else "connor",
                "actor_name": "Aion",
                "text": f"留言{idx}",
                "shape": "heart",
            },
        )
    assert store.count() == 5
    assert "留言6" in store.latest()["summary"]
    assert "留言2" in store.get_by_index(4)["summary"]
    assert store.get_by_index(5) is None

    reloaded = desktop_companion.GraffitiHistoryStore(hist_path, max_items=5)
    assert reloaded.count() == 5
    assert "留言6" in reloaded.latest()["summary"]
    assert reloaded.latest()["kind"] == "board"

    doodle = reloaded.add(
        "doodle",
        {
            "action": "doodle",
            "actor": "aion",
            "actor_name": "Aion",
            "shape": "heart",
            "text": "记得喝水",
            "duration_sec": 8.5,
        },
    )
    assert doodle["summary"] == "[爱心] 记得喝水"
    assert doodle["cmd"]["duration_sec"] == 8.5
    assert reloaded.count() == 5
    assert reloaded.latest()["kind"] == "doodle"
    remaining = reloaded.add(
        "doodle",
        {"action": "doodle", "actor": "connor", "shape": "star", "text": ""},
    )
    assert remaining["summary"] == "屏幕涂鸦 · 星星"
    assert reloaded.latest()["actor"] == "connor"

    # Persistence is atomic JSON; a corrupted file safely falls back to empty.
    assert hist_path.exists()
    assert not hist_path.with_name("desktop_graffiti_history.json.tmp").exists()
    hist_path.write_text("{broken", encoding="utf-8")
    broken = desktop_companion.GraffitiHistoryStore(hist_path, max_items=5)
    assert broken.count() == 0
    broken.add("board", {"actor": "aion", "text": "还能用"})
    assert broken.count() == 1


def test_graffiti_overlay_controller_auto_clear_manual_clear_and_replay(tmp_path):
    clock = {"now": 0.0}
    idle = {"value": 0.0}
    store = desktop_companion.GraffitiHistoryStore(
        tmp_path / "history.json", max_items=5
    )
    ctrl = desktop_companion.GraffitiOverlayController(
        store,
        get_idle_seconds=lambda: idle["value"],
        clock=lambda: clock["now"],
    )

    cmd = ctrl.begin_doodle(
        {
            "action": "doodle",
            "actor": "aion",
            "actor_name": "Aion",
            "shape": "star",
            "text": "晚安",
        }
    )
    assert cmd["duration_sec"] == 12.0
    assert ctrl.active_kind == "doodle"
    assert ctrl.active_history_id
    assert ctrl.history.count() == 1
    assert ctrl.autoclear.is_armed() is True
    assert ctrl.tick(now=11.9) is False
    assert ctrl.tick(now=12.0) is True

    # Manual clear cancels the timer and hides the overlay but keeps history.
    clock["now"] = 50.0
    ctrl.begin_doodle(
        {
            "action": "doodle",
            "actor": "aion",
            "shape": "heart",
            "text": "早点睡",
            "duration_sec": 6.0,
        }
    )
    assert ctrl.history.count() == 2
    assert ctrl.tick(now=52.0) is False
    ctrl.clear()
    assert ctrl.active_kind == ""
    assert ctrl.active_cmd is None
    assert ctrl.autoclear.is_armed() is False
    assert ctrl.tick(now=500.0) is False
    assert ctrl.history.count() == 2

    # Replay re-arms auto-clear from the stored duration without duplicating history.
    clock["now"] = 600.0
    replayed = ctrl.replay(1)
    assert replayed is not None
    assert replayed["kind"] == "doodle"
    assert replayed["cmd"]["shape"] == "star"
    assert replayed["cmd"]["duration_sec"] == 12.0
    assert ctrl.history.count() == 2
    assert ctrl.history_idx == 1
    assert ctrl.tick(now=611.9) is False
    assert ctrl.tick(now=612.0) is True

    # Idle-away holds doodle cleanup until the user returns.
    clock["now"] = 700.0
    idle["value"] = 120.0
    ctrl.begin_doodle(
        {"action": "doodle", "actor": "aion", "shape": "cat", "duration_sec": 5.0}
    )
    assert ctrl.autoclear.waiting_for_return is True
    assert ctrl.tick(now=900.0, idle_seconds=120.0) is False
    assert ctrl.tick(now=905.0, idle_seconds=1.0) is False
    assert ctrl.tick(now=909.9, idle_seconds=1.0) is False
    assert ctrl.tick(now=910.0, idle_seconds=1.0) is True


def test_graffiti_overlay_controller_board_manual_clear_and_duo_history_merge(tmp_path):
    clock = {"now": 0.0}
    store = desktop_companion.GraffitiHistoryStore(
        tmp_path / "history.json", max_items=5
    )
    ctrl = desktop_companion.GraffitiOverlayController(
        store,
        get_idle_seconds=lambda: 0.0,
        clock=lambda: clock["now"],
    )
    aion_cmd = {
        "action": "board",
        "actor": "aion",
        "actor_name": "Aion",
        "entries": [{"actor": "aion", "name": "Aion", "text": "少熬夜"}],
        "shape": "fox",
        "strokes": desktop_companion.PRESET_SHAPES["fox"],
        "rest_mode": False,
    }
    first = ctrl.begin_board(aion_cmd)
    assert ctrl.active_kind == "board"
    assert ctrl.active_board_cmd is not None
    assert ctrl.history.count() == 1
    # Boards remain until manual clear (no auto-clear timer armed).
    assert ctrl.autoclear.is_armed() is False
    assert ctrl.tick(now=99999.0) is False
    assert ctrl.active_board_cmd["entries"][0]["text"] == "少熬夜"
    assert first["shape"] == "fox"

    connor_cmd = {
        "action": "board",
        "actor": "connor",
        "actor_name": "Connor",
        "entries": [{"actor": "connor", "name": "Connor", "text": "喝口水再写"}],
        "shape": "heart",
        "strokes": desktop_companion.PRESET_SHAPES["heart"],
        "rest_mode": False,
    }
    merged = ctrl.begin_board(connor_cmd)
    assert merged["actor_name"] == "Aion & Connor"
    assert len(merged["entries"]) == 2
    assert ctrl.history.count() == 1
    assert ctrl.history.latest()["actor_name"] == "Aion & Connor"
    assert ctrl.history.latest()["cmd"]["stroke_actor"] == "connor"

    ctrl.clear()
    assert ctrl.active_kind == ""
    assert ctrl.active_board_cmd is None
    assert ctrl.history.count() == 1
    # After manual clear, the next board starts a fresh history entry.
    ctrl.begin_board({**aion_cmd})
    assert ctrl.history.count() == 2

    # Replaying a board does not add history or arm auto-clear.
    clock["now"] = 500.0
    replay = ctrl.replay(1)
    assert replay["kind"] == "board"
    assert ctrl.history.count() == 2
    assert ctrl.autoclear.is_armed() is False
    assert ctrl.tick(now=99999.0) is False
    assert ctrl.active_board_cmd is None  # replays never merge into a new duo board


def test_graffiti_history_and_controller_stay_separate_from_doodle_board_db(tmp_path):
    hist_path = tmp_path / "desktop_graffiti_history.json"
    store = desktop_companion.GraffitiHistoryStore(hist_path, max_items=5)
    store.add(
        "doodle",
        {"action": "doodle", "actor": "aion", "shape": "heart", "text": "hi"},
    )
    assert hist_path.exists()
    assert list(tmp_path.iterdir()) == [hist_path]
    assert desktop_companion.DirectScreenGraffiti is not None
    assert hasattr(desktop_companion.DirectScreenGraffiti, "play_doodle")
    assert hasattr(desktop_companion.DirectScreenGraffiti, "replay_latest")
    assert hasattr(desktop_companion.DirectScreenGraffiti, "open_history_window")


# ── Launcher / scripts ───────────────────────────────────────────────────────

def test_manual_launcher_and_restart_stop_scripts_wire_companion():
    repo_root = Path(__file__).resolve().parent.parent

    launcher = (repo_root / "启动桌面互动.bat").read_text(encoding="utf-8")
    assert 'cd /d "%~dp0"' in launcher
    assert "desktop_companion.py" in launcher
    assert ".venv\\Scripts\\activate.bat" in launcher

    restart = (repo_root / "scripts" / "restart-aionshome.ps1").read_text(
        encoding="utf-8"
    )
    assert "desktop_companion.py" in restart
    assert "pythonw.exe" in restart
    assert "-WindowStyle Hidden" in restart

    stop = (repo_root / "scripts" / "stop-aionshome.ps1").read_text(encoding="utf-8")
    assert "desktop_companion\\.py" in stop
    assert "if (-not $ServersOnly)" in stop

    restart_qq = (repo_root / "aion-chat" / "restart-home-qq.ps1").read_text(
        encoding="utf-8"
    )
    assert "desktop_companion.py" in restart_qq
    assert "pythonw.exe" in restart_qq


# ── Mouse tug / quiet / DND (#151) ──────────────────────────────────────────

def test_mouse_tug_pure_helpers_pull_step_and_move_only_non_windows():
    assert desktop_companion.compute_opposite_pull(-20.0, 0.0, 1.0, 0.0) == 20.0
    assert desktop_companion.compute_opposite_pull(20.0, 0.0, 1.0, 0.0) == 0.0
    assert desktop_companion.compute_opposite_pull(0.0, 0.0, 0.0, 0.0) == 0.0
    assert desktop_companion.compute_opposite_pull(-3.0, 4.0, 1.0, 0.0) == 3.0

    assert desktop_companion.interpolate_tug_step(
        0, 0, 1000, 0, gain=0.28, max_step_px=56.0
    ) == (56, 0)
    assert desktop_companion.interpolate_tug_step(
        0, 0, 10, 0, gain=0.2, max_step_px=56.0
    ) == (2, 0)
    assert desktop_companion.interpolate_tug_step(
        0, 0, 3, 4, gain=1.0, max_step_px=2.0
    ) == (1, 2)
    assert desktop_companion.move_cursor_safely(10, 20, platform="linux") is False


class _FakeMouseTug:
    def __init__(self):
        self.started: list[dict] = []
        self.stops = 0
        self.dnd: list[list[str]] = []

    def start(self, cmd: dict) -> None:
        self.started.append(dict(cmd))

    def stop(self) -> None:
        self.stops += 1

    def set_dnd_processes(self, processes) -> None:
        self.dnd.append(list(processes))


def test_companion_controller_mouse_tug_quiet_sync_and_test_action():
    clock = {"now": 1000.0}
    mouse = _FakeMouseTug()
    shows: list[dict] = []
    clears: list[bool] = []
    posts: list[tuple[str, dict]] = []
    sent: list[dict] = []
    quiet_states: list[bool] = []

    controller = desktop_companion.CompanionController(
        on_show_board=lambda data: shows.append(data),
        on_clear_board=lambda: clears.append(True),
        send_ws=lambda msg: sent.append(msg),
        http_post=lambda url, payload: posts.append((url, payload)),
        api_base="http://127.0.0.1:8080",
        platform="win32",
        mouse_tug=mouse,
        clock=lambda: clock["now"],
        on_quiet_state=lambda active: quiet_states.append(active),
    )

    # Server pushes persisted quiet/DND config when the desktop connects.
    controller.handle_server_message(
        {
            "type": "desktop_presence_config_changed",
            "data": {
                "quiet_until": 2000.0,
                "dnd_processes": ["Zoom.exe", "wemeetapp.exe"],
            },
        }
    )
    assert controller.quiet_active() is True
    assert quiet_states[-1] is True
    assert mouse.dnd[-1] == ["zoom.exe", "wemeetapp.exe"]
    assert mouse.stops == 1
    assert clears == [True]

    # Quiet mode suppresses non-forced actions locally; forced manual test runs.
    controller.handle_server_message(
        {"type": "desktop_command", "data": {"action": "mouse_tug", "mode": "tug"}}
    )
    assert mouse.started == []
    controller.handle_server_message(
        {
            "type": "desktop_command",
            "data": {"action": "mouse_tug", "mode": "tug", "force": True},
        }
    )
    assert len(mouse.started) == 1
    assert mouse.started[0]["mode"] == "tug"

    # Expiry re-enables commands using the injected clock.
    clock["now"] = 2001.0
    assert controller.quiet_active() is False
    controller.handle_server_message(
        {
            "type": "desktop_command",
            "data": {"action": "mouse_tug", "mode": "tug_of_war", "actor": "aion"},
        }
    )
    assert len(mouse.started) == 2
    assert mouse.started[-1]["mode"] == "tug_of_war"

    # Tray pause/resume posts /quiet and updates local state/overlay immediately.
    mouse.stops = 0
    clears.clear()
    quiet_states.clear()
    controller.toggle_quiet()
    assert posts[-1] == (
        "http://127.0.0.1:8080/api/desktop-presence/quiet",
        {"minutes": 60},
    )
    assert controller.quiet_active() is True
    assert quiet_states == [True]
    assert mouse.stops == 1
    assert clears == [True]

    controller.toggle_quiet()
    assert posts[-1] == (
        "http://127.0.0.1:8080/api/desktop-presence/quiet",
        {"minutes": 0},
    )
    assert controller.quiet_active() is False
    assert quiet_states[-1] is False

    # Tray mouse test button posts a forced manual trigger payload.
    controller.trigger_test_action("mouse_tug")
    url, payload = posts[-1]
    assert url.endswith("/api/desktop-presence/trigger")
    assert payload["action"] == "mouse_tug"
    assert payload["mode"] == "tug_of_war"

    # stop_active and capability toggle-off stop mouse and clear overlay.
    mouse.stops = 0
    clears.clear()
    controller.handle_server_message(
        {"type": "desktop_command", "data": {"action": "stop_active"}}
    )
    assert mouse.stops == 1
    assert clears == [True]
    mouse.stops = 0
    clears.clear()
    controller.handle_server_message(
        {"type": "desktop_presence_toggled", "data": {"enabled": False}}
    )
    assert mouse.stops == 1
    assert clears == [True]


def _tug_harness(*, sensor=None, escape=None, thread_factory=None):
    clock = {"now": 0.0}
    pos = {"x": 1000, "y": 500}
    moves: list[tuple[int, int]] = []
    bubbles: list[tuple] = []
    cleared: list[bool] = []
    events: list[str] = []

    def get_cursor():
        return (pos["x"], pos["y"])

    def set_cursor(x, y):
        moves.append((int(x), int(y)))
        pos["x"], pos["y"] = int(x), int(y)

    def sleep(_dt):
        clock["now"] += 0.25

    controller = desktop_companion.MouseTugController(
        on_bubble=lambda *args: bubbles.append(args),
        on_clear_bubble=lambda: cleared.append(True),
        on_event=lambda kind: events.append(kind),
        sensor=sensor,
        get_cursor=get_cursor,
        set_cursor=set_cursor,
        monitor_rect=lambda _x, _y: (0, 0, 1920, 1080),
        is_escape=escape or (lambda: False),
        clock=lambda: clock["now"],
        sleep=sleep,
        thread_factory=thread_factory,
    )
    return controller, clock, moves, bubbles, cleared, events


def test_mouse_tug_controller_tug_of_war_timing_bubbles_and_bounds():
    controller, clock, moves, bubbles, cleared, events = _tug_harness()
    controller.run(
        {
            "action": "mouse_tug",
            "mode": "tug_of_war",
            "duration_sec": 3.0,
            "actor": "aion",
            "actor_name": "Aion",
            "partner": "connor",
            "partner_name": "Connor",
            "message": "别盯屏幕了",
            "partner_message": "再让她五分钟",
        }
    )
    assert clock["now"] == pytest.approx(3.0)
    assert cleared == [True]
    assert events == []
    speakers = {bubble[0] for bubble in bubbles}
    assert {"Aion", "Connor"} <= speakers
    texts = [bubble[1] for bubble in bubbles]
    assert any("别盯屏幕了" in text for text in texts)
    assert any("再让她五分钟" in text for text in texts)
    assert any("Esc" in text for text in texts)
    assert len(moves) == 12

    # Every step is bounded in size and clamped inside the monitor margins.
    prev = (1000, 500)
    for x, y in moves:
        assert 32 <= x <= 1920 - 32
        assert 32 <= y <= 1080 - 32
        assert math.hypot(x - prev[0], y - prev[1]) <= 56.5
        prev = (x, y)


def test_mouse_tug_controller_single_tug_mode_and_escape_abort():
    controller, clock, moves, bubbles, cleared, events = _tug_harness()
    controller.run(
        {
            "mode": "tug",
            "duration_sec": 3.0,
            "actor": "connor",
            "actor_name": "Connor",
            "partner": "aion",
            "partner_name": "Aion",
            "message": "歇两分钟",
        }
    )
    assert cleared == [True]
    assert {bubble[0] for bubble in bubbles} == {"Connor"}
    assert any("歇两分钟" in bubble[1] for bubble in bubbles)
    assert moves

    calls = {"n": 0}

    def escape_after_two():
        calls["n"] += 1
        return calls["n"] >= 3

    controller2, clock2, moves2, bubbles2, cleared2, events2 = _tug_harness(
        escape=escape_after_two
    )
    controller2.run(
        {
            "mode": "tug_of_war",
            "duration_sec": 3.0,
            "actor": "aion",
            "actor_name": "Aion",
            "partner": "connor",
            "partner_name": "Connor",
            "message": "拉一下",
            "partner_message": "拉住",
        }
    )
    assert events2 == ["mouse_escaped"]
    assert len(moves2) == 2
    assert clock2["now"] == pytest.approx(0.5)
    assert cleared2 == []
    assert bubbles2[-1][0] == "Aion"
    assert "Esc" in bubbles2[-1][1]


def test_mouse_tug_controller_dnd_skip_and_stop_event():
    fullscreen_sensor = type(
        "_Sensor",
        (),
        {"get_foreground_info": staticmethod(lambda: {"process": "game.exe", "is_fullscreen": True})},
    )()
    controller, clock, moves, bubbles, cleared, events = _tug_harness(
        sensor=fullscreen_sensor
    )
    controller.run({"mode": "tug_of_war", "duration_sec": 3.0})
    assert moves == []
    assert events == []
    assert clock["now"] == 0.0

    meeting_sensor = type(
        "_Sensor",
        (),
        {"get_foreground_info": staticmethod(lambda: {"process": "WeMeetApp.EXE", "is_fullscreen": False})},
    )()
    controller2, clock2, moves2, bubbles2, cleared2, events2 = _tug_harness(
        sensor=meeting_sensor
    )
    controller2.set_dnd_processes(["wemeetapp.exe", "zoom.exe"])
    controller2.run({"mode": "tug_of_war", "duration_sec": 3.0})
    assert moves2 == []
    assert clock2["now"] == 0.0

    code_sensor = type(
        "_Sensor",
        (),
        {"get_foreground_info": staticmethod(lambda: {"process": "Code.exe", "is_fullscreen": False})},
    )()
    controller3, clock3, moves3, bubbles3, cleared3, events3 = _tug_harness(
        sensor=code_sensor
    )
    controller3.set_dnd_processes(["wemeetapp.exe"])
    controller3.run({"mode": "tug", "duration_sec": 3.0})
    assert moves3
    assert cleared3 == [True]

    stopped_controller, _clock, stopped_moves, _bubbles, _cleared, _events = _tug_harness()
    stopped_controller.stop()
    stopped_controller.run({"mode": "tug", "duration_sec": 3.0})
    assert stopped_moves == []


def test_mouse_tug_controller_start_uses_injected_thread_factory():
    spawned: list[tuple] = []

    class _FakeThread:
        def __init__(self, target, args, daemon):
            self.target = target
            self.args = args
            self.daemon = daemon
            self.started = False

        def start(self):
            self.started = True

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return False

    def factory(target, args, daemon):
        thread = _FakeThread(target, args, daemon)
        spawned.append(thread)
        return thread

    controller, _clock, moves, _bubbles, _cleared, _events = _tug_harness(
        thread_factory=factory
    )
    controller.start({"mode": "tug", "duration_sec": 3.0})
    assert len(spawned) == 1
    assert spawned[0].started is True
    assert spawned[0].daemon is True
    assert spawned[0].args[0]["mode"] == "tug"
    controller.stop()
    # After stop, running the spawned target performs no cursor movement.
    spawned[0].target(*spawned[0].args)
    assert moves == []


def test_desktop_graffiti_has_bubble_helpers_and_no_click_api():
    source = (
        Path(__file__).resolve().parent.parent / "desktop_companion.py"
    ).read_text(encoding="utf-8")
    assert "def show_bubble(" in source
    assert "def compute_opposite_pull(" in source
    assert "def interpolate_tug_step(" in source
    assert "def move_cursor_safely(" in source
    assert "def set_dnd_processes(" in source
    assert "class MouseTugController" in source
    assert "MOUSEEVENTF_LEFTDOWN" not in source
    assert "MOUSEEVENTF_RIGHTDOWN" not in source
    assert "mouse_event" not in source

def test_normalize_render_strokes_legacy_and_rich():
    legacy = desktop_companion.normalize_render_strokes(
        [[[0.1, 0.2], [0.9, 0.8]]],
        default_color="#4CE09B",
        default_width=9,
    )
    assert len(legacy) == 1
    assert legacy[0]["color"] == "#4CE09B"
    assert legacy[0]["width"] == 9
    assert legacy[0]["smooth"] is True

    rich = desktop_companion.normalize_render_strokes(
        [
            {"points": [[0.5, 0.5]], "color": "#010203", "width": 12, "smooth": False},
            {"points": [[0.2, 0.3], [0.8, 0.3]], "color": "#fd6", "width": 30, "smooth": True},
            {"points": []},
        ],
        default_color="#62B0FF",
    )
    assert len(rich) == 2
    assert len(rich[0]["points"]) == 2
    assert rich[0]["color"] == "#62B0FF"
    assert rich[0]["smooth"] is False
    assert rich[1]["color"] == "#FFDD66"
    assert rich[1]["width"] == 16


def test_graffiti_history_and_merge_preserve_doodle_title(tmp_path):
    aion_cmd = {
        "action": "board",
        "actor": "aion",
        "actor_name": "Aion",
        "entries": [{"actor": "aion", "name": "Aion", "text": "喝口水"}],
        "shape": "热拿铁",
        "doodle_title": "冒热气的热拿铁",
        "strokes": [
            {"points": [[0.2, 0.4], [0.8, 0.4]], "color": "#FFF3D6", "width": 8, "smooth": True},
        ],
        "rest_mode": False,
    }
    connor_text_only = {
        "action": "board",
        "actor": "connor",
        "actor_name": "Connor",
        "entries": [{"actor": "connor", "name": "Connor", "text": "我加点奶"}],
        "shape": "",
        "strokes": [],
        "rest_mode": False,
    }
    merged = desktop_companion.merge_duo_board_cmd(aion_cmd, connor_text_only)
    assert merged is not None
    assert merged["doodle_title"] == "冒热气的热拿铁"

    store = desktop_companion.GraffitiHistoryStore(tmp_path / "h.json")
    item = store.add("board", merged)
    assert item["doodle_title"] == "冒热气的热拿铁"
    assert "冒热气的热拿铁" in item["summary"]
