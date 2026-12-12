"""Dependency-group table and readiness (#93).

Every assertion drives the public ``dependency_statuses`` function with an
injected ``find_spec`` so the test never imports an optional package or depends
on what happens to be installed. The table is the single source of truth for
group ids, module probes, requirement files, install commands and the affected
capabilities/integrations.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent

EXPECTED_GROUP_IDS = (
    "core",
    "voice",
    "camera",
    "reading",
    "music",
    "finance",
    "mcp",
    "google",
)

EXPECTED_MODULES = {
    "voice": ("sounddevice", "webrtcvad", "numpy", "edge_tts"),
    "camera": ("cv2", "numpy"),
    "reading": ("ebooklib", "bs4", "docx"),
    "music": ("pyncm",),
    "finance": ("akshare", "chinese_calendar"),
    "mcp": ("mcp",),
    "google": ("google.auth",),
}


def _groups():
    import dependency_groups

    return {group.group_id: group for group in dependency_groups.DEPENDENCY_GROUPS}


def _statuses(**kwargs):
    import dependency_groups

    return dependency_groups.dependency_statuses(**kwargs)


def test_table_defines_core_and_seven_optional_groups_with_required_fields():
    groups = _groups()

    assert tuple(groups) == EXPECTED_GROUP_IDS
    for group_id, group in groups.items():
        assert group.display_name
        assert isinstance(group.modules, tuple) and group.modules
        assert all(isinstance(module, str) and module for module in group.modules)
        assert isinstance(group.capabilities, tuple)
        assert isinstance(group.integrations, tuple)
        if group_id == "core":
            assert group.requirement_file == "requirements.txt"
        else:
            assert group.requirement_file == (
                f"requirements-optional/{group_id}.txt"
            )
        assert group.install == (
            f"python -m pip install -r aion-chat/{group.requirement_file}"
        )

    core = ("fastapi", "uvicorn", "httpx", "aiosqlite", "PIL", "pydantic",
            "multipart", "websockets", "cryptography", "psutil")
    expected_core = core + (("win32api",) if sys.platform == "win32" else ())
    assert groups["core"].modules == expected_core
    for group_id, modules in EXPECTED_MODULES.items():
        assert groups[group_id].modules == modules, group_id

    assert groups["finance"].integrations == ("fund",)
    assert groups["music"].integrations == ("netease",)
    assert {"ai_town_mcp", "lounge_mcp", "luckin", "taobao"} <= set(
        groups["mcp"].integrations
    )
    assert groups["google"].capabilities == ("chat",)


def test_installed_groups_report_empty_missing_modules_and_reason():
    statuses = _statuses(find_spec=lambda _name: object())

    assert tuple(statuses) == EXPECTED_GROUP_IDS
    for status in statuses.values():
        assert set(status) == {
            "display_name",
            "installed",
            "missing_modules",
            "requirement_file",
            "install",
            "reason",
        }
        assert status["installed"] is True
        assert status["missing_modules"] == []
        assert status["reason"] == ""
        assert status["display_name"]
        assert status["requirement_file"]
        assert status["install"].startswith("python -m pip install -r aion-chat/")


def test_missing_modules_are_listed_in_table_order_with_group_reason():
    missing = {"sounddevice", "edge_tts"}

    statuses = _statuses(
        find_spec=lambda name: None if name in missing else object()
    )

    voice = statuses["voice"]
    assert voice["installed"] is False
    assert voice["missing_modules"] == ["sounddevice", "edge_tts"]
    assert voice["reason"] == "缺少依赖组：语音（sounddevice、edge_tts）"
    assert statuses["camera"]["installed"] is True


def test_every_missing_module_appears_in_the_reason():
    statuses = _statuses(find_spec=lambda _name: None)

    for group_id, group in _groups().items():
        status = statuses[group_id]
        assert status["installed"] is False
        assert status["missing_modules"] == list(group.modules)
        assert status["display_name"] in status["reason"]
        for module in group.modules:
            assert module in status["reason"]


def test_probe_exceptions_count_as_missing():
    def probe(name: str):
        if name == "mcp":
            raise ImportError("boom")
        if name == "akshare":
            raise ValueError("boom")
        return object()

    statuses = _statuses(find_spec=probe)

    assert statuses["mcp"]["missing_modules"] == ["mcp"]
    assert statuses["finance"]["missing_modules"] == ["akshare"]
    assert statuses["music"]["installed"] is True


def test_table_module_never_imports_an_optional_package():
    tree = ast.parse((ROOT / "dependency_groups.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    optional_roots = {
        module.split(".")[0]
        for modules in EXPECTED_MODULES.values()
        for module in modules
    }
    optional_roots -= {"numpy"}  # shared, still not imported by the table
    assert not (imported & optional_roots), imported & optional_roots
