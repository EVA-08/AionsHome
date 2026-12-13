"""P3-T12 acceptance: catalog accessors, thin delegates and the audited boundary.

These are characterization tests for the final cleanup ticket: no mutable
``config.MODELS`` view, no transport/subprocess/branch fallback inside the old
AI provider module, and every old entry point is a Registry delegate.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parent


def _source(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


async def _collect(iterator):
    return [item async for item in iterator]


# ── config: compatibility view removed, accessors are read-only/on-demand ────
def test_config_model_compatibility_view_is_gone():
    import config

    assert not hasattr(config, "MODELS")
    assert not hasattr(config, "DEFAULT_MODEL")
    assert not hasattr(config, "refresh_custom_models")
    assert not hasattr(config, "iter_visible_models")


def test_model_accessors_are_on_demand_and_never_leak_secrets():
    import config

    entries = config.model_catalog_entries()
    assert entries
    assert all("api_key" not in cfg for cfg in entries.values())
    assert config.default_model_key() in entries

    # A caller cannot mutate the source state through a returned mapping.
    first_key = next(iter(entries))
    entries.pop(first_key)
    entries[first_key] = {"provider": "tampered", "model": "tampered"}
    assert first_key in config.model_catalog_entries()
    assert config.model_catalog_entries()[first_key].get("provider") != "tampered"

    visible = dict(config.visible_models())
    assert all(not config.is_model_deprecated(key) for key in visible)


def test_antigravity_replacement_only_updates_source_state():
    import config

    before = dict(config.ANTIGRAVITY_MODELS)
    try:
        config.replace_antigravity_models({
            "AGY · Acceptance": {
                "provider": "antigravity_cli",
                "model": "gemini-4-neon-low",
            }
        })
        assert "AGY · Acceptance" in config.ANTIGRAVITY_MODELS
        # The effective catalog (not a MODELS dict) reflects the source state.
        assert any(
            key.startswith(("ACP · ", "AGY ACP · "))
            for key in config.model_catalog_entries()
        )
        assert not hasattr(config, "MODELS")
    finally:
        config.replace_antigravity_models(before)


# ── chat_runtime: no transport branches, HTTP, subprocess or log decorators ──
def _chat_runtime_source() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "chat_runtime").glob("*.py"))
    )


def test_chat_runtime_is_the_business_implementation_and_ai_providers_reexports():
    source = _chat_runtime_source()

    assert "import httpx" not in source
    assert "subprocess" not in source
    assert "@logged_ai_call" not in source
    assert not re.search(r"if\s+provider\s*==", source)
    assert 'if cfg["provider"] ==' not in source
    # Every compatibility surface still delegates through the Registry.
    assert "chat_by_provider" in source
    assert "_runtime_registry()" in source
    assert "provider_call(" in source

    shell = _source("ai_providers.py")
    assert "from chat_runtime import *" in shell
    assert "def " not in shell
    assert "class " not in shell


def test_process_and_environment_helpers_live_outside_chat_runtime():
    source = _chat_runtime_source()
    runtime = _source("ai_runtime.py")

    assert "npm" not in source
    assert "pipe:1" not in source
    assert "subprocess" in runtime
    assert "find_codex_script" in runtime


# ── delegates: the old entry points really call the Registry ────────────────
class _Bound:
    def __init__(self, events):
        self._events = events

    async def stream(self, request):
        for event in self._events:
            yield event


class _Catalog:
    def __init__(self, provider):
        self._provider = provider

    def get(self, key):
        return type("Info", (), {"provider": self._provider})()


class _Registry:
    def __init__(self, provider, events):
        self.catalog = _Catalog(provider)
        self._events = events

    def fallback_chain(self, capability, primary=None):
        return (primary,)

    def chat(self, model_key):
        return _Bound(self._events)

    def chat_by_provider(self, provider_id, *, model="", model_key=""):
        return _Bound(self._events)


def test_call_gemini_delegates_to_registry_and_maps_chunks():
    import ai_providers
    from chat_runtime import entrypoints
    from providers import TextChunk

    registry = _Registry("gemini", [TextChunk("hello")])
    with patch.object(entrypoints, "model_config", return_value={"provider": "gemini"}), \
            patch.object(entrypoints, "resolve_model_key", side_effect=lambda key: key), \
            patch.object(entrypoints, "is_model_deprecated", return_value=False), \
            patch.object(entrypoints, "_runtime_registry", return_value=registry):
        chunks = asyncio.run(_collect(ai_providers.call_gemini(
            [{"role": "user", "content": "hi"}], "unit"
        )))

    assert chunks == ["hello"]


def test_stream_ai_uses_the_registry_fallback_chain():
    import ai_providers
    from chat_runtime import entrypoints
    from providers import TextChunk

    registry = _Registry("custom_openai", [TextChunk("reply")])
    route = {"provider": "custom_openai", "model": "unit", "vision": True, "audio": False}
    with patch.object(entrypoints, "model_config", side_effect=lambda key: route), \
            patch.object(entrypoints, "model_catalog_entries", return_value={"unit": route}), \
            patch.object(entrypoints, "resolve_model_key", side_effect=lambda key: key), \
            patch.object(entrypoints, "is_model_deprecated", return_value=False), \
            patch.object(entrypoints, "_runtime_registry", return_value=registry):
        chunks = asyncio.run(_collect(ai_providers.stream_ai(
            [{"role": "user", "content": "hi"}], "unit",
            include_device_context=False,
        )))

    assert "".join(chunks) == "reply"


# ── usage bridge ────────────────────────────────────────────────────────────
def test_system_log_usage_sink_attaches_one_record_to_the_active_attempt():
    import system_logs
    from providers.usage import UsageRecord

    folder = tempfile.TemporaryDirectory()
    try:
        with patch.object(system_logs, "LOG_DB_PATH", Path(folder.name) / "logs.db"):
            async def run():
                async with system_logs.provider_call(
                    "gemini", model="unit", messages=[{"role": "user", "content": "hi"}]
                ):
                    system_logs.SystemLogUsageSink().record(
                        UsageRecord(
                            capability="chat",
                            provider="gemini",
                            model="unit",
                            started_at=0.0,
                            finished_at=0.1,
                            latency_ms=100.0,
                            prompt_tokens=3,
                            completion_tokens=4,
                            total_tokens=7,
                        )
                    )

            asyncio.run(run())
            entry, = system_logs.list_logs()
    finally:
        folder.cleanup()

    assert entry["provider"] == "gemini"
    assert entry["model"] == "unit"
    assert entry["usage"]["total_tokens"] == 7


def test_runtime_registry_injects_the_system_log_sink():
    import ai_providers
    import system_logs

    registry = ai_providers._runtime_registry()
    assert isinstance(registry._usage_sink, system_logs.SystemLogUsageSink)


# ── import safety / boundary audit ──────────────────────────────────────────
def test_providers_import_is_side_effect_free():
    import subprocess
    import sys

    code = (
        "import sys;"
        f"sys.path.insert(0, r'{ROOT}');"
        "import providers;"
        "assert 'config' not in sys.modules;"
        "assert 'ai_providers' not in sys.modules;"
        "print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr


def test_runtime_catalog_entries_override_the_builtin_gemini_mirror():
    from providers.catalog import ModelCatalog

    catalog = ModelCatalog(
        {"官neon": {"provider": "custom_openai", "model": "operator-model"}}
    )
    assert catalog.get("官neon").provider == "custom_openai"
    assert catalog.get("官neon").model == "operator-model"


def test_image_adapters_do_not_import_config_at_import_time():
    """The injected integration gate replaced the adapters' ``config`` import."""
    import subprocess
    import sys

    code = (
        "import sys;"
        f"sys.path.insert(0, r'{ROOT}');"
        "import providers;"
        "import providers.image.codex;"
        "import providers.image.flowai;"
        "assert 'config' not in sys.modules, 'image adapters imported config';"
        "print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_external_call_primitives_are_confined_to_providers():
    """Business modules keep names/URL parsing, but no direct external calls.

    URL validation-only usages (``httpx.URL`` / ``httpx.InvalidURL``) are
    acceptable: they never open a connection.
    """
    forbidden_calls = (
        "httpx.AsyncClient(",
        "create_subprocess_exec(",
        "create_subprocess_shell(",
        "subprocess.run(",
        "subprocess.check_output(",
        "websockets.connect(",
    )
    business = {
        "tts.py": _source("tts.py"),
        "asr.py": _source("asr.py"),
        "image_gen.py": _source("image_gen.py"),
        "web_search.py": _source("web_search.py"),
        # The Flow AI and ElevenLabs business modules are now thin shims too.
        "flowai_image_gen.py": _source("flowai_image_gen.py"),
        "elevenlabs_tts.py": _source("elevenlabs_tts.py"),
        # The settings route performs no capability HTTP call (voice catalogs
        # go through the TTS adapters); it keeps URL validation only.
        "routes/settings.py": _source("routes/settings.py"),
    }
    for name, source in business.items():
        for marker in forbidden_calls:
            assert marker not in source, f"{name} still calls {marker}"

    # Embedding owns the shared client for connection reuse, but no request
    # is issued here; the adapter inside providers performs the call.
    memory_source = _source("memory.py")
    assert "subprocess" not in memory_source
    assert "websockets" not in memory_source
    assert ".post(" not in memory_source
    assert ".stream(" not in memory_source

    # chat_runtime delegates every external call to providers.
    ai_source = _chat_runtime_source()
    for marker in forbidden_calls:
        assert marker not in ai_source, f"chat_runtime still calls {marker}"

    # providers owns the actual httpx client and subprocess transports.
    http_source = _source("providers/http.py")
    assert "httpx.AsyncClient(**kwargs)" in http_source


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
