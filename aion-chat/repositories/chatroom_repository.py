"""SQL access for chatroom rooms and messages.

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


# ── Messages ─────────────────────────────────────────────────────────────────

async def list_messages(db, room_id: str, *, limit: int, before: float | None = None):
    _rows(db)
    if before:
        cursor = await db.execute(
            "SELECT * FROM chatroom_messages WHERE room_id=? AND created_at<? "
            "ORDER BY created_at DESC LIMIT ?",
            (room_id, before, limit),
        )
    else:
        cursor = await db.execute(
            "SELECT * FROM chatroom_messages WHERE room_id=? "
            "ORDER BY created_at DESC LIMIT ?",
            (room_id, limit),
        )
    return list(reversed(await cursor.fetchall()))


async def search_messages(db, room_id: str, *, pattern: str, limit: int):
    _rows(db)
    cursor = await db.execute(
        "SELECT * FROM chatroom_messages "
        "WHERE room_id=? AND COALESCE(content,'') LIKE ? ESCAPE '\\' "
        "ORDER BY created_at DESC LIMIT ?",
        (room_id, pattern, limit),
    )
    return await cursor.fetchall()


async def get_message(db, msg_id: str):
    _rows(db)
    cursor = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
    return await cursor.fetchone()


async def get_message_identity(db, msg_id: str):
    """Return only the fields needed to authorise a reaction/read change."""
    _rows(db)
    cursor = await db.execute(
        "SELECT id, room_id, sender FROM chatroom_messages WHERE id=?", (msg_id,)
    )
    return await cursor.fetchone()


async def get_message_with_room_type(db, msg_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT m.*, r.type AS room_type FROM chatroom_messages m "
        "JOIN chatroom_rooms r ON r.id = m.room_id WHERE m.id=?",
        (msg_id,),
    )
    return await cursor.fetchone()


async def get_message_in_room(db, room_id: str, msg_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT * FROM chatroom_messages WHERE room_id=? AND id=?",
        (room_id, msg_id),
    )
    return await cursor.fetchone()


async def messages_before(db, room_id: str, *, target_ts: float, msg_id: str, limit: int):
    _rows(db)
    cursor = await db.execute(
        "SELECT * FROM chatroom_messages "
        "WHERE room_id=? AND (created_at<? OR id=?) "
        "ORDER BY created_at DESC LIMIT ?",
        (room_id, target_ts, msg_id, limit),
    )
    return list(await cursor.fetchall())


async def messages_after(db, room_id: str, *, target_ts: float, limit: int):
    _rows(db)
    cursor = await db.execute(
        "SELECT * FROM chatroom_messages WHERE room_id=? AND created_at>? "
        "ORDER BY created_at ASC LIMIT ?",
        (room_id, target_ts, limit),
    )
    return list(await cursor.fetchall())


async def recent_messages(db, room_id: str, limit: int):
    _rows(db)
    cursor = await db.execute(
        "SELECT * FROM chatroom_messages WHERE room_id=? "
        "ORDER BY created_at DESC LIMIT ?",
        (room_id, limit),
    )
    return list(reversed(await cursor.fetchall()))


async def message_columns(db) -> set[str]:
    cursor = await db.execute("PRAGMA table_info(chatroom_messages)")
    return {row[1] for row in await cursor.fetchall()}


async def insert_message(
    db,
    *,
    msg_id: str,
    room_id: str,
    sender: str,
    content: str,
    attachments_json: str,
    reasoning_content: str,
    model_key: str,
    now: float,
    include_model_key: bool,
) -> None:
    if include_model_key:
        await db.execute(
            "INSERT INTO chatroom_messages "
            "(id, room_id, sender, content, attachments, reasoning_content, model_key, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                msg_id,
                room_id,
                sender,
                content,
                attachments_json,
                reasoning_content,
                model_key or "",
                now,
            ),
        )
    else:
        await db.execute(
            "INSERT INTO chatroom_messages "
            "(id, room_id, sender, content, attachments, reasoning_content, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (msg_id, room_id, sender, content, attachments_json, reasoning_content, now),
        )


async def touch_room(db, room_id: str, now: float) -> None:
    await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (now, room_id))


async def get_room_type(db, room_id: str):
    _rows(db)
    cursor = await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))
    return await cursor.fetchone()


async def delete_message(db, msg_id: str) -> None:
    await db.execute("DELETE FROM chatroom_messages WHERE id=?", (msg_id,))


async def update_message_content(db, msg_id: str, content: str) -> None:
    await db.execute("UPDATE chatroom_messages SET content=? WHERE id=?", (content, msg_id))


async def set_message_feedback(
    db,
    msg_id: str,
    *,
    rating: str,
    reason: str,
    created_at: float,
    updated_at: float,
) -> None:
    await db.execute(
        "UPDATE chatroom_messages SET ai_feedback_rating=?, ai_feedback_reason=?, "
        "ai_feedback_created_at=?, ai_feedback_updated_at=? WHERE id=?",
        (rating, reason, created_at, updated_at, msg_id),
    )


async def delete_dedupe_key(db, dedupe_key: str) -> None:
    await db.execute("DELETE FROM message_ingress_dedupe WHERE dedupe_key=?", (dedupe_key,))


# ── Image retries ────────────────────────────────────────────────────────────

async def begin_immediate(db) -> None:
    await db.execute("BEGIN IMMEDIATE")


async def get_image_retry_snapshot(db, message_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT snapshot FROM chatroom_image_retries WHERE message_id=?",
        (message_id,),
    )
    return await cursor.fetchone()


async def update_image_retry_snapshot(db, message_id: str, snapshot) -> None:
    await db.execute(
        "UPDATE chatroom_image_retries SET snapshot=? WHERE message_id=?",
        (snapshot, message_id),
    )


async def update_message_content_and_attachments(
    db, msg_id: str, *, content: str, attachments_json: str
) -> None:
    await db.execute(
        "UPDATE chatroom_messages SET content=?,attachments=? WHERE id=?",
        (content, attachments_json, msg_id),
    )


async def claim_image_retry(
    db,
    msg_id: str,
    room_id: str,
    *,
    attempt: int,
    content: str,
    attachments_json: str,
) -> int:
    """Move a failed image message into the running state exactly once."""
    cursor = await db.execute(
        """UPDATE chatroom_messages SET content=?,attachments=?
        WHERE id=? AND room_id=? AND json_extract(attachments,'$[0].running')=1
        AND json_extract(attachments,'$[0].attempt')=?""",
        (content, attachments_json, msg_id, room_id, attempt),
    )
    return cursor.rowcount


async def delete_image_retry(db, message_id: str) -> None:
    await db.execute(
        "DELETE FROM chatroom_image_retries WHERE message_id=?", (message_id,)
    )
