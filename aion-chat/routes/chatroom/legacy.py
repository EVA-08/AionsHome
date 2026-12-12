"""Chatroom routes not yet moved: abort, intimacy and edit/regenerate.

Ticket #87 moved send / single reply / AI chat / generation status into
``routes.chatroom.ai_turns`` and the turn services; ticket #89 moved ambient
voice to the same submodules.  Abort, intimacy and edit/regenerate stay here
for ticket #26 (chatroom message actions).  Route submodules do HTTP only; the
remaining edit/regenerate SQL moves in that later ticket.
"""

import json
import time
import asyncio

import aiosqlite
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from active_window_state import record_chatroom_active
from camera import cam
from config import default_model_key
from database import get_db
from generation_control import (
    cancel_generation,
    cancellable,
    GenerationQueue,
    spawn_generation_task,
    stream_generation_queue,
)
from intimacy_skill import (
    get_card_preview as get_intimacy_preview,
    get_state as get_intimacy_state,
    set_enabled as set_intimacy_enabled,
    start_session as start_intimacy_session,
)
from message_reactions import (
    broadcast_reaction_update,
    clear_message_reactions_and_reads,
)
from services.chatroom_ai_turns import (
    _is_manual_group_reply_mode,
    _save_cancelled_reply,
)
from services.chatroom_messages import (
    load_room_and_messages as _load_room_and_messages,
    save_message as _save_msg,
)
from services.chatroom_replies import (
    _generate_connor_reply,
    _generate_group_replies,
    _reply_aion,
    _reply_connor,
)
from services.chatroom_turn_stream import _save_chatroom_generation_failure
from services.connor import (
    _resolve_aion_chat_model,
    _resolve_aion_model,
    _resolve_connor_chat_model,
    _resolve_connor_model,
    _stream_connor_model,
)
from sync_events import broadcast_synced
from ws import manager


router = APIRouter()


class IntimacyToggle(BaseModel):
    enabled: bool


class MsgEditResend(BaseModel):
    content: str
    model: str = Field(default_factory=default_model_key)
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class MsgRegenerate(BaseModel):
    model: str = Field(default_factory=default_model_key)
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


@router.post("/rooms/{room_id}/abort")
async def abort_generation(room_id: str, generation_id: str | None = Query(None, max_length=128)):
    return await cancel_generation("chatroom", room_id, generation_id)


@router.get("/rooms/{room_id}/intimacy")
async def get_room_intimacy(room_id: str):
    return get_intimacy_state("room", room_id)


@router.get("/rooms/{room_id}/intimacy/preview")
async def get_room_intimacy_preview(room_id: str):
    return get_intimacy_preview("room", room_id)


@router.put("/rooms/{room_id}/intimacy")
async def update_room_intimacy(room_id: str, body: IntimacyToggle):
    return set_intimacy_enabled("room", room_id, body.enabled)


@router.post("/rooms/{room_id}/intimacy/start")
async def start_room_intimacy(room_id: str):
    room, _messages = await _load_room_and_messages(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="room not found")
    mode = "group" if room.get("type") == "group" else "private"
    try:
        return start_intimacy_session("room", room_id, mode)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/messages/{msg_id}/edit-resend")
@cancellable("chatroom", _save_cancelled_reply)
async def edit_resend_chatroom_message(msg_id: str, body: MsgEditResend):
    """编辑用户消息后重发：更新内容，删除后续消息，再按房间类型重新生成回复。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        orig = await cur.fetchone()
        if not orig:
            return {"error": "message not found"}
        if orig["sender"] != "user":
            return {"error": "only user messages can be edited"}
        room_id = orig["room_id"]
        msg_created_at = orig["created_at"]
        resent_at = time.time()
        cur2 = await db.execute(
            "SELECT id FROM chatroom_messages WHERE room_id=? AND created_at>?",
            (room_id, msg_created_at),
        )
        later_msgs = await cur2.fetchall()
        await db.execute("DELETE FROM chatroom_messages WHERE room_id=? AND created_at>?", (room_id, msg_created_at))
        await db.execute(
            "UPDATE chatroom_messages SET content=?, created_at=? WHERE id=?",
            (body.content, resent_at, msg_id),
        )
        await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (resent_at, room_id))
        cleared_ids = [msg_id] + [lm["id"] for lm in later_msgs]
        await clear_message_reactions_and_reads(db, "chatroom", cleared_ids)
        await db.commit()

    updated = dict(orig)
    updated["content"] = body.content
    updated["created_at"] = resent_at
    updated["reactions"] = []
    updated["read_receipts"] = []
    try:
        updated["attachments"] = json.loads(updated.get("attachments") or "[]") if updated.get("attachments") else []
    except Exception:
        updated["attachments"] = []
    await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": updated})
    await broadcast_reaction_update("chatroom", room_id, msg_id, {"reactions": [], "read_receipts": []})
    for lm in later_msgs:
        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": lm["id"], "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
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

    return StreamingResponse(
        stream_generation_queue(_q),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/messages/{msg_id}/regenerate")
@cancellable("chatroom", _save_cancelled_reply)
async def regenerate_chatroom_message(msg_id: str, body: MsgRegenerate):
    """重新生成一条 AI 消息：删除该消息及其后的消息，再让同一位 AI 重答。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        target = await cur.fetchone()
        if not target:
            return {"error": "message not found"}
        if target["sender"] not in ("aion", "connor"):
            return {"error": "only AI messages can be regenerated"}
        room_id = target["room_id"]
        msg_created_at = target["created_at"]
        cur2 = await db.execute(
            "SELECT id FROM chatroom_messages WHERE room_id=? AND created_at>=?",
            (room_id, msg_created_at),
        )
        later_msgs = await cur2.fetchall()
        await db.execute("DELETE FROM chatroom_messages WHERE room_id=? AND created_at>=?", (room_id, msg_created_at))
        await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (time.time(), room_id))
        await db.commit()

    for lm in later_msgs:
        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": lm["id"], "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    context_limit = room.get("context_minutes", 30)
    query_text = msgs[-1]["content"] if msgs else ""
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if target["sender"] == "aion":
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

    return StreamingResponse(
        stream_generation_queue(_q),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
