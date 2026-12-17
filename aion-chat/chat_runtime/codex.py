"""Codex/Antigravity business assembly.

Process discovery, environment construction and command primitives remain in
:mod:`ai_runtime`; this module only composes them for the chat adapters.  The
legacy ``_CODEX_SCRIPT`` compatibility value resolves lazily so importing the
business package never runs package-manager or filesystem discovery.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path

import ai_runtime
import antigravity_acp
import antigravity_cli
from codex_app_server import stream_codex_app_server
from config import (
    SETTINGS,
    antigravity_model_supports_audio,
    codex_model_supports_audio,
    model_config,
    resolve_model_key,
)
from providers import ChatMessage, ChatRequest
from providers.chat.cli_common import (
    build_cli_prompt as _build_cli_prompt_impl,
    collect_cli_media_paths as _collect_cli_media_paths_impl,
    split_leading_system_messages as _split_leading_system_messages_impl,
    strip_replacement_chars as _strip_replacement_chars_impl,
)
from system_logs import record_cli_prompt

from .attachments import _resolve_attachment_path

_ANTIGRAVITY_DEFAULT_PRINT_TIMEOUT = "10m"
# Let agy's own 10m deadline (+30s transport cleanup) report first. Its
# upstream can stay idle for 5m before retrying; a 5m app cutoff races it.
_ANTIGRAVITY_CHAT_IDLE_TIMEOUT = 660.0
_ANTIGRAVITY_PRINT_TIMEOUT_RE = re.compile(r"\d+(?:ms|s|m|h)?")


def _antigravity_print_timeout(meta: dict | None) -> str:
    if not isinstance(meta, dict):
        return _ANTIGRAVITY_DEFAULT_PRINT_TIMEOUT
    value = str(meta.get("antigravity_print_timeout") or "").strip()
    if value and _ANTIGRAVITY_PRINT_TIMEOUT_RE.fullmatch(value):
        return value
    return _ANTIGRAVITY_DEFAULT_PRINT_TIMEOUT


def model_chat_idle_timeout(model_key: str) -> float | None:
    """Override only AGY's chat idle deadline; keep the shared total limit."""
    if not model_key:
        return None
    cfg = model_config(resolve_model_key(model_key)) or {}
    return _ANTIGRAVITY_CHAT_IDLE_TIMEOUT if cfg.get('provider') == 'antigravity_acp' else None


# ── Codex CLI discovery (lazy) ────────────────────────────────
def _find_codex_script() -> str | None:
    """Compatibility alias; discovery lives in :mod:`ai_runtime`.

    ``find_codex_script`` treats its argument as the directory whose *parent*
    holds ``Connor-Codex``.  Pass ``aion-chat`` so the project-local install is
    ``<repo>/Connor-Codex`` -- the same root the Flow AI adapter resolves.
    """
    return ai_runtime.find_codex_script(Path(__file__).resolve().parents[1])


class _LazyCodexScript:
    """Path-like value for ``_CODEX_SCRIPT`` resolved on first use.

    The former business module historically ran Codex discovery at import.
    The compatibility value must keep working for direct readers (including
    ``providers/image`` until #110 lands) without paying that cost at import.
    """

    __slots__ = ("_resolved", "_value")

    def __init__(self) -> None:
        self._resolved = False
        self._value: str | None = None

    def _resolve(self) -> str | None:
        if not self._resolved:
            self._value = _find_codex_script()
            self._resolved = True
        return self._value

    def __bool__(self) -> bool:
        return bool(self._resolve())

    def __str__(self) -> str:
        return self._resolve() or ""

    def __repr__(self) -> str:
        return repr(self._resolve())

    def __fspath__(self) -> str:
        return self._resolve() or ""

    def __eq__(self, other) -> bool:
        return self._resolve() == other

    def __hash__(self) -> int:
        return hash(self._resolve())

    def __format__(self, spec: str) -> str:
        return format(self._resolve() or "", spec)


_CODEX_SCRIPT = _LazyCodexScript()
_CODEX_WORKSPACE: str = str(Path(__file__).resolve().parents[2])
_CODEX_HOME: str = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
_CODEX_CHAT_HOME: str = str(
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    / "AionsHome"
    / "codex-chat"
)
_CODEX_COMPANION_INSTRUCTIONS_FILE = (
    Path(__file__).resolve().parents[1] / "prompts" / "codex_companion_base.md"
).resolve()
_CODEX_CHAT_DEVELOPER_INSTRUCTIONS = ai_runtime.CODE_CHAT_DEVELOPER_INSTRUCTIONS
_CODEX_SENTINEL_INSTRUCTIONS = ai_runtime.SENTINEL_INSTRUCTIONS


def _split_codex_chat_messages(messages: list) -> tuple[str, list]:
    """Lift leading system messages into Codex developerInstructions."""
    return _split_leading_system_messages_impl(
        messages, _CODEX_CHAT_DEVELOPER_INSTRUCTIONS
    )


