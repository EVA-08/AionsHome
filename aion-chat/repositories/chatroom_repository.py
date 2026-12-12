"""SQL access for chatroom rooms.

Every function takes an open database handle and returns plain rows/lists.
No FastAPI, HTTP client, subprocess or provider call belongs here.
"""

from __future__ import annotations

import aiosqlite


def _rows(db) -> None:
    db.row_factory = aiosqlite.Row


async def list_rooms(db):
    _rows(db)
    cursor = await db.execute(
        "SELECT r.*, "
        "(SELECT COUNT(*) FROM chatroom_messages m WHERE m.room_id = r.id) AS message_count, "
        "(SELECT MAX(created_at) FROM chatroom_messages m WHERE m.room_id = r.id) AS last_message_at "
        "FROM chatroom_rooms r ORDER BY r.type='peer_dm', last_message_at DESC, r.updated_at DESC"
    )
    return await cursor.fetchall()


async def get_room(db, room_id: str):
    _rows(db)
    cursor = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
    return await cursor.fetchone()


async def insert_room(db, *, room_id: str, title: str, room_type: str, now: float) -> None:
    await db.execute(
        "INSERT INTO chatroom_rooms (id, title, type, aion_persona, connor_persona, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (room_id, title, room_type, "", "", now, now),
    )


async def update_room(db, room_id: str, *, fields: dict, now: float) -> None:
    if not fields:
        return
    sets, values = [], []
    for column, value in fields.items():
        sets.append(f"{column}=?")
        values.append(value)
    sets.append("updated_at=?")
    values.extend([now, room_id])
    await db.execute(f"UPDATE chatroom_rooms SET {', '.join(sets)} WHERE id=?", values)


async def delete_room(db, room_id: str) -> None:
    await db.execute("PRAGMA foreign_keys = ON")
    await db.execute("DELETE FROM chatroom_rooms WHERE id=?", (room_id,))
    # 清理锚点（记忆跨房间共享，不随房间删除）
    await db.execute("DELETE FROM chatroom_digest_anchors WHERE room_id=?", (room_id,))
