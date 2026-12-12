"""Voice dependency group: lazy imports and conditional wake routes (#100).

The ``voice`` group (``sounddevice`` / ``webrtcvad`` / ``numpy`` / ``edge_tts``)
must never be imported by the core startup path.  When it is missing:

* the application still imports and a core endpoint answers;
* the wake/local-capture routes are absent (HTTP 404) because the whole group
  is skipped by ``optional_assembly``;
* the ASR upload routes stay registered because they do not touch a soundcard;
* ``GET /api/settings`` reports the missing modules with the shared reason;
* exactly one startup line names every missing module and the install command.

The missing-dependency paths run in a fresh interpreter whose ``sys.meta_path``
refuses the optional modules, matching the subprocess seam used by
``test_finance_conditional_assembly.py`` and
``test_camera_core_dependency_separation.py``.  Provider readiness is checked
through the documented ``build_registry(probes={"find_spec": ...})`` seam.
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

VOICE_MODULES = ("sounddevice", "webrtcvad", "numpy", "edge_tts")
VOICE_INSTALL = "python -m pip install -r aion-chat/requirements-optional/voice.txt"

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


def _voice_log_lines(process: subprocess.CompletedProcess) -> list[str]:
    return [
        line
        for line in process.stderr.splitlines()
        if "缺少依赖组：语音" in line
    ]


def _startup_body(blocked_module: str) -> str:
    """Import main and probe the HTTP surface with one optional module blocked."""
    return f"""
    import json
    import sys

    import main
    from fastapi.testclient import TestClient

    client = TestClient(main.app)

    settings = client.get("/api/settings")
    wake_toggle = client.post("/api/voice/toggle", json={{"enabled": False}})
    wake_status = client.get("/api/voice/status")
    # An empty upload reaches the shared transcriber, which raises before any
    # network access; the point is that the route itself is still registered.
    asr = client.post(
        "/api/voice/transcribe",
        files={{"file": ("voice.webm", b"", "audio/webm")}},
    )

    # Later traffic must not repeat the startup line.
    client.get("/api/settings")
    client.get("/api/voice/status")

    voice = settings.json()["dependencies"]["voice"]
    print("REPORT " + json.dumps({{
        "settings_status": settings.status_code,
        "wake_toggle_status": wake_toggle.status_code,
        "wake_status_status": wake_status.status_code,
        "asr_status": asr.status_code,
        "asr_body": asr.json(),
        "voice": voice,
        "blocked_loaded": {blocked_module!r} in sys.modules,
        "sounddevice_loaded": "sounddevice" in sys.modules,
        "webrtcvad_loaded": "webrtcvad" in sys.modules,
    }}, ensure_ascii=False))
    """


class TestMissingVoiceGroup:
    """Core install with one voice module refused by the import machinery."""

    def test_sounddevice_blocked_starts_with_wake_routes_absent_and_asr_available(self):
        process = _run_blocked(("sounddevice",), _startup_body("sounddevice"))

        assert process.returncode == 0, process.stderr
        report = _report(process)

        assert report["settings_status"] == 200
        assert report["wake_toggle_status"] == 404
        assert report["wake_status_status"] == 404
        assert report["asr_status"] != 404, report["asr_body"]
        assert "text" in report["asr_body"]

        voice = report["voice"]
        assert voice["installed"] is False
        assert voice["missing_modules"] == ["sounddevice"]
        assert voice["reason"] == "缺少依赖组：语音（sounddevice）"
        assert voice["install"] == VOICE_INSTALL

        assert report["blocked_loaded"] is False
        assert report["sounddevice_loaded"] is False

        log_lines = _voice_log_lines(process)
        assert len(log_lines) == 1, process.stderr
        assert "sounddevice" in log_lines[0]
        assert VOICE_INSTALL in log_lines[0]

    def test_edge_tts_blocked_starts_with_wake_routes_absent_and_asr_available(self):
        process = _run_blocked(("edge_tts",), _startup_body("edge_tts"))

        assert process.returncode == 0, process.stderr
        report = _report(process)

        assert report["settings_status"] == 200
        assert report["wake_toggle_status"] == 404
        assert report["wake_status_status"] == 404
        assert report["asr_status"] != 404, report["asr_body"]

        voice = report["voice"]
        assert voice["installed"] is False
        assert voice["missing_modules"] == ["edge_tts"]
        assert voice["reason"] == "缺少依赖组：语音（edge_tts）"
        assert voice["install"] == VOICE_INSTALL

        assert report["blocked_loaded"] is False

        log_lines = _voice_log_lines(process)
        assert len(log_lines) == 1, process.stderr
        assert "edge_tts" in log_lines[0]
        assert VOICE_INSTALL in log_lines[0]


class TestVoiceAssemblySeam:
    """The reusable ``optional_assembly`` seam owns the conditional wake routes."""

    def test_voice_assembly_entry_exists_and_tracks_readiness(self):
        import optional_assembly

        voice = optional_assembly.GROUP_ASSEMBLIES["voice"]
        assert voice.group_id == "voice"
        assert callable(voice.register)

        active, missing = optional_assembly.select_group_assemblies(
            find_spec=lambda name: None if name == "sounddevice" else object()
        )
        assert "voice" not in {assembly.group_id for assembly in active}
        assert missing["voice"] == ("sounddevice",)

        installed, no_missing = optional_assembly.select_group_assemblies(
            find_spec=lambda _name: object()
        )
        assert "voice" in {assembly.group_id for assembly in installed}
        assert no_missing == {}

    def test_missing_voice_group_is_logged_only_once_per_process(self):
        import optional_assembly

        class RecordingLogger:
            def __init__(self) -> None:
                self.messages: list[str] = []

            def warning(self, message: str, *args) -> None:
                self.messages.append(message % args)

        logger = RecordingLogger()
        missing = {"voice": ("sounddevice", "edge_tts")}

        first = optional_assembly.report_missing_groups(missing, logger=logger)
        second = optional_assembly.report_missing_groups(missing, logger=logger)

        assert first == ("voice",)
        assert second == ()
        assert len(logger.messages) == 1
        assert "缺少依赖组：语音（sounddevice、edge_tts）" in logger.messages[0]
        assert VOICE_INSTALL in logger.messages[0]


class TestEdgeProviderReadiness:
    """A missing voice group only marks Edge not-ready."""

    def test_edge_not_ready_with_group_reason_other_tts_providers_unaffected(self):
        from providers import build_registry

        secrets = {
            "siliconflow_key": "silicon",
            "minimax_tts_key": "minimax",
            "elevenlabs_tts_key": "elevenlabs",
        }
        snapshot = {
            "integrations": {
                "minimax_tts": {"enabled": True},
                "elevenlabs": {"enabled": True},
            }
        }
        registry = build_registry(
            snapshot,
            lambda name: secrets.get(name, ""),
            probes={
                "find_spec": lambda name: None if name == "edge_tts" else object()
            },
        )
        statuses = {status.provider: status for status in registry.statuses()}

        assert statuses["edge"].ready is False
        assert statuses["edge"].reason == "缺少依赖组：语音（edge_tts）"
        assert statuses["siliconflow"].ready is True
        assert statuses["minimax"].ready is True
        assert statuses["elevenlabs"].ready is True


class TestFullInstall:
    def test_wake_asr_and_tts_behavior_stays_available(self, app_client):
        if any(importlib.util.find_spec(name) is None for name in VOICE_MODULES):
            pytest.skip("voice dependency group is not installed")

        settings = app_client.get("/api/settings")
        assert settings.status_code == 200
        assert settings.json()["dependencies"]["voice"]["installed"] is True

        assert app_client.get("/api/voice/status").status_code == 200
        toggle = app_client.post("/api/voice/toggle", json={"enabled": False})
        assert toggle.status_code == 200
        assert toggle.json() == {"ok": True, "enabled": False}

        asr = app_client.post(
            "/api/voice/transcribe",
            files={"file": ("voice.webm", b"", "audio/webm")},
        )
        assert asr.status_code == 200
        assert "text" in asr.json()


def test_voice_module_has_no_top_level_optional_imports():
    """Structural guard: optional voice packages are imported at the call site."""

    tree = ast.parse((ROOT / "voice.py").read_text(encoding="utf-8"))
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module.split(".")[0])

    assert not (top_level_imports & set(VOICE_MODULES))
