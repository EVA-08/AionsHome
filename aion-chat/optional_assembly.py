"""Conditional assembly of optional dependency groups (#97).

``dependency_groups`` is the single source of truth for *whether* a group is
installed.  This module is the shared seam for *what* to assemble when it is:

* :data:`GROUP_ASSEMBLIES` maps a group id to its ``register`` / ``start`` /
  ``stop`` hooks.  Every later group ticket (#98/#100/#101/#102/#103) adds one
  entry here; it must not reimplement the installed/missing check, the
  one-time startup log or the lifespan dispatch.
* ``register(app)`` installs the group's HTTP routes while the app is built.
  A missing group is skipped without raising, so its routes are simply absent
  (HTTP 404) while the core app keeps working.
* ``start(loop, app)`` / ``stop()`` run during FastAPI lifespan and only for
  groups that were assembled.
* :func:`report_missing_groups` prints one Chinese line per missing group per
  process (shared reason text plus install command).  Later requests never
  call it, so the startup line cannot repeat.  Every optional group in the
  single table is reported, including groups that keep their routes
  (``mcp`` / ``google``) and therefore have no assembly hooks.

Hooks import their optional modules *inside the hook body*.  Importing ``main``
therefore never pulls ``akshare`` / ``chinese_calendar`` (or later groups'
heavy packages) into the core process.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi.responses import FileResponse

import dependency_groups

__all__ = [
    "GROUP_ASSEMBLIES",
    "AssembledGroups",
    "GroupAssembly",
    "assemble_optional_groups",
    "report_missing_groups",
    "select_group_assemblies",
]

_assembly_log = logging.getLogger("aion.assembly")

RegisterHook = Callable[[Any], None]
StartHook = Callable[[asyncio.AbstractEventLoop, Any], None]
StopHook = Callable[[], None]


@dataclass(frozen=True)
class GroupAssembly:
    """Assembly hooks for one dependency group."""

    group_id: str
    register: RegisterHook | None = None
    start: StartHook | None = None
    stop: StopHook | None = None


_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _register_page(app: Any, path: str, filename: str) -> None:
    """Register one static page only when its group is assembled."""
    file_path = _STATIC_DIR / filename

    async def page():
        return FileResponse(
            file_path,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    page.__name__ = "page_" + filename.replace("-", "_").replace(".", "_")
    app.get(path)(page)


# ── voice (#100) ─────────────────────────────────────────────────────────────
# Core routes keep the upload/ASR endpoints; only the local wake/call controls
# live in ``wake_router`` and are registered with the voice group.
def _register_voice(app: Any) -> None:
    from routes import voice as voice_routes

    app.include_router(voice_routes.wake_router)


# ── finance (#97) ────────────────────────────────────────────────────────────
# Deferred imports: these hooks run only after the group is known to be
# installed, so the core import path stays free of akshare / chinese_calendar.
def _register_finance(app: Any) -> None:
    from routes import fund as fund_routes

    app.include_router(fund_routes.router)
    _register_page(app, "/fund", "fund.html")


def _start_finance(loop: asyncio.AbstractEventLoop, app: Any) -> None:
    from fund import fund_scheduler

    fund_scheduler.set_event_loop(loop)
    fund_scheduler.start()


def _stop_finance() -> None:
    from fund import fund_scheduler

    fund_scheduler.stop()


# ── reading (#101) ───────────────────────────────────────────────────────────
def _register_reading(app: Any) -> None:
    from routes import book as book_routes

    app.include_router(book_routes.router)
    _register_page(app, "/reading", "reading.html")


# ── camera (#103) ───────────────────────────────────────────────────────────
# cv2 / numpy are probed through dependency_groups; the routes and the monitor
# loop are only imported after the group is known to be installed.
def _register_camera(app: Any) -> None:
    from routes import cam as cam_routes
    from routes import phone_camera as phone_camera_routes

    app.include_router(cam_routes.router)
    app.include_router(phone_camera_routes.router)
    _register_page(app, "/camera", "camera.html")
    _register_page(app, "/monitor-logs", "monitor-logs.html")


def _start_camera(loop: asyncio.AbstractEventLoop, app: Any) -> None:
    from camera import cam
    from config import load_cam_config

    cam.set_event_loop(loop)
    cam_cfg = load_cam_config()
    if not cam_cfg.get("monitor_enabled"):
        return
    if cam_cfg.get("active_source") == "esp32":
        cam.open_esp32()
    elif cam_cfg.get("active_source") == "phone":
        # Android camera arming is intentionally not restored after a process
        # restart; monitoring may run and report capture failure.
        cam.running = False
    else:
        cam.open_camera(cam_cfg["camera_index"])
    cam.start_monitoring()


def _stop_camera() -> None:
    from camera import cam

    cam.close_camera()


# ── music (#102) ─────────────────────────────────────────────────────────────
# NetEase search/detail/stream and the 点歌台 API exist only with pyncm.
# Importing the route modules inside the hook keeps `pyncm` (and the music
# modules that rely on it) out of the core import path.
def _register_music(app: Any) -> None:
    from routes import music as music_routes
    from routes import music_station as music_station_routes

    app.include_router(music_routes.router)
    app.include_router(music_station_routes.router)
    _register_page(app, "/music-station", "music-station.html")
    _register_page(app, "/music-box", "music-box.html")


GROUP_ASSEMBLIES: dict[str, GroupAssembly] = {
    "voice": GroupAssembly(
        group_id="voice",
        register=_register_voice,
    ),
    "finance": GroupAssembly(
        group_id="finance",
        register=_register_finance,
        start=_start_finance,
        stop=_stop_finance,
    ),
    "reading": GroupAssembly(
        group_id="reading",
        register=_register_reading,
    ),
    "camera": GroupAssembly(
        group_id="camera",
        register=_register_camera,
        start=_start_camera,
        stop=_stop_camera,
    ),
    "music": GroupAssembly(
        group_id="music",
        register=_register_music,
    ),
}


def _missing_optional_groups(
    find_spec: Callable[[str], Any] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Every optional group whose modules are not all present.

    ``core`` is excluded (a broken core cannot reach this module).  Groups
    without assembly hooks (``mcp`` / ``google``) are included because they are
    still missing dependency groups and must be reported at startup.
    """
    missing: dict[str, tuple[str, ...]] = {}
    for group in dependency_groups.DEPENDENCY_GROUPS:
        if group.group_id == "core":
            continue
        absent = dependency_groups.missing_modules(group, find_spec)
        if absent:
            missing[group.group_id] = absent
    return missing


