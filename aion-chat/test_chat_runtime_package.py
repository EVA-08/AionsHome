"""P6-T1: the business chat runtime and the deleted legacy module.

These tests pin the new import surface (``chat_runtime``), prove the legacy
module is gone, and lock the behavior seams that must not drift now that the
implementation lives outside the former business module.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent

#: The P6-T7 deleted business module.  Assembled from pieces so a grep for
#: direct imports of the dead name stays clean.
LEGACY_BUSINESS_MODULE = "ai_" + "providers"

#: Names every consumer or acceptance test may import from ``chat_runtime``.
REQUIRED_NAMES = (
    # entry points and constants
    "stream_ai",
    "simple_ai_call",
    "CLI_STATUS_PREFIX",
    "call_gemini",
    "call_vertex",
    "call_custom_openai",
    "call_custom_openai_completion",
    "call_antigravity_acp",
    "call_codex_cli",
    "call_codex_sentinel",
    "model_chat_idle_timeout",
    # request / attachment normalization
    "build_multimodal_messages",
    "build_gemini_contents",
    "filter_audio_attachments_for_model",
    "prepare_image_context_attachment",
    "ChatRequest",
    "ChatMessage",
    "ChatPart",
    "_attachment_file_ref",
    "_resolve_attachment_path",
    "_openai_input_audio",
    # streaming / think tags / status / errors
    "ThinkTagReasoningFilter",
    "extract_think_tag_reasoning",
    "_filter_think_tags",
    "_stream_ai_chunks",
    "_stream_provider_chunks",
    "_format_gemini_error",
    "_format_vertex_error",
    "_format_custom_openai_error",
    "_map_chat_events",
    "StreamActivity",
    "TextChunk",
    # Codex business assembly
    "_CODEX_SCRIPT",
    "_CODEX_HOME",
    "_CODEX_CHAT_HOME",
    "_CODEX_WORKSPACE",
    "_CODEX_COMPANION_INSTRUCTIONS_FILE",
    "_CODEX_CHAT_DEVELOPER_INSTRUCTIONS",
    "_CODEX_SENTINEL_INSTRUCTIONS",
    "_find_codex_script",
    "_build_codex_chat_command",
    "_build_codex_sentinel_command",
    "_build_codex_chat_environment",
    "_codex_adapter_options",
    "_codex_sentinel_adapter_options",
    "_acp_adapter_options",
    "_codex_reasoning_summary",
    "_codex_max_concurrency",
    "_codex_semaphore",
    "_apply_codex_usage_meta",
    "_build_cli_prompt",
    "_collect_cli_image_paths",
    "_collect_cli_media_paths",
    "_split_codex_chat_messages",
    "_cli_chat_request",
    # device context / sentinel
    "with_current_device_context",
    "_messages_have_images",
    "_sentinel_describe_images",
    "_sentinel_prompt",
    # raw response retention
    "MODEL_RAW_RESPONSE_DIR",
    "MODEL_RAW_RESPONSE_RETENTION_SECONDS",
    "_cleanup_model_raw_responses",
    "_save_model_raw_response",
    # runtime registry
    "_runtime_registry",
    "_request_builder",
    "_build_relay_request",
    # modules that legacy tests patch through the compatibility name
    "antigravity_acp",
    "antigravity_cli",
)


def test_chat_runtime_exposes_the_compatibility_surface():
    import chat_runtime

    missing = [name for name in REQUIRED_NAMES if not hasattr(chat_runtime, name)]
    assert not missing, f"chat_runtime is missing {missing}"


def test_codex_paths_keep_the_legacy_repo_root_workspace():
    """Discovery lives in ``aion-chat``; the Codex workspace is still the repo root."""
    import chat_runtime

    assert Path(chat_runtime._CODEX_WORKSPACE) == ROOT.parent
    assert (
        Path(chat_runtime._CODEX_COMPANION_INSTRUCTIONS_FILE)
        == ROOT / "prompts" / "codex_companion_base.md"
    )
    with patch("ai_runtime.find_codex_script", return_value="/fixture/codex.js") as find:
        assert chat_runtime._find_codex_script() == "/fixture/codex.js"
        # ``find_codex_script`` looks at the directory whose *parent* holds
        # ``Connor-Codex``: that is ``aion-chat``, so the repo-local install is
        # ``<repo>/Connor-Codex`` (the same root Flow AI resolves).
        find.assert_called_once_with(ROOT)


def test_codex_discovery_finds_the_project_local_install_from_both_entry_points(
    tmp_path, monkeypatch
):
    """``chat_runtime`` and ``providers.codex_paths`` share ``<repo>/Connor-Codex``."""
    from chat_runtime import codex as chat_codex
    from providers import codex_paths

    repo = tmp_path / "AionsHome"
    aion_chat = repo / "aion-chat"
    (aion_chat / "chat_runtime").mkdir(parents=True)
    script = repo / "Connor-Codex" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    script.parent.mkdir(parents=True)
    script.write_text("// fake codex", encoding="utf-8")

    # Point both discovery implementations at the fake checkout without
    # requiring a real install.
    monkeypatch.setattr(
        chat_codex, "__file__", str(aion_chat / "chat_runtime" / "codex.py")
    )
    monkeypatch.setattr(codex_paths, "_PACKAGE_DIR", aion_chat)

    assert Path(chat_codex._find_codex_script()).resolve() == script.resolve()
    assert Path(codex_paths.codex_paths()[1]).resolve() == script.resolve()


def test_lifespan_warms_the_lazy_codex_script_off_the_event_loop():
    """Startup warms ``_CODEX_SCRIPT`` in a thread; import remains side-effect free."""
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    cleanup = "await asyncio.to_thread(cleanup_model_raw_responses)"
    warm_import = "from chat_runtime import _CODEX_SCRIPT"
    warm_resolve = "await asyncio.to_thread(lambda: bool(_CODEX_SCRIPT))"

    assert cleanup in source
    assert warm_import in source
    assert warm_resolve in source
    assert source.index(cleanup) < source.index(warm_import) < source.index(warm_resolve)


def test_lazy_codex_script_resolves_once_and_caches(monkeypatch):
    from chat_runtime import codex

    calls = []

    def fake_find():
        calls.append(True)
        return "/fixture/codex.js"

    monkeypatch.setattr(codex, "_find_codex_script", fake_find)
    value = codex._LazyCodexScript()

    assert bool(value) is True
    assert bool(value) is True
    assert str(value) == "/fixture/codex.js"
    assert calls == [True]


def test_legacy_business_module_is_deleted():
    assert not (ROOT / f"{LEGACY_BUSINESS_MODULE}.py").exists()

    code = f"""
