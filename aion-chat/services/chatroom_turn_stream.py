"""Stream consumption, failure persistence and reaction finalization for chatroom turns.

Moved verbatim from ``routes.chatroom.legacy`` (ticket #87).  This module is
part of the service layer: it imports no FastAPI types.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from functools import wraps

import httpx

from ai_providers import CLI_STATUS_PREFIX, model_chat_idle_timeout
from chatroom import get_chatroom_names
from config import resolve_model_transport_mode
from context_builder import (
    META_TAG_PATTERN,
    PRIVATE_WHISPER_CMD_PATTERN,
    strip_tool_commands,
)
from generation_control import current_generation
from lounge_visit_commands import LoungeVisitCommandStreamFilter
from message_reactions import (
    broadcast_reaction_update,
    parse_message_reaction_commands,
    record_message_read,
    upsert_message_reaction,
)
from realtime_stream_transport import consume_realtime_transport
from safe_live_stream import KnownCommandStreamFilter, consume_safe_live_stream
from schedule import (
    ALARM_CMD,
    MONITOR_CMD,
    REMINDER_CMD,
    SCHEDULE_DEL_CMD,
    SCHEDULE_LIST_CMD,
)
from services.chatroom_messages import save_message as _save_msg
from stream_safety import (
    CHAT_STREAM_POLICY,
    StreamSafetyResult,
    consume_safe_stream,
)
from tts import TTSStreamer
from web_search import WebCommandStreamFilter


TRANSFER_CMD_PATTERN = re.compile(r'\[转账(?:给([^：:]+?))?[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]')
ORPHAN_HOME_ARGS_PATTERN = re.compile(
    r'(?im)^\s*[^\n\[]+\|(?:mode|hvac_mode|temperature|temp|fan_mode|fan|swing_mode|swing)\s*=[^\n\]]*\]?\s*$'
)

def _name_for_identity(identity: str) -> str:
    user_name, ai_name, connor_name = get_chatroom_names()
    return {"user": user_name, "aion": ai_name, "connor": connor_name}.get(identity, identity)


async def _consume_chatroom_stream(
    source,
    queue,
    *,
    chunk_type: str,
    model_key: str = "",
) -> StreamSafetyResult:
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()

    async def on_commit(chunk: str) -> None:
        visible = lounge_filter.feed(stream_filter.feed(chunk))
        if visible:
            await queue.put({"type": chunk_type, "content": visible})

    idle_timeout = model_chat_idle_timeout(model_key)
    policy = replace(CHAT_STREAM_POLICY, idle_timeout=idle_timeout) if idle_timeout is not None else CHAT_STREAM_POLICY
    result = await consume_safe_stream(source, policy, on_commit)
    visible_tail = lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()
    if visible_tail:
        await queue.put({"type": chunk_type, "content": visible_tail})
    if result.notice:
        await queue.put({
            "type": chunk_type,
            "content": f"\n\n[{result.notice}]",
        })
    return result


async def _consume_safe_chatroom_stream(
    source,
    queue,
    *,
    chunk_type: str,
    model_key: str = "",
    tts_streamer: TTSStreamer | None = None,
    read_private_whispers: bool = False,
) -> tuple[StreamSafetyResult, str]:
    visible_text = ""
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()
    display_filter = KnownCommandStreamFilter()

    async def on_commit(chunk: str) -> None:
        nonlocal visible_text
        speech = lounge_filter.feed(stream_filter.feed(chunk))
        visible = display_filter.feed(speech) if read_private_whispers else speech
        if visible:
            visible_text += visible
            await queue.put({"type": chunk_type, "content": visible})
        if tts_streamer:
            await tts_streamer.feed_async(PRIVATE_WHISPER_CMD_PATTERN.sub(r"\1", speech))

    result = await consume_safe_live_stream(
        source, on_commit, idle_timeout=model_chat_idle_timeout(model_key),
        preserve_private_whispers=read_private_whispers and tts_streamer is not None,
    )
    if result.stop_reason is None:
        visible_tail = lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()
        if visible_tail:
            visible_text += visible_tail
            await queue.put({"type": chunk_type, "content": visible_tail})
            if tts_streamer:
                await tts_streamer.feed_async(visible_tail)
    return result, visible_text


async def _consume_chatroom_realtime_stream(
    source_factory,
    queue,
    *,
    chunk_type: str,
    model_key: str = "",
    tts_streamer: TTSStreamer | None = None,
    transport_mode: str | None = None,
    read_private_whispers: bool = False,
):
    mode = transport_mode or resolve_model_transport_mode(model_key)
    failed_prefix = ""

    async def checked_source():
        source = source_factory()
        try:
            async for chunk in source:
                # Some providers return errors as text instead of raising.
                detail = _chatroom_provider_error(chunk)
                if detail:
                    raise RuntimeError(detail)
                yield chunk
        except httpx.TimeoutException as exc:
            raise RuntimeError(f"请求超时：{str(exc) or type(exc).__name__}") from exc
        finally:
            if hasattr(source, "aclose"):
                await source.aclose()

    async def safe_consumer(source):
        nonlocal failed_prefix
        result, visible = await _consume_safe_chatroom_stream(
            source,
            queue,
            chunk_type=chunk_type,
            model_key=model_key,
            tts_streamer=tts_streamer,
            read_private_whispers=read_private_whispers,
        )
        if result.stop_reason:
            failed_prefix = visible
        return result, visible

    async def legacy_consumer(source):
        nonlocal failed_prefix
        result = await _consume_chatroom_stream(source, queue, chunk_type=chunk_type, model_key=model_key)
        if result.stop_reason and result.committed_text:
            failed_prefix = result.committed_text
        return result, ""

    async def reset_visible():
        reset_type = "connor_reset" if chunk_type == "connor_chunk" else "aion_reset"
        await queue.put({"type": reset_type})

    outcome = await consume_realtime_transport(
        mode=mode,
        source_factory=checked_source,
        safe_consumer=safe_consumer,
        legacy_consumer=legacy_consumer,
        reset_visible=reset_visible,
        tts_streamer=tts_streamer,
    )
    if outcome.result.stop_reason or outcome.manual_retry_required:
        if tts_streamer:
            tts_streamer.cancel()
        # The shared retry transport clears failed output. Keep the received
        # prefix here so the chatroom can persist it together with the reason.
        outcome = replace(outcome, result=replace(outcome.result,
            committed_text=outcome.result.committed_text or failed_prefix))
    return outcome


def _chatroom_provider_error(chunk: str) -> str:
    text = str(chunk or "").strip()
    if re.match(r"^\[(?:[^\]\n]*错误|[^\]\n]*error)[^\]\n]*\]", text, re.I):
        return text
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return ""
    if isinstance(payload, dict) and payload.get("error"):
        return text
    return ""


def _chatroom_reply_failure_text(sender: str, reason: str | None = None) -> str:
    """Build a short, configured-name notice for a reply that produced no message."""
    label = _name_for_identity(sender)
    detail = str(reason or "").strip()
    lowered = detail.lower()
    if "timeout" in lowered or "timed out" in lowered or "超时" in detail:
        if lowered in {"timeout", "request timeout", "idle_timeout", "total_timeout"}:
            return f"{label} 本次回复超时，请重试。"
        return f"{label} 本次回复超时：{detail}"
    if not detail or lowered in {"empty", "empty_response", "no_content"}:
        return f"{label} 本次没有成功返回回复，请重试。"
    detail = {"transport": "连接中断", "quality": "返回内容异常，回复已停止",
              "length": "回复超过输出长度限制", "repetition": "检测到持续重复，回复已停止"}.get(lowered, detail)
    return f"{label} 本次回复失败：{detail}"


async def _save_chatroom_reply_failure(
    room_id: str,
    sender: str,
    queue: asyncio.Queue,
    reason: str | None = None,
    *,
    partial_text: str = "",
    msg_id: str | None = None,
) -> dict:
    """Keep a failed reply under its AI sender so it can be regenerated, without TTS."""
    content = _chatroom_reply_failure_text(sender, reason)
    partial_text = _visible_chatroom_text(KnownCommandStreamFilter().feed(partial_text)).strip()
    if partial_text:
        content = f"{partial_text}\n\n[{content}]"
    message = await _save_msg(
        room_id,
        sender,
        content,
        msg_id=msg_id,
        attachments=[{"type": "chatroom_reply_failure", "sender": sender}],
        auto_tts=False,
    )
    await queue.put({"type": f"{sender}_failed", "content": content, "message": message})
    return message


async def _save_chatroom_generation_failure(room_id: str, queue: asyncio.Queue, error=None) -> dict:
    """Persist an unexpected request-level failure and its diagnostic."""
    detail = str(error or "").strip() or (type(error).__name__ if error else "")
    content = f"本次回复失败：{detail}" if detail else "本次回复失败，请重试。"
    message = await _save_msg(
        room_id,
        "system",
        content,
        attachments=[{"type": "chatroom_reply_failure"}],
        auto_tts=False,
    )
    await queue.put({"type": "error", "content": content, "message": message})
    return message


def _chatroom_reply_guard(sender):
    """Bound prompt preparation too, and let the other participant continue."""
    def decorate(function):
        @wraps(function)
        async def wrapped(room_id, *args, **kwargs):
            queue = kwargs.get("_q")
            if queue is None:
                queue = next(arg for arg in args if isinstance(arg, asyncio.Queue))
            scope = current_generation()
            previous_ids = set(scope.partials) if scope else set()
            try:
                async with asyncio.timeout(960):
                    return await function(room_id, *args, **kwargs)
            except Exception as exc:
                reason = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else (str(exc) or type(exc).__name__)
                partial = next((p for key, p in reversed(list(scope.partials.items()))
                                if key not in previous_ids and p["sender"] == sender
                                and not p.get("saved")), {}) if scope else {}
                await _save_chatroom_reply_failure(room_id, sender, queue, reason,
                    partial_text=partial.get("content", ""), msg_id=partial.get("id"))
                return kwargs.get("digest_result")
        return wrapped
    return decorate


def _visible_chatroom_text(text: str) -> str:
    """Remove local tool protocol tags and malformed HOME remnants from chatroom replies."""
    if not text:
        return ""

    transfers: list[str] = []

    def _hold_transfer(match: re.Match) -> str:
        transfers.append(match.group(0))
        return f"__AION_CHATROOM_TRANSFER_{len(transfers) - 1}__"

    cleaned = TRANSFER_CMD_PATTERN.sub(_hold_transfer, text)
    cleaned = strip_tool_commands(cleaned)
    for pat in (ALARM_CMD, REMINDER_CMD, MONITOR_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD):
        cleaned = pat.sub("", cleaned)
    cleaned = ORPHAN_HOME_ARGS_PATTERN.sub("", cleaned)
    cleaned = META_TAG_PATTERN.sub("", cleaned).strip()

    for idx, transfer in enumerate(transfers):
        cleaned = cleaned.replace(f"__AION_CHATROOM_TRANSFER_{idx}__", transfer)
    return cleaned.strip()


def _process_voice_attachments(history: list):
    """转写注入 content；最近一次真人发言的音频保留至下一次真人发言。"""
    # 群聊时间线把 AI 发言也包装成 user；一轮中的另一位 AI 回复不能消耗音频。
    keep_idx = -1
    for i in range(len(history) - 1, -1, -1):
        if history[i].get("_timeline_sender", history[i].get("role")) == "user":
            keep_idx = i
            break

    for i, msg in enumerate(history):
        atts = msg.get("attachments", [])
        if not atts:
            continue
        is_kept = (i == keep_idx)
        media_transcripts = []
        non_media_atts = []
        for att in atts:
            if isinstance(att, dict) and att.get("type") == "voice":
                transcript = att.get("transcript", "")
                if transcript:
                    media_transcripts.append(f"[语音消息] {transcript}")
                if is_kept:
                    non_media_atts.append(att)  # Preserve voice type for WebM/MP4 audio containers.
            elif isinstance(att, dict) and att.get("type") == "video_clip":
                transcript = att.get("transcript", "")
                if transcript:
                    media_transcripts.append(f"[视频通话] {transcript}")
                if is_kept:
                    non_media_atts.append(att.get("url", ""))
            else:
                non_media_atts.append(att)
        if media_transcripts:
            vt = "\n".join(media_transcripts)
            orig = msg["content"].strip() if msg.get("content") else ""
            msg["content"] = vt + (f"\n{orig}" if orig else "")
        if non_media_atts:
            msg["attachments"] = non_media_atts
        else:
            msg.pop("attachments", None)


async def _finalize_chatroom_reactions(
    full_text: str,
    *,
    room_id: str,
    actor: str,
    target_user_msg_id: str,
    allow_emoji: bool,
    allow_no_reply: bool,
    queue,
    live_tts=None,
    emitted_emoji: list[str] | None = None,
) -> str | None:
    directive = parse_message_reaction_commands(
        full_text,
        allow_emoji=allow_emoji,
        allow_no_reply=allow_no_reply,
    )
    if directive.emoji and target_user_msg_id:
        already = emitted_emoji[0] if emitted_emoji else ""
        if already != directive.emoji:
            state = await upsert_message_reaction("chatroom", target_user_msg_id, actor, directive.emoji)
            await broadcast_reaction_update("chatroom", room_id, target_user_msg_id, state, queue=queue)
    if directive.no_reply:
        if target_user_msg_id:
            state = await record_message_read("chatroom", target_user_msg_id, actor, silent_skip=True)
            await broadcast_reaction_update("chatroom", room_id, target_user_msg_id, state, queue=queue)
        if live_tts is not None:
            await live_tts.abort()
        await queue.put({"type": f"{actor}_done", "message": None, "silent": True})
        return None
    return directive.cleaned_text
