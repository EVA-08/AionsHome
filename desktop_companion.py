"""AionsHome Windows Desktop Interactive Companion (#148 base + #150 doodle + #151 mouse).

Implements the single-instance system tray companion, WebSocket
connect/reconnect + state/heartbeat reporting, the frosted on-screen board
(糊屏留言板), the click-through screen doodle overlay with bounded
auto-clearing history, and the move-only mouse tug / quiet-mode / DND-aware
controller. NetEase playback is owned by #152 and is intentionally skipped
here.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import math
import os
import queue
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    import ctypes.wintypes as wintypes
except Exception:
    # pragma: no cover - non-Windows fallback
    wintypes = None

try:
    import win32api
    import win32con
    import win32gui
    import win32process
except ImportError:  # pragma: no cover - non-Windows fallback
    win32api = None
    win32con = None
    win32gui = None
    win32process = None

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None

try:
    import tkinter as tk
except ImportError:  # pragma: no cover - headless test environments
    tk = None

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover
    Image = None
    ImageDraw = None

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None


BASE_DIR = Path(__file__).resolve().parent
API_BASE = os.environ.get("AIONSHOME_API_BASE", "http://127.0.0.1:8080")
WS_URL = os.environ.get("AIONSHOME_WS_URL", "ws://127.0.0.1:8080/ws")

GLASS_BG = "#141923"
GLASS_CARD = "#1C2333"
GLASS_CARD_ALT = "#20283B"
GLASS_BORDER = "#2F3D57"
TEXT_PRIMARY = "#F1F5FF"
TEXT_SECONDARY = "#94A3B8"
CHROMA_KEY = "#010203"

ACTOR_ACCENTS = {
    "aion": "#4CE09B",
    "connor": "#62B0FF",
    "user": "#F2849E",
}

PRESET_SHAPES: dict[str, list[list[list[float]]]] = {
    "heart": [[
        [0.50, 0.30], [0.43, 0.21], [0.34, 0.16], [0.24, 0.17], [0.16, 0.24],
        [0.14, 0.35], [0.18, 0.48], [0.26, 0.60], [0.37, 0.72], [0.50, 0.84],
        [0.63, 0.72], [0.74, 0.60], [0.82, 0.48], [0.86, 0.35], [0.84, 0.24],
        [0.76, 0.17], [0.66, 0.16], [0.57, 0.21], [0.50, 0.30],
    ]],
    "fox": [
        [
            [0.26, 0.42], [0.21, 0.25], [0.22, 0.14], [0.33, 0.22], [0.42, 0.31],
            [0.50, 0.30], [0.58, 0.31], [0.67, 0.22], [0.78, 0.14], [0.79, 0.25],
            [0.74, 0.42], [0.81, 0.56], [0.71, 0.69], [0.50, 0.82], [0.29, 0.69],
            [0.19, 0.56], [0.26, 0.42],
        ],
        [[0.36, 0.49], [0.40, 0.47], [0.43, 0.49]],
        [[0.57, 0.49], [0.60, 0.47], [0.64, 0.49]],
        [[0.46, 0.66], [0.50, 0.70], [0.54, 0.66]],
    ],
    "star": [[
        [0.50, 0.12], [0.60, 0.38], [0.88, 0.39], [0.66, 0.56],
        [0.74, 0.84], [0.50, 0.67], [0.26, 0.84], [0.34, 0.56],
        [0.12, 0.39], [0.40, 0.38], [0.50, 0.12],
    ]],
    "cat": [
        [
            [0.24, 0.46], [0.23, 0.28], [0.27, 0.18], [0.36, 0.28], [0.43, 0.34],
            [0.57, 0.34], [0.64, 0.28], [0.73, 0.18], [0.77, 0.28], [0.76, 0.46],
            [0.80, 0.60], [0.74, 0.73], [0.62, 0.81], [0.50, 0.83], [0.38, 0.81],
            [0.26, 0.73], [0.20, 0.60], [0.24, 0.46],
        ],
        [[0.37, 0.53], [0.40, 0.52]],
        [[0.60, 0.52], [0.63, 0.53]],
        [[0.43, 0.63], [0.47, 0.66], [0.50, 0.62], [0.53, 0.66], [0.57, 0.63]],
        [[0.12, 0.56], [0.25, 0.57]],
        [[0.13, 0.64], [0.26, 0.62]],
        [[0.75, 0.57], [0.88, 0.56]],
        [[0.74, 0.62], [0.87, 0.64]],
    ],
    "wave": [[
        [0.08, 0.50], [0.14, 0.41], [0.20, 0.38], [0.26, 0.42], [0.32, 0.51],
        [0.38, 0.59], [0.44, 0.62], [0.50, 0.58], [0.56, 0.49], [0.62, 0.41],
        [0.68, 0.38], [0.74, 0.42], [0.80, 0.51], [0.86, 0.58], [0.92, 0.52],
    ]],
    "clock": [
        [
            [0.50, 0.15], [0.59, 0.16], [0.68, 0.20], [0.75, 0.25], [0.80, 0.33],
            [0.84, 0.41], [0.85, 0.50], [0.84, 0.59], [0.80, 0.68], [0.75, 0.75],
            [0.68, 0.80], [0.59, 0.84], [0.50, 0.85], [0.41, 0.84], [0.32, 0.80],
            [0.25, 0.75], [0.20, 0.68], [0.16, 0.59], [0.15, 0.50], [0.16, 0.41],
            [0.20, 0.33], [0.25, 0.25], [0.32, 0.20], [0.41, 0.16], [0.50, 0.15],
        ],
        [[0.50, 0.50], [0.50, 0.29]],
        [[0.50, 0.50], [0.67, 0.58]],
    ],
    "arrow": [
        [[0.16, 0.72], [0.46, 0.46], [0.78, 0.24]],
        [[0.56, 0.22], [0.78, 0.24], [0.72, 0.46]],
    ],
}

SHAPE_LABELS = {
    "heart": "爱心",
    "fox": "小狐狸",
    "star": "星星",
    "cat": "小猫",
    "wave": "波浪",
    "clock": "时钟",
    "arrow": "箭头",
}

DOODLE_DEFAULT_DURATION_SEC = 12.0
DOODLE_MIN_DURATION_SEC = 4.0
DOODLE_MAX_DURATION_SEC = 20.0

_DESKTOP_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


# ── NetEase CloudMusic helpers (SMTC + URI + keyword fallback) ───────────────

def parse_command_executable(command_template: str) -> str | None:
    raw = str(command_template or "").strip()
    if not raw:
        return None
    if raw.startswith('"'):
        end = raw.find('"', 1)
        if end > 1:
            return raw[1:end]
    exe_match = re.search(r'([A-Za-z]:\\[^"\r\n]*?\.exe)', raw, re.IGNORECASE)
    if exe_match:
        return exe_match.group(1)
    first = raw.split()[0].strip('"')
    return first if first.lower().endswith(".exe") else None


def discover_cloudmusic_exe() -> str | None:
    if winreg is not None:
        for reg_path in (r"orpheus\shell\open\command", r"cloudmusic\shell\open\command"):
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, reg_path) as key:
                    val, _ = winreg.QueryValueEx(key, "")
                exe = parse_command_executable(str(val))
                if exe and os.path.isfile(exe):
                    return exe
            except OSError:
                continue
    for candidate in (
        r"G:\音乐\CloudMusic\cloudmusic.exe",
        r"C:\Program Files (x86)\Netease\CloudMusic\cloudmusic.exe",
        r"C:\Program Files\Netease\CloudMusic\cloudmusic.exe",
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def build_orpheus_play_uri(song_id: int | str) -> str:
    raw_id = str(song_id).strip()
    sid: int | str = int(raw_id) if raw_id.isdigit() else raw_id
    payload = json.dumps(
        {"type": "song", "id": sid, "cmd": "play", "channel": "webset"},
        separators=(",", ":"),
    )
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return f"orpheus://{encoded}"


def find_cloudmusic_hwnd() -> tuple[int, str]:
    if sys.platform != "win32" or win32gui is None:
        return (0, "")
    matches: list[tuple[int, str]] = []

    def _cb(hwnd, _):
        try:
            cls = win32gui.GetClassName(hwnd)
            if cls == "OrpheusBrowserHost":
                matches.append((int(hwnd), (win32gui.GetWindowText(hwnd) or "").strip()))
        except Exception:
            pass

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return (0, "")
    if matches:
        return matches[0]
    return (0, "")


def send_appcommand(hwnd: int, cmd_id: int) -> bool:
    if sys.platform != "win32" or win32gui is None or not hwnd:
        return False
    try:
        win32gui.PostMessage(int(hwnd), 0x0319, int(hwnd), int(cmd_id) << 16)
        return True
    except Exception:
        return False


_SMTC_PS_SCRIPT = r"""
$Action = if ($env:AION_SMTC_ACTION) { $env:AION_SMTC_ACTION } else { "status" }
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
Function Await-WinRT($op, $type) {
    $m = $asTaskGeneric.MakeGenericMethod($type)
    $t = $m.Invoke($null, @($op))
    $t.Wait(-1) | Out-Null
    return $t.Result
}
$mgr = Await-WinRT ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
$sessions = $mgr.GetSessions()
$target = $null
foreach ($s in $sessions) {
    $id = ([string]$s.SourceAppUserModelId).ToLowerInvariant()
    if ($id -match 'cloudmusic|netease|orpheus') {
        $target = $s
        break
    }
}
if (-not $target) { Write-Output "NONE"; exit 0 }
$status = [string]$target.GetPlaybackInfo().PlaybackStatus
if ($Action -eq "status") { Write-Output $status; exit 0 }
if ($Action -eq "pause") {
    if ($status -eq "Playing") {
        Await-WinRT ($target.TryPauseAsync()) ([bool]) | Out-Null
        Write-Output "PAUSED"
    } else {
        Write-Output "NOT_PLAYING:$status"
    }
    exit 0
}
if ($Action -eq "play") {
    if ($status -ne "Playing") {
        Await-WinRT ($target.TryPlayAsync()) ([bool]) | Out-Null
        Write-Output "PLAYING"
    } else {
        Write-Output "ALREADY_PLAYING"
    }
    exit 0
}
Write-Output $status
"""


class NeteaseDesktopController:
    """Drive the desktop NetEase CloudMusic client without a UI dependency."""

    def __init__(
        self,
        *,
        exe_path: str | None = None,
        discover: Callable[[], str | None] | None = None,
        run_smtc: Callable[[str], str] | None = None,
        find_hwnd: Callable[[], tuple[int, str]] | None = None,
        send_command: Callable[[int, int], bool] | None = None,
        launch_uri: Callable[[str], None] | None = None,
        launch_exe: Callable[[list[str]], None] | None = None,
        startfile: Callable[[str], None] | None = None,
        search_song_id: Callable[[str], int | str | None] | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
    ):
        self.exe_path = exe_path if exe_path is not None else (
            discover() if discover is not None else discover_cloudmusic_exe()
        )
        self._lock = threading.Lock()
        self._last_started_ts = 0.0
        self.last_keyword = ""
        self._run_smtc_override = run_smtc
        self._find_hwnd_override = find_hwnd
        self._send_command_override = send_command
        self._launch_uri_override = launch_uri
        self._launch_exe_override = launch_exe
        self._startfile_override = startfile
        self._search_song_id_override = search_song_id
        self._sleep_override = sleep
        self._clock = clock or time.time
        self._monotonic = monotonic or time.monotonic

    @staticmethod
    def _run_smtc(action: str) -> str:
        if sys.platform != "win32":
            return "UNSUPPORTED"
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    _SMTC_PS_SCRIPT,
                ],
                env={**os.environ, "AION_SMTC_ACTION": action},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else "NONE"
        except Exception:
            return "ERROR"

    def _smtc(self, action: str) -> str:
        fn = self._run_smtc_override or self._run_smtc
        return fn(action)

    def _hwnd(self) -> tuple[int, str]:
        fn = self._find_hwnd_override or find_cloudmusic_hwnd
        return fn()

    def _send_command(self, hwnd: int, cmd_id: int) -> bool:
        fn = self._send_command_override or send_appcommand
        return bool(fn(hwnd, cmd_id))

    def _sleep(self, seconds: float) -> None:
        if self._sleep_override is not None:
            self._sleep_override(seconds)
        else:
            time.sleep(seconds)

    def _startfile(self, target: str) -> None:
        if self._startfile_override is not None:
            self._startfile_override(target)
        else:
            os.startfile(target)  # type: ignore[attr-defined]

    def _launch_exe(self, args: list[str], *, detached: bool = False) -> None:
        if self._launch_exe_override is not None:
            self._launch_exe_override(args)
        else:
            subprocess.Popen(
                args,
                creationflags=getattr(
                    subprocess, "DETACHED_PROCESS", 0
                ) if detached else 0,
            )

    def _search_song_id(self, keyword: str) -> int | str | None:
        if self._search_song_id_override is not None:
            return self._search_song_id_override(keyword)
        try:
            url = (
                "https://music.163.com/api/search/get/web?s="
                + quote(keyword.strip())
                + "&type=1&limit=1"
            )
            req = Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://music.163.com/",
                },
            )
            with urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            songs = ((data or {}).get("result") or {}).get("songs") or []
            if songs:
                return songs[0].get("id")
        except Exception:
            return None
        return None

    def is_playing(self) -> bool:
        return self._smtc("status").upper() == "PLAYING"

    def pause_if_playing(self) -> str:
        with self._lock:
            res = self._smtc("pause")
            if res != "NONE":
                return res
            hwnd, _ = self._hwnd()
            if hwnd and self._send_command(hwnd, 47):  # APPCOMMAND_MEDIA_PAUSE
                return "APPCOMMAND_PAUSED"
            return "NONE"

    def _launch_uri(self, uri: str) -> None:
        if self._launch_uri_override is not None:
            self._launch_uri_override(uri)
            return
        try:
            self._startfile(uri)
            return
        except Exception:
            pass
        if self.exe_path and os.path.isfile(self.exe_path):
            self._launch_exe([self.exe_path, f"--webcmd={uri}"], detached=True)

    def _ensure_client_ready(self) -> tuple[int, str]:
        hwnd, title = self._hwnd()
        if hwnd:
            return hwnd, title
        try:
            if self.exe_path and os.path.isfile(self.exe_path):
                self._launch_exe([self.exe_path], detached=True)
            else:
                self._startfile("orpheus://")
        except Exception:
            pass
        deadline = self._monotonic() + 10.0
        attempts = 0
        while self._monotonic() < deadline and attempts < 25:
            attempts += 1
            self._sleep(0.4)
            hwnd, title = self._hwnd()
            if hwnd:
                self._sleep(1.5)
                return hwnd, title
        return (0, "")

    def play_song(
        self,
        *,
        song_id: int | str | None,
        keyword: str = "",
        title: str = "",
    ) -> str:
        with self._lock:
            self.last_keyword = str(keyword or "").strip()
            resolved_id = song_id
            if not resolved_id and self.last_keyword:
                try:
                    resolved_id = self._search_song_id(self.last_keyword)
                except Exception:
                    resolved_id = None
            hwnd, prev_title = self._ensure_client_ready()
            if not resolved_id:
                if self.last_keyword:
                    self._launch_uri(
                        "https://music.163.com/#/search/m/?s="
                        + quote(self.last_keyword)
                    )
                    self._last_started_ts = self._clock()
                    return "KEYWORD_FALLBACK"
                if self._smtc("play") == "NONE" and hwnd:
                    self._send_command(hwnd, 46)  # APPCOMMAND_MEDIA_PLAY
                self._last_started_ts = self._clock()
                return "STARTED"

            self._launch_uri(build_orpheus_play_uri(resolved_id))
            self._sleep(2.2)
            state = self._smtc("status").upper()
            _, cur_title = self._hwnd()
            title_matched = bool(
                (title and title.lower() in cur_title.lower())
                or (cur_title and cur_title != prev_title)
            )
            if state != "PLAYING" and not title_matched:
                try:
                    self._startfile(f"orpheus://song/{resolved_id}/?autoplay=1")
                except Exception:
                    pass
                self._sleep(1.6)
                smtc_res = self._smtc("play").upper()
                if smtc_res == "NONE" and hwnd:
                    self._send_command(hwnd, 46)
                state = smtc_res
            self._last_started_ts = self._clock()
            return state if state != "NONE" else ("PLAYING" if title_matched else "DISPATCHED")


# ── Pure helpers ─────────────────────────────────────────────────────────────

def compute_board_geometry(sw: int, sh: int, dpi_scale: float = 1.0) -> tuple[int, int, int, int]:
    scale = max(1.0, min(2.0, float(dpi_scale or 1.0)))
    w = min(max(int(740 * scale), int(sw * 0.26)), 960, max(520, sw - 120))
    h = min(max(int(640 * scale), int(sh * 0.56)), 840, max(480, sh - 120))
    x = max(20, (sw - w) // 2)
    y = max(20, (sh - h) // 2)
    return w, h, x, y


def pick_graffiti_font_size(text: str, screen_h: int) -> int:
    length = len(str(text or "").strip())
    sh = max(720, int(screen_h or 1080))
    if length <= 14:
        return max(48, min(68, int(sh * 0.044)))
    if length <= 30:
        return max(38, min(54, int(sh * 0.034)))
    return max(30, min(44, int(sh * 0.027)))


def _extract_board_entries(cmd: dict[str, Any] | None) -> list[dict[str, str]]:
    if not isinstance(cmd, dict):
        return []
    raw_entries = cmd.get("entries")
    if not raw_entries:
        text = str(cmd.get("text") or "").strip()
        if not text:
            return []
        raw_entries = [{
            "actor": str(cmd.get("actor") or "aion"),
            "name": str(cmd.get("actor_name") or "Aion"),
            "text": text,
        }]
    out: list[dict[str, str]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        actor = str(item.get("actor") or cmd.get("actor") or "aion")
        name = str(item.get("name") or cmd.get("actor_name") or actor.upper())
        out.append({"actor": actor, "name": name, "text": text})
    return out


def merge_duo_board_cmd(
    active_cmd: dict[str, Any] | None,
    incoming_cmd: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Stack two different actors' live desktop boards onto one duo overlay."""
    if not isinstance(active_cmd, dict) or not isinstance(incoming_cmd, dict):
        return None
    if active_cmd.get("rest_mode") or incoming_cmd.get("rest_mode"):
        return None
    prev_entries = _extract_board_entries(active_cmd)
    new_entries = _extract_board_entries(incoming_cmd)
    if len(prev_entries) != 1 or len(new_entries) != 1:
        return None
    prev_actor = prev_entries[0]["actor"]
    new_actor = new_entries[0]["actor"]
    if prev_actor == new_actor:
        return None

    has_new_strokes = bool(incoming_cmd.get("strokes"))
    shape = (
        str(incoming_cmd.get("shape") or "")
        if has_new_strokes
        else str(active_cmd.get("shape") or "")
    )
    doodle_title = (
        str(incoming_cmd.get("doodle_title") or "")
        if has_new_strokes
        else str(active_cmd.get("doodle_title") or "")
    )
    strokes = (
        list(incoming_cmd.get("strokes") or [])
        if has_new_strokes
        else list(active_cmd.get("strokes") or [])
    )
    stroke_actor = (
        new_actor
        if has_new_strokes
        else str(active_cmd.get("stroke_actor") or prev_actor)
    )
    return {
        "action": "board",
        "actor": prev_actor,
        "actor_name": f"{prev_entries[0]['name']} & {new_entries[0]['name']}",
        "entries": [prev_entries[0], new_entries[0]],
        "shape": shape,
        "doodle_title": doodle_title,
        "strokes": strokes,
        "stroke_actor": stroke_actor,
        "rest_mode": False,
        "rest_message": "",
    }