def _build_codex_chat_environment(base_env: dict | None = None) -> dict:
    """Compatibility wrapper; environment construction lives in :mod:`ai_runtime`."""
    return ai_runtime.build_codex_chat_environment(
        codex_script=_CODEX_SCRIPT,
        codex_home=_CODEX_HOME,
        chat_home=_CODEX_CHAT_HOME,
        workspace=_CODEX_WORKSPACE,
        base_env=base_env,
    )


def _build_codex_chat_command(
    node: str,
    script: str,
    workspace: str,
    model: str,
    image_paths=None,
) -> list[str]:
    return ai_runtime.build_codex_chat_command(
        node, script, workspace, model, image_paths=image_paths,
        chat_home=_CODEX_CHAT_HOME,
        companion_instructions_file=_CODEX_COMPANION_INSTRUCTIONS_FILE,
    )


def _build_codex_sentinel_command(node: str, script: str) -> list[str]:
    """Build a small, tool-free Codex profile for latency-sensitive patrols."""
    return ai_runtime.build_codex_sentinel_command(node, script)


# ── CLI prompt shaping ────────────────────────────────────────
def _strip_replacement_chars(text: str) -> str:
    """Compatibility alias; prompt shaping lives in ``providers.chat.cli_common``."""
    return _strip_replacement_chars_impl(text)


def _build_cli_prompt(
    messages: list,
    *,
    include_image_refs: bool = True,
    include_audio_refs: bool = True,
) -> str:
    """Compatibility wrapper around the shared CLI prompt builder.

    Attachment resolution stays in this business module (and remains patched by
    existing tests); the provider-layer helper only receives resolved paths.
    """
    return _build_cli_prompt_impl(
        messages,
        resolve_attachment=_resolve_attachment_path,
        include_image_refs=include_image_refs,
        include_audio_refs=include_audio_refs,
    )


def _collect_cli_image_paths(messages: list) -> tuple[str, ...]:
    """收集用户消息中的本地图片，供支持原生图片参数的 CLI 使用。"""
    return _collect_cli_media_paths(messages, "image/")


def _collect_cli_media_paths(messages: list, mime_prefix: str) -> tuple[str, ...]:
    """Collect unique local user attachments, including structured voice messages."""
    return _collect_cli_media_paths_impl(
        messages, mime_prefix, resolve_attachment=_resolve_attachment_path
    )


# ── CLI Chat adapters (Codex / Antigravity ACP) ───
def _cli_chat_request(messages, model, meta=None, *, audio_supported=False):
    """Bridge legacy business messages into the provider-neutral request."""
    chat_messages = tuple(
        ChatMessage(
            role="user" if message.get("role") == "user" else "assistant",
            content=message.get("content") or "",
        )
        for message in messages
    )
    metadata = {"cli_messages": messages}
    if isinstance(meta, dict):
        metadata.update(meta)
    if audio_supported:
        metadata["cli_audio_supported"] = True
    return ChatRequest(model=model, messages=chat_messages, metadata=metadata)


def _codex_cli_event_stream(request):
    """Compatibility seam; the App Server bridge lives in :mod:`ai_runtime`."""
    return ai_runtime.codex_cli_event_stream(
        request, stream_app_server=stream_codex_app_server
    )


def _sentinel_prompt(messages) -> str:
    """The sentinel prompt is passed through verbatim (no [User] wrapper)."""
    items = list(messages)
    return str(items[0].get("content") or "") if items else ""


def _codex_sentinel_adapter_options():
    """Options for the tool-free, background-friendly Luna sentinel adapter."""
    return {
        "script_provider": lambda: _CODEX_SCRIPT,
        "command_builder": lambda node, script, workspace, model, image_paths: (
            _build_codex_sentinel_command(node, script)
        ),
        "environment_builder": lambda: _build_codex_chat_environment(),
        "prompt_builder": _sentinel_prompt,
        "developer_splitter": lambda messages: ("", list(messages)),
        "record_prompt": lambda prompt, images=(), **_kwargs: record_cli_prompt(
            prompt, developer=_CODEX_SENTINEL_INSTRUCTIONS, images=images,
        ),
        "reasoning_summary_provider": lambda: "none",
        "semaphore_factory": _codex_semaphore,
        "temp_workspace": True,
    }


def _codex_adapter_options():
    return {
        "script_provider": lambda: _CODEX_SCRIPT,
        "instructions_file_provider": lambda: _CODEX_COMPANION_INSTRUCTIONS_FILE,
        "workspace_provider": lambda: _CODEX_WORKSPACE,
        "node_provider": lambda: shutil.which("node") or "node",
        "command_builder": lambda node, script, workspace, model, image_paths: _build_codex_chat_command(
            node, script, workspace, model, image_paths=image_paths,
        ),
        "environment_builder": lambda: _build_codex_chat_environment(),
        "prompt_builder": lambda messages: _build_cli_prompt(
            messages, include_image_refs=False, include_audio_refs=False,
        ),
        "developer_splitter": lambda messages: _split_codex_chat_messages(messages),
        "image_paths_collector": lambda messages: _collect_cli_image_paths(messages),
        "audio_paths_collector": lambda messages: _collect_cli_media_paths(messages, "audio/"),
        "audio_supported": codex_model_supports_audio,
        "record_prompt": lambda *args, **kwargs: record_cli_prompt(*args, **kwargs),
        "reasoning_summary_provider": lambda: _codex_reasoning_summary(),
        "semaphore_factory": _codex_semaphore,
    }


