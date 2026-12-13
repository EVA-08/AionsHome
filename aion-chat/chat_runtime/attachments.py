"""Request and attachment normalization for the business chat layer.

Attachment file resolution (uploads, album, screenshots, private QQ media)
stays here; provider adapters only ever see bytes and MIME types.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import mimetypes
import re
import tempfile
from pathlib import Path

import ai_runtime
from config import (
    ALBUM_IMAGES_DIR,
    CODEX_UPLOADS_DIR,
    DATA_DIR,
    SCREENSHOTS_DIR,
    UPLOADS_DIR,
    openai_compatible_url,
)
from providers import ChatMessage, ChatPart, ChatRequest
from system_logs import record_sent_messages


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
    return ai_runtime.openai_input_audio(fpath, mime)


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


# ── Provider-neutral chat requests ────────────────────────────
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
