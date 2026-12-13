"""Shared chatroom-turn helpers: system-message bubbles and attachment builders.

Moved verbatim out of ``services.chatroom_turn_commands`` so the command
processor stays a cohesive unit.  No FastAPI imports; SQL goes through
``repositories.chatroom_repository``.
"""

from __future__ import annotations

import asyncio
import json
import time

from context_builder import append_message_meta
from database import get_db
from memory import (
    _pack_embedding,
    get_embedding,
    memory_kind_for_type,
    memory_kind_label,
)
from repositories import chatroom_repository as repository
from services.chatroom_turn_stream import _name_for_identity
from sync_events import broadcast_synced
from ws import manager


async def _chatroom_sys_msg(room_id: str, text: str, _q: asyncio.Queue, after_msg_id: str = None):
    """在聊天室中插入系统消息气泡"""
    now = time.time()
    msg_id = f"cm_{time.time_ns()}_sys"
    order_atts = [{"type": "system_model_context"}]
    if after_msg_id:
        order_atts.append({"type": "system_notice_order", "after_msg_id": after_msg_id})
    att_json = json.dumps(order_atts, ensure_ascii=False) if order_atts else "[]"
    async with get_db() as db:
        await repository.insert_system_message(
            db,
            msg_id=msg_id,
            room_id=room_id,
            content=text,
            now=now,
            attachments_json=att_json,
        )
        await db.commit()
    msg = {"id": msg_id, "room_id": room_id, "sender": "system", "content": text, "created_at": now, "attachments": order_atts}
    await _q.put({"type": "system_msg", "message": msg})
    await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": msg})
    return msg

async def _append_system_message_attachment(
    room_id: str,
    msg_id: str,
    attachment: dict | None,
) -> dict | None:
    if not room_id or not msg_id or not attachment:
        return None
    async with get_db() as db:
        row = await repository.get_system_message(db, room_id, msg_id)
        if not row:
            return None
        try:
            attachments = json.loads(row[2] or "[]")
        except (TypeError, json.JSONDecodeError):
            attachments = []
        if not isinstance(attachments, list):
            attachments = []
        if attachment not in attachments:
            attachments.append(attachment)
            await repository.update_system_message_attachments(
                db,
                msg_id,
                room_id,
                json.dumps(attachments, ensure_ascii=False),
            )
            await db.commit()
    msg = {
        "id": msg_id,
        "room_id": room_id,
        "sender": "system",
        "content": row[0],
        "created_at": row[1],
        "attachments": attachments,
    }
    await broadcast_synced(
        manager,
        {"type": "chatroom_msg_updated", "data": msg},
    )
    return msg

async def _complete_chatroom_memory_search_status(
    room_id: str, msg_id: str, speaker: str
) -> None:
    if not room_id or not msg_id:
        return
    from services.chatroom_turn_commands import _chatroom_memory_completed_text

    content = _chatroom_memory_completed_text(speaker)
    async with get_db() as db:
        await repository.update_system_message_content(db, msg_id, room_id, content)
        row = await repository.get_system_message_status(db, msg_id, room_id)
        await db.commit()
    if not row:
        return
    try:
        attachments = json.loads(row[1] or "[]")
    except (TypeError, json.JSONDecodeError):
        attachments = []
    msg = {
        "id": msg_id,
        "room_id": room_id,
        "sender": "system",
        "content": content,
        "created_at": row[0],
        "attachments": attachments,
    }
    await broadcast_synced(
        manager,
        {"type": "chatroom_msg_updated", "data": msg},
    )

async def _save_main_memory_from_chatroom(room_id: str, msg_id: str, content: str) -> dict:
    """Save an Aion-authored chatroom MEMORY command into the main Aion memory table."""
    mem_now = time.time()
    mem_id = f"mem_{int(mem_now * 1000)}"
    vec = await get_embedding(content)
    async with get_db() as mem_db:
        await repository.insert_main_memory(
            mem_db,
            mem_id=mem_id,
            content=content,
            now=mem_now,
            source_conv=f"chatroom:{room_id}",
            embedding_blob=_pack_embedding(vec) if vec else None,
            source_msg_id=msg_id,
        )
        await mem_db.commit()
    return {
        "id": mem_id,
        "content": content,
        "type": "重要事件",
        "created_at": mem_now,
        "keywords": "",
        "importance": 0.5,
        "source_start_ts": None,
        "source_end_ts": None,
        "source_msg_id": msg_id,
        "memory_kind": memory_kind_for_type("重要事件"),
        "memory_kind_label": memory_kind_label("重要事件"),
    }

def _render_recent_room_messages_for_ai(msgs: list[dict]) -> list[dict]:
    """把聊天室临时上下文渲染为带说话人名字和精确时间 meta 的历史记录。

    这里不要把 Aion/Connor 的历史发言渲染成 assistant 消息，否则模型在监控/动态等
    二次回复里容易把输入误当成多人剧本，继续输出 [Aion]/[Connor] 前缀。
    """
    recent = []
    for m in msgs:
        sender = m.get("sender", "")
        if sender == "system":
            continue
        name = "系统事件" if sender == "system" else _name_for_identity(sender)
        text = f"历史消息 - {name}：{m.get('content') or ''}"
        content = append_message_meta(text, m.get("created_at"), "聊天室")
        recent.append({"role": "user", "content": content})
    return recent

def _toy_attachments_from_triggered(triggered: dict) -> list[dict]:
    commands = triggered.get("toy_commands") or []
    if not commands:
        return []
    return [{"type": "toy", "commands": commands}]


def _music_attachments_from_triggered(triggered: dict) -> list[dict]:
    cards = triggered.get("music_cards") or []
    if not cards:
        return []
    attachments = []
    for song in cards:
        if not isinstance(song, dict):
            continue
        item = {
            "type": "music",
            "id": song.get("id"),
            "name": song.get("name", ""),
            "artist": song.get("artist", ""),
            "album": song.get("album", ""),
            "cover": song.get("cover", ""),
        }
        if song.get("audio_url"):
            item["audio_url"] = song.get("audio_url")
        candidates = []
        for candidate in song.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            candidates.append({
                "id": candidate.get("id"),
                "name": candidate.get("name", ""),
                "artist": candidate.get("artist", ""),
                "album": candidate.get("album", ""),
                "cover": candidate.get("cover", ""),
            })
        if candidates:
            item["candidates"] = candidates
        attachments.append(item)
    return attachments


def _luckin_attachments_from_triggered(triggered: dict) -> list[dict]:
    attachments = triggered.get("luckin_payment") or []
    return [item for item in attachments if isinstance(item, dict)]
