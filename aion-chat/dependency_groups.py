"""Single source of truth for the core/optional dependency groups (#93).

The table declares, per group, the group id, Chinese display name, import names
probed with :func:`importlib.util.find_spec`, the optional requirements file,
the install command and the capabilities/integrations it affects.

This module is pure: it never imports an optional package, reads a file, opens
a socket or starts a subprocess. Any probe exception counts as "not installed".
Integration Registry, Provider Registry and the settings endpoint all read the
same table and the same Chinese reason text.
"""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass
from typing import Any, Callable

__all__ = [
    "DEPENDENCY_GROUPS",
    "GROUPS_BY_ID",
    "DependencyGroup",
    "dependency_statuses",
    "group_reason",
    "missing_modules",
]


@dataclass(frozen=True)
class DependencyGroup:
    group_id: str
    display_name: str
    modules: tuple[str, ...]
    requirement_file: str
    install: str
    capabilities: tuple[str, ...] = ()
    integrations: tuple[str, ...] = ()


def _optional(
    group_id: str,
    display_name: str,
    modules: tuple[str, ...],
    *,
    capabilities: tuple[str, ...] = (),
    integrations: tuple[str, ...] = (),
) -> DependencyGroup:
    requirement_file = f"requirements-optional/{group_id}.txt"
    return DependencyGroup(
        group_id=group_id,
        display_name=display_name,
        modules=modules,
        requirement_file=requirement_file,
        install=f"python -m pip install -r aion-chat/{requirement_file}",
        capabilities=capabilities,
        integrations=integrations,
    )


# pywin32 only exists on Windows; probing it elsewhere would mark core missing.
_CORE_MODULES: tuple[str, ...] = (
    "fastapi",
    "uvicorn",
    "httpx",
    "aiosqlite",
    "PIL",
    "pydantic",
    "multipart",
    "websockets",
    "cryptography",
    "psutil",
) + (("win32api",) if sys.platform == "win32" else ())

DEPENDENCY_GROUPS: tuple[DependencyGroup, ...] = (
    DependencyGroup(
        group_id="core",
        display_name="核心",
        modules=_CORE_MODULES,
        requirement_file="requirements.txt",
        install="python -m pip install -r aion-chat/requirements.txt",
        capabilities=("chat", "tts", "asr", "image", "embedding", "search"),
    ),
    _optional(
        "voice",
        "语音",
        ("sounddevice", "webrtcvad", "numpy", "edge_tts"),
        capabilities=("tts",),
    ),
    _optional("camera", "摄像头", ("cv2", "numpy")),
    _optional("reading", "阅读", ("ebooklib", "bs4", "docx")),
    _optional("music", "音乐", ("pyncm",), integrations=("netease",)),
    _optional(
        "finance",
        "基金",
        ("akshare", "chinese_calendar"),
        integrations=("fund",),
    ),
    _optional(
        "mcp",
        "MCP",
        ("mcp",),
        integrations=("ai_town_mcp", "lounge_mcp", "luckin", "taobao"),
    ),
    _optional(
        "google",
        "Google 登录",
        ("google.auth",),
        capabilities=("chat",),
    ),
)

GROUPS_BY_ID: dict[str, DependencyGroup] = {
    group.group_id: group for group in DEPENDENCY_GROUPS
}


def missing_modules(
    group: DependencyGroup,
    find_spec: Callable[[str], Any] | None = None,
) -> tuple[str, ...]:
    """Return the group's import names that ``find_spec`` cannot find."""
    probe = find_spec or importlib.util.find_spec
    missing: list[str] = []
    for module in group.modules:
        try:
            present = bool(probe(module))
        except Exception:
            # any probe failure is reported as "not installed"
            present = False
        if not present:
            missing.append(module)
    return tuple(missing)


def group_reason(group: DependencyGroup, missing: tuple[str, ...]) -> str:
    """The shared Chinese reason, or ``""`` when the group is complete."""
    if not missing:
        return ""
    return f"缺少依赖组：{group.display_name}（{'、'.join(missing)}）"


def dependency_statuses(
    *,
    find_spec: Callable[[str], Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{group_id: {display_name, installed, missing_modules, ...}}``."""
    statuses: dict[str, dict[str, Any]] = {}
    for group in DEPENDENCY_GROUPS:
        missing = missing_modules(group, find_spec)
        statuses[group.group_id] = {
            "display_name": group.display_name,
            "installed": not missing,
            "missing_modules": list(missing),
            "requirement_file": group.requirement_file,
            "install": group.install,
            "reason": group_reason(group, missing),
        }
    return statuses
