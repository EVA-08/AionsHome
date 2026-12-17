"""Pure/controller tests for desktop companion NetEase playback (#152).

No real win32/SMTC/process/audio calls: all seams are injected.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import desktop_companion


def test_parse_command_executable_and_orpheus_uri():
    exe = desktop_companion.parse_command_executable(
        '"G:\\音乐\\CloudMusic\\cloudmusic.exe"--webcmd="%1"'
    )
    assert exe == r"G:\音乐\CloudMusic\cloudmusic.exe"
    assert desktop_companion.parse_command_executable("") is None
    assert desktop_companion.parse_command_executable("cloudmusic.exe --webcmd=x") == "cloudmusic.exe"

    uri = desktop_companion.build_orpheus_play_uri(186016)
    assert uri.startswith("orpheus://")
    decoded = json.loads(base64.b64decode(uri[len("orpheus://"):]).decode("utf-8"))
    assert decoded == {"type": "song", "id": 186016, "cmd": "play", "channel": "webset"}


def test_netease_controller_plays_song_id_and_pauses():
    events: list[tuple] = []
    states = {"status": "PLAYING"}

    def run_smtc(action: str) -> str:
        events.append(("smtc", action))
        if action == "status":
            return states["status"]
        if action == "pause":
            return "PAUSED"
        return "PLAYING"

    def find_hwnd():
        return (1234, "CloudMusic")

    controller = desktop_companion.NeteaseDesktopController(
        exe_path="C:/CloudMusic/cloudmusic.exe",
        run_smtc=run_smtc,
        find_hwnd=find_hwnd,
        send_command=lambda hwnd, cmd: events.append(("appcmd", hwnd, cmd)) or True,
        launch_uri=lambda uri: events.append(("uri", uri)),
        launch_exe=lambda args: events.append(("exe", tuple(args))),
        startfile=lambda target: events.append(("startfile", target)),
        sleep=lambda _s: None,
        search_song_id=lambda keyword: None,
        clock=lambda: 500.0,
    )

    result = controller.play_song(song_id=186016, keyword="稻香", title="稻香")
    assert result == "PLAYING"
    uri_events = [e for e in events if e[0] == "uri"]
    assert uri_events and uri_events[0][1] == desktop_companion.build_orpheus_play_uri(186016)
    assert any(e[0] == "smtc" and e[1] == "status" for e in events)
    assert controller._last_started_ts == 500.0

    events.clear()
    assert controller.pause_if_playing() == "PAUSED"
    assert ("smtc", "pause") in events

    # When SMTC reports NONE, appcommand pause is attempted.
    events.clear()
    controller2 = desktop_companion.NeteaseDesktopController(
        exe_path=None,
        run_smtc=lambda action: "NONE",
        find_hwnd=lambda: (4321, "CloudMusic"),
        send_command=lambda hwnd, cmd: events.append(("appcmd", hwnd, cmd)) or True,
        launch_uri=lambda uri: events.append(("uri", uri)),
        launch_exe=lambda args: None,
        startfile=lambda target: None,
        sleep=lambda _s: None,
        search_song_id=lambda keyword: None,
    )
    assert controller2.pause_if_playing() == "APPCOMMAND_PAUSED"
    assert ("appcmd", 4321, 47) in events


def test_netease_controller_keyword_fallback_searches_or_launches_search():
    events: list[tuple] = []
    controller = desktop_companion.NeteaseDesktopController(
        exe_path="C:/CloudMusic/cloudmusic.exe",
        run_smtc=lambda action: "PLAYING" if action == "status" else "NONE",
        find_hwnd=lambda: (11, "CloudMusic"),
        send_command=lambda hwnd, cmd: True,
        launch_uri=lambda uri: events.append(("uri", uri)),
        launch_exe=lambda args: events.append(("exe", tuple(args))),
        startfile=lambda target: events.append(("startfile", target)),
        sleep=lambda _s: None,
        search_song_id=lambda keyword: 777 if "晴天" in keyword else None,
        clock=lambda: 10.0,
    )
    # Keyword search resolves to a song id -> protocol URI is used.
    assert controller.play_song(song_id=None, keyword="晴天 周杰伦") in ("PLAYING", "DISPATCHED")
    uri_events = [e[1] for e in events if e[0] == "uri"]
    assert any(desktop_companion.build_orpheus_play_uri(777) == u for u in uri_events)
    assert "晴天" in controller.last_keyword

    # Search unavailable -> keyword search URI fallback is launched instead of crashing.
    events.clear()
    result = controller.play_song(song_id=None, keyword="不存在的歌")
    assert result == "KEYWORD_FALLBACK"
    uri_events = [e[1] for e in events if e[0] == "uri"]
    assert uri_events and "music.163.com" in uri_events[0]
    assert "%E4%B8%8D%E5%AD%98%E5%9C%A8%E7%9A%84%E6%AD%8C" in uri_events[0] or "不存在的歌" in uri_events[0]

    # No keyword and no id -> media play fallback.
    assert controller.play_song(song_id=None, keyword="") == "STARTED"


def test_companion_controller_handles_netease_messages_and_state_flag():
    plays: list[dict] = []
    pauses: list[bool] = []
    sent: list[dict] = []
    posted: list[tuple[str, dict]] = []

    controller = desktop_companion.CompanionController(
        on_show_board=lambda data: None,
        on_clear_board=lambda: None,
        send_ws=lambda msg: sent.append(msg),
        http_post=lambda url, payload: posted.append((url, payload)),
        api_base="http://127.0.0.1:8080",
        platform="win32",
        on_netease_play=lambda data: plays.append(data),
        on_netease_pause=lambda: pauses.append(True),
        cloudmusic_available=lambda: True,
    )
    assert controller.state_payload() == {"platform": "win32", "cloudmusic": True}

    controller.handle_server_message(
        {
            "type": "desktop_command",
            "data": {
                "action": "netease_play",
                "song_id": 186016,
                "title": "稻香",
                "artist": "周杰伦",
                "keyword": "稻香 周杰伦",
            },
        }
    )
    assert len(plays) == 1
    assert plays[0]["song_id"] == 186016
    assert plays[0]["keyword"] == "稻香 周杰伦"

    controller.handle_server_message(
        {"type": "desktop_command", "data": {"action": "netease_pause", "source": "web"}}
    )
    assert pauses == [True]

    controller.trigger_test_action("netease_play")
    url, payload = posted[-1]
    assert url.endswith("/api/desktop-presence/trigger")
    assert payload["action"] == "netease_play"
    assert payload["keyword"]


def test_tray_menu_exposes_netease_test_action():
    calls: list[tuple] = []
    tray = desktop_companion.DesktopTrayIcon(
        on_open_board=lambda: None,
        on_clear_board=lambda: None,
        on_test_action=lambda action: calls.append(("test", action)),
        on_quit=lambda: None,
    )
    items = tray.menu_items()
    commands = {label: cmd for cmd, label in items if label}
    assert any("网易云" in label for label in commands)
    netease_cmd = next(cmd for label, cmd in commands.items() if "网易云" in label)
    tray.handle_command(netease_cmd)
    assert ("test", "netease_play") in calls
    assert not any("抢鼠标" in label for label in commands)
