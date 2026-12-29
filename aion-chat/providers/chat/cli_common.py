"""Pure helpers shared by the CLI chat adapters.

Prompt shaping, attachment collection, persona/system-message splitting and
noise cleanup are provider concerns that used to live in the business layer.
Filesystem roots are injected as a ``resolve_attachment`` callable so this
module never imports the root ``config`` module.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
from contextlib import aclosing
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Mapping

from ..cli import CliEvent, CliRequest, CliTransport, CliTransportError
from ..errors import CancelledError, ProviderError, UpstreamError

__all__ = [
    "attachment_file_ref",
    "build_cli_prompt",
    "collect_cli_media_paths",
    "is_cancelled",
    "iter_validated_events",
    "raw_messages",
    "split_leading_system_messages",
    "strip_gemini_cli_noise",
    "strip_replacement_chars",
]

_FAKE_ACK_PREFIXES = (
    "收到，我会",
    "好的，需要时我会",
    "好的，我会",
    "明白了，我会",
    "收到，我会自然",
    "收到，我会按照",
)

_GEMINI_CLI_NOISE_PATTERNS = [
    re.compile(r"<image_description>[\s\S]*?</image_description>", re.IGNORECASE),
    re.compile(r"<thought>[\s\S]*?</thought>", re.IGNORECASE),
    re.compile(r"<[^<>\n]{0,40}>thought[\s\S]*?</[^<>\n]{0,40}>thought", re.IGNORECASE),
    re.compile(r"Footnote\s*\{[\s\S]*?\}\s*", re.IGNORECASE),
    re.compile(r"^.*CRITICAL INSTRUCTION\s*\d+\s*:.*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^.*Currently no further tools are needed.*$", re.IGNORECASE | re.MULTILINE),
]
_LEADING_CLI_ROLE_HEADER_RE = re.compile(
    r"^\s*\[(?:Assistant|Model|AI|Aion)\]\s*", re.IGNORECASE
)

_STRUCTURED_ATTACHMENT_TYPES = {
    "link_preview",
    "xhs_note_card",
    "autonomy_activity_card",
    "taobao_trip",
    "music",
    "luckin_payment",
    "wish_fulfillment",
    "date_summary",
    "usage",
}


def strip_replacement_chars(text: str) -> str:
    """Drop U+FFFD replacement chars introduced by lossy console capture."""
    if not text:
        return text
    return text.replace("�", "")


def attachment_file_ref(att) -> str:
    if isinstance(att, str):
        return att.strip()
    if isinstance(att, dict):
        att_type = str(att.get("type") or "").strip()
        if att_type in _STRUCTURED_ATTACHMENT_TYPES:
            return ""
        url = att.get("url")
        return url.strip() if isinstance(url, str) else ""
    return ""


def strip_gemini_cli_noise(text: str) -> str:
    """Remove Gemini CLI agent-mode thoughts that leak into visible replies."""
    if not text:
        return text
    cleaned = text
    for pattern in _GEMINI_CLI_NOISE_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    cleaned = _LEADING_CLI_ROLE_HEADER_RE.sub("", cleaned, count=1)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def raw_messages(request) -> list[dict]:
    """Recover the business message dicts (attachments included) for CLI use."""
    metadata = getattr(request, "metadata", None) or {}
    bridge = metadata.get("cli_messages")
    if isinstance(bridge, (list, tuple)):
        return [dict(message) if isinstance(message, dict) else message for message in bridge]
    return [
        {"role": message.role, "content": message.content}
        for message in request.messages
    ]


def build_cli_prompt(
    messages: Iterable[Mapping],
    *,
    resolve_attachment: Callable[[Any], Any] | None = None,
    include_image_refs: bool = True,
    include_audio_refs: bool = True,
) -> str:
    """Assemble the exact ``[System Instruction]/[User]/[Assistant]`` prompt."""
    messages = list(messages)
    system_chunks: list[str] = []
    consume_until = 0
    i = 0
    while i < len(messages):
        m1 = messages[i]
        if m1.get("role") == "system":
            content = (m1.get("content", "") or "").strip()
            if content:
                system_chunks.append(content)
            i += 1
            consume_until = i
            continue
        if i + 1 >= len(messages):
            break
        m2 = messages[i + 1]
        if m1.get("role") == "user" and m2.get("role") in ("assistant", "model"):
            ack_text = (m2.get("content", "") or "").strip()
            if any(ack_text.startswith(prefix) for prefix in _FAKE_ACK_PREFIXES):
                config = (m1.get("content", "") or "").strip()
                if config:
                    system_chunks.append(config)
                consume_until = i + 2
                i += 2
                continue
        break

    real_messages = messages[consume_until:]
    items: list[tuple[str, str]] = []
    if system_chunks:
        items.append(("system", "\n\n".join(system_chunks)))

    for message in real_messages:
        role = message["role"]
        content = strip_replacement_chars((message.get("content", "") or "")).strip()

        attachment_images: list[str] = []
        attachment_audio: list[str] = []
        if role == "user" and resolve_attachment is not None:
            attachments = message.get("attachments", [])
            if isinstance(attachments, str):
                try:
                    attachments = json.loads(attachments) if attachments else []
                except Exception:
                    attachments = []
            for attachment in attachments:
                if isinstance(attachment, dict):
                    continue
                path = resolve_attachment(attachment)
                if not path or not Path(path).exists():
                    continue
                mime = mimetypes.guess_type(str(path))[0] or ""
                if mime.startswith("image/"):
                    attachment_images.append(str(Path(path).resolve()))
                elif mime.startswith("audio/"):
                    attachment_audio.append(str(Path(path).resolve()))

        if role in ("assistant", "model"):
            content = strip_gemini_cli_noise(content)
            unified_role = "assistant"
        elif role == "system":
            unified_role = "system"
        else:
            unified_role = "user"

        text = content
        if attachment_images and include_image_refs:
            safe_paths = [path.replace("\\", "/") for path in attachment_images]
            refs = " ".join(f"@{path}" for path in safe_paths)
            text = (text + "\n" + refs).strip() if text else refs
        if attachment_audio and include_audio_refs:
            safe_paths = [path.replace("\\", "/") for path in attachment_audio]
            refs = " ".join(f"@{path}" for path in safe_paths)
            text = (text + "\n" + refs).strip() if text else refs

        if not text:
            continue
        items.append((unified_role, text))

    merged: list[tuple[str, str]] = []
    for role, text in items:
        if merged and merged[-1][0] == role:
            merged[-1] = (role, merged[-1][1] + "\n\n" + text)
        else:
            merged.append((role, text))

    parts = []
    for role, text in merged:
        if role == "system":
            parts.append(f"[System Instruction]\n{text}")
        elif role == "assistant":
            parts.append(f"[Assistant]\n{text}")
        else:
            parts.append(f"[User]\n{text}")
    parts.append("[Assistant]")
    return "\n\n".join(parts)


def collect_cli_media_paths(
    messages: Iterable[Mapping],
    mime_prefix: str,
    *,
    resolve_attachment: Callable[[Any], Any] | None = None,
) -> tuple[str, ...]:
    """Collect unique local user attachments of one media family."""
    if resolve_attachment is None:
        return ()
    found: dict[str, str] = {}
    for message in messages:
        if message.get("role") != "user":
            continue
        attachments = message.get("attachments", [])
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments) if attachments else []
            except Exception:
                attachments = []
        for attachment in attachments:
            path = resolve_attachment(attachment)
            if not path or not Path(path).exists():
                continue
            mime = mimetypes.guess_type(str(path))[0] or ""
            if not (
                mime.startswith(mime_prefix)
                or (
                    mime_prefix == "audio/"
                    and isinstance(attachment, dict)
                    and attachment.get("type") == "voice"
                )
            ):
                continue
            resolved = str(Path(path).resolve())
            found[os.path.normcase(resolved)] = resolved
    return tuple(found.values())


def split_leading_system_messages(
    messages: Iterable[Mapping],
    developer_instructions: str = "",
) -> tuple[str, list]:
    """Lift leading system messages into Codex developerInstructions."""
    messages = list(messages)
    system_parts: list[str] = []
    index = 0
    while index < len(messages) and messages[index].get("role") == "system":
        text = strip_replacement_chars(
            (messages[index].get("content", "") or "")
        ).strip()
        if text:
            system_parts.append(text)
        index += 1
    developer_parts = list(system_parts)
    if developer_instructions:
        developer_parts.append(developer_instructions)
    return "\n\n".join(developer_parts), messages[index:]


def is_cancelled(cancel_event: Any) -> bool:
    return bool(
        cancel_event is not None
        and getattr(cancel_event, "is_set", lambda: False)()
    )


def _cancel_error(provider: str, model: str) -> CancelledError:
    return CancelledError(
        "调用已取消", provider=provider, capability="chat", model=model
    )


async def iter_validated_events(
    transport: CliTransport | Any,
    request: CliRequest,
    *,
    provider: str,
) -> AsyncIterator[CliEvent]:
    """Run one transport stream, normalizing failures and empty streams."""
    if is_cancelled(request.cancel_event):
        raise _cancel_error(provider, request.model)
    saw_event = False
    try:
        async with aclosing(transport.stream(request)) as events:
            async for event in events:
                saw_event = True
                if is_cancelled(request.cancel_event):
                    raise _cancel_error(provider, request.model)
                if event.kind == "exit":
                    if event.exit_code not in (None, 0):
                        message = event.error or (
                            f"CLI 进程异常退出（退出码 {event.exit_code}）"
                        )
                        raise UpstreamError(
                            message,
                            provider=provider,
                            capability="chat",
                            model=request.model,
                            code="exit",
                        )
                    return
                yield event
    except CliTransportError as exc:
        error_class = UpstreamError if exc.category == "upstream" else None
        if error_class is None:
            from ..errors import ConfigError

            error_class = ConfigError
        raise error_class(
            str(exc),
            provider=provider,
            capability="chat",
            model=request.model,
            code=exc.code,
        ) from exc
    except (asyncio.CancelledError, GeneratorExit, ProviderError):
        raise
    except Exception as exc:
        raise UpstreamError(
            str(exc) or type(exc).__name__,
            provider=provider,
            capability="chat",
            model=request.model,
        ) from exc

    if is_cancelled(request.cancel_event):
        raise _cancel_error(provider, request.model)
    if not saw_event:
        raise UpstreamError(
            "CLI 未返回任何事件",
            provider=provider,
            capability="chat",
            model=request.model,
            code="empty_stream",
        )
