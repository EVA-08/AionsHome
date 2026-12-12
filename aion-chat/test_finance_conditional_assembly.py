"""Finance is assembled only when its dependency group is installed (#97).

This file fixes the two seams later dependency-group tickets reuse:

* **Conditional assembly** — ``optional_assembly.assemble_optional_groups``
  reads the single dependency-group table (``dependency_groups.py``) and either
  calls the group's registered hooks or skips it without raising.  The expected
  HTTP behaviour is externally observable: core endpoints stay up, the group's
  API routes are simply absent (404).
* **One-time startup log** — a missing group is reported exactly once per
  process, with the shared Chinese reason and the install command.  Requests
  made after startup must not repeat it.

The missing-dependency path runs in a fresh interpreter whose ``sys.meta_path``
refuses ``akshare`` / ``chinese_calendar``, matching the subprocess seam used by
``test_camera_core_dependency_separation.py``.  The full-install path uses the
real ``app_client`` fixture and skips when the finance group genuinely is not
installed.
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

FINANCE_MODULES = ("akshare", "chinese_calendar")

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
        if line.startswith("REPORT "):
            return json.loads(line[len("REPORT "):])
    raise AssertionError(
        f"subprocess produced no report\nstdout:\n{process.stdout}\nstderr:\n{process.stderr}"
    )


def _finance_log_lines(process: subprocess.CompletedProcess) -> list[str]:
    return [
        line
        for line in process.stderr.splitlines()
        if "缺少依赖组：基金" in line
    ]


class TestMissingFinanceGroup:
    """Core install with ``akshare`` / ``chinese_calendar`` blocked."""

    def test_core_starts_fund_api_absent_and_reports_once(self):
        body = """
        import json
        import sys

        import main
        from fastapi.testclient import TestClient

        client = TestClient(main.app)

        settings = client.get("/api/settings")
        fund_config = client.get("/api/fund/config")
        fund_page = client.get("/fund")

        # Later traffic must not repeat the startup line.
        client.get("/api/settings")
        client.get("/api/fund/config")

        finance = settings.json()["dependencies"]["finance"]
        print("REPORT " + json.dumps({
            "settings_status": settings.status_code,
            "fund_api_status": fund_config.status_code,
            "fund_page_status": fund_page.status_code,
            "finance": finance,
            "akshare_loaded": "akshare" in sys.modules,
            "chinese_calendar_loaded": "chinese_calendar" in sys.modules,
            "fund_module_loaded": "fund" in sys.modules,
        }))
        """
        process = _run_blocked(FINANCE_MODULES, body)

        assert process.returncode == 0, process.stderr
        report = _report(process)

        # The core app imported and a core endpoint answered.
        assert report["settings_status"] == 200
        # Missing group => the fund API and page are not registered.
        assert report["fund_api_status"] == 404
        assert report["fund_page_status"] == 404

        # The shared dependency table still reports what is missing and how to fix it.
        finance = report["finance"]
        assert finance["installed"] is False
        assert finance["missing_modules"] == ["akshare", "chinese_calendar"]
        assert finance["install"] == (
            "python -m pip install -r aion-chat/requirements-optional/finance.txt"
        )
        assert finance["reason"] == "缺少依赖组：基金（akshare、chinese_calendar）"

        # Neither optional package was imported, nor the fund module itself.
        assert report["akshare_loaded"] is False
        assert report["chinese_calendar_loaded"] is False
        assert report["fund_module_loaded"] is False

        # Exactly one startup line, even after further requests.
        log_lines = _finance_log_lines(process)
        assert len(log_lines) == 1, process.stderr
        assert "akshare" in log_lines[0]
        assert "chinese_calendar" in log_lines[0]
        assert "python -m pip install -r aion-chat/requirements-optional/finance.txt" in log_lines[0]


class TestAssemblySeam:
    """The reusable seam later group tickets follow."""

    def test_single_assembly_mapping_entry_per_group(self):
        import dependency_groups
        import optional_assembly

        # Every assembly hook belongs to a group declared by the single table.
        assert set(optional_assembly.GROUP_ASSEMBLIES) <= set(
            dependency_groups.GROUPS_BY_ID
        )
        finance = optional_assembly.GROUP_ASSEMBLIES["finance"]
        assert finance.group_id == "finance"
        assert callable(finance.register)
        assert callable(finance.start)
        assert callable(finance.stop)

    def test_selection_skips_missing_group_and_keeps_installed_groups(self):
        import optional_assembly

        active, missing = optional_assembly.select_group_assemblies(
            find_spec=lambda name: None if name in FINANCE_MODULES else object()
        )

        assert "finance" not in {assembly.group_id for assembly in active}
        assert missing["finance"] == FINANCE_MODULES
        # Groups without assembly hooks are not part of this sweep.
        assert set(missing) == {"finance"}

        installed, no_missing = optional_assembly.select_group_assemblies(
            find_spec=lambda _name: object()
        )
        assert "finance" in {assembly.group_id for assembly in installed}
        assert no_missing == {}

    def test_missing_group_is_logged_only_once_per_process(self):
        import optional_assembly

        class RecordingLogger:
            def __init__(self) -> None:
                self.messages: list[str] = []

            def warning(self, message: str, *args) -> None:
                self.messages.append(message % args)

        logger = RecordingLogger()
        missing = {"music": ("pyncm",)}

        first = optional_assembly.report_missing_groups(missing, logger=logger)
        second = optional_assembly.report_missing_groups(missing, logger=logger)

        assert first == ("music",)
        assert second == ()
        assert len(logger.messages) == 1
        assert "缺少依赖组：音乐（pyncm）" in logger.messages[0]
        assert "python -m pip install -r aion-chat/requirements-optional/music.txt" in logger.messages[0]


class TestFullInstall:
    def test_fund_routes_and_page_stay_registered(self, app_client):
        if any(importlib.util.find_spec(name) is None for name in FINANCE_MODULES):
            pytest.skip("finance dependency group is not installed")

        assert app_client.get("/api/fund/config").status_code == 200
        assert app_client.get("/fund").status_code == 200


def test_fund_module_has_no_top_level_optional_imports():
    """Structural guard: the deferred-import boundary lives in ``fund.py``."""

    tree = ast.parse((ROOT / "fund.py").read_text(encoding="utf-8"))
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module.split(".")[0])

    assert not (top_level_imports & {"akshare", "chinese_calendar"})


def test_importing_main_does_not_load_finance_packages():
    """Even a full install must not import the optional packages at startup."""

    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import main; "
            "print('akshare' in sys.modules, 'chinese_calendar' in sys.modules)",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_SUBPROCESS_ENV,
        timeout=60,
    )

    assert process.returncode == 0, process.stderr
    assert process.stdout.strip().endswith("False False"), process.stdout
