"""
AI 模型调用：硅基流动 / Gemini 流式 + 多模态消息构建
"""

import json, base64, mimetypes, asyncio, shutil, os, re, time, uuid
import tempfile
import hashlib
import io
from pathlib import Path

from generation_control import own_stream
from system_logs import (
    SystemLogUsageSink,
    provider_call,
    record_cli_prompt,
    record_sent_messages,
)

from config import (
    ALBUM_IMAGES_DIR,
    CODEX_UPLOADS_DIR,
    DATA_DIR,
    SCREENSHOTS_DIR,
    SETTINGS,
    UPLOADS_DIR,
    config_snapshot,
    get_key,
    get_sentinel_config,
    is_model_deprecated,
    model_catalog_entries,
    model_config,
    openai_compatible_url,
    resolve_model_key,
)
from codex_app_server import stream_codex_app_server
import antigravity_cli
import antigravity_acp
from config import antigravity_model_supports_audio
from stream_safety import StreamActivity
from providers import (
    ActivityChunk,
    CancelledError as ProviderCancelledError,
    ChatMessage,
    ChatPart,
    ChatRequest,
    ProviderError as RegistryProviderError,
    ReasoningChunk,
    StatusChunk,
    TextChunk,
    ToolCallChunk,
    UsageChunk,
    build_registry,
    stream_fallback,
)
from providers.chat.cli_common import (
    build_cli_prompt as _build_cli_prompt_impl,
    collect_cli_media_paths as _collect_cli_media_paths_impl,
    split_leading_system_messages as _split_leading_system_messages_impl,
    strip_replacement_chars as _strip_replacement_chars_impl,
)
import ai_runtime
from ai_runtime import (
    build_codex_chat_command as _runtime_build_codex_chat_command,
    build_codex_sentinel_command as _runtime_build_codex_sentinel_command,
    find_codex_script as _runtime_find_codex_script,
    openai_input_audio as _runtime_openai_input_audio,
)

# CLI 状态前缀：yield 此前缀的 chunk 会被 _bg_generate 拦截为状态事件，不送入 TTS 和正文
CLI_STATUS_PREFIX = "\x00CLI_STATUS:"
_ANTIGRAVITY_DEFAULT_PRINT_TIMEOUT = "10m"
# Let agy's own 10m deadline (+30s transport cleanup) report first. Its
# upstream can stay idle for 5m before retrying; a 5m app cutoff races it.
_ANTIGRAVITY_CHAT_IDLE_TIMEOUT = 660.0
_ANTIGRAVITY_PRINT_TIMEOUT_RE = re.compile(r"\d+(?:ms|s|m|h)?")
MODEL_RAW_RESPONSE_DIR = DATA_DIR / "model_raw_responses"
MODEL_RAW_RESPONSE_RETENTION_SECONDS = 3 * 24 * 60 * 60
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


def _attachment_file_ref(att) -> str:
    if isinstance(att, str):
        return att.strip()
    if isinstance(att, dict):
        att_type = str(att.get("type") or "").strip()
        if att_type in {"link_preview", "xhs_note_card", "music", "luckin_payment", "wish_fulfillment", "date_summary", "usage"}:
            return ""
        url = att.get("url")
        return url.strip() if isinstance(url, str) else ""
    return ""


def _resolve_attachment_path(att) -> Path | None:
    """根据附件 URL 路径解析到本地文件"""
    att = _attachment_file_ref(att)
    if not att:
        return None
    if att.startswith('/qq-media/'):
        # Private QQ worker files: this reference is not an HTTP static route.
        name = att[len('/qq-media/'):]
        if not re.fullmatch(r'[a-zA-Z0-9_-]+\.jpg', name):
            return None
        return DATA_DIR / 'qq_social/media' / name
    if att.startswith("/cr-uploads/"):
        # /cr-uploads/2026-05-07/xxx.jpg → CODEX_UPLOADS_DIR/2026-05-07/xxx.jpg
        rel = att[len("/cr-uploads/"):]
        return CODEX_UPLOADS_DIR / rel
    elif att.startswith("/uploads/album/"):
        return ALBUM_IMAGES_DIR / Path(att).name
    elif att.startswith("/uploads/"):
        return UPLOADS_DIR / att[len("/uploads/"):]
    elif att.startswith("/screenshots/"):
        return SCREENSHOTS_DIR / att[len("/screenshots/"):]
    else:
        # fallback: 只取文件名去主 uploads 找
        return UPLOADS_DIR / Path(att).name


