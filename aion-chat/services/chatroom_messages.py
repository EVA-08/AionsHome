"""Business operations for chatroom messages.

Message CRUD, search, before/after windows, feedback, reactions, read stamps
and the shared save path live here.  Every chatroom-message SQL statement goes
through ``repositories.chatroom_repository``; this module imports no FastAPI
types, so request parsing and ``HTTPException`` mapping stay in
``routes.chatroom.messages``.
"""

from __future__ import annotations

import json
import time

from chatroom import connor_1v1_on_message, load_chatroom_config
from context_builder import extract_image_command
from database import get_db
from generation_control import current_generation
from link_preview import build_link_preview_attachments, strip_urls_for_message
from message_dedup import reserve_message_ingress
from message_reactions import (
    attach_reactions_to_messages,
    broadcast_reaction_update,
    clear_message_reactions_and_reads,
    record_message_read,
    remove_message_read,
    remove_message_reaction,
    upsert_message_reaction,
)
from peer_dm import ROOM_ID as PEER_ROOM_ID
from repositories import chatroom_repository as repository
from sync_events import broadcast_synced
from tts import synthesize_message_tts_later
from band_commands import with_band_vibration_attachment
from ws import manager


def _dedupe_chatroom_attachments(items: list) -> list:
    seen = set()
    out = []
    for item in items or []:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True) if isinstance(item, dict) else str(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def _with_link_previews(content: str, attachments: list | None, *, resolve_xhs: bool = False) -> list:
    att_list = _dedupe_chatroom_attachments(list(attachments or []))
    if resolve_xhs:
        try:
            from xhs.share import build_xhs_share_attachments
            xhs_cards = await build_xhs_share_attachments(content, att_list, shared_by="user")
            if xhs_cards:
                att_list = _dedupe_chatroom_attachments(att_list + xhs_cards)
        except Exception as exc:
            print(f"[xhs_lite] chatroom share resolve failed: {exc}")
    previews = await build_link_preview_attachments(content, att_list)
    return _dedupe_chatroom_attachments(att_list + previews)


def _chatroom_auto_tts_voice(sender: str) -> str:
    if sender not in ("aion", "connor"):
        return ""
    cfg = load_chatroom_config()
    if not cfg.get("tts_enabled"):
        return ""
    key = "tts_aion_voice" if sender == "aion" else "tts_connor_voice"
    return (cfg.get(key) or "").strip()


def _chatroom_msg_from_row(row) -> dict:
    msg = dict(row)
    try:
        msg["attachments"] = json.loads(msg.get("attachments") or "[]") if msg.get("attachments") else []
    except Exception:
        msg["attachments"] = []
    return msg


def _chatroom_message_dict(row) -> dict:
    d = dict(row)
    if d.get("room_id") != PEER_ROOM_ID and d["sender"] in ("connor", "aion"):
        # Older scheduled replies can contain an unprocessed image command.
        d["content"], _, _ = extract_image_command(d["content"] or "")
    d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
    return d


def _like_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def list_messages(room_id: str, *, limit: int, before: float | None = None) -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_messages(db, room_id, limit=limit, before=before)
        result = [_chatroom_message_dict(r) for r in rows]
        await attach_reactions_to_messages(db, "chatroom", result)
        return result


async def search_messages(room_id: str, *, query: str, limit: int) -> dict:
    keyword = query.strip()
    if not keyword:
        return {"items": []}
    like = f"%{_like_escape(keyword)}%"
    async with get_db() as db:
        rows = await repository.search_messages(db, room_id, pattern=like, limit=limit)
    return {"items": [_chatroom_message_dict(r) for r in rows]}


async def messages_around(
    room_id: str,
    msg_id: str,
    *,
    before_count: int,
    after_count: int,
) -> dict:
    async with get_db() as db:
        target = await repository.get_message_in_room(db, room_id, msg_id)
        if not target:
            return {"ok": False, "error": "message not found", "messages": []}
        target_ts = target["created_at"]
        older_rows = await repository.messages_before(
            db,
            room_id,
            target_ts=target_ts,
            msg_id=msg_id,
            limit=before_count + 1,
        )
        newer_rows = await repository.messages_after(
            db,
            room_id,
            target_ts=target_ts,
            limit=after_count,
        )
        older_rows.reverse()
        messages = [_chatroom_message_dict(r) for r in older_rows + newer_rows]
        await attach_reactions_to_messages(db, "chatroom", messages)

    return {
        "ok": True,
        "target_id": msg_id,
        "messages": messages,
        "has_more_older": len(older_rows) >= before_count + 1,
    }


async def get_message(msg_id: str):
    async with get_db() as db:
        return await repository.get_message(db, msg_id)


async def get_message_identity(msg_id: str):
    async with get_db() as db:
        return await repository.get_message_identity(db, msg_id)


async def get_message_for_feedback(msg_id: str):
    async with get_db() as db:
        return await repository.get_message_with_room_type(db, msg_id)


async def delete_message(msg_id: str) -> None:
    async with get_db() as db:
        row = await repository.get_message(db, msg_id)
        if row:
            await repository.delete_message(db, msg_id)
            await clear_message_reactions_and_reads(db, "chatroom", [msg_id])
            await db.commit()
            await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": msg_id, "room_id": row["room_id"]}})


async def update_message_content(msg_id: str, content: str, *, row) -> dict:
    async with get_db() as db:
        await repository.update_message_content(db, msg_id, content)
        await db.commit()
        data = _chatroom_message_dict(row)
        data["content"] = content
    await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": data})
    return data


async def update_feedback(
    msg_id: str,
    rating: str,
    reason: str,
    *,
    existing_created_at: float | None,
) -> dict:
    now = time.time()
    created_at = existing_created_at or now
    async with get_db() as db:
        await repository.set_message_feedback(
            db,
            msg_id,
            rating=rating,
            reason=reason,
            created_at=created_at,
            updated_at=now,
        )
        await db.commit()
        updated = await repository.get_message(db, msg_id)
        data = _chatroom_message_dict(updated)
        await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": data})
    return data


async def set_user_reaction(msg_id: str, room_id: str, emoji: str) -> dict:
    state = await upsert_message_reaction("chatroom", msg_id, "user", emoji)
    await broadcast_reaction_update("chatroom", room_id, msg_id, state)
    return state


async def clear_user_reaction(msg_id: str, room_id: str) -> dict:
    state = await remove_message_reaction("chatroom", msg_id, "user")
    await broadcast_reaction_update("chatroom", room_id, msg_id, state)
    return state


async def clear_user_read(msg_id: str, room_id: str) -> dict:
    state = await remove_message_read("chatroom", msg_id, "user")
    await broadcast_reaction_update("chatroom", room_id, msg_id, state)
    return state


async def mark_user_read(msg_id: str, room_id: str) -> dict:
    state = await record_message_read("chatroom", msg_id, "user", silent_skip=True)
    await broadcast_reaction_update("chatroom", room_id, msg_id, state)
    return state


async def load_room_and_messages(room_id: str, limit: int = 50) -> tuple[dict, list[dict]]:
    """加载房间信息和最近消息"""
    async with get_db() as db:
        room = await repository.get_room(db, room_id)
        if not room:
            return None, []
        room = dict(room)
        rows = await repository.recent_messages(db, room_id, limit)
        msgs = [_chatroom_message_dict(r) for r in rows]
    return room, msgs


async def save_message(
    room_id: str,
    sender: str,
    content: str,
    msg_id: str = None,
    attachments: list = None,
    *,
    auto_tts: bool = True,
    reasoning_content: str = "",
    model_key: str = "",
    dedupe_key: str | None = None,
    dedupe_target_type: str = "chatroom",
    dedupe_target_id: str = "",
    reading_notice: str = "",
) -> dict:
    """保存消息到数据库"""
    now = time.time()
    if not msg_id:
        msg_id = f"cm_{int(now * 1000)}_{sender[:1]}"
    att_list = attachments or []
    if sender != "system":
        att_list = await _with_link_previews(content, att_list, resolve_xhs=(sender == "user"))
        if sender == "user":
            from xhs.types import strip_xhs_share_text
            content = strip_xhs_share_text(content, att_list)
        elif sender in ("aion", "connor"):
            content = strip_urls_for_message(content)
    else:
        att_list = _dedupe_chatroom_attachments(list(att_list))
    att_list = await with_band_vibration_attachment(msg_id, att_list)
    att_json = json.dumps(att_list, ensure_ascii=False) if att_list else "[]"
    duplicate_msg = None
    notice_event = None
    async with get_db() as db:
        if dedupe_key:
            duplicate = await reserve_message_ingress(
                db,
                dedupe_key=dedupe_key,
                target_type=dedupe_target_type,
                target_id=dedupe_target_id or room_id,
                message_id=msg_id,
                now=now,
            )
            if duplicate:
                row = await repository.get_message(db, duplicate.get("message_id", ""))
                if row:
                    duplicate_msg = _chatroom_msg_from_row(row)
                    duplicate_msg["duplicate"] = True
                else:
                    await repository.delete_dedupe_key(db, dedupe_key)
                    duplicate = await reserve_message_ingress(
                        db,
                        dedupe_key=dedupe_key,
                        target_type=dedupe_target_type,
                        target_id=dedupe_target_id or room_id,
                        message_id=msg_id,
                        now=now,
                    )
        if not duplicate_msg:
            if reading_notice:
                from autonomy.reading import insert_reading_notice
                notice_event = await insert_reading_notice(db, reading_notice, msg_id, now, room_id=room_id)
            cols = await repository.message_columns(db)
            await repository.insert_message(
                db,
                msg_id=msg_id,
                room_id=room_id,
                sender=sender,
                content=content,
                attachments_json=att_json,
                reasoning_content=reasoning_content,
                model_key=model_key,
                now=now,
                include_model_key="model_key" in cols,
            )
            await repository.touch_room(db, room_id, now)
        await db.commit()
    if duplicate_msg:
        return duplicate_msg
    if notice_event:
        await manager.broadcast(notice_event)
    scope = current_generation()
    if scope and msg_id in scope.partials:
        scope.partials[msg_id]["saved"] = True
    msg = {"id": msg_id, "room_id": room_id, "sender": sender, "content": content,
           "created_at": now, "attachments": att_list, "reasoning_content": reasoning_content,
           "model_key": model_key or ""}
    await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": msg})

    if auto_tts and content.strip():
        voice = _chatroom_auto_tts_voice(sender)
        if voice:
            synthesize_message_tts_later(msg_id, content, voice, manager)

    # Connor 相关消息产生时重置自动总结计时器（私聊和群聊都触发）
    async with get_db() as _db:
        room = await repository.get_room_type(_db, room_id)
        if room and room["type"] in ("connor_1v1", "group"):
            connor_1v1_on_message()

    return msg
