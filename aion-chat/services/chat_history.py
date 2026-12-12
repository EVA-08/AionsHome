"""Business operations for private-chat conversation and message history.

This layer owns the order of database work, broadcasts and the reuse of shared
private-chat helpers.  It deliberately imports no FastAPI types: request
validation and ``HTTPException`` mapping stay in ``routes.chat.history``.
"""

from __future__ import annotations

import json
import time

from config import resolve_model_key
from database import get_db
from message_reactions import (
    attach_reactions_to_messages,
    broadcast_reaction_update,
    clear_message_reactions_and_reads,
    record_message_read,
    remove_message_read,
    remove_message_reaction,
    upsert_message_reaction,
)
from repositories import chat_repository as repository
from ws import manager


def _conversation_dict(row) -> dict:
    data = dict(row)
    data["model"] = resolve_model_key(data.get("model"))
    return data


def _decode_attachments(raw) -> list:
    try:
        return json.loads(raw or "[]") if raw else []
    except Exception:
        return []


def _message_dict(row) -> dict:
    data = dict(row)
    data["attachments"] = _decode_attachments(data.get("attachments"))
    return data


def _listed_message_dict(row) -> dict:
    data = _message_dict(row)
    data["starred"] = data.get("starred") or 0
    return data


async def list_conversations() -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_conversations(db)
    return [_conversation_dict(row) for row in rows]


async def create_conversation(title: str, model: str) -> dict:
    now = time.time()
    conv_id = f"conv_{int(now * 1000)}"
    resolved_model = resolve_model_key(model)
    async with get_db() as db:
        await repository.insert_conversation(
            db, conv_id=conv_id, title=title, model=resolved_model, now=now
        )
        await db.commit()
    conv = {
        "id": conv_id,
        "title": title,
        "model": resolved_model,
        "created_at": now,
        "updated_at": now,
    }
    await manager.broadcast({"type": "conv_created", "data": conv})
    return conv


async def update_conversation(conv_id: str, *, title: str | None = None, model: str | None = None) -> dict:
    resolved_model = resolve_model_key(model) if model is not None else None
    now = time.time()
    async with get_db() as db:
        if title is not None:
            await repository.set_conversation_title(db, conv_id, title, now)
        if resolved_model is not None:
            await repository.set_conversation_model(db, conv_id, resolved_model, now)
        await db.commit()
    payload: dict = {}
    if title is not None:
        payload["title"] = title
    if resolved_model is not None:
        payload["model"] = resolved_model
    await manager.broadcast({"type": "conv_updated", "data": {"id": conv_id, **payload}})
    return payload


async def delete_conversation(conv_id: str) -> None:
    async with get_db() as db:
        await repository.delete_conversation(db, conv_id)
        await db.commit()
    await manager.broadcast({"type": "conv_deleted", "data": {"id": conv_id}})


async def list_messages(conv_id: str, *, limit: int, before: float | None = None) -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_messages(db, conv_id, limit=limit, before=before)
        result = [_listed_message_dict(row) for row in rows]
        await attach_reactions_to_messages(db, "private", result)
        return result


async def get_message(msg_id: str):
    async with get_db() as db:
        return await repository.get_message(db, msg_id)


async def delete_message(msg_id: str) -> str | None:
    async with get_db() as db:
        row = await repository.get_message(db, msg_id)
        if not row:
            return None
        conv_id = row["conv_id"]
        await repository.delete_message(db, msg_id)
        await clear_message_reactions_and_reads(db, "private", [msg_id])
        await db.commit()
    await manager.broadcast({"type": "msg_deleted", "data": {"id": msg_id, "conv_id": conv_id}})
    return conv_id


async def update_message_content(msg_id: str, content: str) -> dict:
    async with get_db() as db:
        await repository.update_message_content(db, msg_id, content)
        await db.commit()
        row = await repository.get_message(db, msg_id)
        data = _message_dict(row)
        data["content"] = content
        await manager.broadcast({"type": "msg_updated", "data": data})
    return data


async def toggle_star(msg_id: str) -> int | None:
    async with get_db() as db:
        row = await repository.get_message_starred(db, msg_id)
        if not row:
            return None
        new_value = 0 if row["starred"] else 1
        await repository.set_message_starred(db, msg_id, new_value)
        await db.commit()
        message = await repository.get_message(db, msg_id)
        await manager.broadcast({"type": "msg_updated", "data": _message_dict(message)})
    return new_value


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
        message = await repository.get_message(db, msg_id)
        data = _message_dict(message)
        await manager.broadcast({"type": "msg_updated", "data": data})
    return data


async def list_starred_messages() -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_starred_messages(db)
        result = [_message_dict(row) for row in rows]
        await attach_reactions_to_messages(db, "private", result)
        return result


async def messages_around(conv_id: str, msg_id: str, *, limit: int) -> list[dict]:
    async with get_db() as db:
        rows = await repository.messages_around(db, conv_id, msg_id, limit=limit)
        result = [_message_dict(row) for row in rows]
        await attach_reactions_to_messages(db, "private", result)
        return result


async def get_conversation_model(conv_id: str) -> str | None:
    async with get_db() as db:
        row = await repository.get_conversation_model(db, conv_id)
    return row["model"] if row else None


async def set_user_reaction(msg_id: str, conv_id: str, emoji: str) -> dict:
    state = await upsert_message_reaction("private", msg_id, "user", emoji)
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state


async def clear_user_reaction(msg_id: str, conv_id: str) -> dict:
    state = await remove_message_reaction("private", msg_id, "user")
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state


async def clear_user_read(msg_id: str, conv_id: str) -> dict:
    state = await remove_message_read("private", msg_id, "user")
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state


async def mark_user_read(msg_id: str, conv_id: str) -> dict:
    state = await record_message_read("private", msg_id, "user", silent_skip=True)
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state