def prepare_image_context_attachment(attachment) -> str:
    """Cache a small viewing copy shared by API and CLI chat providers."""
    from PIL import Image, ImageOps

    original_url = _attachment_file_ref(attachment)
    source = _resolve_attachment_path(attachment)
    if not source or not source.is_file():
        return original_url
    try:
        stat = source.stat()
        identity = f'{source.resolve()}:{stat.st_mtime_ns}:{stat.st_size}:1280-80-v1'
        filename = hashlib.sha256(identity.encode()).hexdigest() + '.jpg'
        directory = UPLOADS_DIR / 'image-context'
        destination = directory / filename
        url = '/uploads/image-context/' + filename
        if destination.is_file():
            return url
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image).convert('RGBA')
            image.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
            background = Image.new('RGB', image.size, 'white')
            background.paste(image, mask=image.getchannel('A'))
        while True:
            output = io.BytesIO()
            background.save(output, 'JPEG', quality=80, optimize=True)
            if output.tell() <= 350 * 1024:
                break
            scale = 0.9 * (350 * 1024 / output.tell()) ** 0.5
            background = background.resize(
                tuple(max(1, int(size * scale)) for size in background.size), Image.Resampling.LANCZOS)
        directory.mkdir(parents=True, exist_ok=True)
        # Atomic publication keeps simultaneous readers away from partial JPEGs.
        with tempfile.NamedTemporaryFile(dir=directory, suffix='.tmp', delete=False) as temp:
            pending = Path(temp.name)
            temp.write(output.getvalue())
        try:
            pending.replace(destination)
        finally:
            pending.unlink(missing_ok=True)
        return url
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        print(f'[image_context] 图片压缩失败（{type(exc).__name__}）')
        return original_url


# ── 多模态消息构建 ────────────────────────────────
def _is_audio_attachment(att) -> bool:
    if isinstance(att, dict) and att.get("type") == "voice":
        return True
    fpath = _resolve_attachment_path(att)
    if not fpath:
        return False
    mime = mimetypes.guess_type(str(fpath))[0] or ""
    return mime.startswith("audio/")


def filter_audio_attachments_for_model(messages: list, *, include_audio: bool) -> list:
    """按模型能力裁掉音频附件，不修改调用方传入的消息。"""
    result = []
    for message in messages:
        copied = dict(message)
        attachments = copied.get("attachments", [])
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments) if attachments else []
            except Exception:
                attachments = []
        if not include_audio and attachments:
            copied["attachments"] = [
                att for att in attachments if not _is_audio_attachment(att)
            ]
        result.append(copied)
    return result


def _attachment_mime_type(att, fpath: Path) -> str:
    mime = mimetypes.guess_type(str(fpath))[0] or "application/octet-stream"
    if isinstance(att, dict) and att.get("type") == "voice":
        # Browser audio-only recordings share containers/extensions with video.
        return {".webm": "audio/webm", ".mp4": "audio/mp4"}.get(fpath.suffix.lower(), mime)
    return mime


def _openai_input_audio(fpath: Path, mime: str) -> dict:
    """Compatibility alias; FFmpeg conversion lives in :mod:`ai_runtime`."""
    return _runtime_openai_input_audio(fpath, mime)


