"""Chatroom regenerate, edit-resend and abort orchestration.

Moved from ``routes.chatroom.legacy`` (ticket #88).  The route layer in
``routes.chatroom.ai_turns`` parses the request and wraps the returned queue in
an SSE response.  This module owns the message rewrite/delete SQL calls through
``repositories.chatroom_repository`` and reuses the AI-turn reply helpers; it
imports no FastAPI types and contains no SQL.
"""

from __future__ import annotations

import asyncio
import time

from active_window_state import record_chatroom_active
from camera import cam
from database import get_db
from generation_control import (
    GenerationQueue,
    cancel_generation,
    spawn_generation_task,
)
from message_reactions import (
    broadcast_reaction_update,
    clear_message_reactions_and_reads,
)
from repositories import chatroom_repository as repository
from services.chat_attachments import decode_message_attachments
from services.chatroom_ai_turns import _connor_enabled, _is_manual_group_reply_mode
from services.chatroom_messages import load_room_and_messages as _load_room_and_messages
from services.chatroom_replies import (
    _generate_connor_reply,
    _generate_group_replies,
    _reply_aion,
    _reply_connor,
)
from services.chatroom_turn_stream import _save_chatroom_generation_failure
from services.connor import _resolve_aion_chat_model, _resolve_connor_chat_model
from sync_events import broadcast_synced
from ws import manager


async def abort_generation(room_id: str, generation_id: str | None = None):
    """Cancel the owned chatroom generation for a room."""
    return await cancel_generation("chatroom", room_id, generation_id)


async def edit_resend_message(msg_id: str, body):
    """编辑用户消息后重发：更新内容，删除后续消息，再按房间类型重新生成回复。"""
    async with get_db() as db:
        orig = await repository.get_message(db, msg_id)
        if not orig:
            return {"error": "message not found"}
        if orig["sender"] != "user":
            return {"error": "only user messages can be edited"}
        room_id = orig["room_id"]
        msg_created_at = orig["created_at"]
        resent_at = time.time()
        later_ids = await repository.message_ids_after(db, room_id, msg_created_at)
        await repository.delete_messages_after(db, room_id, msg_created_at)
        await repository.update_message_content_and_created_at(
            db, msg_id, content=body.content, created_at=resent_at
        )
        await repository.touch_room(db, room_id, resent_at)
        cleared_ids = [msg_id] + later_ids
        await clear_message_reactions_and_reads(db, "chatroom", cleared_ids)
        await db.commit()

    updated = dict(orig)
    updated["content"] = body.content
    updated["created_at"] = resent_at
    updated["reactions"] = []
    updated["read_receipts"] = []
    updated["attachments"] = decode_message_attachments(updated.get("attachments"))
    await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": updated})
    await broadcast_reaction_update("chatroom", room_id, msg_id, {"reactions": [], "read_receipts": []})
    for later_id in later_ids:
        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": later_id, "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    if room_type == "connor_1v1" and not _connor_enabled():
        return {"error": "第二 AI 已关闭"}
    await record_chatroom_active(room_id, room_type)
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
    context_limit = room.get("context_minutes", 30)
    if room_type == "group":
        cam.reset_patrol_timer()

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == "connor_1v1":
                if not _connor_enabled():
                    return
                await _generate_connor_reply(
                    room_id, room, msgs, _q, context_limit,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=connor_from_pool,
                )
            elif _is_manual_group_reply_mode():
                return
            else:
                await _generate_group_replies(
                    room_id, room, msgs, model_key, connor_model_key, _q, context_limit,
                    tts_enabled=body.tts_enabled,
                    tts_aion_voice=body.tts_aion_voice,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    aion_from_pool=aion_from_pool,
                    connor_from_pool=connor_from_pool,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q


async def regenerate_message(msg_id: str, body):
    """重新生成一条 AI 消息：仅删除该条 AI 消息，保留其后的其他消息，再让同一位 AI 重答。"""
    async with get_db() as db:
        target = await repository.get_message(db, msg_id)
        if not target:
            return {"error": "message not found"}
        sender = str(target["sender"] or "").strip().lower()
        if sender not in ("aion", "connor"):
            return {"error": "only AI messages can be regenerated"}
        if sender == "connor" and not _connor_enabled():
            return {"error": "第二 AI 已关闭"}
        room_id = target["room_id"]
        await repository.delete_message(db, msg_id)
        await clear_message_reactions_and_reads(db, "chatroom", [msg_id])
        await repository.touch_room(db, room_id, time.time())
        await db.commit()

    await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": msg_id, "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    if room_type == "group":
        cam.reset_patrol_timer()
    context_limit = room.get("context_minutes", 30)
    query_text = msgs[-1]["content"] if msgs else ""
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == "connor_1v1":
                if not _connor_enabled():
                    return
                await _generate_connor_reply(
                    room_id, room, msgs, _q, context_limit,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=connor_from_pool,
                    allow_no_reply_override=False,
                )
            elif sender == "aion":
                await _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=aion_from_pool,
                    allow_no_reply_override=False,
                )
            else:
                await _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=connor_from_pool,
                    allow_no_reply_override=False,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q
