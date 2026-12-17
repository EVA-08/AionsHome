"""Legacy chat entry points, composed over the Provider Registry.

These functions keep the historical names, signatures and chunk semantics.
Large helpers live in the sibling modules; this module only orchestrates.
"""

from __future__ import annotations

import time

from config import (
    get_key,  # noqa: F401  (compatibility surface for callers/tests)
    get_sentinel_config,  # noqa: F401
    is_model_deprecated,
    model_catalog_entries,  # noqa: F401
    model_config,
    resolve_model_key,
)
from providers import (
    CancelledError as ProviderCancelledError,
    ProviderError as RegistryProviderError,
    build_registry,  # noqa: F401
    stream_fallback,
)
from system_logs import provider_call, record_sent_messages

from .attachments import (
    _RelayAttachmentError,
    _build_custom_openai_request,
    _custom_openai_request,
    _gemini_chat_request,
    _gemini_log_messages,
    _openai_chat_request,
    build_multimodal_messages,  # noqa: F401
    filter_audio_attachments_for_model,
)
from .codex import (
    _acp_adapter_options,  # noqa: F401
    _build_codex_chat_command,  # noqa: F401
    _build_codex_chat_environment,  # noqa: F401
    _build_codex_sentinel_command,  # noqa: F401
    _cli_chat_request,
    _codex_adapter_options,  # noqa: F401
    _codex_cli_event_stream,  # noqa: F401
    _codex_sentinel_adapter_options,  # noqa: F401
    _split_codex_chat_messages,  # noqa: F401
    _antigravity_print_timeout,  # noqa: F401
    model_chat_idle_timeout,  # noqa: F401
)
from .device_context import with_current_device_context
from .raw_responses import (
    MODEL_RAW_RESPONSE_DIR,  # noqa: F401
    MODEL_RAW_RESPONSE_RETENTION_SECONDS,  # noqa: F401
    _cleanup_model_raw_responses,  # noqa: F401
    _save_model_raw_response,
)
from .registry import _runtime_registry
from .sentinel import _messages_have_images, _sentinel_describe_images
from .streaming import (
    CLI_STATUS_PREFIX,
    _filter_think_tags,
    _format_provider_error,
    _stream_provider_chunks,
)

# ── Gemini / Vertex compatibility delegates ───────
async def _stream_provider_compat(
    provider: str,
    model: str,
    messages: list,
    meta: dict,
    request,
    log_messages=None,
):
    """Stream one provider turn, yielding normalized compatibility chunks.

    Gemini/Vertex pass ``log_messages`` for the legacy sent-message log; the
    CLI adapters do not.  ``provider_call`` / ``record_sent_messages`` /
    ``_runtime_registry`` stay module-level so existing patches keep working.
    """
    async with provider_call(provider, model=model, messages=messages, meta=meta) as tracker:
        if log_messages is not None:
            await record_sent_messages(log_messages())
        events = _runtime_registry().chat_by_provider(provider, model=model).stream(request)
        async for chunk in _stream_provider_chunks(provider, events, meta):
            tracker.observe(chunk)
            yield chunk


async def call_gemini(
    messages: list, model: str, meta: dict | None = None, temperature: float | None = None,
    max_tokens: int | None = None, include_audio: bool = False, include_thoughts: bool = False,
    *, thinking_level: str | None = None,
):
    """Compatibility delegate: Gemini streaming through the Provider Registry."""
    if meta is None:
        meta = {}
    request = _gemini_chat_request(
        messages, model,
        max_tokens=max_tokens,
        include_audio=include_audio,
        include_thoughts=include_thoughts,
        thinking_level=thinking_level,
    )
    async for chunk in _stream_provider_compat(
        "gemini", model, messages, meta, request,
        log_messages=lambda: _gemini_log_messages(request),
    ):
        yield chunk


async def call_vertex(
    messages: list, model: str, meta: dict | None = None, temperature: float | None = None,
    max_tokens: int | None = None, include_audio: bool = False, include_thoughts: bool = False,
    *, thinking_level: str | None = None,
):
    """Compatibility delegate: Vertex streaming through the Provider Registry."""
    if meta is None:
        meta = {}
    request = _gemini_chat_request(
        messages, model,
        max_tokens=max_tokens,
        include_audio=include_audio,
        include_thoughts=include_thoughts,
        thinking_level=thinking_level,
    )
    async for chunk in _stream_provider_compat(
        "vertex", model, messages, meta, request,
        log_messages=lambda: _gemini_log_messages(request),
    ):
        yield chunk