def _acp_preflight():
    if not antigravity_cli.find_binary():
        raise antigravity_cli.AntigravityError("未找到 agy CLI")
    antigravity_cli.require_chat_permissions()


def _acp_adapter_options():
    return {
        "preflight": _acp_preflight,
        "persona_splitter": lambda messages: antigravity_cli.extract_persona_identity_core(messages),
        "image_paths_collector": lambda messages: _collect_cli_image_paths(messages),
        "audio_paths_collector": lambda messages: _collect_cli_media_paths(messages, "audio/"),
        "prompt_builder": lambda messages, **kwargs: _build_cli_prompt(messages, **kwargs),
        "audio_supported": antigravity_model_supports_audio,
        "timeout_provider": lambda meta: antigravity_cli._timeout_seconds(_antigravity_print_timeout(meta)),
    }


# ── Codex usage meta / concurrency ────────────────────────────
_CODEX_REASONING_SUMMARIES = {"auto", "concise", "detailed", "none"}
_CODEX_SEMAPHORE_LOOP = None
_CODEX_SEMAPHORE_LIMIT = 0
_CODEX_SEMAPHORE: asyncio.Semaphore | None = None


def _codex_reasoning_summary(settings: dict | None = None) -> str:
    value = str((settings if settings is not None else SETTINGS).get(
        "codex_reasoning_summary", "auto"
    ) or "auto").strip().lower()
    return value if value in _CODEX_REASONING_SUMMARIES else "auto"


def _codex_max_concurrency(settings: dict | None = None) -> int:
    raw = (settings if settings is not None else SETTINGS).get(
        "codex_max_concurrent_requests", 2
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 2
    return min(8, max(1, value))


def _codex_semaphore() -> asyncio.Semaphore:
    global _CODEX_SEMAPHORE_LOOP, _CODEX_SEMAPHORE_LIMIT, _CODEX_SEMAPHORE
    loop = asyncio.get_running_loop()
    limit = _codex_max_concurrency()
    if (
        _CODEX_SEMAPHORE is None
        or _CODEX_SEMAPHORE_LOOP is not loop
        or _CODEX_SEMAPHORE_LIMIT != limit
    ):
        _CODEX_SEMAPHORE_LOOP = loop
        _CODEX_SEMAPHORE_LIMIT = limit
        _CODEX_SEMAPHORE = asyncio.Semaphore(limit)
    return _CODEX_SEMAPHORE


def _normalize_codex_app_server_usage(usage: dict | None) -> dict:
    usage = usage or {}
    return {
        "input_tokens": usage.get("inputTokens", usage.get("input_tokens", 0)),
        "cached_input_tokens": usage.get(
            "cachedInputTokens", usage.get("cached_input_tokens", 0)
        ),
        "output_tokens": usage.get("outputTokens", usage.get("output_tokens", 0)),
        "reasoning_output_tokens": usage.get(
            "reasoningOutputTokens", usage.get("reasoning_output_tokens", 0)
        ),
        "total_tokens": usage.get("totalTokens", usage.get("total_tokens", 0)),
    }


def _usage_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _apply_codex_usage_meta(meta: dict | None, usage: dict | None) -> None:
    if meta is None or not usage:
        return

    input_tokens = _usage_int(usage.get("input_tokens"))
    output_tokens = _usage_int(usage.get("output_tokens"))
    total_tokens = _usage_int(usage.get("total_tokens")) or input_tokens + output_tokens
    cached_tokens = _usage_int(usage.get("cached_input_tokens"))
    reasoning_tokens = _usage_int(usage.get("reasoning_output_tokens"))

    meta["prompt_tokens"] = input_tokens
    meta["completion_tokens"] = output_tokens
    meta["total_tokens"] = total_tokens

    raw = dict(usage)
    raw.setdefault("prompt_tokens", input_tokens)
    raw.setdefault("completion_tokens", output_tokens)
    raw.setdefault("total_tokens", total_tokens)

    if cached_tokens:
        prompt_details = dict(raw.get("prompt_tokens_details") or {})
        prompt_details.setdefault("cached_tokens", cached_tokens)
        raw["prompt_tokens_details"] = prompt_details

    if reasoning_tokens:
        completion_details = dict(raw.get("completion_tokens_details") or {})
        completion_details.setdefault("reasoning_tokens", reasoning_tokens)
        raw["completion_tokens_details"] = completion_details

    meta["raw"] = raw