import importlib.util, sys
sys.path.insert(0, r'{ROOT}')
assert importlib.util.find_spec({LEGACY_BUSINESS_MODULE!r}) is None
print('ok')
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_importing_chat_runtime_runs_no_startup_work():
    """No npm/Codex discovery, no raw-response cleanup, no config snapshot."""
    code = f"""
import os, sys, time
from pathlib import Path
root = Path(r'{ROOT}')
sys.path.insert(0, str(root))
data = Path(os.environ['AIONSHOME_DATA_DIR'])
raw = data / 'model_raw_responses'
raw.mkdir(parents=True, exist_ok=True)
stale = raw / 'stale.json'
stale.write_text('{{}}', encoding='utf-8')
old = time.time() - 10 * 24 * 60 * 60
os.utime(stale, (old, old))

import config
calls = {{'snapshot': 0, 'find': 0, 'npm': 0}}
def snapshot(*args, **kwargs):
    calls['snapshot'] += 1
    raise AssertionError('config_snapshot called at import')
config.config_snapshot = snapshot

import ai_runtime
def find(*args, **kwargs):
    calls['find'] += 1
    raise AssertionError('Codex discovery called at import')
ai_runtime.find_codex_script = find

import subprocess
def check_output(*args, **kwargs):
    calls['npm'] += 1
    raise AssertionError('npm discovery called at import')
subprocess.check_output = check_output

import chat_runtime
assert calls == {{'snapshot': 0, 'find': 0, 'npm': 0}}, calls
assert stale.exists(), 'importing the package cleaned raw responses'
assert chat_runtime.registry._RUNTIME_REGISTRY is None, 'registry was built at import'
assert chat_runtime.codex._CODEX_SCRIPT._resolved is False, 'Codex script resolved at import'
print('ok')
"""
    with tempfile.TemporaryDirectory() as data_dir:
        env = {**os.environ, "AIONSHOME_DATA_DIR": data_dir}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


# ── behavior parity at the compatibility seam ────────────────────────────────
def test_think_tag_and_cli_status_prefix_are_unchanged():
    from chat_runtime import (
        CLI_STATUS_PREFIX,
        ThinkTagReasoningFilter,
        extract_think_tag_reasoning,
    )

    assert CLI_STATUS_PREFIX == "\x00CLI_STATUS:"
    visible, reasoning = extract_think_tag_reasoning(
        "<think>\n内部计划\n</think>\n\n可见回复。", ""
    )
    assert visible == "可见回复。"
    assert reasoning == "内部计划"

    meta = {}
    filter_ = ThinkTagReasoningFilter(meta)
    assert "".join([
        filter_.feed("你好 <thi"),
        filter_.feed("nk>秘密</thi"),
        filter_.feed("nk> 再见"),
        filter_.flush(),
    ]) == "你好  再见"
    assert meta["reasoning_content"] == "秘密"


def test_device_context_insertion_and_acknowledgement_are_unchanged():
    import chat_runtime

    messages = [
        {"role": "user", "content": "[系统能力]"},
        {"role": "assistant", "content": "好的。"},
        {"role": "user", "content": "正文"},
    ]
    context = "【设备当前状态】\n电脑：刚刚有键鼠输入。"
    with patch("activity.get_device_context_for_prompt", return_value=context):
        prepared = chat_runtime.with_current_device_context(
            messages, insert_at=2, add_acknowledgement=True
        )
    assert prepared[2] == {"role": "user", "content": context}
    assert prepared[3] == {
        "role": "assistant",
        "content": "收到，我会结合当前设备状态判断。",
    }
    assert prepared[4] == messages[2]

    existing = [{"role": "user", "content": f"{context}\n\n正文"}]
    with patch("activity.get_device_context_for_prompt", return_value=context):
        assert chat_runtime.with_current_device_context(existing) == existing