def build_multimodal_messages(history: list, *, include_audio: bool = False, include_video: bool = False):
    """将带附件的历史记录转换为 OpenAI 兼容多模态格式"""
    result = []
    for m in history:
        attachments = m.get("attachments", [])
        if isinstance(attachments, str):
            try: attachments = json.loads(attachments) if attachments else []
            except: attachments = []
        if attachments and m["role"] == "user":
            parts = []
            if m["content"]:
                parts.append({"type": "text", "text": m["content"]})
            has_file_parts = False
            for att in attachments:
                fpath = _resolve_attachment_path(att)
                if fpath and fpath.exists():
                    mime = _attachment_mime_type(att, fpath)
                    if mime.startswith("image/"):
                        b64 = base64.b64encode(fpath.read_bytes()).decode()
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                        has_file_parts = True
                    elif mime.startswith("audio/"):
                        if include_audio:
                            parts.append({
                                "type": "input_audio",
                                "input_audio": _openai_input_audio(fpath, mime),
                            })
                            has_file_parts = True
                    elif mime.startswith("video/"):
                        if include_video:
                            b64 = base64.b64encode(fpath.read_bytes()).decode()
                            parts.append({
                                "type": "video_url",
                                "video_url": {"url": f"data:{mime};base64,{b64}"},
                            })
                            has_file_parts = True
                    else:
                        parts.append({
                            "type": "text",
                            "text": (
                                f"[Attachment not sent inline: {fpath.name} ({mime}). "
                                "OpenAI-compatible relay payloads only include text and image_url parts.]"
                            ),
                        })
                        has_file_parts = True
            result.append({"role": m["role"], "content": parts if has_file_parts else m["content"]})
        else:
            result.append({"role": m["role"], "content": m["content"]})
    return result


def build_gemini_contents(history: list, *, include_audio: bool = False):
    """将对话转换为 Gemini 格式；system 由调用方放入 systemInstruction。"""
    contents = []
    for m in history:
        if m["role"] == "system":
            continue
        role = "user" if m["role"] == "user" else "model"
        attachments = m.get("attachments", [])
        if isinstance(attachments, str):
            try: attachments = json.loads(attachments) if attachments else []
            except: attachments = []
        parts = []
        if m["content"]:
            parts.append({"text": m["content"]})
        if attachments and m["role"] == "user":
            for att in attachments:
                fpath = _resolve_attachment_path(att)
                if fpath and fpath.exists():
                    mime = _attachment_mime_type(att, fpath)
                    if mime.startswith("audio/") and not include_audio:
                        continue
                    b64 = base64.b64encode(fpath.read_bytes()).decode()
                    parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        contents.append({"role": role, "parts": parts if parts else [{"text": m["content"]}]})
    return contents


# ── Registry chunk mapping (legacy compatibility surface) ──
# Every provider speaks the same ChatChunk contract; these tables describe the
# small visible differences (thinking status, CLI usage shape, error text) so
# the entry points stay behavior-identical without a transport branch.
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


# ── Gemini / Vertex compatibility delegates ───────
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
    async with provider_call("gemini", model=model, messages=messages, meta=meta) as tracker:
        await record_sent_messages(_gemini_log_messages(request))
        events = _runtime_registry().chat_by_provider("gemini", model=model).stream(request)
        async for chunk in _stream_provider_chunks("gemini", events, meta):
            tracker.observe(chunk)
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
    async with provider_call("vertex", model=model, messages=messages, meta=meta) as tracker:
        await record_sent_messages(_gemini_log_messages(request))
        events = _runtime_registry().chat_by_provider("vertex", model=model).stream(request)
        async for chunk in _stream_provider_chunks("vertex", events, meta):
            tracker.observe(chunk)
            yield chunk


# ── P3 Provider Registry（Gemini 线路） ─────────────
_RUNTIME_REGISTRY = None
_RUNTIME_REGISTRY_GENERATION = None


