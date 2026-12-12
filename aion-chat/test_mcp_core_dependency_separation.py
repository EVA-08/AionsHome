"""The MCP dependency is optional: the core app starts without the ``mcp`` package.

Each check runs in a fresh interpreter whose ``sys.meta_path`` refuses ``mcp``
(and its submodules), so it observes the real missing-package path. The MCP
client module must import without the SDK, the core application must import and
serve its core endpoints, MCP-backed routes stay registered, and an MCP call
must fail quickly with the shared Chinese dependency-group reason instead of a
traceback, a secret or a hang.

The route-registration and settings assertions are at the HTTP boundary; the
call assertion drives the public ``MCPManager`` seam.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Decode child output deterministically regardless of the Windows console code
# page (harnesses may preset PYTHONIOENCODING to utf-8:surrogateescape).
_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}

MCP_REASON = "缺少依赖组：MCP（mcp）"
MCP_INSTALL = "python -m pip install -r aion-chat/requirements-optional/mcp.txt"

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


class MCPClientWithoutThePackageTests(unittest.TestCase):
    def test_client_imports_and_calls_fail_readable_without_mcp(self):
        body = """
        import asyncio
        import json
        import sys

        import mcp_client

        manager = mcp_client.MCPManager()
        report = {"mcp_loaded_after_import": "mcp" in sys.modules}

        async def call():
            try:
                await asyncio.wait_for(
                    manager.connect_ephemeral(
                        "visitor-lounge:aion:friend-1",
                        "https://friend.example/mcp",
                        {"Authorization": "Bearer SECRET-KEY"},
                    ),
                    timeout=5,
                )
            except Exception as error:
                message = str(error)
                return (
                    type(error).__name__,
                    message,
                    "Traceback (most recent call last)" not in message,
                )
            return "no-error", "", True

        error_type, message, no_traceback = asyncio.run(call())
        report.update({
            "error_type": error_type,
            "message": message,
            "no_traceback": no_traceback,
            "mcp_loaded_after_call": "mcp" in sys.modules,
        })
        print(json.dumps(report, ensure_ascii=False))
        """
        process = _run_blocked(("mcp",), body)

        self.assertEqual(0, process.returncode, process.stderr)
        report = _report(process)
        self.assertFalse(report["mcp_loaded_after_import"])
        self.assertFalse(report["mcp_loaded_after_call"])
        self.assertEqual("MCPUnavailableError", report["error_type"])
        self.assertEqual(MCP_REASON, report["message"])
        self.assertTrue(report["no_traceback"])
        self.assertNotIn("SECRET-KEY", report["message"])
        self.assertNotIn("friend.example", report["message"])

    def test_taobao_mcp_module_imports_without_the_package(self):
        body = """
        import json
        import sys

        import taobao_shopping

        print(json.dumps({"mcp_loaded": "mcp" in sys.modules}))
        """
        process = _run_blocked(("mcp",), body)

        self.assertEqual(0, process.returncode, process.stderr)
        self.assertFalse(_report(process)["mcp_loaded"])


class CoreAppWithoutMCPTests(unittest.TestCase):
    MCP_ROUTES = (
        "/api/playground/servers",
        "/api/playground/connect",
        "/api/lounge-friends",
    )

    def test_core_app_starts_serves_core_endpoints_and_keeps_mcp_routes(self):
        body = """
        import json
        import sys

        from fastapi.testclient import TestClient

        import main

        app = main.app
        client = TestClient(app)
        settings = client.get("/api/settings")
        connect = client.post(
            "/api/playground/connect", json={"server": "not-configured"}
        )
        paths = {route.path for route in app.routes}
        dependencies = settings.json()["dependencies"]
        print(json.dumps({
            "settings_status": settings.status_code,
            "connect_status": connect.status_code,
            "connect_body": connect.json(),
            "mcp_dependency": dependencies["mcp"],
            "mcp_routes_registered": {
                path: path in paths for path in __ROUTES__
            },
            "mcp_loaded": "mcp" in sys.modules,
        }, ensure_ascii=False))
        """.replace("__ROUTES__", repr(list(self.MCP_ROUTES)))
        process = _run_blocked(("mcp",), body)

        self.assertEqual(0, process.returncode, process.stderr)
        report = _report(process)
        self.assertFalse(report["mcp_loaded"])
        self.assertEqual(200, report["settings_status"])
        self.assertEqual(
            {path: True for path in self.MCP_ROUTES},
            report["mcp_routes_registered"],
        )

        dependency = report["mcp_dependency"]
        self.assertFalse(dependency["installed"])
        self.assertEqual(["mcp"], dependency["missing_modules"])
        self.assertEqual(MCP_REASON, dependency["reason"])
        self.assertEqual(MCP_INSTALL, dependency["install"])

        self.assertEqual(200, report["connect_status"])
        body = report["connect_body"]
        self.assertFalse(body["ok"])
        self.assertEqual(MCP_REASON, body["error"])
        self.assertNotIn("Traceback", json.dumps(body))


class MCPDependencyStatusTests(unittest.TestCase):
    def test_mcp_group_lists_module_reason_and_install_command(self):
        import dependency_groups

        status = dependency_groups.dependency_statuses(
            find_spec=lambda name: None if name == "mcp" else object()
        )["mcp"]

        self.assertFalse(status["installed"])
        self.assertEqual(["mcp"], status["missing_modules"])
        self.assertEqual(MCP_REASON, status["reason"])
        self.assertEqual(MCP_INSTALL, status["install"])


if __name__ == "__main__":
    unittest.main()
