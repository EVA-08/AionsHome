"""Provider-event mapping and the legacy stream/think-tag surface.

Every provider speaks the same ChatChunk contract; this module describes the
small visible differences (thinking status, CLI usage shape, error text) so the
business entry points stay behavior-identical without a transport branch.
"""

from __future__ import annotations

import re

from providers import (
    ActivityChunk,
    CancelledError as ProviderCancelledError,
    ProviderError as RegistryProviderError,
    ReasoningChunk,
    StatusChunk,
    TextChunk,
    ToolCallChunk,
    UsageChunk,
)
from stream_safety import StreamActivity

from .codex import _apply_codex_usage_meta

# CLI 状态前缀：yield 此前缀的 chunk 会被 _bg_generate 拦截为状态事件，不送入 TTS 和正文
CLI_STATUS_PREFIX = "\x00CLI_STATUS:"
THINK_TAG_OPEN = "<think>"
THINK_TAG_CLOSE = "</think>"
_THINK_TAG_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)


def _tag_prefix_suffix_len(text: str, tag: str) -> int:
    max_len = min(len(text), len(tag) - 1)
    for size in range(max_len, 0, -1):
        if tag.startswith(text[-size:]):
            return size
    return 0


def extract_think_tag_reasoning(text: str, existing_reasoning: str = "") -> tuple[str, str]:
    """Move standard <think>...</think> blocks from visible text into reasoning."""
    original = text or ""
    existing = (existing_reasoning or "").strip()
    if not original or not _THINK_TAG_RE.search(original):
        return original, existing

    reasoning_parts: list[str] = []

    def _remove(match: re.Match) -> str:
        inner = (match.group(1) or "").strip()
        if inner:
            reasoning_parts.append(inner)
        return "\n\n"

    visible = _THINK_TAG_RE.sub(_remove, original)
    visible = re.sub(r"[ \t]+\n", "\n", visible)
    visible = re.sub(r"\n[ \t]+", "\n", visible)
    visible = re.sub(r"\n{3,}", "\n\n", visible).strip()
    extracted = "\n\n".join(part for part in reasoning_parts if part).strip()
    reasoning = "\n\n".join(part for part in (existing, extracted) if part).strip()
    return visible, reasoning


class ThinkTagReasoningFilter:
    """Streaming filter for relay providers that send reasoning as <think> tags."""

    def __init__(self, meta: dict | None = None):
        self.meta = meta
        self.pending = ""
        self.in_think = False

    def _append_reasoning(self, text: str) -> None:
        if self.meta is None or not text:
            return
        current = str(self.meta.get("reasoning_content") or "")
        self.meta["reasoning_content"] = current + text

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""

        buf = self.pending + str(chunk)
        self.pending = ""
        out: list[str] = []

        while buf:
            lower = buf.lower()
            if self.in_think:
                close_idx = lower.find(THINK_TAG_CLOSE)
                if close_idx >= 0:
                    self._append_reasoning(buf[:close_idx])
                    buf = buf[close_idx + len(THINK_TAG_CLOSE):]
                    self.in_think = False
                    continue

                keep = _tag_prefix_suffix_len(lower, THINK_TAG_CLOSE)
                if keep:
                    self._append_reasoning(buf[:-keep])
                    self.pending = buf[-keep:]
                else:
                    self._append_reasoning(buf)
                break

            open_idx = lower.find(THINK_TAG_OPEN)
            if open_idx >= 0:
                out.append(buf[:open_idx])
                buf = buf[open_idx + len(THINK_TAG_OPEN):]
                self.in_think = True
                continue

            keep = _tag_prefix_suffix_len(lower, THINK_TAG_OPEN)
            if keep:
                out.append(buf[:-keep])
                self.pending = buf[-keep:]
            else:
                out.append(buf)
            break

        return "".join(out)

    def flush(self) -> str:
        pending = self.pending
        self.pending = ""
        if not pending:
            return ""
        if self.in_think:
            self._append_reasoning(pending)
            return ""
        return pending


_USAGE_MODE = {
    "gemini": "openai",
    "vertex": "openai",
    "custom_openai": "openai",
    "codex_cli": "codex",
    "antigravity_acp": "codex",
}
_THINKING_STATUS_PROVIDERS = frozenset({"custom_openai"})
_USAGE_ACTIVITY_PROVIDERS = frozenset({"codex_cli", "antigravity_acp"})