def _runtime_registry():
    """Build/cache the runtime registry from the current config generation.

    ``providers`` never imports config; the business layer passes a read-only
    snapshot plus the secret accessor at call time.
    """
    global _RUNTIME_REGISTRY, _RUNTIME_REGISTRY_GENERATION
    import config as config_module

    snapshot = config_snapshot()
    models = model_catalog_entries()
    secret = config_module.get_secret("gemini_key")
    generation = hashlib.sha256(
        json.dumps([snapshot, models, secret], sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    def _registry_secret(name: str) -> str:
        # Custom relay keys live on their model config entry, not in the
        # secret store; resolve them by model key.
        if name.startswith("custom_openai:"):
            key = name.split(":", 1)[1]
            entry = model_config(key) or {}
            return str(entry.get("api_key") or "")
        return config_module.get_secret(name)

    if _RUNTIME_REGISTRY is None or _RUNTIME_REGISTRY_GENERATION != generation:
        _RUNTIME_REGISTRY = build_registry(
            snapshot,
            _registry_secret,
            models=models,
            generation=generation,
            usage_sink=SystemLogUsageSink(),
            transports={
                # Cancellation closes an in-flight HTTP stream promptly.
                "on_stream": own_stream,
                # The compatibility factory keeps monkeypatched CLI streams
                # observable while still delegating the turn to the adapter.
                "cli": {
                    "codex_cli": _codex_cli_event_stream,
                    "codex_sentinel": _codex_cli_event_stream,
                },
                "codex": _codex_adapter_options(),
                "codex_sentinel": _codex_sentinel_adapter_options(),
                "acp": _acp_adapter_options(),
            },
        )
        _RUNTIME_REGISTRY_GENERATION = generation
    return _RUNTIME_REGISTRY


def _chat_messages_for_gemini(messages: list, *, include_audio: bool) -> tuple:
    """Normalize business history into the provider-neutral chat contract.

    Attachment file resolution stays here; the adapter only sees bytes and
    MIME types.  The resulting Gemini payload matches the legacy
    ``build_gemini_contents`` output exactly.
    """
    chat_messages = []
    for message in messages:
        if message.get("role") == "system":
            continue
        role = "user" if message.get("role") == "user" else "assistant"
        content = message.get("content") or ""
        parts = []
        if content:
            parts.append(ChatPart(kind="text", text=content))
        attachments = message.get("attachments", [])
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments) if attachments else []
            except Exception:
                attachments = []
        if attachments and message.get("role") == "user":
            for attachment in attachments:
                path = _resolve_attachment_path(attachment)
                if not path or not path.exists():
                    continue
                mime = _attachment_mime_type(attachment, path)
                if mime.startswith("audio/") and not include_audio:
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                parts.append(ChatPart(kind="media", data=data, mime_type=mime))
        if not parts:
            parts.append(ChatPart(kind="text", text=content))
        chat_messages.append(
            ChatMessage(role=role, content=content, parts=tuple(parts))
        )
    return tuple(chat_messages)


def _gemini_chat_request(
    messages: list,
    model: str,
    *,
    max_tokens: int | None,
    include_audio: bool,
    include_thoughts: bool,
    thinking_level: str | None,
    cancel_event=None,
) -> ChatRequest:
    system_instruction = tuple(
        str(message.get("content"))
        for message in messages
        if message.get("role") == "system" and message.get("content")
    )
    return ChatRequest(
        model=model,
        messages=_chat_messages_for_gemini(messages, include_audio=include_audio),
        system_instruction=system_instruction,
        max_tokens=max_tokens,
        include_thoughts=include_thoughts,
        thinking_level=thinking_level,
        cancel_event=cancel_event,
    )


def _gemini_log_messages(request: ChatRequest) -> list:
    """Rebuild the legacy ``record_sent_messages`` shape without base64 data."""
    contents = []
    for message in request.messages:
        parts = []
        for part in message.parts:
            if part.kind == "text":
                parts.append({"text": part.text})
            else:
                parts.append({"inline_data": {"mime_type": part.mime_type}})
        contents.append(
            {"role": "user" if message.role == "user" else "model", "parts": parts}
        )
    system_parts = [{"text": text} for text in request.system_instruction]
    prefix = [{"role": "system", "parts": system_parts}] if system_parts else []
    return prefix + contents


# ── 自定义 OpenAI 兼容中转站 ─────────────────────────
def _decode_data_url(url: str) -> tuple[bytes, str]:
    if not isinstance(url, str) or not url.startswith("data:"):
        return b"", ""
    header, _, payload = url[5:].partition(",")
    mime = header.split(";", 1)[0]
    try:
        return base64.b64decode(payload), mime
    except (ValueError, TypeError):
        return b"", mime


def _openai_chat_message(message: dict) -> ChatMessage:
    """Convert one legacy OpenAI-format message into the chat contract."""
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind == "text":
                parts.append(ChatPart(kind="text", text=part.get("text", "")))
            elif kind == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                data, mime = _decode_data_url(url)
                parts.append(ChatPart(kind="image", data=data, mime_type=mime))
            elif kind == "video_url":
                url = (part.get("video_url") or {}).get("url", "")
                data, mime = _decode_data_url(url)
                parts.append(ChatPart(kind="video", data=data, mime_type=mime))
            elif kind == "input_audio":
                audio = part.get("input_audio") or {}
                try:
                    data = base64.b64decode(audio.get("data") or "")
                except (ValueError, TypeError):
                    data = b""
                fmt = str(audio.get("format") or "wav")
                parts.append(
                    ChatPart(kind="audio", data=data, mime_type=f"audio/{fmt}")
                )
        return ChatMessage(
            role=str(message.get("role") or "user"),
            content="" if content is not None else None,
            parts=tuple(parts),
        )
    return ChatMessage(
        role=str(message.get("role") or "user"),
        content=content,
        tool_call_id=str(message.get("tool_call_id") or ""),
        name=str(message.get("name") or ""),
        tool_calls=tuple(message.get("tool_calls") or ()),
    )


def _openai_route_config(cfg: dict) -> dict:
    keys = (
        "base_url",
        "model",
        "route_id",
        "route_name",
        "use_default_reasoning_effort",
        "reasoning_effort",
        "vision",
        "audio",
        "video",
    )
    return {key: cfg[key] for key in keys if key in cfg}


def _openai_chat_request(
    messages: list,
    cfg: dict,
    *,
    max_tokens: int | None,
    request_timeout: float,
    cancel_event=None,
    model_key: str = "",
    tools: list | None = None,
    temperature: float | None = None,
) -> ChatRequest:
    metadata = {"_route": _openai_route_config(cfg)}
    api_key = str(cfg.get("api_key") or "").strip()
    if api_key:
        metadata["_api_key"] = api_key
    return ChatRequest(
        model=(cfg.get("model") or "").strip(),
        messages=tuple(_openai_chat_message(item) for item in messages),
        model_key=model_key,
        tools=tuple(tools or ()),
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=request_timeout,
        cancel_event=cancel_event,
        metadata=metadata,
    )


class _RelayAttachmentError(Exception):
    """Audio/image conversion failed before the relay request was built."""


def _custom_openai_request(cfg: dict) -> tuple[str, str, dict]:
    """Build the shared URL, model name and auth headers for a relay route."""
    url = openai_compatible_url(cfg.get("base_url", ""))
    model = (cfg.get("model") or "").strip()
    headers = {"Content-Type": "application/json"}
    api_key = (cfg.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return url, model, headers


async def _build_custom_openai_request(
    messages: list,
    cfg: dict,
    *,
    max_tokens: int | None,
    request_timeout: float,
    cancel_event=None,
    model_key: str = "",
    temperature: float | None = None,
    tools: list | None = None,
    record: bool = True,
) -> ChatRequest:
    """Normalize attachments (including FFmpeg conversion) for a relay call."""
    try:
        # Audio conversion must not block other chats on the event loop.
        api_messages = await asyncio.to_thread(
            build_multimodal_messages, messages,
            include_audio=bool(cfg.get("audio", False)),
            include_video=bool(cfg.get("video", False)),
        )
    except (OSError, ValueError) as error:
        raise _RelayAttachmentError(str(error)) from error
    if record:
        await record_sent_messages(api_messages)
    return _openai_chat_request(
        api_messages,
        cfg,
        max_tokens=max_tokens,
        request_timeout=request_timeout,
        cancel_event=cancel_event,
        model_key=model_key,
        tools=tools,
        temperature=temperature,
    )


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
def _cli_chat_request(messages, model, meta=None):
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
            messages, include_image_refs=False,
        ),
        "developer_splitter": lambda messages: _split_codex_chat_messages(messages),
        "image_paths_collector": lambda messages: _collect_cli_image_paths(messages),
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


# ── Antigravity ACP ───────────────────────────────

async def call_antigravity_acp(messages, model, meta=None):
    """Compatibility delegate: ACP streaming through the Provider Registry."""
    if meta is None:
        meta = {}
    async with provider_call("antigravity_acp", model=model, messages=messages, meta=meta) as tracker:
        request = _cli_chat_request(messages, model, meta)
        events = _runtime_registry().chat_by_provider(
            "antigravity_acp", model=model
        ).stream(request)
        async for chunk in _stream_provider_chunks("antigravity_acp", events, meta):
            tracker.observe(chunk)
            yield chunk


# ── Codex CLI ─────────────────────────────────────
def _find_codex_script() -> str | None:
    """Compatibility alias; discovery lives in :mod:`ai_runtime`."""
    return _runtime_find_codex_script(Path(__file__).parent.parent)


_CODEX_SCRIPT: str | None = _find_codex_script()
_CODEX_WORKSPACE: str = str(Path(__file__).parent.parent)
_CODEX_HOME: str = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
_CODEX_CHAT_HOME: str = str(
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    / "AionsHome"
    / "codex-chat"
)
_CODEX_COMPANION_INSTRUCTIONS_FILE = (
    Path(__file__).parent / "prompts" / "codex_companion_base.md"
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
    return _runtime_build_codex_chat_command(
        node, script, workspace, model, image_paths=image_paths,
        chat_home=_CODEX_CHAT_HOME,
        companion_instructions_file=_CODEX_COMPANION_INSTRUCTIONS_FILE,
    )


def _build_codex_sentinel_command(node: str, script: str) -> list[str]:
    """Build a small, tool-free Codex profile for latency-sensitive patrols."""
    return _runtime_build_codex_sentinel_command(node, script)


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


async def call_codex_cli(messages: list, model: str, meta: dict | None = None,
                         temperature: float | None = None, max_tokens: int | None = None):
    """Compatibility delegate: Codex CLI streaming through the Provider Registry."""
    if meta is None:
        meta = {}
    async with provider_call("codex_cli", model=model, messages=messages, meta=meta) as tracker:
        request = _cli_chat_request(messages, model, meta)
        events = _runtime_registry().chat_by_provider(
            "codex_cli", model=model
        ).stream(request)
        async for chunk in _stream_provider_chunks("codex_cli", events, meta):
            tracker.observe(chunk)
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
def _cleanup_model_raw_responses(log_dir: Path = MODEL_RAW_RESPONSE_DIR, now: float | None = None) -> int:
    """删除超过三天的非流式模型原始响应日志。"""
    cutoff = float(now if now is not None else time.time()) - MODEL_RAW_RESPONSE_RETENTION_SECONDS
    if not log_dir.exists():
        return 0
    removed = 0
    for path in log_dir.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _save_model_raw_response(
    *,
    messages: list,
    model_key: str,
    trace_label: str,
    raw_response: str,
    filtered_response: str,
    error: str = "",
    started_at: float,
    finished_at: float,
    usage: dict | None = None,
    log_dir: Path = MODEL_RAW_RESPONSE_DIR,
) -> Path | None:
    """保存模型调用的原始返回和请求上下文，供近三天故障追踪。"""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_model_raw_responses(log_dir, finished_at)
        safe_label = re.sub(r"[^0-9A-Za-z_.-]+", "_", trace_label or "simple_ai_call").strip("_")[:60]
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(started_at))
        path = log_dir / f"{stamp}_{safe_label or 'simple_ai_call'}_{uuid.uuid4().hex[:8]}.json"
        payload = {
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": round(max(0.0, finished_at - started_at), 3),
            "trace_label": trace_label or "simple_ai_call",
            "model_key": model_key,
            "provider": (model_config(model_key) or {}).get("provider", "unknown"),
            "request_messages": messages,
            "raw_response": raw_response,
            "filtered_response": filtered_response,
            "error": error,
            "usage": usage or {},
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return path
    except Exception as exc:
        print(f"[model_raw_response] 保存失败: {exc}")
        return None


# 服务启动时也执行一次，避免长时间没有新调用时遗留过期日志。
_cleanup_model_raw_responses()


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


# ── 哨兵代看：为不支持视觉的模型描述图片 ─────────────
def _messages_have_images(messages: list) -> bool:
    """检查消息列表中是否存在图片附件"""
    for m in messages:
        if m.get("role") != "user":
            continue
        atts = m.get("attachments", [])
        if isinstance(atts, str):
            try: atts = json.loads(atts) if atts else []
            except: atts = []
        for att in atts:
            fpath = _resolve_attachment_path(att)
            if fpath and fpath.exists():
                mime = mimetypes.guess_type(str(fpath))[0] or ""
                if mime.startswith("image/"):
                    return True
    return False


async def _sentinel_describe_images(messages: list) -> list:
    """用哨兵模型识别消息中的图片，将描述注入文本并剥离图片附件。
    优先使用用户配置的哨兵模型，失败则回退到 gemini-3.1-flash-lite。"""
    from memory import _call_sentinel_vision
    scfg = get_sentinel_config()

    result = []
    for m in messages:
        nm = dict(m)
        atts = nm.get("attachments", [])
        if isinstance(atts, str):
            try: atts = json.loads(atts) if atts else []
            except: atts = []

        if nm.get("role") != "user" or not atts:
            result.append(nm)
            continue

        img_descs = []
        non_img_atts = []
        for att in atts:
            fpath = _resolve_attachment_path(att)
            if not fpath or not fpath.exists():
                non_img_atts.append(att)
                continue
            mime = mimetypes.guess_type(str(fpath))[0] or ""
            if not mime.startswith("image/"):
                non_img_atts.append(att)
                continue
            # 识图
            img_b64 = base64.b64encode(fpath.read_bytes()).decode()
            prompt = "请详细描述这张图片的内容，包括画面中的人物、物体、文字、场景、颜色、构图等关键信息。用中文回答，尽量简洁但不遗漏重要细节。"
            desc = None
            try:
                desc = await _call_sentinel_vision(scfg, prompt, img_b64, mime, timeout=30)
            except Exception as e:
                print(f"[Vision Fallback] 哨兵模型识图失败: {e}，尝试回退 gemini-3.1-flash-lite")
                # 回退到 Gemini flash-lite
                fallback_cfg = {
                    "base_url": "",
                    "api_key": get_key("gemini_free"),
                    "model": "gemini-3.1-flash-lite",
                    "use_openai": False,
                }
                try:
                    desc = await _call_sentinel_vision(fallback_cfg, prompt, img_b64, mime, timeout=30)
                except Exception as e2:
                    print(f"[Vision Fallback] 回退模型也失败: {e2}")
            if desc:
                img_descs.append(f"[图片内容：{desc}]")
            else:
                img_descs.append("[图片内容：识别失败]")

        # 将图片描述注入到消息文本前面
        if img_descs:
            desc_text = "\n".join(img_descs)
            nm["content"] = f"{desc_text}\n{nm.get('content', '')}".strip()
        nm["attachments"] = non_img_atts
        result.append(nm)
    return result


# ── 统一调度 ──────────────────────────────────────
def with_current_device_context(
    messages: list,
    *,
    insert_at: int | None = None,
    add_acknowledgement: bool = False,
) -> list:
    prepared = [dict(message) for message in messages]
    if any(
        "【设备当前状态】" in str(message.get("content") or "")
        for message in prepared
    ):
        return prepared
    try:
        from activity import get_device_context_for_prompt
        device_context = get_device_context_for_prompt()
    except Exception:
        device_context = ""
    if not device_context:
        return prepared

    if insert_at is not None:
        index = max(0, min(len(prepared), int(insert_at)))
        prepared.insert(index, {"role": "user", "content": device_context})
        if add_acknowledgement:
            prepared.insert(index + 1, {
                "role": "assistant",
                "content": "收到，我会结合当前设备状态判断。",
            })
        return prepared

    for index in range(len(prepared) - 1, -1, -1):
        if prepared[index].get("role") in ("user", "cam_user", "cam_trigger"):
            content = str(prepared[index].get("content") or "").rstrip()
            prepared[index]["content"] = f"{content}\n\n{device_context}".strip()
            return prepared
    prepared.append({"role": "user", "content": device_context})
    return prepared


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
    return _cli_chat_request(messages, cfg.get("model") or "", options["meta"])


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
