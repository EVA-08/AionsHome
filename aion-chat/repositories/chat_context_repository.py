"""SQL access for private-chat context follow-ups.

Every function takes an open database handle and returns plain rows.  No
FastAPI, HTTP client, subprocess or provider call belongs here.
"""

from __future__ import annotations

import aiosqlite


def _rows(db) -> None:
    db.row_factory = aiosqlite.Row


async def update_system_message_content(db, *, msg_id: str, conv_id: str, content: str) -> None:
    await db.execute(
        "UPDATE messages SET content=? WHERE id=? AND conv_id=? AND role='system'",
        (content, msg_id, conv_id),
    )


async def get_system_message(db, *, msg_id: str, conv_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT created_at, attachments FROM messages WHERE id=? AND conv_id=? AND role='system'",
        (msg_id, conv_id),
    )
    return await cursor.fetchone()


async def insert_message(
    db,
    *,
    msg_id: str,
    conv_id: str,
    role: str,
    content: str,
    created_at: float,
    attachments_json: str,
) -> None:
    await db.execute(
        "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
        (msg_id, conv_id, role, content, created_at, attachments_json),
    )


async def touch_conversation(db, conv_id: str, now: float) -> None:
    await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conv_id))


async def recent_dialogue(db, conv_id: str, limit: int):
    _rows(db)
    cursor = await db.execute(
        "SELECT role, content FROM messages WHERE conv_id=? AND role IN ('user','assistant') "
        "ORDER BY created_at DESC LIMIT ?",
        (conv_id, limit),
    )
    return await cursor.fetchall()


async def recent_messages_with_attachments(db, conv_id: str, limit: int):
    _rows(db)
    cursor = await db.execute(
        "SELECT role, content, attachments FROM messages WHERE conv_id=? AND role IN ('user','assistant') "
        "ORDER BY created_at DESC LIMIT ?",
        (conv_id, limit),
    )
    return await cursor.fetchall()
