"""The reading dependency group is optional (#101).

Without ``ebooklib`` / ``bs4`` / ``python-docx`` the core application must still
import and serve core endpoints.  The bookshelf/reading routes are simply not
registered (HTTP 404), the shared dependency table reports the missing modules,
chat reading-context injection skips instead of failing, and the theater DOCX
export reports "not ready" with the shared Chinese reason and install command.

The missing-dependency checks run in a fresh interpreter whose ``sys.meta_path``
refuses the reading modules, matching the subprocess seam used by
``test_mcp_core_dependency_separation.py`` and ``test_camera_core_dependency_
separation.py``.  The full-install check uses the real ``app_client`` fixture and
skips when the reading group genuinely is not installed.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent

# Decode child output deterministically regardless of the Windows console code
# page (harnesses may preset PYTHONIOENCODING to utf-8:surrogateescape).
_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}

READING_MODULES = ("ebooklib", "bs4", "docx")
READING_REASON = "缺少依赖组：阅读（ebooklib、bs4、docx）"
READING_INSTALL = (
    "python -m pip install -r aion-chat/requirements-optional/reading.txt"
)

_PREAMBLE = """
import importlib.abc
import sys


class _BlockOptionalDependencies(importlib.abc.MetaPathFinder):
    def __init__(self, blocked):
        self._blocked = set(blocked)

    def find_spec(self, fullname, path=None, target=None):
        top_level = fullname.split(".", 1)[0]
        if top_level in self._blocked:
            raise ModuleNotFoundError(
                f"No module named {top_level!r}", name=top_level
            )
        return None


sys.meta_path.insert(0, _BlockOptionalDependencies(__BLOCKED__))
"""


def _run_blocked(blocked: tuple[str, ...], body: str) -> subprocess.CompletedProcess:
    preamble = _PREAMBLE.replace("__BLOCKED__", repr(list(blocked)))
    script = preamble + textwrap.dedent(body)
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_SUBPROCESS_ENV,
        timeout=60,
    )


def _report(process: subprocess.CompletedProcess) -> dict:
    for line in reversed(process.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(
        f"subprocess produced no report\nstdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    )


class TestCoreAppWithoutReading:
    def test_core_starts_bookshelf_absent_and_reports_missing_modules(self):
        body = """
        import json
        import sys

        from fastapi.testclient import TestClient

        import main

        client = TestClient(main.app)
        settings = client.get("/api/settings")
        books = client.get("/api/books")
        reading_page = client.get("/reading")
        paths = {route.path for route in main.app.routes}

        print(json.dumps({
            "settings_status": settings.status_code,
            "books_api_status": books.status_code,
            "reading_page_status": reading_page.status_code,
            "books_routes_registered": {
                path: path in paths for path in ("/api/books", "/reading")
            },
            "reading": settings.json()["dependencies"]["reading"],
            "ebooklib_loaded": "ebooklib" in sys.modules,
            "bs4_loaded": "bs4" in sys.modules,
            "docx_loaded": "docx" in sys.modules,
        }, ensure_ascii=False))
        """
        process = _run_blocked(READING_MODULES, body)

        assert process.returncode == 0, process.stderr
        report = _report(process)

        # The core app imported and a core endpoint answered.
        assert report["settings_status"] == 200
        # Missing group => no bookshelf API and no reading page.
        assert report["books_api_status"] == 404
        assert report["reading_page_status"] == 404
        assert report["books_routes_registered"] == {
            "/api/books": False,
            "/reading": False,
        }

        # The shared dependency table reports what is missing and how to fix it.
        reading = report["reading"]
        assert reading["installed"] is False
        assert reading["missing_modules"] == list(READING_MODULES)
        assert reading["reason"] == READING_REASON
        assert reading["install"] == READING_INSTALL

        # Nothing optional was imported just by starting the core app.
        assert report["ebooklib_loaded"] is False
        assert report["bs4_loaded"] is False
        assert report["docx_loaded"] is False


class TestReadingModulesWithoutPackages:
    def test_book_imports_and_reading_context_injection_skips(self):
        body = """
        import asyncio
        import json
        import sys

        import book

        touched = []

        def db_factory():
            touched.append("db")
            raise AssertionError("injection must not touch the database")

        context = asyncio.run(
            book.load_reading_selection_context(
                {"book_id": "b1", "chapter_index": 0},
                db_factory=db_factory,
            )
        )
        print(json.dumps({
            "context": context,
            "db_touched": bool(touched),
            "ebooklib_loaded": "ebooklib" in sys.modules,
            "bs4_loaded": "bs4" in sys.modules,
            "docx_loaded": "docx" in sys.modules,
        }, ensure_ascii=False))
        """
        process = _run_blocked(READING_MODULES, body)

        assert process.returncode == 0, process.stderr
        report = _report(process)

        # ``book`` is importable and the loader returns "no context" without
        # querying the database when the group is missing.
        assert report["context"] == ""
        assert report["db_touched"] is False
        assert report["ebooklib_loaded"] is False
        assert report["bs4_loaded"] is False
        assert report["docx_loaded"] is False

    def test_docx_export_reports_not_ready_while_txt_still_works(self):
        body = """
        import json
        import sys

        import theater_export

        chapters = [dict(number=1, title="测试", status="ready",
                         content="月光落在窗前。", images=[])]
        try:
            theater_export.build_export("月下故事", chapters, "docx", False, {})
            docx_error = None
        except theater_export.ExportError as exc:
            docx_error = str(exc)

        txt = theater_export.build_export("月下故事", chapters, "txt", False, {})
        print(json.dumps({
            "docx_error": docx_error,
            "txt_ok": txt.decode("utf-8-sig").startswith("月下故事"),
            "docx_loaded": "docx" in sys.modules,
        }, ensure_ascii=False))
        """
        process = _run_blocked(READING_MODULES, body)

        assert process.returncode == 0, process.stderr
        report = _report(process)

        error = report["docx_error"]
        assert error is not None
        assert "缺少依赖组：阅读" in error
        assert "docx" in error
        assert READING_INSTALL in error
        assert "Traceback" not in error
        # Plain text export never depends on python-docx.
        assert report["txt_ok"] is True
        assert report["docx_loaded"] is False


class TestReadingAssemblySeam:
    def test_reading_registers_through_the_shared_assembly_seam(self):
        import dependency_groups
        import optional_assembly

        reading = optional_assembly.GROUP_ASSEMBLIES["reading"]
        assert reading.group_id == "reading"
        assert callable(reading.register)
        assert set(optional_assembly.GROUP_ASSEMBLIES) <= set(
            dependency_groups.GROUPS_BY_ID
        )

        active, missing = optional_assembly.select_group_assemblies(
            find_spec=lambda name: None if name in READING_MODULES else object()
        )
        assert "reading" not in {assembly.group_id for assembly in active}
        assert missing["reading"] == READING_MODULES


class TestFullInstall:
    def test_reading_routes_and_page_stay_registered(self, app_client):
        if any(importlib.util.find_spec(name) is None for name in READING_MODULES):
            pytest.skip("reading dependency group is not installed")

        assert app_client.get("/api/books").status_code == 200
        assert app_client.get("/reading").status_code == 200


def _top_level_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    return imported


def test_reading_modules_defer_optional_imports_to_call_sites():
    """Structural guard: importing the reading modules never imports the group."""

    optional_roots = set(READING_MODULES)
    assert not (_top_level_imports(ROOT / "book.py") & optional_roots)
    assert not (_top_level_imports(ROOT / "theater_export.py") & optional_roots)