# ── 自定义 OpenAI 兼容中转站 ─────────────────────────
async def call_custom_openai_completion(
    messages: list,
    cfg: dict,
    tools: list | None = None,
    meta: dict | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    request_timeout: float = 180,
) -> dict:
    """Non-streaming OpenAI-compatible completion for tool-calling loops.

    Shares URL construction, auth headers, error-body decoding and usage
    extraction with :func:`call_custom_openai`. Returns the first choice's
    ``{"content": ..., "tool_calls": ...}``.
    """
    url, model, _headers = _custom_openai_request(cfg)
    if not url or not model:
        raise RuntimeError("[自定义中转站错误] 缺少 API 地址或模型名称")

    request = _openai_chat_request(
        messages,
        cfg,
        max_tokens=max_tokens,
        request_timeout=request_timeout,
        tools=tools,
        model_key=str(cfg.get("_model_key") or ""),
        temperature=temperature,
    )
    provider = _runtime_registry().chat_by_provider("custom_openai", model=model)
    try:
        result = await provider.complete(request)
    except RegistryProviderError as error:
        if error.status_code:
            body = error.raw_body or error.detail or error.user_message
            if meta is not None:
                meta["provider_error"] = f"HTTP {error.status_code}: {body}"
            raise RuntimeError(f"AI 调用失败 [{error.status_code}]: {body[:500]}")
        if error.code in ("stream_error", "provider_error"):
            body = error.detail or error.user_message
            if meta is not None:
                meta["provider_error"] = body
            raise RuntimeError(f"AI 调用失败: {body[:500]}")
        if error.code == "invalid_json":
            body = error.detail or ""
            raise RuntimeError(f"AI 调用失败: 无法解析响应 {body[:500]}")
        raise RuntimeError(f"AI 调用失败: {error.user_message}")

    if meta is not None and result.usage is not None:
        meta["prompt_tokens"] = result.usage.prompt_tokens
        meta["completion_tokens"] = result.usage.completion_tokens
        meta["total_tokens"] = result.usage.total_tokens
        meta["raw"] = dict(result.usage.raw)
    message = result.raw.get("message") if result.raw else {}
    message = message if isinstance(message, dict) else {}
    return {
        "content": message.get("content"),
        "tool_calls": message.get("tool_calls"),
    }


async def call_custom_openai(
    messages: list, cfg: dict, meta: dict | None = None,
    temperature: float | None = None, max_tokens: int | None = None,
    request_timeout: float = 120,
):
    """Compatibility delegate: relay streaming through the Provider Registry."""
    if meta is None:
        meta = {}
    _url, model, _headers = _custom_openai_request(cfg)
    async with provider_call("custom_openai", model=model, messages=messages, meta=meta) as tracker:
        if not _url or not model:
            error = "[自定义中转站错误] 缺少 API 地址或模型名称"
            tracker.observe(error)
            yield error
            return
        try:
            request = await _build_custom_openai_request(
                messages,
                cfg,
                max_tokens=max_tokens,
                request_timeout=request_timeout,
                model_key=str(cfg.get("_model_key") or ""),
            )
        except _RelayAttachmentError as error:
            text = f"[自定义中转站错误] 附件处理失败：{error}"
            tracker.observe(text)
            yield text
            return
        events = _runtime_registry().chat_by_provider(
            "custom_openai", model=model, model_key=str(cfg.get("_model_key") or "")
        ).stream(request)
        async for chunk in _stream_provider_chunks("custom_openai", events, meta):
            tracker.observe(chunk)
            yield chunk


# ── Antigravity ACP / Codex CLI ───────────────────
async def call_antigravity_acp(messages, model, meta=None):
    """Compatibility delegate: ACP streaming through the Provider Registry."""
    if meta is None:
        meta = {}
    request = _cli_chat_request(messages, model, meta)
    async for chunk in _stream_provider_compat(
        "antigravity_acp", model, messages, meta, request
    ):
        yield chunk