async def _map_chat_events(provider: str, events, meta: dict | None):
    """Adapt Registry chat chunks to the legacy strings/StreamActivity surface.

    Provider failures propagate; callers decide whether to format or fallback.
    """
    usage_mode = _USAGE_MODE.get(provider, "openai")
    thinking_status = provider in _THINKING_STATUS_PROVIDERS
    content_started = False
    reasoning_status_sent = False
    async for event in events:
        if isinstance(event, TextChunk):
            content_started = True
            yield event.text
        elif isinstance(event, ReasoningChunk):
            if meta is not None:
                meta["reasoning_content"] = (
                    meta.get("reasoning_content", "") + event.text
                )
            if thinking_status and not reasoning_status_sent and not content_started:
                yield f"{CLI_STATUS_PREFIX}正在思考..."
                reasoning_status_sent = True
            yield StreamActivity()
        elif isinstance(event, UsageChunk):
            if usage_mode == "codex":
                _apply_codex_usage_meta(meta, dict(event.raw))
                yield StreamActivity()
            elif meta is not None:
                meta["prompt_tokens"] = event.prompt_tokens
                meta["completion_tokens"] = event.completion_tokens
                meta["total_tokens"] = event.total_tokens
                meta["raw"] = dict(event.raw)
        elif isinstance(event, StatusChunk):
            yield f"{CLI_STATUS_PREFIX}{event.text}"
        elif isinstance(event, ActivityChunk):
            yield StreamActivity()
        elif isinstance(event, ToolCallChunk):
            # The streaming compatibility surface has no tool event.
            continue


def _format_gemini_error(error: RegistryProviderError):
    if error.code == "empty_stream":
        return None
    if error.status_code:
        return f"[Gemini错误 {error.status_code}] {error.detail or error.user_message}"
    raise error


def _format_vertex_error(error: RegistryProviderError):
    if error.category == "config":
        reason = error.detail or type(error).__name__
        return (
            f"[Gemini错误] Vertex 认证失败（{reason}），"
            "请检查本机凭证和到 Google 的网络连接。"
        )
    return _format_gemini_error(error)


def _format_custom_openai_error(
    error: RegistryProviderError, meta: dict | None
):
    if error.category == "timeout":
        if meta is not None:
            meta["provider_timeout"] = error.retry_after or "timeout"
        raise error
    if error.status_code:
        body = error.raw_body or error.detail or error.user_message
        if meta is not None:
            meta["provider_error"] = f"HTTP {error.status_code}: {body}"
        return body
    if error.code == "stream_error":
        body = error.detail or error.user_message
        if meta is not None:
            meta["provider_error"] = body
        return body
    if error.code == "empty_stream":
        return None
    raise error


def _format_codex_error(error: RegistryProviderError):
    return f"[CodexCLI错误] {error}"


def _format_acp_error(error: RegistryProviderError):
    return f"[AntigravityCLI错误] ACP：{error}"


def _format_provider_error(
    provider: str, error: RegistryProviderError, meta: dict | None
):
    formatter = {
        "gemini": _format_gemini_error,
        "vertex": _format_vertex_error,
        "custom_openai": lambda exc: _format_custom_openai_error(exc, meta),
        "codex_cli": _format_codex_error,
        "antigravity_acp": _format_acp_error,
    }.get(provider)
    if formatter is None:
        return f"[错误] {error}"
    return formatter(error)


async def _stream_provider_chunks(
    provider: str,
    events,
    meta: dict | None,
    *,
    legacy_errors: bool = True,
):
    """Yield legacy chunks for one Registry stream attempt.

    ``legacy_errors`` formats the historical provider error strings for direct
    compatibility entry points; ``stream_ai`` disables it so the explicit
    fallback chain can decide whether to retry.
    """
    try:
        async for chunk in _map_chat_events(provider, events, meta):
            yield chunk
    except ProviderCancelledError:
        if legacy_errors:
            return
        raise
    except RegistryProviderError as error:
        if not legacy_errors:
            raise
        formatted = _format_provider_error(provider, error, meta)
        if formatted is not None:
            yield formatted


async def _filter_think_tags(chunks, meta, cancel_event):
    """Apply the streaming think-tag splitter used by the legacy surface."""
    think_filter = ThinkTagReasoningFilter(meta)
    async for chunk in chunks:
        if cancel_event and cancel_event.is_set():
            return
        if isinstance(chunk, StreamActivity):
            yield chunk
            continue
        if isinstance(chunk, str) and chunk.startswith(CLI_STATUS_PREFIX):
            yield chunk
            continue
        visible = think_filter.feed(chunk)
        if visible:
            yield visible
        elif chunk:
            # A real content chunk can be entirely hidden inside <think> tags.
            yield StreamActivity()

    tail = think_filter.flush()
    if tail and not (cancel_event and cancel_event.is_set()):
        yield tail
