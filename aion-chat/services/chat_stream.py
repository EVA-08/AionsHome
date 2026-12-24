"""Stream consumption and reply helpers shared by private-chat generation paths.

The send, edit-resend, regenerate and read-stamp flows all use the same visible
chunk filtering, safety consumers, reaction interception and post-reply cleanup.
Keeping them here lets the send orchestration move to ``services.chat_send``
while the remaining routes reuse one implementation.  No FastAPI types are
imported and message SQL goes through ``repositories.chat_repository``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import replace

from chat_runtime import model_chat_idle_timeout, with_current_device_context
from config import SETTINGS, resolve_model_transport_mode
from context_builder import build_ability_block
from database import get_db
from generation_control import current_generation
from intimacy_skill import build_play_prompt
from lounge_visit_commands import LoungeVisitCommandStreamFilter
from message_reactions import (
    broadcast_reaction_update,
    parse_message_reaction_commands,
    record_message_read,
    upsert_message_reaction,
)
from model_errors import MODEL_ERROR_PREFIXES
from realtime_stream_transport import consume_realtime_transport
from repositories import chat_repository as repository
from safe_live_stream import consume_safe_live_stream
from services.chat_attachments import decode_message_attachments
from services.chat_context import export_conversation
from song_gen import SONG_CMD_PATTERN
from stream_safety import (
    CHAT_STREAM_POLICY,
    StreamSafetyResult,
    consume_safe_stream,
)
from tts import TTSStreamer
from web_search import WebCommandStreamFilter
from ws import manager

MOMENT_CMD_PATTERN = re.compile(r'\[MOMENT:(.+?)(?:\|(true|false))?\]')
MEMORY_CMD_PATTERN = re.compile(
    r'\[\s*M[\u200b\u200c\u200d\ufeff]*E[\u200b\u200c\u200d\ufeff]*M[\u200b\u200c\u200d\ufeff]*O[\u200b\u200c\u200d\ufeff]*R[\u200b\u200c\u200d\ufeff]*Y\s*[：:]\s*([^\]]+)\]',
    re.IGNORECASE,
)
SELFIE_CMD_PATTERN = re.compile(r'\[SELFIE:\s*([^\]]+)\]')
DRAW_CMD_PATTERN = re.compile(r'\[DRAW:\s*([^\]]+)\]')
THEATER_STAT_PATTERN = re.compile(r'\[剧场属性[：:]([^\s]+)\s*([+\-＋－]\d+)\]')
THEATER_ITEM_PATTERN = re.compile(r'\[剧场道具[：:]([^\]]+)\]')

# ── 活跃生成任务（用于 abort 取消） ──
active_generations: dict[str, asyncio.Event] = {}  # conv_id → cancel_event


async def _insert_private_ability_block(
    history: list,
    cap_idx: int,
    inject_offset: int,
    *,
    user_name: str,
    ai_name: str,
    model_key: str,
    whisper_mode: bool = False,
    conv_id: str = "",
    excluded_capabilities: set[str] | None = None,
) -> int:
    ability_block = await build_ability_block(
        user_name,
        whisper_mode=whisper_mode,
        model_key=model_key,
        profile_query=next((m.get('content', '') for m in reversed(history)
                            if m.get('role') == 'user' and m.get('_timeline_source') != 'peer_dm'), ''),
        include_kitchen=True,
        include_web_cards=True,
        excluded_capabilities=excluded_capabilities,
    )
    if ability_block:
        history.insert(cap_idx + inject_offset, {"role": "user", "content": ability_block})
        history.insert(cap_idx + inject_offset + 1, {"role": "assistant", "content": "好的，需要时我会使用这些指令。"})
        inject_offset += 2

    if conv_id:
        play_prompt = build_play_prompt(
            "private",
            conv_id,
            "private",
            actor="aion",
            user_name=user_name,
            actor_names=(ai_name, ""),
        )
        if play_prompt:
            history.insert(cap_idx + inject_offset, {"role": "user", "content": play_prompt})
            history.insert(
                cap_idx + inject_offset + 1,
                {"role": "assistant", "content": "收到，我会顺着当前上下文自然发挥。"},
            )
            inject_offset += 2

    before_count = len(history)
    history[:] = with_current_device_context(
        history,
        insert_at=cap_idx + inject_offset,
        add_acknowledgement=True,
    )
    return inject_offset + (len(history) - before_count)


async def _finalize_private_reactions(
    full_text: str,
    *,
    conv_id: str,
    target_user_msg_id: str,
    allow_emoji: bool,
    allow_no_reply: bool,
    queue,
    ai_msg_id: str,
    tts_streamer=None,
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
            state = await upsert_message_reaction("private", target_user_msg_id, "aion", directive.emoji)
            await broadcast_reaction_update("private", conv_id, target_user_msg_id, state, queue=queue)
    if directive.no_reply:
        if target_user_msg_id:
            state = await record_message_read("private", target_user_msg_id, "aion", silent_skip=True)
            await broadcast_reaction_update("private", conv_id, target_user_msg_id, state, queue=queue)
        if tts_streamer is not None:
            await tts_streamer.abort()
        await queue.put({"type": "silent_done", "id": ai_msg_id})
        return None
    return directive.cleaned_text


def _chat_stream_event(model_key: str, full_text: str, chunk: str) -> dict[str, str]:
    return {"type": "chunk", "content": chunk}


async def _emit_chat_visible_chunk(
    _q: asyncio.Queue,
    model_key: str,
    visible_text: str,
    visible_chunk: str,
    tts_streamer: TTSStreamer | None = None,
):
    if not visible_chunk:
        return
    await _q.put(_chat_stream_event(model_key, visible_text, visible_chunk))
    if tts_streamer:
        await tts_streamer.feed_async(visible_chunk)


async def _consume_chat_stream(
    source,
    queue,
    *,
    model_key: str,
    tts_streamer: TTSStreamer | None = None,
) -> tuple[StreamSafetyResult, str]:
    visible_text = ""
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()

    async def on_commit(chunk: str) -> None:
        nonlocal visible_text
        visible_chunk = lounge_filter.feed(stream_filter.feed(chunk))
        if visible_chunk:
            visible_text += visible_chunk
            await _emit_chat_visible_chunk(
                queue,
                model_key,
                visible_text,
                visible_chunk,
                tts_streamer,
            )

    idle_timeout = model_chat_idle_timeout(model_key)
    policy = replace(CHAT_STREAM_POLICY, idle_timeout=idle_timeout) if idle_timeout is not None else CHAT_STREAM_POLICY
    result = await consume_safe_stream(source, policy, on_commit)
    visible_tail = lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()
    if visible_tail:
        visible_text += visible_tail
        await _emit_chat_visible_chunk(
            queue,
            model_key,
            visible_text,
            visible_tail,
            tts_streamer,
        )
    if result.notice:
        notice = f"\n\n[{result.notice}]"
        visible_text += notice
        await queue.put(_chat_stream_event(model_key, visible_text, notice))
    return result, visible_text


async def _consume_safe_chat_stream(
    source,
    queue,
    *,
    model_key: str,
    tts_streamer: TTSStreamer | None = None,
) -> tuple[StreamSafetyResult, str]:
    """Independent safe-live consumer; the legacy consumer above stays intact."""
    visible_text = ""
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()

    async def on_commit(chunk: str) -> None:
        nonlocal visible_text
        visible_chunk = lounge_filter.feed(stream_filter.feed(chunk))
        if visible_chunk:
            visible_text += visible_chunk
            await _emit_chat_visible_chunk(
                queue,
                model_key,
                visible_text,
                visible_chunk,
                tts_streamer,
            )

    result = await consume_safe_live_stream(source, on_commit, idle_timeout=model_chat_idle_timeout(model_key))
    if result.stop_reason is None:
        visible_tail = lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()
        if visible_tail:
            visible_text += visible_tail
            await _emit_chat_visible_chunk(
                queue,
                model_key,
                visible_text,
                visible_tail,
                tts_streamer,
            )
    return result, visible_text


async def _consume_chat_realtime_stream(
    source_factory,
    queue,
    *,
    model_key: str,
    tts_streamer: TTSStreamer | None = None,
    transport_mode: str | None = None,
) -> tuple[StreamSafetyResult, str, bool, bool]:
    mode = transport_mode or resolve_model_transport_mode(model_key)

    async def safe_consumer(source):
        return await _consume_safe_chat_stream(
            source,
            queue,
            model_key=model_key,
            tts_streamer=tts_streamer,
        )

    async def legacy_consumer(source):
        return await _consume_chat_stream(
            source,
            queue,
            model_key=model_key,
            tts_streamer=tts_streamer,
        )

    async def reset_visible():
        await queue.put({"type": "stream_reset"})

    outcome = await consume_realtime_transport(
        mode=mode,
        source_factory=source_factory,
        safe_consumer=safe_consumer,
        legacy_consumer=legacy_consumer,
        reset_visible=reset_visible,
        tts_streamer=tts_streamer,
    )
    return (
        outcome.result,
        outcome.visible_text,
        outcome.used_fallback,
        outcome.manual_retry_required,
    )


async def _save_stopped_chat_reply(conv_id, msg_id, visible_text, result, queue):
    """Persist the checked prefix without executing its unfinished commands."""
    notice = result.notice or "回复已停止，可重试。"
    content = f"{visible_text.strip()}\n\n[{notice}]".strip()
    now = time.time()
    async with get_db() as db:
        await repository.insert_stopped_message(
            db, msg_id=msg_id, conv_id=conv_id, content=content, created_at=now
        )
        await repository.touch_conversation(db, conv_id, now)
        await db.commit()
    scope = current_generation()
    if scope and msg_id in scope.partials:
        scope.partials[msg_id]["saved"] = True
    message = {"id": msg_id, "conv_id": conv_id, "role": "assistant",
               "content": content, "created_at": now, "attachments": []}
    await queue.put({"type": "stream_error", "content": notice, "message": message})
    await manager.broadcast({"type": "msg_created", "data": message})


def _is_ai_error_text(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    if stripped.startswith(MODEL_ERROR_PREFIXES):
        return True
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except Exception:
            return False
        return isinstance(payload, dict) and bool(payload.get("error"))
    return False


def _message_dict_from_row(row) -> dict:
    data = dict(row)
    data["attachments"] = decode_message_attachments(data.get("attachments"))
    return data


def _extract_song_gen_prompt(text: str) -> tuple[str, str | None]:
    match = SONG_CMD_PATTERN.search(text or "")
    cleaned = SONG_CMD_PATTERN.sub("", text or "").strip()
    if not match or not SETTINGS.get("song_gen_enabled", False):
        return cleaned, None
    prompt = match.group(1).strip()
    return cleaned, prompt or None


# ── 异步生图任务 ─────────────────────────────────
async def _do_image_gen(conv_id: str, trigger_msg_id: str, prompt: str, is_selfie: bool, user_references=None):
    from chat_image_delivery import deliver_chat_image

    if await deliver_chat_image(conv_id, prompt, is_selfie, user_references=user_references):
        await export_conversation(conv_id)


# ── 服务端延迟触发监控查看（不再依赖前端 API 调用） ─────
async def _do_song_gen(conv_id: str, trigger_msg_id: str, prompt: str):
    """Generate a song with Gemini Lyria and save it as a new assistant message."""
    from song_gen import generate_song

    try:
        result = await generate_song(prompt)
        if result:
            now = time.time()
            song_msg_id = f"msg_{int(now*1000)}_song"
            title = result.get("title") or "AI 生成歌曲"
            attachment = {
                "type": "generated_song",
                "url": result.get("url"),
                "title": title,
                "mime_type": result.get("mime_type", "audio/mpeg"),
                "model": result.get("model", "lyria-3-pro-preview"),
            }
            if result.get("lyrics"):
                attachment["lyrics"] = result["lyrics"]
            if result.get("prompt"):
                attachment["prompt"] = result["prompt"]
            if result.get("text"):
                attachment["description"] = result["text"]
            att_list = [attachment]
            att_json = json.dumps(att_list, ensure_ascii=False)
            content = f"为你写的歌《{title}》"
            async with get_db() as db:
                await repository.insert_assistant_message(
                    db,
                    msg_id=song_msg_id,
                    conv_id=conv_id,
                    content=content,
                    created_at=now,
                    attachments_json=att_json,
                )
                await repository.touch_conversation(db, conv_id, now)
                await db.commit()
            song_msg = {
                "id": song_msg_id,
                "conv_id": conv_id,
                "role": "assistant",
                "content": content,
                "created_at": now,
                "attachments": att_list,
            }
            await manager.broadcast({"type": "msg_created", "data": song_msg})
            await manager.broadcast({"type": "song_gen_done", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id, "song_msg_id": song_msg_id}})
            await export_conversation(conv_id)
            print(f"[song_gen] Song message created: {song_msg_id}")
        else:
            await manager.broadcast({"type": "song_gen_failed", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id}})
            print("[song_gen] Song generation failed")
    except Exception as e:
        print(f"[song_gen] Async song generation error: {e}")
        await manager.broadcast({"type": "song_gen_failed", "data": {"conv_id": conv_id, "trigger_msg_id": trigger_msg_id}})