async def call_codex_cli(messages: list, model: str, meta: dict | None = None,
                         temperature: float | None = None, max_tokens: int | None = None):
    """Compatibility delegate: Codex CLI streaming through the Provider Registry."""
    if meta is None:
        meta = {}
    request = _cli_chat_request(messages, model, meta)
    async for chunk in _stream_provider_compat(
        "codex_cli", model, messages, meta, request
    ):
        yield chunk


async def call_codex_sentinel(
    prompt: str,
    *,
    model: str = "gpt-6-luna",
    image_b64: str | None = None,
    mime_type: str = "image/jpeg",
    timeout: int = 60,
    use_chat_slot: bool = True,
) -> str:
    """Compatibility delegate: run one Luna sentinel turn via the Registry."""
    from memory import _sentinel_call

    scfg = {"provider": "codex", "model": model, "use_chat_slot": use_chat_slot}
    if image_b64:
        return await _sentinel_call(
            scfg,
            prompt,
            img_b64=image_b64,
            mime_type=mime_type,
            timeout=max(1, int(timeout)),
        )
    return await _sentinel_call(
        scfg, prompt, timeout=max(1, int(timeout))
    )


# ── 非流式调用（收集流式输出） ────────────────────
async def simple_ai_call(
    messages: list,
    model_key: str,
    temperature: float | None = None,
    *,
    trace_label: str = "simple_ai_call",
    include_device_context: bool = False,
    usage: dict | None = None,
) -> str:
    """收集 stream_ai 的全部 chunk并留存三天原始响应，返回过滤状态行后的正文。"""
    model_key = resolve_model_key(model_key)
    started_at = time.time()
    full_text = ""
    raw_chunks = []
    error = ""
    try:
        async for chunk in stream_ai(
            messages,
            model_key,
            meta=usage,
            temperature=temperature,
            include_device_context=include_device_context,
        ):
            raw_chunks.append(chunk)
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
        return full_text
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _save_model_raw_response(
            messages=messages,
            model_key=model_key,
            trace_label=trace_label,
            raw_response="".join(raw_chunks),
            filtered_response=full_text,
            error=error,
            started_at=started_at,
            finished_at=time.time(),
            usage=usage,
        )


# ── 统一调度 ──────────────────────────────────────
async def _build_gemini_request(messages, cfg, model_key, options):
    request = _gemini_chat_request(
        messages, cfg["model"],
        max_tokens=options["max_tokens"],
        include_audio=bool(cfg.get("audio", False)),
        include_thoughts=options["include_thoughts"],
        thinking_level=cfg.get("thinking_level"),
        cancel_event=options["cancel_event"],
    )
    await record_sent_messages(_gemini_log_messages(request))
    return request


async def _build_relay_request(messages, cfg, model_key, options):
    return await _build_custom_openai_request(
        messages, cfg,
        max_tokens=options["max_tokens"],
        request_timeout=options["request_timeout"],
        cancel_event=options["cancel_event"],
        model_key=model_key,
    )


async def _build_cli_request(messages, cfg, model_key, options):
    return _cli_chat_request(
        messages,
        cfg.get("model") or "",
        options["meta"],
        audio_supported=bool(cfg.get("audio", False)),
    )


# Provider id -> neutral request builder name. Choosing the request shape is
# business glue; transport dispatch itself lives entirely in the Registry.
# Names (not function objects) keep the module-level seam patchable in tests.
_CHAT_REQUEST_BUILDERS = {
    "gemini": "_build_gemini_request",
    "vertex": "_build_gemini_request",
    "custom_openai": "_build_relay_request",
    "antigravity_acp": "_build_cli_request",
    "codex_cli": "_build_cli_request",
}


def _request_builder(provider_id: str):
    name = _CHAT_REQUEST_BUILDERS.get(provider_id)
    return globals().get(name) if name else None


def _attempt_config(name: str) -> dict:
    cfg = model_config(name)
    if cfg is not None:
        return cfg
    return {"provider": name, "model": ""}


def _chunk_is_visible(chunk) -> bool:
    return (
        isinstance(chunk, str)
        and bool(chunk)
        and not chunk.startswith(CLI_STATUS_PREFIX)
    )


