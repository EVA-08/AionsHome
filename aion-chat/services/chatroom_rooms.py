"""Business operations for chatroom room CRUD and room settings.

HTTP parsing, request models and ``HTTPException`` mapping stay in
``routes.chatroom.rooms``.  This module imports no FastAPI types.
"""

from __future__ import annotations

import time

from chatroom import load_chatroom_config, save_chatroom_config
from database import get_db
from generation_control import spawn_generation_task
from repositories import chatroom_repository as repository
from services import chatroom_settings
from sync_events import append_sync_event, attach_sync_seq
from ws import manager


def _room_dict(row) -> dict:
    room = dict(row)
    room["context_limit"] = room.get("context_minutes", 30)
    return room


def _connor_enabled() -> bool:
    return bool(load_chatroom_config().get("connor_enabled", True))


async def list_rooms() -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_rooms(db)
    rooms = [_room_dict(row) for row in rows]
    if not _connor_enabled():
        rooms = [room for room in rooms if room.get("type") == "group"]
    return rooms


async def get_room(room_id: str) -> dict | None:
    async with get_db() as db:
        row = await repository.get_room(db, room_id)
    if not row:
        return None
    room = _room_dict(row)
    if not _connor_enabled() and room.get("type") != "group":
        return None
    return room


async def get_room_settings(room_id: str) -> dict | None:
    """One RTT for the setting panel's authoritative room and global values."""
    async with get_db() as db:
        row = await repository.get_room(db, room_id)
    if not row:
        return None
    room = _room_dict(row)
    if not _connor_enabled() and room.get("type") != "group":
        return None
    return {
        "room": room,
        "config": chatroom_settings.public_config(load_chatroom_config()),
    }


async def create_room(title: str, room_type: str) -> dict:
    now = time.time()
    room_id = f"cr_{int(now * 1000)}"

    async with get_db() as db:
        await repository.insert_room(
            db, room_id=room_id, title=title, room_type=room_type, now=now
        )
        await db.commit()

    room = {
        "id": room_id, "title": title, "type": room_type,
        "aion_persona": "", "connor_persona": "",
        "context_limit": 30, "context_minutes": 30, "ai_chat_rounds": 1,
        "created_at": now, "updated_at": now, "message_count": 0,
    }
    await manager.broadcast({"type": "chatroom_room_created", "data": room})
    return room


async def update_room(room_id: str, values: dict) -> None:
    context_limit = values.get("context_limit")
    if context_limit is None:
        context_limit = values.get("context_minutes")
    fields = {}
    for field in ["title", "ai_chat_rounds"]:
        value = values.get(field)
        if value is not None:
            fields[field] = value
    if context_limit is not None:
        fields["context_minutes"] = context_limit
    if fields:
        async with get_db() as db:
            await repository.update_room(db, room_id, fields=fields, now=time.time())
            await db.commit()
    payload = {"id": room_id, **{key: value for key, value in values.items() if value is not None}}
    if context_limit is not None:
        payload["context_limit"] = context_limit
        payload["context_minutes"] = context_limit
    await manager.broadcast({"type": "chatroom_room_updated", "data": payload})


async def delete_room(room_id: str) -> None:
    async with get_db() as db:
        await repository.delete_room(db, room_id)
        await db.commit()
    await manager.broadcast({"type": "chatroom_room_deleted", "data": {"id": room_id}})


async def patch_room_settings(room_id: str, values: dict) -> dict | None:
    """Save all visible setting fields in one idempotent request."""
    cfg = chatroom_settings.apply_config_update(load_chatroom_config(), values)
    async with get_db() as db:
        if not await repository.get_room(db, room_id):
            return None

        fields = {}
        if values.get("title") is not None:
            fields["title"] = values["title"]
        if values.get("context_limit") is not None:
            fields["context_minutes"] = chatroom_settings._clamp_int(
                values["context_limit"], 30, 1, 500
            )
        if values.get("ai_chat_rounds") is not None:
            fields["ai_chat_rounds"] = chatroom_settings._clamp_int(
                values["ai_chat_rounds"], 1, 1, 20
            )
        if fields:
            await repository.update_room(db, room_id, fields=fields, now=time.time())

        # Atomic file replacement happens before the DB commit.  A failed file
        # write therefore rolls back the room update instead of reporting a
        # misleading partial success.
        room = _room_dict(await repository.get_room(db, room_id))
        public_cfg = chatroom_settings.public_config(cfg)
        payload = {"room_id": room_id, "room": room, "config": public_cfg}
        sync_event = {"type": "chatroom_settings_updated", "data": payload}
        seq = await append_sync_event(db, sync_event)
        save_chatroom_config(cfg)
        await db.commit()

    # The HTTP save result no longer waits for every WebSocket client.
    spawn_generation_task(manager.broadcast(attach_sync_seq(sync_event, seq)), background=True)
    spawn_generation_task(manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id,
        "title": room.get("title"),
        "context_limit": room.get("context_limit"),
        "context_minutes": room.get("context_minutes"),
        "ai_chat_rounds": room.get("ai_chat_rounds"),
    }}), background=True)
    return payload