def test_simple_ai_call_drops_status_lines_and_retains_the_raw_stream():
    import chat_runtime
    from chat_runtime import entrypoints

    saved = {}

    async def fake_stream(*_args, **_kwargs):
        yield f"{chat_runtime.CLI_STATUS_PREFIX}正在思考..."
        yield "正文"

    def fake_save(**kwargs):
        saved.update(kwargs)
        return Path("unused.json")

    with (
        patch.object(entrypoints, "stream_ai", fake_stream),
        patch.object(entrypoints, "_save_model_raw_response", fake_save),
    ):
        result = asyncio.run(
            chat_runtime.simple_ai_call(
                [{"role": "user", "content": "hi"}], "unit-model"
            )
        )

    assert result == "正文"
    assert saved["raw_response"].startswith(chat_runtime.CLI_STATUS_PREFIX)
    assert saved["filtered_response"] == "正文"


def test_raw_response_retention_keeps_three_days_and_the_legacy_fields(tmp_path):
    import chat_runtime

    now = time.time()
    old = tmp_path / "old.json"
    old.write_text("{}", encoding="utf-8")
    old_time = now - chat_runtime.MODEL_RAW_RESPONSE_RETENTION_SECONDS - 10
    os.utime(old, (old_time, old_time))
    fresh = tmp_path / "fresh.json"
    fresh.write_text("{}", encoding="utf-8")

    assert chat_runtime._cleanup_model_raw_responses(tmp_path, now) == 1
    assert not old.exists()
    assert fresh.exists()

    path = chat_runtime._save_model_raw_response(
        messages=[{"role": "user", "content": "hi"}],
        model_key="unit-model",
        trace_label="unit test / label",
        raw_response="raw",
        filtered_response="filtered",
        error="",
        started_at=now - 1,
        finished_at=now,
        usage={"total_tokens": 3},
        log_dir=tmp_path,
    )
    assert path is not None
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert set(payload) == {
        "started_at",
        "finished_at",
        "duration_seconds",
        "trace_label",
        "model_key",
        "provider",
        "request_messages",
        "raw_response",
        "filtered_response",
        "error",
        "usage",
    }
    assert payload["trace_label"] == "unit test / label"
    assert payload["usage"] == {"total_tokens": 3}


def test_sentinel_vision_description_parity(tmp_path):
    import chat_runtime

    image = tmp_path / "photo.png"
    image.write_bytes(b"not-a-real-image")
    messages = [
        {
            "role": "user",
            "content": "看看这张图",
            "attachments": [{"type": "image", "url": "/uploads/photo.png"}],
        }
    ]
    with (
        patch("chat_runtime.sentinel._resolve_attachment_path", return_value=image),
        patch("memory._call_sentinel_vision", AsyncMock(return_value="一只猫")),
        patch("chat_runtime.sentinel.get_sentinel_config", return_value={"provider": "codex"}),
        patch("chat_runtime.sentinel.get_key", return_value="free-key"),
    ):
        prepared = asyncio.run(chat_runtime._sentinel_describe_images(messages))

    assert prepared[0]["content"] == "[图片内容：一只猫]\n看看这张图"
    assert prepared[0]["attachments"] == []
    assert messages[0]["attachments"], "the caller's message must not be mutated"


def test_registry_is_lazy_and_caches_by_config_generation():
    from chat_runtime import registry

    builds = []
    snapshots = iter([{"generation": 1}, {"generation": 1}, {"generation": 2}])

    def fake_build(snapshot, secret_accessor, **kwargs):
        builds.append((snapshot, secret_accessor, kwargs))
        return object()

    with (
        patch.object(registry, "_RUNTIME_REGISTRY", None),
        patch.object(registry, "_RUNTIME_REGISTRY_GENERATION", None),
        patch.object(registry, "config_snapshot", side_effect=lambda: next(snapshots)),
        patch.object(registry, "model_catalog_entries", return_value={"unit": {}}),
        patch.object(registry, "get_secret", return_value="secret"),
        patch.object(registry, "build_registry", side_effect=fake_build),
    ):
        first = registry._runtime_registry()
        second = registry._runtime_registry()
        third = registry._runtime_registry()

    assert first is second
    assert third is not first
    assert len(builds) == 2
    snapshot, _secret, kwargs = builds[0]
    assert snapshot == {"generation": 1}
    assert kwargs["models"] == {"unit": {}}
    assert kwargs["generation"]
    assert kwargs["usage_sink"] is not None
    assert set(kwargs["transports"]) >= {"on_stream", "cli", "codex", "acp"}