async def _stream_ai_chunks(messages: list, model_key: str, meta: dict | None = None, temperature: float | None = None, max_tokens: int | None = None, cancel_event=None, *, include_device_context: bool = True, request_timeout: float = 120, include_thoughts: bool = False):
    """Stream a chat attempt through the Provider Registry.

    Business normalization, the vision sentinel fallback, the legacy
    think-tag/``StreamActivity``/CLI-status surface, and explicit
    ``models.fallbacks.chat`` behavior all stay here; every external call is
    made by an adapter inside ``providers``.
    """
    # Older callers may still supply temperature; all routes use model defaults.
    temperature = None
    if meta is None:
        meta = {}
    if include_device_context:
        messages = with_current_device_context(messages)
    model_key = resolve_model_key(model_key)
    normalized = []
    for m in messages:
        nm = dict(m)
        if nm["role"] in ("cam_user", "cam_trigger"):
            nm["role"] = "user"
        elif nm["role"] == "cam_log":
            nm["role"] = "assistant"
        normalized.append(nm)
    cfg = model_config(model_key)
    if not cfg:
        yield f"[错误] 未知模型: {model_key}"
        return
    if is_model_deprecated(model_key):
        yield f"[错误] 模型线路已停用: {model_key}"
        return

    normalized = filter_audio_attachments_for_model(
        normalized,
        include_audio=bool(cfg.get("audio", False)),
    )

    # 非视觉模型 + 消息含图片 → 哨兵代看
    if not cfg.get("vision", True) and _messages_have_images(normalized):
        yield f"{CLI_STATUS_PREFIX}哨兵模型正在识别图片内容..."
        normalized = await _sentinel_describe_images(normalized)
        yield f"{CLI_STATUS_PREFIX}图片处理完成，正在等待模型回复..."

    options = {
        "max_tokens": max_tokens,
        "request_timeout": request_timeout,
        "cancel_event": cancel_event,
        "include_thoughts": include_thoughts,
        "meta": meta,
    }
    registry = _runtime_registry()
    chain = registry.fallback_chain("chat", primary=model_key)

    def _attempt(name: str):
        attempt_cfg = _attempt_config(name)
        provider_id = str(attempt_cfg.get("provider") or name)
        return provider_id, attempt_cfg, _request_builder(provider_id)

    def _factory(name: str):
        provider_id, attempt_cfg, builder = _attempt(name)

        async def _stream():
            if builder is None:
                # Keep the legacy visible text; a missing builder is terminal.
                yield f"[错误] 未知 provider: {provider_id}"
                return
            async with provider_call(
                provider_id,
                model=attempt_cfg.get("model") or name,
                messages=normalized,
                meta=meta,
            ) as tracker:
                request = await builder(normalized, attempt_cfg, name, options)
                if registry.catalog.get(name) is not None:
                    bound = registry.chat(name)
                else:
                    bound = registry.chat_by_provider(
                        provider_id,
                        model=attempt_cfg.get("model") or "",
                        model_key=name,
                    )
                async for chunk in _stream_provider_chunks(
                    provider_id, bound.stream(request), meta, legacy_errors=False
                ):
                    tracker.observe(chunk)
                    yield chunk

        return _stream()

    def _label(name: str) -> str:
        provider_id, _cfg, _builder = _attempt(name)
        return provider_id

    try:
        async for chunk in stream_fallback(
            chain, _factory, is_visible=_chunk_is_visible, label=_label
        ):
            yield chunk
    except ProviderCancelledError:
        return
    except RegistryProviderError as error:
        provider_id = str(getattr(error, "provider", "") or "")
        formatted = _format_provider_error(provider_id, error, meta)
        if formatted is not None:
            yield formatted


async def stream_ai(
    messages: list,
    model_key: str,
    meta: dict | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    cancel_event=None,
    *,
    include_device_context: bool = True,
    request_timeout: float = 120,
    include_thoughts: bool = False,
):
    """Legacy entry point: normalized chat plus think-tag/activity filtering."""
    async for chunk in _filter_think_tags(
        _stream_ai_chunks(
            messages,
            model_key,
            meta,
            temperature,
            max_tokens,
            cancel_event,
            include_device_context=include_device_context,
            request_timeout=request_timeout,
            include_thoughts=include_thoughts,
        ),
        meta,
        cancel_event,
    ):
        yield chunk