def select_group_assemblies(
    find_spec: Callable[[str], Any] | None = None,
) -> tuple[tuple[GroupAssembly, ...], dict[str, tuple[str, ...]]]:
    """Split the optional groups into assembled and missing.

    Readiness comes from :mod:`dependency_groups` (same probe and same reason
    text as the settings endpoint).  ``missing`` includes every missing
    optional group; the returned hooks only contain groups that have an
    assembly entry and are installed.
    """
    missing = _missing_optional_groups(find_spec)
    active = tuple(
        hooks
        for group_id, hooks in GROUP_ASSEMBLIES.items()
        if group_id not in missing
    )
    return active, missing


#: Groups already reported per logger, making the startup line one-shot.
#: Production always passes the same module logger, so this is "once per
#: process"; tests that inject a recording logger stay isolated from one
#: another instead of leaking the one-shot state across the suite.
_reported_missing: "weakref.WeakKeyDictionary[Any, set[str]]" = (
    weakref.WeakKeyDictionary()
)


def report_missing_groups(
    missing: dict[str, tuple[str, ...]],
    *,
    logger: logging.Logger | None = None,
) -> tuple[str, ...]:
    """Log one line per newly missing group and return the ids just logged."""
    target = logger or _assembly_log
    already_reported = _reported_missing.setdefault(target, set())
    reported: list[str] = []
    for group_id, absent in missing.items():
        if group_id in already_reported:
            continue
        already_reported.add(group_id)
        group = dependency_groups.GROUPS_BY_ID[group_id]
        target.warning(
            "%s；安装命令：%s",
            dependency_groups.group_reason(group, absent),
            group.install,
        )
        reported.append(group_id)
    return tuple(reported)


@dataclass
class AssembledGroups:
    """Result of one assembly pass; drives lifespan start/stop."""

    app: Any
    active: tuple[GroupAssembly, ...]
    missing: dict[str, tuple[str, ...]]

    def is_assembled(self, group_id: str) -> bool:
        """Whether ``group_id`` was installed and therefore assembled."""
        return any(hooks.group_id == group_id for hooks in self.active)

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        for hooks in self.active:
            if hooks.start is not None:
                hooks.start(loop, self.app)

    def stop(self) -> None:
        for hooks in reversed(self.active):
            if hooks.stop is not None:
                hooks.stop()


def assemble_optional_groups(
    app: Any,
    *,
    find_spec: Callable[[str], Any] | None = None,
    logger: logging.Logger | None = None,
) -> AssembledGroups:
    """Register every installed group's routes and report missing ones once."""
    active, missing = select_group_assemblies(find_spec)
    for hooks in active:
        if hooks.register is not None:
            hooks.register(app)
    report_missing_groups(missing, logger=logger)
    return AssembledGroups(app=app, active=active, missing=missing)