def compute_graffiti_entry_centers(
    screen_w: int,
    screen_h: int,
    count: int,
    *,
    has_strokes: bool,
    rest_mode: bool = False,
) -> list[tuple[int, int]]:
    sw = max(320, int(screen_w or 1920))
    sh = max(320, int(screen_h or 1080))
    n = max(1, min(2, int(count or 1)))
    if n == 1:
        ratio = 0.54 if (has_strokes and not rest_mode) else (0.44 if rest_mode else 0.42)
        return [(sw // 2, int(sh * ratio))]
    if has_strokes:
        return [
            (int(sw * 0.46), int(sh * 0.44)),
            (int(sw * 0.54), int(sh * 0.65)),
        ]
    return [
        (int(sw * 0.46), int(sh * 0.36)),
        (int(sw * 0.54), int(sh * 0.58)),
    ]


def compute_non_overlapping_doodle_box(
    screen_w: int,
    screen_h: int,
    *,
    content_top: float,
    content_bottom: float,
    bottom_limit: float,
    preferred: str = "above",
    min_size: float = 170.0,
    max_size: float = 340.0,
    gap: float = 20.0,
    top_margin: float = 48.0,
) -> tuple[float, float, float]:
    """Place a square shape strictly above or below text bounds without overlap."""
    sw = max(320, int(screen_w or 1920))
    sh = max(320, int(screen_h or 1080))
    avail_above = max(0.0, float(content_top) - gap - top_margin)
    avail_below = max(0.0, float(bottom_limit) - (float(content_bottom) + gap))
    target = max(min_size, min(max_size, sh * 0.23))

    place_above = preferred != "below"
    if place_above and avail_above < min_size and avail_below > avail_above:
        place_above = False
    elif not place_above and avail_below < min_size and avail_above > avail_below:
        place_above = True

    if place_above:
        avail = avail_above
        size = min(target, avail) if avail > 0 else 110.0
        size = max(110.0, size) if avail >= 110.0 else max(80.0, avail)
        top = max(top_margin, float(content_top) - gap - size)
    else:
        avail = avail_below
        size = min(target, avail) if avail > 0 else 110.0
        size = max(110.0, size) if avail >= 110.0 else max(80.0, avail)
        top = min(float(bottom_limit) - size, float(content_bottom) + gap)
        top = max(float(content_bottom) + 4.0, top)

    left = max(40.0, (sw - size) / 2.0)
    return left, top, size


def normalize_doodle_duration(value: Any) -> float:
    try:
        duration = float(value) if value not in (None, "") else DOODLE_DEFAULT_DURATION_SEC
    except (TypeError, ValueError):
        duration = DOODLE_DEFAULT_DURATION_SEC
    if not math.isfinite(duration):
        duration = DOODLE_DEFAULT_DURATION_SEC
    if duration == 0:
        duration = DOODLE_DEFAULT_DURATION_SEC
    return max(
        DOODLE_MIN_DURATION_SEC,
        min(DOODLE_MAX_DURATION_SEC, duration),
    )


class GraffitiAutoClearTracker:
    """Hold on-screen graffiti while user is away, then start countdown once she returns."""

    def __init__(self, *, clock: Callable[[], float] | None = None):
        self._clock = clock or time.monotonic
        self.delay_sec: float = DOODLE_DEFAULT_DURATION_SEC
        self.waiting_for_return: bool = False
        self.countdown_started_at: float | None = None

    def _now(self, now: float | None) -> float:
        return float(self._clock()) if now is None else float(now)

    def is_armed(self) -> bool:
        return self.waiting_for_return or self.countdown_started_at is not None

    def arm(
        self,
        delay_sec: float,
        *,
        idle_seconds: float,
        hold_if_away: bool = True,
        now: float | None = None,
    ) -> None:
        ts = self._now(now)
        self.delay_sec = max(1.0, float(delay_sec))
        if hold_if_away and float(idle_seconds or 0.0) >= 8.0:
            self.waiting_for_return = True
            self.countdown_started_at = None
        else:
            self.waiting_for_return = False
            self.countdown_started_at = ts

    def reset(self, delay_sec: float | None = None, *, now: float | None = None) -> None:
        ts = self._now(now)
        if delay_sec is not None:
            self.delay_sec = max(1.0, float(delay_sec))
        self.waiting_for_return = False
        self.countdown_started_at = ts

    def disarm(self) -> None:
        self.waiting_for_return = False
        self.countdown_started_at = None

    def should_clear(self, *, idle_seconds: float, now: float | None = None) -> bool:
        ts = self._now(now)
        if self.waiting_for_return:
            if float(idle_seconds or 0.0) >= 5.0:
                return False
            self.waiting_for_return = False
            self.countdown_started_at = ts
            return False
        if self.countdown_started_at is None:
            return False
        return (ts - self.countdown_started_at) >= self.delay_sec


class GraffitiHistoryStore:
    """Persist recent desktop graffiti & doodles for replay even after auto-clear."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_items: int = 30,
    ):
        self.path = Path(path) if path is not None else (
            BASE_DIR / "aion-chat" / "data" / "desktop_graffiti_history.json"
        )
        self.max_items = max(1, int(max_items))
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = self._load()

    def _load(self) -> list[dict[str, Any]]:
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    return [
                        item
                        for item in raw
                        if isinstance(item, dict) and isinstance(item.get("cmd"), dict)
                    ][: self.max_items]
        except Exception:
            pass
        return []

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(self._items, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except Exception:
            pass

    @staticmethod
    def _summarize(kind: str, cmd: dict[str, Any]) -> str:
        if kind == "board":
            entries = cmd.get("entries") or []
            texts = [
                str(e.get("text") or "").strip()
                for e in entries
                if isinstance(e, dict) and str(e.get("text") or "").strip()
            ]
            text = " / ".join(texts) or str(
                cmd.get("text") or cmd.get("rest_message") or ""
            ).strip()
        else:
            text = str(cmd.get("text") or "").strip()
        shape = str(cmd.get("shape") or "").strip()
        doodle_title = str(cmd.get("doodle_title") or "").strip()
        shape_label = doodle_title or SHAPE_LABELS.get(shape, shape)
        if text and shape_label:
            return f"[{shape_label}] {text}"
        return text or (f"屏幕涂鸦 · {shape_label}" if shape_label else "屏幕涂鸦")

    def add(self, kind: str, cmd: dict[str, Any]) -> dict[str, Any]:
        clean_cmd = json.loads(json.dumps(cmd, ensure_ascii=False))
        now = time.time()
        entry = {
            "id": f"gh_{int(now * 1000)}_{random.randint(100, 999)}",
            "kind": kind,
            "ts": now,
            "actor": str(clean_cmd.get("actor") or "aion"),
            "actor_name": str(clean_cmd.get("actor_name") or "Aion"),
            "shape": str(clean_cmd.get("shape") or ""),
            "doodle_title": str(clean_cmd.get("doodle_title") or ""),
            "summary": self._summarize(kind, clean_cmd)[:140],
            "cmd": clean_cmd,
        }
        with self._lock:
            self._items.insert(0, entry)
            self._items = self._items[: self.max_items]
            self._save()
        return dict(entry)

    def replace(self, item_id: str, kind: str, cmd: dict[str, Any]) -> dict[str, Any] | None:
        clean_cmd = json.loads(json.dumps(cmd, ensure_ascii=False))
        now = time.time()
        with self._lock:
            for item in self._items:
                if item.get("id") == item_id:
                    item.update(
                        {
                            "kind": kind,
                            "ts": now,
                            "actor": str(clean_cmd.get("actor") or "aion"),
                            "actor_name": str(clean_cmd.get("actor_name") or "Aion"),
                            "shape": str(clean_cmd.get("shape") or ""),
                            "doodle_title": str(clean_cmd.get("doodle_title") or ""),
                            "summary": self._summarize(kind, clean_cmd)[:140],
                            "cmd": clean_cmd,
                        }
                    )
                    self._save()
                    return dict(item)
        return None

    def list_items(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._items]

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def get_by_index(self, index: int) -> dict[str, Any] | None:
        with self._lock:
            if 0 <= index < len(self._items):
                return dict(self._items[index])
            return None

    def latest(self) -> dict[str, Any] | None:
        return self.get_by_index(0)


class GraffitiOverlayController:
    """Pure state controller for overlay history, replay and auto-clear timing."""

    def __init__(
        self,
        history: GraffitiHistoryStore | None = None,
        *,
        get_idle_seconds: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.history = history if history is not None else GraffitiHistoryStore()
        self._get_idle_seconds = get_idle_seconds or (lambda: 0.0)
        self.autoclear = GraffitiAutoClearTracker(clock=clock)
        self.active_kind: str = ""
        self.active_cmd: dict[str, Any] | None = None
        self.active_history_id: str = ""
        self.history_idx: int = 0
        self._prev_board_cmd: dict[str, Any] | None = None
        self._prev_board_history_id: str = ""

    def _idle_seconds(self) -> float:
        try:
            return float(self._get_idle_seconds() or 0.0)
        except Exception:
            return 0.0

    @property
    def active_board_cmd(self) -> dict[str, Any] | None:
        return self._prev_board_cmd if self.active_kind == "board" else None

    def begin_doodle(
        self,
        cmd: dict[str, Any],
        *,
        record_history: bool = True,
        history_idx: int = 0,
    ) -> dict[str, Any]:
        clean_cmd = dict(cmd or {})
        clean_cmd["duration_sec"] = normalize_doodle_duration(
            clean_cmd.get("duration_sec")
        )
        self.autoclear.disarm()
        if record_history:
            saved = self.history.add("doodle", clean_cmd)
            self.active_history_id = str(saved.get("id") or "")
            self.history_idx = 0
        else:
            self.history_idx = max(0, int(history_idx))
            item = self.history.get_by_index(self.history_idx)
            self.active_history_id = str(item.get("id") or "") if item else ""
        self.active_kind = "doodle"
        self.active_cmd = clean_cmd
        self._prev_board_cmd = None
        self._prev_board_history_id = ""
        self.autoclear.arm(
            clean_cmd["duration_sec"],
            idle_seconds=self._idle_seconds(),
            hold_if_away=True,
        )
        return dict(clean_cmd)

    def begin_board(
        self,
        cmd: dict[str, Any],
        *,
        record_history: bool = True,
        history_idx: int = 0,
        previous_cmd: dict[str, Any] | None = None,
        previous_history_id: str | None = None,
    ) -> dict[str, Any]:
        clean_cmd = dict(cmd or {})
        self.autoclear.disarm()
        prev_cmd = self._prev_board_cmd if previous_cmd is None else previous_cmd
        prev_id = (
            self._prev_board_history_id
            if previous_history_id is None
            else previous_history_id
        )
        if record_history:
            merged = merge_duo_board_cmd(prev_cmd, clean_cmd)
            if merged is not None:
                clean_cmd = merged
                updated = (
                    self.history.replace(prev_id, "board", clean_cmd) if prev_id else None
                )
                saved = updated or self.history.add("board", clean_cmd)
            else:
                saved = self.history.add("board", clean_cmd)
            self.active_history_id = str(saved.get("id") or "")
            self.history_idx = 0
        else:
            self.history_idx = max(0, int(history_idx))
            item = self.history.get_by_index(self.history_idx)
            self.active_history_id = str(item.get("id") or "") if item else ""
        self.active_kind = "board"
        self.active_cmd = clean_cmd
        rest_mode = bool(clean_cmd.get("rest_mode", False))
        if rest_mode or not record_history:
            self._prev_board_cmd = None
            self._prev_board_history_id = ""
        else:
            self._prev_board_cmd = dict(clean_cmd)
            self._prev_board_history_id = self.active_history_id
        return dict(clean_cmd)

    def tick(
        self,
        *,
        now: float | None = None,
        idle_seconds: float | None = None,
    ) -> bool:
        idle = self._idle_seconds() if idle_seconds is None else float(idle_seconds)
        return self.autoclear.should_clear(idle_seconds=idle, now=now)

    def clear(self) -> None:
        self.autoclear.disarm()
        self.active_kind = ""
        self.active_cmd = None
        self.active_history_id = ""
        self._prev_board_cmd = None
        self._prev_board_history_id = ""

    def replay(self, index: int = 0) -> dict[str, Any] | None:
        item = self.history.get_by_index(max(0, int(index)))
        if not item:
            return None
        kind = str(item.get("kind") or "board")
        cmd = dict(item.get("cmd") or {})
        if kind == "doodle":
            replayed = self.begin_doodle(
                cmd, record_history=False, history_idx=int(index)
            )
        else:
            replayed = self.begin_board(
                cmd, record_history=False, history_idx=int(index)
            )
        return {"kind": kind, "cmd": replayed}


_RENDER_HEX_RE = re.compile(r"^#(?:([0-9a-fA-F]{3})|([0-9a-fA-F]{6}))$")


def _normalize_render_color(raw: Any, fallback: str) -> str:
    match = _RENDER_HEX_RE.match(str(raw or "").strip())
    if not match:
        return fallback
    short, full = match.groups()
    hex_val = ("#" + "".join(ch * 2 for ch in short) if short else "#" + full).upper()
    if hex_val == CHROMA_KEY.upper():
        return fallback
    return hex_val


def normalize_render_strokes(
    raw_strokes: Any,
    *,
    default_color: str,
    default_width: int = 9,
) -> list[dict[str, Any]]:
    """Normalize legacy bare polylines and rich multi-color stroke dicts for Tk rendering."""
    if not isinstance(raw_strokes, list):
        return []
    safe_default = _normalize_render_color(default_color, ACTOR_ACCENTS["aion"])
    base_width = max(3, min(16, int(default_width)))
    out: list[dict[str, Any]] = []

    for item in raw_strokes:
        if isinstance(item, dict):
            raw_pts = item.get("points")
            color = _normalize_render_color(item.get("color"), safe_default)
            try:
                width = max(3, min(16, int(round(float(item.get("width", base_width))))))
            except (TypeError, ValueError):
                width = base_width
            smooth = bool(item.get("smooth", True))
        elif isinstance(item, list):
            raw_pts = item
            color = safe_default
            width = base_width
            smooth = True
        else:
            continue

        if not isinstance(raw_pts, list):
            continue
        pts: list[list[float]] = []
        for pair in raw_pts:
            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                continue
            try:
                x = float(pair[0])
                y = float(pair[1])
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(x) and math.isfinite(y)):
                continue
            pts.append([max(0.0, min(1.0, x)), max(0.0, min(1.0, y))])
        if not pts:
            continue
        if len(pts) == 1:
            pts.append([min(1.0, pts[0][0] + 0.004), min(1.0, pts[0][1] + 0.004)])
        out.append({
            "points": pts,
            "color": color,
            "width": width,
            "smooth": smooth,
        })
    return out


def interpolate_polyline_points(
    polylines: list[list[list[float]]],
    *,
    left: float,
    top: float,
    width: float,
    height: float,
    step_px: float = 10.0,
) -> list[list[tuple[float, float]]]:
    result: list[list[tuple[float, float]]] = []
    for line in polylines:
        if len(line) < 2:
            continue
        dense: list[tuple[float, float]] = []
        for idx in range(len(line) - 1):
            x0 = left + float(line[idx][0]) * width
            y0 = top + float(line[idx][1]) * height
            x1 = left + float(line[idx + 1][0]) * width
            y1 = top + float(line[idx + 1][1]) * height
            seg_len = math.hypot(x1 - x0, y1 - y0)
            steps = max(1, int(math.ceil(seg_len / max(2.0, step_px))))
            for step in range(steps):
                t = step / steps
                dense.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
        dense.append(
            (
                left + float(line[-1][0]) * width,
                top + float(line[-1][1]) * height,
            )
        )
        result.append(dense)
    return result


# ── Mouse tug helpers & controller (#151) ────────────────────────────────────

def get_monitor_rect_at(
    x: int, y: int, *, platform: str | None = None
) -> tuple[int, int, int, int]:
    plat = platform or sys.platform
    if plat != "win32" or win32api is None or win32con is None:
        return (0, 0, 1920, 1080)
    try:
        mon = win32api.MonitorFromPoint(
            (int(x), int(y)), win32con.MONITOR_DEFAULTTONEAREST
        )
        rect = win32api.GetMonitorInfo(mon)["Monitor"]
        return (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    except Exception:
        try:
            sw = win32api.GetSystemMetrics(0) or 1920
            sh = win32api.GetSystemMetrics(1) or 1080
        except Exception:
            sw, sh = 1920, 1080
        return (0, 0, int(sw), int(sh))


def move_cursor_safely(x: int, y: int, *, platform: str | None = None) -> bool:
    """Move the cursor only; this module never synthesizes mouse clicks."""
    plat = platform or sys.platform
    if plat != "win32":
        return False
    try:
        if ctypes.windll.user32.SetCursorPos(int(x), int(y)):
            return True
    except Exception:
        pass
    try:
        if wintypes is None:
            return False
        v_left = ctypes.windll.user32.GetSystemMetrics(76)
        v_top = ctypes.windll.user32.GetSystemMetrics(77)
        v_w = max(1, ctypes.windll.user32.GetSystemMetrics(78))
        v_h = max(1, ctypes.windll.user32.GetSystemMetrics(79))
        norm_x = max(
            0, min(65535, int((int(x) - v_left) * 65535 / max(1, v_w - 1)))
        )
        norm_y = max(
            0, min(65535, int((int(y) - v_top) * 65535 / max(1, v_h - 1)))
        )

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

        inp = _INPUT()
        inp.type = 0  # INPUT_MOUSE
        inp.union.mi = _MOUSEINPUT(
            norm_x, norm_y, 0, 0x0001 | 0x8000 | 0x4000, 0, 0
        )
        return bool(
            ctypes.windll.user32.SendInput(
                1, ctypes.byref(inp), ctypes.sizeof(_INPUT)
            )
        )
    except Exception:
        return False


def compute_opposite_pull(
    user_dx: float, user_dy: float, dir_x: float, dir_y: float
) -> float:
    mag = math.hypot(dir_x, dir_y)
    if mag <= 1e-6:
        return 0.0
    ux = dir_x / mag
    uy = dir_y / mag
    return max(0.0, -(float(user_dx) * ux + float(user_dy) * uy))


def interpolate_tug_step(
    cur_x: int,
    cur_y: int,
    target_x: int,
    target_y: int,
    *,
    gain: float = 0.22,
    max_step_px: float = 28.0,
) -> tuple[int, int]:
    dx = (target_x - cur_x) * gain
    dy = (target_y - cur_y) * gain
    dist = math.hypot(dx, dy)
    if dist > max_step_px and dist > 0:
        scale = max_step_px / dist
        dx *= scale
        dy *= scale
    return int(round(cur_x + dx)), int(round(cur_y + dy))


class MouseTugController:
    """Light cursor tug / duo tug-of-war with injectable OS seams.

    ``run(cmd)`` is synchronous and used directly by unit tests; ``start(cmd)``
    spawns a daemon thread via the injectable ``thread_factory``.
    """

    def __init__(
        self,
        *,
        on_bubble: Callable[[str, str, int, int, str], None] | None = None,
        on_clear_bubble: Callable[[], None] | None = None,
        on_event: Callable[[str], None] | None = None,
        sensor: Any = None,
        get_cursor: Callable[[], tuple[int, int]] | None = None,
        set_cursor: Callable[[int, int], None] | None = None,
        monitor_rect: Callable[[int, int], tuple[int, int, int, int]] | None = None,
        is_escape: Callable[[], bool] | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Any] | None = None,
        thread_factory: Callable[..., Any] | None = None,
    ):
        self.on_bubble = on_bubble
        self.on_clear_bubble = on_clear_bubble
        self.on_event = on_event
        self.sensor = sensor
        self._get_cursor = get_cursor or self.get_cursor_pos
        self._set_cursor = set_cursor or self.set_cursor_pos
        self._monitor_rect = monitor_rect or self.monitor_rect_at
        self._is_escape = is_escape or self.is_escape_pressed
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._thread_factory = thread_factory
        self._stop_event = threading.Event()
        self._thread: Any = None
        self.dnd_processes: set[str] = set()

    @staticmethod
    def is_escape_pressed() -> bool:
        if sys.platform != "win32" or win32api is None:
            return False
        try:
            return bool(win32api.GetAsyncKeyState(0x1B) & 0x8000)
        except Exception:
            return False

    @staticmethod
    def get_cursor_pos() -> tuple[int, int]:
        if sys.platform != "win32" or win32api is None:
            return (0, 0)
        try:
            return tuple(win32api.GetCursorPos())
        except Exception:
            return (0, 0)

    @staticmethod
    def set_cursor_pos(x: int, y: int) -> None:
        move_cursor_safely(int(x), int(y))

    @staticmethod
    def monitor_rect_at(x: int, y: int) -> tuple[int, int, int, int]:
        return get_monitor_rect_at(x, y)

    def set_dnd_processes(self, processes: Any) -> None:
        cleaned: list[str] = []
        for item in processes or []:
            name = str(item).strip().lower()
            if name and name not in cleaned:
                cleaned.append(name)
        self.dnd_processes = set(cleaned)

    def _dnd_blocked(self) -> bool:
        if self.sensor is None:
            return False
        try:
            fg = self.sensor.get_foreground_info() or {}
        except Exception:
            return False
        if fg.get("is_fullscreen"):
            return True
        proc = str(fg.get("process") or "").strip().lower()
        return bool(proc and proc in self.dnd_processes)

    def stop(self) -> None:
        self._stop_event.set()

    def start(self, cmd: dict[str, Any]) -> None:
        self.stop()
        if self._thread is not None:
            try:
                if self._thread.is_alive():
                    self._thread.join(timeout=0.3)
            except Exception:
                pass
        self._stop_event.clear()
        factory = self._thread_factory or (
            lambda target, args, daemon: threading.Thread(
                target=target, args=args, daemon=daemon
            )
        )
        self._thread = factory(self.run, (dict(cmd or {}),), True)
        self._thread.start()

    def run(self, cmd: dict[str, Any]) -> None:
        cmd = dict(cmd or {})
        if self._dnd_blocked():
            return
        try:
            duration = float(cmd.get("duration_sec") or 8.5)
        except (TypeError, ValueError):
            duration = 8.5
        if not math.isfinite(duration):
            duration = 8.5
        duration = max(3.0, min(12.0, duration))
        mode = str(cmd.get("mode") or "tug_of_war")
        if mode not in ("tug", "tug_of_war"):
            mode = "tug_of_war"
        actor_name = str(cmd.get("actor_name") or "Aion")
        partner_name = str(cmd.get("partner_name") or "Connor")
        msg_a = str(cmd.get("message") or "别碰键盘了，先歇会儿！")
        msg_b = str(cmd.get("partner_message") or "等等！再给她五分钟嘛！")
        actor_color = ACTOR_ACCENTS.get(str(cmd.get("actor") or "aion"), ACTOR_ACCENTS["aion"])
        partner_color = ACTOR_ACCENTS.get(
            str(cmd.get("partner") or "connor"), ACTOR_ACCENTS["connor"]
        )

        try:
            cx, cy = self._get_cursor()
        except Exception:
            cx, cy = 0, 0
        try:
            ml, mt, mr, mb = self._monitor_rect(cx, cy)
        except Exception:
            ml, mt, mr, mb = 0, 0, 1920, 1080
        mw = max(320, mr - ml)
        mh = max(240, mb - mt)
        left_target = (ml + int(mw * 0.18), mt + int(mh * 0.46))
        right_target = (ml + int(mw * 0.82), mt + int(mh * 0.54))
        rest_target = (ml + int(mw * 0.76), mt + int(mh * 0.26))

        start_ts = self._clock()
        last_set = (cx, cy)
        last_stage = -1
        resist_until = 0.0
        resist_text = ""
        tick = 0
        escaped = False

        try:
            while not self._stop_event.is_set():
                elapsed = self._clock() - start_ts
                if elapsed >= duration:
                    break
                if tick > 0 and tick % 30 == 0 and self._dnd_blocked():
                    break
                if self._is_escape():
                    escaped = True
                    if self.on_event:
                        self.on_event("mouse_escaped")
                    break

                cur_x, cur_y = self._get_cursor()
                user_dx = cur_x - last_set[0]
                user_dy = cur_y - last_set[1]
                progress = elapsed / max(0.1, duration)

                if mode == "tug_of_war":
                    if progress < 0.28:
                        stage = 0
                        target = left_target
                        speaker, bubble_msg, bubble_color = actor_name, msg_a, actor_color
                    elif progress < 0.56:
                        stage = 1
                        target = right_target
                        speaker, bubble_msg, bubble_color = partner_name, msg_b, partner_color
                    elif progress < 0.82:
                        stage = 2 + int(elapsed / 0.9) % 2
                        target = (
                            ml + int(mw * 0.50 + math.sin(elapsed * 7.5) * mw * 0.26),
                            mt + int(mh * 0.48 + math.cos(elapsed * 5.0) * mh * 0.12),
                        )
                        if stage % 2 == 0:
                            speaker, bubble_msg, bubble_color = actor_name, "别惯着她！按 Esc 才还！", actor_color
                        else:
                            speaker, bubble_msg, bubble_color = partner_name, "鼠标要被扯散架了哈哈！", partner_color
                    else:
                        stage = 4
                        target = rest_target
                        speaker, bubble_msg, bubble_color = actor_name, "听话歇两分钟（按 Esc 随时抢回）", actor_color
                else:
                    stage = 0
                    target = (
                        rest_target[0] + int(math.cos(elapsed * 3.0) * 75),
                        rest_target[1] + int(math.sin(elapsed * 3.0) * 75),
                    )
                    speaker = actor_name
                    bubble_msg = msg_a or "鼠标先没收几秒，去喝口水（按 Esc 投降）"
                    bubble_color = actor_color

                dir_x = target[0] - cur_x
                dir_y = target[1] - cur_y
                if compute_opposite_pull(user_dx, user_dy, dir_x, dir_y) > 18.0:
                    resist_until = self._clock() + 1.1
                    resist_text = (
                        "还敢跟我抢？按 Esc 才还你！"
                        if speaker == actor_name
                        else "哈哈她劲儿挺大，拉住别放！"
                    )
                if self._clock() < resist_until and resist_text:
                    bubble_msg = resist_text

                nx, ny = interpolate_tug_step(
                    cur_x, cur_y, target[0], target[1], gain=0.28, max_step_px=56.0
                )
                nx = max(ml + 32, min(mr - 32, nx))
                ny = max(mt + 32, min(mb - 32, ny))
                self._set_cursor(nx, ny)
                last_set = (nx, ny)

                if self.on_bubble and (stage != last_stage or tick % 3 == 0):
                    last_stage = stage
                    self.on_bubble(speaker, bubble_msg, nx, ny, bubble_color)

                tick += 1
                if tick > 2000:
                    break
                self._sleep(0.016)
        finally:
            if escaped:
                if self.on_bubble:
                    ex, ey = self._get_cursor()
                    self.on_bubble(
                        actor_name, "行行行，按 Esc 了还你。", ex, ey, actor_color
                    )
            elif self.on_clear_bubble:
                self.on_clear_bubble()


# ── System sensing ───────────────────────────────────────────────────────────

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_ulong)]


class DesktopSensor:
    def __init__(
        self,
        own_pid: int | None = None,
        *,
        platform: str | None = None,
        idle_fn: Callable[[], float] | None = None,
        foreground_fn: Callable[[], dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.own_pid = own_pid or os.getpid()
        self.platform = platform or sys.platform
        self._idle_fn = idle_fn
        self._foreground_fn = foreground_fn
        self._clock = clock or time.time
        self.active_work_seconds = 0.0
        self._last_tick = self._clock()
        self._was_idle_away = False

    def get_idle_seconds(self) -> float:
        if self._idle_fn is not None:
            return float(self._idle_fn())
        if self.platform != "win32":
            return 0.0
        try:
            info = _LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return 0.0
            tick = ctypes.windll.kernel32.GetTickCount()
            elapsed_ms = (tick - info.dwTime) & 0xFFFFFFFF
            return max(0.0, elapsed_ms / 1000.0)
        except Exception:
            return 0.0

    def get_foreground_info(self) -> dict[str, Any]:
        if self._foreground_fn is not None:
            return dict(self._foreground_fn())
        info = {"process": "", "title": "", "is_fullscreen": False}
        if self.platform != "win32" or win32gui is None or win32process is None:
            return info
        try:
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return info
            cls = win32gui.GetClassName(hwnd) or ""
            if cls in _DESKTOP_SHELL_CLASSES:
                return info
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = ""
            if psutil is not None and pid:
                try:
                    proc_name = psutil.Process(pid).name()
                except Exception:
                    proc_name = ""
            is_fs = False
            if pid != self.own_pid and win32api is not None:
                try:
                    rect = win32gui.GetWindowRect(hwnd)
                    mon = win32api.MonitorFromWindow(
                        hwnd, win32con.MONITOR_DEFAULTTONEAREST
                    )
                    m_rect = win32api.GetMonitorInfo(mon)["Monitor"]
                    is_fs = (
                        rect[0] <= m_rect[0] + 2
                        and rect[1] <= m_rect[1] + 2
                        and rect[2] >= m_rect[2] - 2
                        and rect[3] >= m_rect[3] - 2
                    )
                except Exception:
                    is_fs = False
            info["process"] = proc_name
            info["title"] = title[:140]
            info["is_fullscreen"] = bool(is_fs)
        except Exception:
            pass
        return info

    def sample(self) -> tuple[dict[str, Any], bool]:
        now = self._clock()
        dt = max(0.0, min(30.0, now - self._last_tick))
        self._last_tick = now
        idle_s = self.get_idle_seconds()
        fg = self.get_foreground_info()

        returned_from_idle = False
        if idle_s >= 180.0:
            self._was_idle_away = True
            self.active_work_seconds = 0.0
        else:
            if self._was_idle_away and idle_s < 10.0:
                returned_from_idle = True
                self._was_idle_away = False
            if idle_s < 60.0 and not fg["is_fullscreen"]:
                self.active_work_seconds += dt

        payload = {
            "idle_seconds": round(idle_s, 1),
            "active_work_seconds": round(self.active_work_seconds, 1),
            "foreground_process": fg["process"],
            "foreground_title": fg["title"],
            "is_fullscreen": fg["is_fullscreen"],
        }
        return payload, returned_from_idle


# ── Windows window helpers ───────────────────────────────────────────────────

def _outer_hwnd(win: Any) -> int:
    wid = int(win.winfo_id())
    if sys.platform == "win32":
        try:
            parent = ctypes.windll.user32.GetParent(wid)
            if parent:
                return int(parent)
        except Exception:
            pass
    return wid


def apply_frosted_glass(win: Any) -> None:
    if sys.platform != "win32":
        return
    try:
        win.update_idletasks()
        hwnd = _outer_hwnd(win)
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ctypes.c_int(0x00573D2F)), 4)

        class ACCENT_POLICY(ctypes.Structure):
            _fields_ = [
                ("AccentState", ctypes.c_int),
                ("AccentFlags", ctypes.c_int),
                ("GradientColor", ctypes.c_uint32),
                ("AnimationId", ctypes.c_int),
            ]

        class WINDOWCOMPOSITIONATTRIBDATA(ctypes.Structure):
            _fields_ = [
                ("Attribute", ctypes.c_int),
                ("Data", ctypes.POINTER(ACCENT_POLICY)),
                ("SizeOfData", ctypes.c_size_t),
            ]

        accent = ACCENT_POLICY(4, 2, 0xCC141923, 0)
        data = WINDOWCOMPOSITIONATTRIBDATA(19, ctypes.pointer(accent), ctypes.sizeof(accent))
        set_attr = getattr(ctypes.windll.user32, "SetWindowCompositionAttribute", None)
        if set_attr:
            set_attr(hwnd, ctypes.byref(data))
    except Exception:
        pass


def make_clickthrough_topmost(win: Any) -> None:
    if sys.platform != "win32" or win32gui is None or win32con is None:
        return
    try:
        win.update_idletasks()
        hwnd = _outer_hwnd(win)
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        ex_style |= (
            win32con.WS_EX_LAYERED
            | win32con.WS_EX_TRANSPARENT
            | win32con.WS_EX_TOOLWINDOW
            | getattr(win32con, "WS_EX_NOACTIVATE", 0x08000000)
        )
        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, ex_style)
    except Exception:
        pass


# ── Frosted board overlay ────────────────────────────────────────────────────

class DirectScreenGraffiti:
    """Full-screen click-through frosted board overlay for the 弹板 action."""

    def __init__(
        self,
        root: Any,
        *,
        on_submit_reply: Callable[[str], None],
        on_rest_accepted: Callable[[], None],
        get_idle_seconds: Callable[[], float] | None = None,
        history: GraffitiHistoryStore | None = None,
        clock: Callable[[], float] | None = None,
    ):
        if tk is None:
            raise RuntimeError("Tkinter is required to run the desktop companion")
        self.root = root
        self.on_submit_reply = on_submit_reply
        self.on_rest_accepted = on_rest_accepted
        self._get_idle_seconds = get_idle_seconds or (lambda: 0.0)
        self._overlay = GraffitiOverlayController(
            history,
            get_idle_seconds=self._get_idle_seconds,
            clock=clock,
        )
        self.history = self._overlay.history
        self._autoclear = self._overlay.autoclear
        self._history_idx: int = 0
        self._history_win: Any = None
        self._active_board_cmd: dict[str, Any] | None = None
        self._active_history_id: str = ""

        self.art_win = tk.Toplevel(root)
        self.art_win.overrideredirect(True)
        self.art_win.attributes("-topmost", True)
        self.art_win.configure(bg=CHROMA_KEY)
        try:
            self.art_win.attributes("-transparentcolor", CHROMA_KEY)
        except Exception:
            pass
        self.sw = self.art_win.winfo_screenwidth()
        self.sh = self.art_win.winfo_screenheight()
        self.art_win.geometry(f"{self.sw}x{self.sh}+0+0")
        self.canvas = tk.Canvas(
            self.art_win,
            width=self.sw,
            height=self.sh,
            bg=CHROMA_KEY,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        make_clickthrough_topmost(self.art_win)
        self.art_win.withdraw()

        self.dock_win = tk.Toplevel(root)
        self.dock_win.overrideredirect(True)
        self.dock_win.attributes("-topmost", True)
        self.dock_win.configure(bg=GLASS_BG)
        self.dock_win.attributes("-alpha", 0.94)
        self._dock_w = min(680, max(520, self.sw - 180))
        self._dock_h = 52
        dx = max(20, (self.sw - self._dock_w) // 2)
        dy = max(20, self.sh - self._dock_h - 68)
        self.dock_win.geometry(f"{self._dock_w}x{self._dock_h}+{dx}+{dy}")
        self._build_dock_ui()
        apply_frosted_glass(self.dock_win)
        self.dock_win.bind("<Escape>", lambda _e: self.clear())
        self.dock_win.withdraw()

        self.rest_accept_win = tk.Toplevel(root)
        self.rest_accept_win.overrideredirect(True)
        self.rest_accept_win.attributes("-topmost", True)
        self.rest_accept_win.configure(bg=GLASS_BG)
        self._accept_btn = tk.Button(
            self.rest_accept_win,
            text="马上去歇会儿",
            bg="#8FA8FF",
            fg="#0C111D",
            bd=0,
            padx=24,
            pady=12,
            font=("Microsoft YaHei UI", 14, "bold"),
            cursor="hand2",
            command=self._accept_rest,
        )
        self._accept_btn.pack()
        apply_frosted_glass(self.rest_accept_win)
        self.rest_accept_win.withdraw()

        self.rest_escape_win = tk.Toplevel(root)
        self.rest_escape_win.overrideredirect(True)
        self.rest_escape_win.attributes("-topmost", True)
        self.rest_escape_win.configure(bg=GLASS_CARD)
        self._escape_btn = tk.Button(
            self.rest_escape_win,
            text="再肝五分钟",
            bg=GLASS_CARD_ALT,
            fg=TEXT_PRIMARY,
            bd=0,
            padx=18,
            pady=10,
            font=("Microsoft YaHei UI", 12),
            cursor="hand2",
            command=self._dodge_rest_button,
        )
        self._escape_btn.pack()
        self._escape_btn.bind("<Enter>", lambda _e: self._dodge_rest_button())
        apply_frosted_glass(self.rest_escape_win)
        self.rest_escape_win.withdraw()

        self._anim_after: str | None = None
        self._type_after: str | None = None
        self._clear_after: str | None = None
        self._bubble_after: str | None = None
        self._update_history_nav()

    def _build_dock_ui(self) -> None:
        bar = tk.Frame(
            self.dock_win,
            bg=GLASS_CARD,
            highlightbackground="#3B4D6E",
            highlightthickness=1,
        )
        bar.pack(fill=tk.BOTH, expand=True)
        self._prev_btn = tk.Button(
            bar,
            text="‹",
            bg=GLASS_CARD_ALT,
            fg=TEXT_PRIMARY,
            bd=0,
            padx=8,
            pady=4,
            font=("Microsoft YaHei UI", 11, "bold"),
            cursor="hand2",
            command=self.replay_older,
        )
        self._prev_btn.pack(side=tk.LEFT, padx=(8, 2))
        self._hist_label = tk.Label(
            bar,
            text="0/0",
            bg=GLASS_CARD,
            fg=TEXT_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self._hist_label.pack(side=tk.LEFT, padx=3)
        self._next_btn = tk.Button(
            bar,
            text="›",
            bg=GLASS_CARD_ALT,
            fg=TEXT_PRIMARY,
            bd=0,
            padx=8,
            pady=4,
            font=("Microsoft YaHei UI", 11, "bold"),
            cursor="hand2",
            command=self.replay_newer,
        )
        self._next_btn.pack(side=tk.LEFT, padx=(2, 4))
        tk.Button(
            bar,
            text="记录",
            bg=GLASS_CARD_ALT,
            fg="#8FA8FF",
            bd=0,
            padx=9,
            pady=4,
            font=("Microsoft YaHei UI", 9, "bold"),
            cursor="hand2",
            command=self.open_history_window,
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Label(
            bar,
            text="回一句",
            bg=GLASS_CARD,
            fg="#8FA8FF",
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 6))
        self.reply_entry = tk.Entry(
            bar,
            bg="#101622",
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 11),
            highlightbackground="#3B4D6E",
            highlightthickness=1,
        )
        self.reply_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8), ipady=5)
        self.reply_entry.bind("<Return>", lambda _e: self._submit_reply())
        tk.Button(
            bar,
            text="发回聊天",
            bg="#8FA8FF",
            fg="#0E131F",
            bd=0,
            padx=14,
            pady=5,
            font=("Microsoft YaHei UI", 10, "bold"),
            cursor="hand2",
            command=self._submit_reply,
        ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            bar,
            text="✕ 擦掉",
            bg=GLASS_CARD_ALT,
            fg="#FF8EA8",
            bd=0,
            padx=12,
            pady=5,
            font=("Microsoft YaHei UI", 10, "bold"),
            cursor="hand2",
            command=self.clear,
        ).pack(side=tk.RIGHT, padx=(0, 8))

    def _update_history_nav(self) -> None:
        total = self.history.count()
        if total <= 0:
            self._hist_label.config(text="0/0")
            self._prev_btn.config(state=tk.DISABLED)
            self._next_btn.config(state=tk.DISABLED)
            return
        idx = max(0, min(total - 1, self._history_idx))
        self._history_idx = idx
        self._hist_label.config(text=f"{idx + 1}/{total}")
        self._prev_btn.config(state=tk.NORMAL if idx + 1 < total else tk.DISABLED)
        self._next_btn.config(state=tk.NORMAL if idx > 0 else tk.DISABLED)

    def _cancel_timers(self) -> None:
        for attr in ("_anim_after", "_type_after", "_clear_after", "_bubble_after"):
            handle = getattr(self, attr)
            if handle:
                try:
                    self.root.after_cancel(handle)
                except Exception:
                    pass
                setattr(self, attr, None)

    def _schedule_autoclear_poll(self) -> None:
        if self._clear_after:
            try:
                self.root.after_cancel(self._clear_after)
            except Exception:
                pass
            self._clear_after = None
        if self._autoclear.is_armed():
            self._clear_after = self.root.after(1000, self._tick_autoclear)

    def _arm_autoclear(self, delay_sec: float, *, hold_if_away: bool = True) -> None:
        if self._clear_after:
            try:
                self.root.after_cancel(self._clear_after)
            except Exception:
                pass
            self._clear_after = None
        self._autoclear.arm(
            delay_sec,
            idle_seconds=self._get_idle_seconds(),
            hold_if_away=hold_if_away,
        )
        self._schedule_autoclear_poll()

    def _tick_autoclear(self) -> None:
        self._clear_after = None
        idle = 0.0
        try:
            idle = float(self._get_idle_seconds() or 0.0)
        except Exception:
            idle = 0.0
        if self._overlay.tick(idle_seconds=idle):
            self.clear()
            return
        if self._autoclear.is_armed():
            self._clear_after = self.root.after(1000, self._tick_autoclear)

    def _reschedule_board_autoclear(self) -> None:
        # Boards stay until the user explicitly clears them; doodles auto-clear.
        return

    def _raise_layers(self, *, interactive: bool, rest_mode: bool = False) -> None:
        self.art_win.deiconify()
        make_clickthrough_topmost(self.art_win)
        self.art_win.lift()
        if interactive:
            if rest_mode:
                self.dock_win.withdraw()
                self.rest_accept_win.deiconify()
                self.rest_escape_win.deiconify()
                self.rest_accept_win.lift()
                self.rest_escape_win.lift()
            else:
                self.rest_accept_win.withdraw()
                self.rest_escape_win.withdraw()
                self.dock_win.deiconify()
                self.dock_win.lift()
        else:
            self.dock_win.withdraw()
            self.rest_accept_win.withdraw()
            self.rest_escape_win.withdraw()

    def clear(self) -> None:
        self._overlay.clear()
        self._cancel_timers()
        self._active_board_cmd = None
        self._active_history_id = ""
        self.canvas.delete("all")
        self.dock_win.withdraw()
        self.rest_accept_win.withdraw()
        self.rest_escape_win.withdraw()
        self.art_win.withdraw()

    def clear_bubble(self) -> None:
        if self._bubble_after:
            try:
                self.root.after_cancel(self._bubble_after)
            except Exception:
                pass
            self._bubble_after = None
        self.canvas.delete("bubble")

    def show_bubble(
        self,
        speaker: str,
        text: str,
        x: int,
        y: int,
        accent: str = ACTOR_ACCENTS["aion"],
        duration_ms: int = 3800,
    ) -> None:
        self.art_win.deiconify()
        make_clickthrough_topmost(self.art_win)
        self.art_win.lift()
        self.canvas.delete("bubble")
        if self._bubble_after:
            try:
                self.root.after_cancel(self._bubble_after)
            except Exception:
                pass
            self._bubble_after = None
        bx = max(80, min(self.sw - 540, int(x) + 32))
        by = max(90, min(self.sh - 110, int(y) - 56))
        self._draw_outlined_text(
            bx,
            by - 34,
            f"{speaker} ✦",
            font=("Microsoft YaHei UI", 16, "bold"),
            fill=accent,
            radius=3,
            anchor="w",
            tag="bubble",
        )
        self._draw_outlined_text(
            bx,
            by,
            str(text or "")[:34],
            font=("Microsoft YaHei UI", 24, "bold"),
            fill="#FFFFFF",
            accent_glow=accent,
            radius=3,
            anchor="w",
            tag="bubble",
        )
        self._bubble_after = self.root.after(duration_ms, self.clear_bubble)

    def _draw_outlined_text(
        self,
        x: int,
        y: int,
        text: str,
        *,
        font: tuple[str, int, str],
        fill: str,
        outline: str = "#070A12",
        accent_glow: str = "",
        radius: int = 4,
        anchor: str = "center",
        width: int = 0,
        tag: str = "art",
    ) -> list[int]:
        ids: list[int] = []
        offsets = [
            (-radius, -radius), (0, -radius), (radius, -radius),
            (-radius, 0), (radius, 0),
            (-radius, radius), (0, radius), (radius, radius),
        ]
        kw: dict[str, Any] = {
            "font": font,
            "anchor": anchor,
            "justify": tk.CENTER if anchor == "center" else tk.LEFT,
            "tags": tag,
        }
        if width > 0:
            kw["width"] = width
        for dx, dy in offsets:
            ids.append(self.canvas.create_text(x + dx, y + dy, text=text, fill=outline, **kw))
        if accent_glow:
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2)):
                ids.append(
                    self.canvas.create_text(x + dx, y + dy, text=text, fill=accent_glow, **kw)
                )
        ids.append(self.canvas.create_text(x, y, text=text, fill=fill, **kw))
        return ids

    def _submit_reply(self) -> None:
        text = self.reply_entry.get().strip()
        if not text:
            return
        self.reply_entry.delete(0, tk.END)
        self.canvas.delete("user_reply")
        self._draw_outlined_text(
            self.sw // 2,
            max(120, self.sh - 175),
            f"你：{text}",
            font=("Microsoft YaHei UI", 30, "bold"),
            fill="#FFE6F0",
            accent_glow="#FF5E8E",
            radius=3,
            width=int(self.sw * 0.72),
            tag="user_reply",
        )
        self.on_submit_reply(text)

    def _dodge_rest_button(self) -> None:
        taunts = [
            "点不到的，乖乖去喝水！",
            "Connor：哈哈，我也按不到~",
            "别挣扎了，快去休息！",
        ]
        self.canvas.delete("taunt")
        self._draw_outlined_text(
            self.sw // 2,
            int(self.sh * 0.24),
            random.choice(taunts),
            font=("Microsoft YaHei UI", 42, "bold"),
            fill="#FFE699",
            accent_glow="#F5B971",
            radius=4,
            tag="taunt",
        )
        nx = random.randint(120, max(160, self.sw - 300))
        ny = random.randint(120, max(160, self.sh - 220))
        self.rest_escape_win.geometry(f"+{nx}+{ny}")
        self.rest_escape_win.lift()

    def _accept_rest(self) -> None:
        self.on_rest_accepted()
        self.clear()

    def _animate_strokes(
        self,
        raw_strokes: Any,
        left: float,
        top: float,
        size: float,
        color: str,
        width: int,
        tag: str,
    ) -> None:
        normalized = normalize_render_strokes(raw_strokes, default_color=color, default_width=width)
        line_objs: list[tuple[int, int, list[tuple[float, float]]]] = []
        total_pts = 0
        for st in normalized:
            dense = interpolate_polyline_points(
                [st["points"]], left=left, top=top, width=size, height=size, step_px=12.0
            )
            if not dense or len(dense[0]) < 2:
                continue
            pts = dense[0]
            st_color = st["color"]
            st_width = st["width"]
            st_smooth = st["smooth"]
            x0, y0 = pts[0]
            x1, y1 = pts[1]
            shadow_id = self.canvas.create_line(
                x0, y0, x1, y1,
                fill="#090D16", width=st_width + 8, capstyle=tk.ROUND,
                joinstyle=tk.ROUND, smooth=st_smooth, tags=(tag, "stroke_shadow"),
            )
            core_id = self.canvas.create_line(
                x0, y0, x1, y1,
                fill=st_color, width=st_width, capstyle=tk.ROUND,
                joinstyle=tk.ROUND, smooth=st_smooth, tags=(tag, "stroke_core"),
            )
            line_objs.append((shadow_id, core_id, pts))
            total_pts += len(pts)
        if not line_objs:
            return
        self.canvas.tag_raise("stroke_core")

        pts_per_frame = max(2, min(10, total_pts // 90))
        line_idx = 0
        pt_idx = 2

        def _step() -> None:
            nonlocal line_idx, pt_idx
            for _ in range(pts_per_frame):
                while line_idx < len(line_objs) and pt_idx > len(line_objs[line_idx][2]):
                    line_idx += 1
                    pt_idx = 2
                if line_idx >= len(line_objs):
                    return
                shadow_id, core_id, pts = line_objs[line_idx]
                flat = [coord for pt in pts[:pt_idx] for coord in pt]
                self.canvas.coords(shadow_id, *flat)
                self.canvas.coords(core_id, *flat)
                pt_idx += 1
            self.canvas.tag_raise("stroke_core")
            if line_idx < len(line_objs):
                self._anim_after = self.root.after(16, _step)

        _step()

    def play_doodle(
        self,
        cmd: dict[str, Any],
        *,
        record_history: bool = True,
        history_idx: int = 0,
        show_dock: bool = True,
    ) -> None:
        self.clear()
        cmd = self._overlay.begin_doodle(
            cmd,
            record_history=record_history,
            history_idx=history_idx,
        )
        self._history_idx = self._overlay.history_idx
        self._active_history_id = self._overlay.active_history_id
        self._active_board_cmd = None
        self._update_history_nav()
        self._raise_layers(interactive=show_dock, rest_mode=False)

        shape = str(cmd.get("shape") or "")
        polylines = cmd.get("strokes") or PRESET_SHAPES.get(shape) or PRESET_SHAPES["heart"]
        actor = str(cmd.get("actor") or "aion")
        color = ACTOR_ACCENTS.get(actor) or str(cmd.get("color") or ACTOR_ACCENTS["aion"])
        actor_name = str(cmd.get("actor_name") or "Aion")
        text = str(cmd.get("text") or "").strip()
        bottom_limit = self.sh - (self._dock_h + 90 if show_dock else 100)

        if shape == "clock":
            size = max(210.0, min(280.0, self.sh * 0.19))
            left = max(40.0, self.sw - size - 64.0)
            top = max(40.0, self.sh - size - 96.0)
            if text:
                fsize = pick_graffiti_font_size(text, self.sh)
                wrap_w = int(self.sw * 0.45)
                tx = int(max(240, min(self.sw - 260, left + size / 2)))
                ty = int(max(120, top - 36))
                m_id = self.canvas.create_text(
                    tx, ty, text=text[:36], font=("Microsoft YaHei UI", fsize, "bold"),
                    anchor="center", justify=tk.CENTER, width=wrap_w,
                )
                tb = self.canvas.bbox(m_id) or (tx - 160, ty - 30, tx + 160, ty + 30)
                self.canvas.delete(m_id)
                shift = max(0, tb[3] - (top - 22))
                cy = int(max(100, ty - shift))
                self._draw_outlined_text(
                    tx, int(tb[1] - shift - 28), f"{actor_name} ✦",
                    font=("Microsoft YaHei UI", 18, "bold"), fill=color, radius=3, tag="doodle",
                )
                self._draw_outlined_text(
                    tx, cy, text[:36],
                    font=("Microsoft YaHei UI", fsize, "bold"), fill="#FFFFFF", accent_glow=color, radius=4,
                    width=wrap_w, tag="doodle",
                )
        elif text:
            fsize = pick_graffiti_font_size(text, self.sh)
            wrap_w = int(self.sw * 0.7)
            tx = self.sw // 2
            ty = int(self.sh * 0.56)
            m_id = self.canvas.create_text(
                tx, ty, text=text[:36], font=("Microsoft YaHei UI", fsize, "bold"),
                anchor="center", justify=tk.CENTER, width=wrap_w,
            )
            tb = self.canvas.bbox(m_id) or (tx - 200, ty - 40, tx + 200, ty + 40)
            self.canvas.delete(m_id)
            self._draw_outlined_text(
                tx, tb[1] - 28, f"{actor_name} ✦",
                font=("Microsoft YaHei UI", 18, "bold"), fill=color, radius=3, tag="doodle",
            )
            self._draw_outlined_text(
                tx, ty, text[:36],
                font=("Microsoft YaHei UI", fsize, "bold"), fill="#FFFFFF", accent_glow=color, radius=4,
                width=wrap_w, tag="doodle",
            )
            left, top, size = compute_non_overlapping_doodle_box(
                self.sw, self.sh,
                content_top=float(tb[1] - 46),
                content_bottom=float(tb[3] + 18),
                bottom_limit=float(bottom_limit),
                preferred="above",
            )
        else:
            size = max(300.0, min(420.0, self.sh * 0.28))
            left = max(40.0, (self.sw - size) / 2.0)
            top = max(60.0, (self.sh - size) / 2.0)

        self._animate_strokes(polylines, left, top, size, color, 10, "doodle")
        self._schedule_autoclear_poll()

    def present(
        self,
        cmd: dict[str, Any],
        *,
        record_history: bool = True,
        history_idx: int = 0,
    ) -> None:
        prev_active_cmd = self._active_board_cmd
        prev_history_id = self._active_history_id
        self.clear()
        cmd = self._overlay.begin_board(
            cmd,
            record_history=record_history,
            history_idx=history_idx,
            previous_cmd=prev_active_cmd,
            previous_history_id=prev_history_id,
        )
        self._history_idx = self._overlay.history_idx
        self._active_history_id = self._overlay.active_history_id
        self._update_history_nav()

        rest_mode = bool(cmd.get("rest_mode", False))
        self._active_board_cmd = self._overlay.active_board_cmd
        self._raise_layers(interactive=True, rest_mode=rest_mode)

        entries = _extract_board_entries(cmd)
        if rest_mode and not entries:
            entries = [{
                "actor": str(cmd.get("actor") or "aion"),
                "name": str(cmd.get("actor_name") or "Aion"),
                "text": str(
                    cmd.get("rest_message")
                    or "别硬撑了，立刻去喝口水休息！"
                ),
            }]

        if rest_mode:
            ax = max(40, self.sw // 2 - 220)
            ay = max(120, int(self.sh * 0.68))
            ex = max(ax + 240, self.sw // 2 + 60)
            self.rest_accept_win.geometry(f"+{ax}+{ay}")
            self.rest_escape_win.geometry(f"+{ex}+{ay}")
            self.rest_accept_win.lift()
            self.rest_escape_win.lift()

        strokes = cmd.get("strokes") or []
        queue_items: list[tuple[list[int], str]] = []
        total = max(1, len(entries))
        centers = compute_graffiti_entry_centers(
            self.sw,
            self.sh,
            total,
            has_strokes=bool(strokes),
            rest_mode=rest_mode,
        )
        wrap_w = int(self.sw * 0.72)
        content_top = float(self.sh)
        content_bottom = 0.0
        prev_entry_bottom = 0.0
        for idx, entry in enumerate(entries):
            actor = str(entry.get("actor") or "aion")
            name = str(entry.get("name") or "Aion")
            full_text = str(entry.get("text") or "").strip()
            accent = ACTOR_ACCENTS.get(actor, ACTOR_ACCENTS["aion"])
            fsize = pick_graffiti_font_size(full_text, self.sh)
            cx, cy = centers[min(idx, len(centers) - 1)]

            def _measure_at(y_pos: int) -> tuple[int, int, int, int]:
                mid = self.canvas.create_text(
                    cx, y_pos, text=full_text,
                    font=("Microsoft YaHei UI", fsize, "bold"),
                    anchor="center", justify=tk.CENTER, width=wrap_w,
                )
                bb = self.canvas.bbox(mid) or (cx - 200, y_pos - 40, cx + 200, y_pos + 40)
                self.canvas.delete(mid)
                return bb

            bbox = _measure_at(cy)
            if idx > 0 and (bbox[1] - 46) < (prev_entry_bottom + 24):
                cy += int((prev_entry_bottom + 24) - (bbox[1] - 46))
                bbox = _measure_at(cy)
            if (bbox[1] - 46) < 48:
                cy += int(48 - (bbox[1] - 46))
                bbox = _measure_at(cy)

            content_top = min(content_top, float(bbox[1] - 46))
            content_bottom = max(content_bottom, float(bbox[3] + 24))
            prev_entry_bottom = float(bbox[3] + 24)

            self._draw_outlined_text(
                cx, bbox[1] - 28, f"{name.upper()} ✦",
                font=("Microsoft YaHei UI", 20, "bold"), fill=accent, radius=3, tag="graffiti_text",
            )
            text_ids = self._draw_outlined_text(
                cx, cy, "",
                font=("Microsoft YaHei UI", fsize, "bold"), fill="#FFFFFF",
                accent_glow=accent, radius=4, width=wrap_w, tag="graffiti_text",
            )
            queue_items.append((text_ids, full_text))

            uw = min(int(self.sw * 0.62), max(220, bbox[2] - bbox[0]))
            uy = bbox[3] + 16
            self.canvas.create_line(
                cx - uw // 2, uy, cx + uw // 2, uy - 5,
                fill="#090D16", width=13, capstyle=tk.ROUND,
                tags=("graffiti_text", "stroke_shadow"),
            )
            self.canvas.create_line(
                cx - uw // 2, uy, cx + uw // 2, uy - 5,
                fill=accent, width=6, capstyle=tk.ROUND,
                tags=("graffiti_text", "stroke_core"),
            )

        def _type_next(item_idx: int, char_idx: int) -> None:
            if item_idx >= len(queue_items):
                return
            ids, full_text = queue_items[item_idx]
            if char_idx <= len(full_text):
                snippet = full_text[:char_idx]
                for tid in ids:
                    self.canvas.itemconfig(tid, text=snippet)
                self._type_after = self.root.after(
                    26, lambda: _type_next(item_idx, char_idx + 1)
                )
            else:
                self._type_after = self.root.after(
                    180, lambda: _type_next(item_idx + 1, 1)
                )

        if queue_items:
            _type_next(0, 1)

        if strokes:
            stroke_actor = str(cmd.get("stroke_actor") or cmd.get("actor") or "aion")
            color = ACTOR_ACCENTS.get(stroke_actor, ACTOR_ACCENTS["aion"])
            bottom_limit = int(self.sh * 0.66) if rest_mode else (self.sh - self._dock_h - 90)
            left, top, size = compute_non_overlapping_doodle_box(
                self.sw,
                self.sh,
                content_top=content_top if queue_items else self.sh * 0.55,
                content_bottom=content_bottom if queue_items else self.sh * 0.55,
                bottom_limit=float(bottom_limit),
                preferred="above",
            )
            self._animate_strokes(strokes, left, top, size, color, 9, "ai_stroke")

    def replay_item(self, index: int = 0) -> bool:
        item = self.history.get_by_index(index)
        if not item:
            return False
        self._close_history_window()
        cmd = dict(item.get("cmd") or {})
        if item.get("kind") == "doodle":
            self.play_doodle(
                cmd, record_history=False, history_idx=index, show_dock=True
            )
        else:
            self.present(cmd, record_history=False, history_idx=index)
        return True

    def replay_latest(self) -> bool:
        return self.replay_item(0)

    def replay_older(self) -> None:
        if self._history_idx + 1 < self.history.count():
            self.replay_item(self._history_idx + 1)

    def replay_newer(self) -> None:
        if self._history_idx > 0:
            self.replay_item(self._history_idx - 1)

    def _close_history_window(self) -> None:
        if self._history_win is not None:
            try:
                self._history_win.destroy()
            except Exception:
                pass
            self._history_win = None

    def open_history_window(self) -> None:
        self._close_history_window()
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=GLASS_BG)
        win.attributes("-alpha", 0.96)
        w, h = min(600, max(440, self.sw - 120)), min(540, max(380, self.sh - 160))
        x = max(20, (self.sw - w) // 2)
        y = max(20, (self.sh - h) // 2)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.bind("<Escape>", lambda _e: self._close_history_window())
        self._history_win = win

        outer = tk.Frame(
            win,
            bg=GLASS_CARD,
            highlightbackground="#3B4D6E",
            highlightthickness=1,
        )
        outer.pack(fill=tk.BOTH, expand=True)
        header = tk.Frame(outer, bg=GLASS_CARD, pady=12, padx=16)
        header.pack(fill=tk.X)
        tk.Label(
            header,
            text="桌面涂鸦记录",
            bg=GLASS_CARD,
            fg=TEXT_PRIMARY,
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(side=tk.LEFT)
        tk.Button(
            header,
            text="✕",
            bg=GLASS_CARD_ALT,
            fg=TEXT_SECONDARY,
            bd=0,
            padx=10,
            pady=2,
            font=("Microsoft YaHei UI", 11, "bold"),
            cursor="hand2",
            command=self._close_history_window,
        ).pack(side=tk.RIGHT)
        if self.history.count() > 0:
            tk.Button(
                header,
                text="重放最新",
                bg="#8FA8FF",
                fg="#0E131F",
                bd=0,
                padx=12,
                pady=3,
                font=("Microsoft YaHei UI", 9, "bold"),
                cursor="hand2",
                command=self.replay_latest,
            ).pack(side=tk.RIGHT, padx=(0, 8))

        list_wrap = tk.Frame(outer, bg=GLASS_BG, padx=14, pady=8)
        list_wrap.pack(fill=tk.BOTH, expand=True)
        items = self.history.list_items()
        if not items:
            tk.Label(
                list_wrap,
                text="还没有收到过桌面大字或涂鸦~",
                bg=GLASS_BG,
                fg=TEXT_SECONDARY,
                font=("Microsoft YaHei UI", 11),
            ).pack(pady=40)
        else:
            canvas = tk.Canvas(list_wrap, bg=GLASS_BG, highlightthickness=0, bd=0)
            scroll = tk.Scrollbar(list_wrap, orient=tk.VERTICAL, command=canvas.yview)
            inner = tk.Frame(canvas, bg=GLASS_BG)
            inner.bind(
                "<Configure>",
                lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
            )
            canvas_win = canvas.create_window((0, 0), window=inner, anchor="nw")
            canvas.bind(
                "<Configure>",
                lambda e: canvas.itemconfig(canvas_win, width=e.width),
            )
            canvas.configure(yscrollcommand=scroll.set)
            canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.RIGHT, fill=tk.Y)
            win.bind(
                "<MouseWheel>",
                lambda e: canvas.yview_scroll(
                    int(-1 * (e.delta / 120)) if e.delta else 0, "units"
                ),
            )

            for idx, item in enumerate(items):
                actor = str(item.get("actor") or "aion")
                accent = ACTOR_ACCENTS.get(actor, ACTOR_ACCENTS["aion"])
                actor_name = str(item.get("actor_name") or actor.upper())
                ts_str = time.strftime(
                    "%m-%d %H:%M", time.localtime(float(item.get("ts") or 0))
                )
                row = tk.Frame(
                    inner,
                    bg=GLASS_CARD,
                    highlightbackground="#2A364F",
                    highlightthickness=1,
                    pady=8,
                    padx=10,
                )
                row.pack(fill=tk.X, pady=4)
                top_row = tk.Frame(row, bg=GLASS_CARD)
                top_row.pack(fill=tk.X)
                tk.Label(
                    top_row,
                    text=f"{actor_name} ✦",
                    bg=GLASS_CARD,
                    fg=accent,
                    font=("Microsoft YaHei UI", 10, "bold"),
                ).pack(side=tk.LEFT)
                tk.Label(
                    top_row,
                    text=ts_str,
                    bg=GLASS_CARD,
                    fg=TEXT_SECONDARY,
                    font=("Microsoft YaHei UI", 9),
                ).pack(side=tk.LEFT, padx=(8, 0))
                tk.Button(
                    top_row,
                    text="▶ 重放",
                    bg="#26334D",
                    fg="#DCE6FF",
                    bd=0,
                    padx=10,
                    pady=2,
                    font=("Microsoft YaHei UI", 9, "bold"),
                    cursor="hand2",
                    command=lambda i=idx: self.replay_item(i),
                ).pack(side=tk.RIGHT)
                tk.Label(
                    row,
                    text=str(item.get("summary") or ""),
                    bg=GLASS_CARD,
                    fg=TEXT_PRIMARY,
                    font=("Microsoft YaHei UI", 10),
                    anchor="w",
                    justify=tk.LEFT,
                    wraplength=w - 90,
                ).pack(fill=tk.X, pady=(4, 0))

        apply_frosted_glass(win)
        win.lift()
        win.focus_force()


# ── Windows system tray ──────────────────────────────────────────────────────

class DesktopTrayIcon:
    def __init__(
        self,
        *,
        on_open_board: Callable[[], None],
        on_clear_board: Callable[[], None] | None = None,
        on_test_action: Callable[[str], None],
        on_toggle_quiet: Callable[[], None] | None = None,
        on_quit: Callable[[], None],
        on_clear_doodle: Callable[[], None] | None = None,
        on_replay_latest: Callable[[], None] | None = None,
        on_open_history: Callable[[], None] | None = None,
        get_history_count: Callable[[], int] | None = None,
    ):
        self.on_open_board = on_open_board
        self.on_clear_board = on_clear_board or on_clear_doodle or (lambda: None)
        self.on_clear_doodle = on_clear_doodle or on_clear_board or (lambda: None)
        self.on_test_action = on_test_action
        self.on_toggle_quiet = on_toggle_quiet or (lambda: None)
        self.on_quit = on_quit
        self.on_replay_latest = on_replay_latest or on_open_board
        self.on_open_history = on_open_history or on_open_board
        self.get_history_count = get_history_count or (lambda: 0)
        self.quiet_active = False
        self._hwnd = None
        self._hicon = None
        self._ico_path: str | None = None
        self._thread: threading.Thread | None = None

    def menu_items(self) -> list[tuple[int, str | None]]:
        hist_count = int(self.get_history_count() or 0)
        return [
            (1001, "打开桌面留言板"),
            (1002, "擦除屏幕留言板/涂鸦"),
            (1009, "重放上一条涂鸦"),
            (1010, f"查看涂鸦记录（共 {hist_count} 条）"),
            (0, None),
            (1003, "测试：糊屏留言板"),
            (1004, "测试：提醒休息"),
            (1005, "测试：网易云放歌"),
            (1011, "测试：屏幕涂鸦"),
            (1006, "测试：抢鼠标拔河"),
            (0, None),
            (1007, "恢复互动" if self.quiet_active else "暂停 1 小时（老实模式）"),
            (1008, "退出桌面互动"),
        ]

    def handle_command(self, cmd: int) -> None:
        if cmd == 1001:
            self.on_open_board()
        elif cmd == 1002:
            self.on_clear_doodle()
        elif cmd == 1009:
            self.on_replay_latest()
        elif cmd == 1010:
            self.on_open_history()
        elif cmd == 1003:
            self.on_test_action("board")
        elif cmd == 1004:
            self.on_test_action("rest_board")
        elif cmd == 1005:
            self.on_test_action("netease_play")
        elif cmd == 1011:
            self.on_test_action("doodle")
        elif cmd == 1006:
            self.on_test_action("mouse_tug")
        elif cmd == 1007:
            self.on_toggle_quiet()
        elif cmd == 1008:
            self.on_quit()

    def _build_icon_file(self) -> str:
        if Image is None or ImageDraw is None:
            return ""
        img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((2, 2, 30, 30), fill=(20, 25, 35, 245), outline=(76, 224, 155, 255), width=2)
        draw.ellipse((9, 10, 15, 16), fill=(76, 224, 155, 255))
        draw.ellipse((17, 10, 23, 16), fill=(98, 176, 255, 255))
        draw.arc((9, 14, 23, 24), start=15, end=165, fill=(242, 132, 158, 255), width=2)
        fd, path = tempfile.mkstemp(prefix="aionshome_tray_", suffix=".ico")
        os.close(fd)
        img.save(path, format="ICO", sizes=[(32, 32)])
        self._ico_path = path
        return path

    def start(self) -> None:
        if sys.platform != "win32" or win32gui is None:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._hwnd and win32gui is not None and win32con is not None:
            try:
                win32gui.PostMessage(self._hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._ico_path and os.path.exists(self._ico_path):
            try:
                os.remove(self._ico_path)
            except OSError:
                pass

    def _run_loop(self) -> None:
        wc = win32gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = "AionsHomeDesktopTrayWnd"
        wc.lpfnWndProc = self._wnd_proc
        try:
            class_atom = win32gui.RegisterClass(wc)
        except Exception:
            class_atom = wc.lpszClassName
        self._hwnd = win32gui.CreateWindow(
            class_atom, "AionsHomeTray", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None
        )
        ico_path = self._build_icon_file()
        self._hicon = win32gui.LoadImage(
            0,
            ico_path,
            win32con.IMAGE_ICON,
            0,
            0,
            win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE,
        )
        nid = (
            self._hwnd,
            0,
            win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
            win32con.WM_USER + 20,
            self._hicon,
            "AionsHome 桌面互动",
        )
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        win32gui.PumpMessages()

    def _show_menu(self) -> None:
        menu = win32gui.CreatePopupMenu()
        for cmd_id, label in self.menu_items():
            if label is None:
                win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            else:
                win32gui.AppendMenu(menu, win32con.MF_STRING, cmd_id, label)
        pos = win32gui.GetCursorPos()
        win32gui.SetForegroundWindow(self._hwnd)
        win32gui.TrackPopupMenu(
            menu, win32con.TPM_LEFTALIGN, pos[0], pos[1], 0, self._hwnd, None
        )
        win32gui.PostMessage(self._hwnd, win32con.WM_NULL, 0, 0)

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == win32con.WM_USER + 20:
            if lparam == win32con.WM_LBUTTONDBLCLK:
                self.on_open_board()
            elif lparam == win32con.WM_RBUTTONUP:
                self._show_menu()
            return 0
        if msg == win32con.WM_COMMAND:
            cmd = win32api.LOWORD(wparam)
            self.handle_command(cmd)
            return 0
        if msg == win32con.WM_DESTROY:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 0))
            except Exception:
                pass
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)


# ── Controller (testable without Tk) ─────────────────────────────────────────

class CompanionController:
    def __init__(
        self,
        *,
        on_show_board: Callable[[dict[str, Any]], None],
        on_clear_board: Callable[[], None],
        send_ws: Callable[[dict[str, Any]], None],
        http_post: Callable[[str, dict[str, Any]], None],
        api_base: str = API_BASE,
        platform: str | None = None,
        on_netease_play: Callable[[dict[str, Any]], None] | None = None,
        on_netease_pause: Callable[[], None] | None = None,
        cloudmusic_available: Callable[[], bool] | None = None,
        on_show_doodle: Callable[[dict[str, Any]], None] | None = None,
        mouse_tug: Any = None,
        clock: Callable[[], float] | None = None,
        on_quiet_state: Callable[[bool], None] | None = None,
    ):
        self._on_show_board = on_show_board
        self._on_show_doodle = on_show_doodle or on_show_board
        self._on_clear_board = on_clear_board
        self._send_ws = send_ws
        self._http_post = http_post
        self.api_base = api_base.rstrip("/")
        self.platform = platform or sys.platform
        self.mouse_tug = mouse_tug
        self._clock = clock or time.time
        self._on_quiet_state = on_quiet_state
        self.quiet_until = 0.0
        self.dnd_processes: list[str] = []
        self._on_netease_play = on_netease_play or (lambda _data: None)
        self._on_netease_pause = on_netease_pause or (lambda: None)
        self._cloudmusic_available = cloudmusic_available or (lambda: False)

    def state_payload(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "cloudmusic": bool(self._cloudmusic_available()),
        }

    def quiet_active(self) -> bool:
        return float(self.quiet_until or 0.0) > float(self._clock())

    def stop_active(self) -> None:
        if self.mouse_tug is not None and hasattr(self.mouse_tug, "stop"):
            self.mouse_tug.stop()
        self._on_clear_board()

    def _apply_config(self, data: dict[str, Any]) -> None:
        try:
            self.quiet_until = max(0.0, float(data.get("quiet_until") or 0.0))
        except (TypeError, ValueError):
            self.quiet_until = 0.0
        processes = data.get("dnd_processes")
        if isinstance(processes, list):
            cleaned: list[str] = []
            for item in processes:
                name = str(item).strip().lower()
                if name and name not in cleaned:
                    cleaned.append(name)
            self.dnd_processes = cleaned
            if self.mouse_tug is not None and hasattr(
                self.mouse_tug, "set_dnd_processes"
            ):
                self.mouse_tug.set_dnd_processes(cleaned)
        active = self.quiet_active()
        if self._on_quiet_state is not None:
            self._on_quiet_state(active)
        if active:
            self.stop_active()

    def toggle_quiet(self) -> None:
        minutes = 0 if self.quiet_active() else 60
        if minutes > 0:
            self.quiet_until = self._clock() + minutes * 60
            self.stop_active()
        else:
            self.quiet_until = 0.0
        if self._on_quiet_state is not None:
            self._on_quiet_state(self.quiet_active())
        self._http_post(
            f"{self.api_base}/api/desktop-presence/quiet",
            {"minutes": minutes},
        )

    def handle_server_message(self, msg: dict[str, Any]) -> None:
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        if mtype == "desktop_presence_toggled":
            if not data.get("enabled", True):
                self.stop_active()
            return
        if mtype == "desktop_presence_config_changed":
            self._apply_config(data)
            return
        if mtype != "desktop_command":
            return
        action = data.get("action")
        if action == "stop_active":
            self.stop_active()
            return
        if action in ("board", "doodle", "mouse_tug", "netease_play"):
            if self.quiet_active() and not data.get("force"):
                return
        if action == "board":
            self._on_show_board(dict(data))
        elif action == "netease_play":
            self._on_netease_play(dict(data))
        elif action == "netease_pause":
            self._on_netease_pause()
        elif action == "doodle":
            self._on_show_doodle(dict(data))
        elif action == "mouse_tug":
            if self.mouse_tug is not None and hasattr(self.mouse_tug, "start"):
                self.mouse_tug.start(dict(data))
    def submit_board_reply(self, text: str) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        self._http_post(
            f"{self.api_base}/api/desktop-presence/board-reply",
            {"text": clean, "strokes": []},
        )

    def rest_accepted(self) -> None:
        self._send_ws({"type": "desktop_event", "data": {"kind": "rest_accepted"}})

    def trigger_test_action(self, action: str) -> None:
        payload: dict[str, Any] = {"action": "board", "actor": "aion"}
        if action == "board":
            sample_subjects = [
                "冒热气的小咖啡杯",
                "戴墨镜的小鬣狗",
                "趴在键盘上的小猫",
                "飘着星星的弯月亮",
            ]
            payload.update({
                "text": "别光顾着盯屏幕了",
                "duo_text": "顺手把你桌面占个地盘，不许装没看见~",
                "subject": random.choice(sample_subjects),
            })
        elif action == "netease_play":
            payload.update({"action": "netease_play", "keyword": "稻香 周杰伦"})
        elif action == "rest_board":
            payload.update({
                "text": "连续肝太久了，站起来去喝水！",
                "rest_mode": True,
                "rest_message": "连续肝太久了，立刻站起来去喝水！",
                "shape": "clock",
            })
        elif action == "doodle":
            payload.update({
                "action": "doodle",
                "subject": "",
                "text": "记得喝水呀",
            })
        elif action == "mouse_tug":
            payload.update({
                "action": "mouse_tug",
                "mode": "tug_of_war",
            })
        else:
            return
        self._http_post(f"{self.api_base}/api/desktop-presence/trigger", payload)


# ── WebSocket client (connect/reconnect/heartbeat/outbox) ────────────────────

def _default_connect(url: str, **kwargs: Any):
    if websockets is None:
        raise RuntimeError("websockets is required to connect to AionsHome")
    return websockets.connect(url, **kwargs)


class DesktopWebSocketClient:
    def __init__(
        self,
        *,
        url: str = WS_URL,
        outbox: queue.Queue | None = None,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        sensor: Any = None,
        state_payload: Callable[[], dict[str, Any]] | None = None,
        connect: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Any] | None = None,
        heartbeat_interval: float = 10.0,
        reconnect_delay: float = 4.0,
        poll_interval: float = 0.2,
        ping_interval: float = 20.0,
        ping_timeout: float = 10.0,
    ):
        self.url = url
        self.outbox = outbox or queue.Queue()
        self._on_message = on_message or (lambda _msg: None)
        self.sensor = sensor or DesktopSensor()
        self._state_payload = state_payload or (lambda: {"platform": sys.platform})
        self._connect = connect or _default_connect
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self.heartbeat_interval = float(heartbeat_interval)
        self.reconnect_delay = float(reconnect_delay)
        self.poll_interval = float(poll_interval)
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout

    def queue_message(self, msg: dict[str, Any]) -> None:
        self.outbox.put(msg)

    async def _recv_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                try:
                    self._on_message(json.loads(raw))
                except Exception:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _run_connected(self, ws: Any, stop_event: asyncio.Event) -> None:
        await ws.send(
            json.dumps(
                {
                    "type": "desktop_state",
                    "enabled": True,
                    "data": self._state_payload(),
                },
                ensure_ascii=False,
            )
        )
        recv_task = asyncio.create_task(self._recv_loop(ws))
        last_hb: float | None = None
        try:
            while not stop_event.is_set() and not recv_task.done():
                while True:
                    try:
                        outgoing = self.outbox.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        await ws.send(json.dumps(outgoing, ensure_ascii=False))
                    except Exception:
                        self.outbox.put(outgoing)
                        raise
                now = self._clock()
                if last_hb is None or now - last_hb >= self.heartbeat_interval:
                    last_hb = now
                    sample, returned = await asyncio.to_thread(self.sensor.sample)
                    await ws.send(
                        json.dumps(
                            {"type": "desktop_heartbeat", "data": sample},
                            ensure_ascii=False,
                        )
                    )
                    if returned:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "desktop_event",
                                    "data": {"kind": "user_returned"},
                                },
                                ensure_ascii=False,
                            )
                        )
                await self._sleep(self.poll_interval)
        finally:
            recv_task.cancel()
            try:
                await recv_task
            except (asyncio.CancelledError, Exception):
                pass

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                session = self._connect(
                    self.url,
                    ping_interval=self.ping_interval,
                    ping_timeout=self.ping_timeout,
                )
                async with session as ws:
                    await self._run_connected(ws, stop_event)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            if stop_event.is_set():
                break
            await self._sleep(self.reconnect_delay)


# ── Main application coordinator ─────────────────────────────────────────────

def _http_post_json(url: str, payload: dict[str, Any]) -> None:
    try:
        req = Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5):
            pass
    except Exception:
        pass


class DesktopCompanionApp:
    def __init__(self):
        if tk is None:
            raise RuntimeError("Tkinter is required to run the desktop companion")
        if sys.platform == "win32":
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass
        self.root = tk.Tk()
        self.root.withdraw()

        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._ws_outbox: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self.sensor = DesktopSensor()
        self.netease = NeteaseDesktopController()
        self.graffiti_history = GraffitiHistoryStore()
        self.graffiti = DirectScreenGraffiti(
            self.root,
            on_submit_reply=self._on_user_board_reply,
            on_rest_accepted=self._on_user_rest_accepted,
            get_idle_seconds=self.sensor.get_idle_seconds,
            history=self.graffiti_history,
        )
        self.mouse_tug = MouseTugController(
            sensor=self.sensor,
            on_bubble=lambda speaker, text, x, y, color: self._enqueue_ui(
                lambda s=speaker, t=text, px=x, py=y, c=color: self.graffiti.show_bubble(
                    s, t, px, py, c
                )
            ),
            on_clear_bubble=lambda: self._enqueue_ui(self.graffiti.clear_bubble),
            on_event=lambda kind: self._send_ws(
                {"type": "desktop_event", "data": {"kind": kind}}
            ),
        )
        self.controller = CompanionController(
            on_show_board=lambda data: self._enqueue_ui(
                lambda d=data: self.graffiti.present(d)
            ),
            on_show_doodle=lambda data: self._enqueue_ui(
                lambda d=data: self.graffiti.play_doodle(d)
            ),
            on_clear_board=lambda: self._enqueue_ui(self.graffiti.clear),
            send_ws=self._send_ws,
            http_post=self._post_async,
            api_base=API_BASE,
            platform=sys.platform,
            mouse_tug=self.mouse_tug,
            on_quiet_state=lambda active: setattr(
                self.tray, "quiet_active", bool(active)
            ),
            on_netease_play=lambda data: threading.Thread(
                target=lambda d=data: self.netease.play_song(
                    song_id=d.get("song_id"),
                    keyword=str(d.get("keyword") or ""),
                    title=str(d.get("title") or ""),
                ),
                daemon=True,
            ).start(),
            on_netease_pause=lambda: threading.Thread(
                target=self.netease.pause_if_playing, daemon=True
            ).start(),
            cloudmusic_available=lambda: bool(self.netease.exe_path),
        )
        self.tray = DesktopTrayIcon(
            on_open_board=lambda: self.controller.trigger_test_action("rest_board"),
            on_clear_board=lambda: self._enqueue_ui(self.graffiti.clear),
            on_clear_doodle=lambda: self._enqueue_ui(self.graffiti.clear),
            on_test_action=self.controller.trigger_test_action,
            on_toggle_quiet=lambda: self.controller.toggle_quiet(),
            on_quit=lambda: self._enqueue_ui(self.quit),
            on_replay_latest=lambda: self._enqueue_ui(self._replay_latest_or_history),
            on_open_history=lambda: self._enqueue_ui(self.graffiti.open_history_window),
            get_history_count=self.graffiti_history.count,
        )
        self.ws_client = DesktopWebSocketClient(
            url=WS_URL,
            outbox=self._ws_outbox,
            on_message=self.controller.handle_server_message,
            sensor=self.sensor,
            state_payload=self.controller.state_payload,
        )

    def _enqueue_ui(self, fn: Callable[[], None]) -> None:
        self._ui_queue.put(fn)

    def _send_ws(self, msg: dict[str, Any]) -> None:
        self._ws_outbox.put(msg)

    def _post_async(self, url: str, payload: dict[str, Any]) -> None:
        threading.Thread(
            target=_http_post_json, args=(url, payload), daemon=True
        ).start()

    def _on_user_board_reply(self, text: str) -> None:
        self._post_async(
            f"{API_BASE}/api/desktop-presence/board-reply",
            {"text": text, "strokes": []},
        )

    def _on_user_rest_accepted(self) -> None:
        self.sensor.active_work_seconds = 0.0
        self._send_ws({"type": "desktop_event", "data": {"kind": "rest_accepted"}})

    def _replay_latest_or_history(self) -> None:
        if not self.graffiti.replay_latest():
            self.graffiti.open_history_window()

    def _handle_server_message(self, msg: dict[str, Any]) -> None:
        self.controller.handle_server_message(msg)

    def _poll_ui_queue(self) -> None:
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass
        if not self._stop.is_set():
            self.root.after(25, self._poll_ui_queue)

    def _ws_thread_main(self) -> None:
        asyncio.run(self._ws_loop())

    async def _ws_loop(self) -> None:
        stop_event = asyncio.Event()

        async def _watch_stop() -> None:
            while not self._stop.is_set():
                await asyncio.sleep(0.2)
            stop_event.set()

        watcher = asyncio.create_task(_watch_stop())
        try:
            await self.ws_client.run(stop_event)
        finally:
            watcher.cancel()
            try:
                await watcher
            except (asyncio.CancelledError, Exception):
                pass

    def quit(self) -> None:
        self._stop.set()
        self.mouse_tug.stop()
        self.tray.stop()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.tray.start()
        threading.Thread(target=self._ws_thread_main, daemon=True).start()
        self.root.after(25, self._poll_ui_queue)
        self.root.mainloop()


def acquire_single_instance_mutex(
    *,
    kernel32: Any = None,
    platform: str | None = None,
) -> Any:
    plat = platform or sys.platform
    if plat != "win32":
        return None
    if kernel32 is None:
        try:
            kernel32 = ctypes.windll.kernel32
        except Exception:
            return None
    name = "Local\\AionsHome-DesktopCompanion"
    handle = kernel32.CreateMutexW(None, False, name)
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return False
    return handle


def main() -> int:
    mutex = acquire_single_instance_mutex()
    if mutex is False:
        print("[DesktopCompanion] 已有一个桌面互动实例在运行。")
        return 0
    app = DesktopCompanionApp()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
