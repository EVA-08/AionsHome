"""SQL access for private-chat conversations and message history.

Every function takes an open database handle and returns plain rows/lists.
No FastAPI, HTTP client, subprocess or provider call belongs here.
"""

from __future__ import annotations

import aiosqlite


def _rows(db) -> None:
    db.row_factory = aiosqlite.Row


async def list_conversations(db):
    _rows(db)
    cursor = await db.execute(
        "SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id AND m.role IN ('user','assistant')) AS message_count "
        "FROM conversations c ORDER BY c.updated_at DESC"
    )
    return await cursor.fetchall()


async def latest_conversation_id(db) -> str | None:
    cursor = await db.execute(
        "SELECT id FROM conversations ORDER BY updated_at DESC LIMIT 1"
    )
    row = await cursor.fetchone()
    return str(row[0]) if row else None


async def insert_conversation(db, *, conv_id: str, title: str, model: str, now: float) -> None:
    await db.execute(
        "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
        (conv_id, title, model, now, now),
    )


async def set_conversation_title(db, conv_id: str, title: str, now: float) -> None:
    await db.execute(
        "UPDATE conversations SET title=?, updated_at=? WHERE id=?",
        (title, now, conv_id),
    )


async def set_conversation_model(db, conv_id: str, model: str, now: float) -> None:
    await db.execute(
        "UPDATE conversations SET model=?, updated_at=? WHERE id=?",
        (model, now, conv_id),
    )


async def delete_conversation(db, conv_id: str) -> None:
    await db.execute("PRAGMA foreign_keys = ON")
    await db.execute("DELETE FROM conversations WHERE id=?", (conv_id,))


async def list_messages(db, conv_id: str, *, limit: int, before: float | None = None):
    _rows(db)
    if before:
        cursor = await db.execute(
            "SELECT * FROM messages WHERE conv_id=? AND created_at<? ORDER BY created_at DESC LIMIT ?",
            (conv_id, before, limit),
        )
    else:
        cursor = await db.execute(
            "SELECT * FROM messages WHERE conv_id=? ORDER BY created_at DESC LIMIT ?",
            (conv_id, limit),
        )
    return list(reversed(await cursor.fetchall()))


async def get_message(db, msg_id: str):
    _rows(db)
    cursor = await db.execute("SELECT * FROM messages WHERE id=?", (msg_id,))
    return await cursor.fetchone()


async def delete_message(db, msg_id: str) -> None:
    await db.execute("DELETE FROM messages WHERE id=?", (msg_id,))


async def update_message_content(db, msg_id: str, content: str) -> None:
    await db.execute("UPDATE messages SET content=? WHERE id=?", (content, msg_id))


async def get_message_starred(db, msg_id: str):
    _rows(db)
    cursor = await db.execute("SELECT starred FROM messages WHERE id=?", (msg_id,))
    return await cursor.fetchone()


async def set_message_starred(db, msg_id: str, starred: int) -> None:
    await db.execute("UPDATE messages SET starred=? WHERE id=?", (starred, msg_id))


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
        "UPDATE messages SET ai_feedback_rating=?, ai_feedback_reason=?, "
        "ai_feedback_created_at=?, ai_feedback_updated_at=? WHERE id=?",
        (rating, reason, created_at, updated_at, msg_id),
    )


async def list_starred_messages(db):
    _rows(db)
    cursor = await db.execute(
        "SELECT m.*, c.title AS conv_title FROM messages m "
        "LEFT JOIN conversations c ON m.conv_id = c.id "
        "WHERE m.starred = 1 ORDER BY m.created_at DESC"
    )
    return await cursor.fetchall()


async def messages_around(db, conv_id: str, msg_id: str, *, limit: int):
    _rows(db)
    cursor = await db.execute("SELECT created_at FROM messages WHERE id=?", (msg_id,))
    target = await cursor.fetchone()
    if not target:
        return []
    timestamp = target["created_at"]
    cursor_before = await db.execute(
        "SELECT * FROM messages WHERE conv_id=? AND created_at<=? ORDER BY created_at DESC LIMIT ?",
        (conv_id, timestamp, limit),
    )
    before = list(reversed(await cursor_before.fetchall()))
    cursor_after = await db.execute(
        "SELECT * FROM messages WHERE conv_id=? AND created_at>? ORDER BY created_at ASC LIMIT ?",
        (conv_id, timestamp, limit),
    )
    return before + list(await cursor_after.fetchall())


async def get_conversation_model(db, conv_id: str):
    _rows(db)
    cursor = await db.execute("SELECT model FROM conversations WHERE id=?", (conv_id,))
    return await cursor.fetchone()


# ── Edit-resend writes ───────────────────────────────────────────────────────


async def list_message_ids_after(db, conv_id: str, created_at: float):
    _rows(db)
    cursor = await db.execute(
        "SELECT id FROM messages WHERE conv_id=? AND created_at>?",
        (conv_id, created_at),
    )
    return await cursor.fetchall()


async def delete_messages_after(db, conv_id: str, created_at: float) -> None:
    await db.execute(
        "DELETE FROM messages WHERE conv_id=? AND created_at>?",
        (conv_id, created_at),
    )


async def set_message_content_and_created_at(
    db, msg_id: str, content: str, created_at: float
) -> None:
    await db.execute(
        "UPDATE messages SET content=?, created_at=? WHERE id=?",
        (content, created_at, msg_id),
    )


# ── Send-path writes ─────────────────────────────────────────────────────────


async def insert_user_message(
    db,
    *,
    msg_id: str,
    conv_id: str,
    content: str,
    created_at: float,
    attachments_json: str,
) -> None:
    await db.execute(
        "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
        (msg_id, conv_id, "user", content, created_at, attachments_json),
    )


async def insert_assistant_message(
    db,
    *,
    msg_id: str,
    conv_id: str,
    content: str,
    created_at: float,
    attachments_json: str,
) -> None:
    await db.execute(
        "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
        (msg_id, conv_id, "assistant", content, created_at, attachments_json),
    )


async def insert_stopped_message(
    db,
    *,
    msg_id: str,
    conv_id: str,
    content: str,
    created_at: float,
) -> None:
    await db.execute(
        "INSERT INTO messages (id, conv_id, role, content, created_at) VALUES (?,?,?,?,?)",
        (msg_id, conv_id, "assistant", content, created_at),
    )


async def insert_private_assistant_message(
    db,
    *,
    msg_id: str,
    conv_id: str,
    content: str,
    created_at: float,
    attachments_json: str,
    reasoning_content: str,
    model_key: str = "",
) -> None:
    col_cur = await db.execute("PRAGMA table_info(messages)")
    cols = {r[1] for r in await col_cur.fetchall()}
    if "model_key" in cols:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments, reasoning_content, model_key) VALUES (?,?,?,?,?,?,?,?)",
            (msg_id, conv_id, "assistant", content, created_at, attachments_json, reasoning_content, model_key or ""),
        )
    else:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments, reasoning_content) VALUES (?,?,?,?,?,?,?)",
            (msg_id, conv_id, "assistant", content, created_at, attachments_json, reasoning_content),
        )


async def touch_conversation(db, conv_id: str, now: float) -> None:
    await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conv_id))


async def delete_message_ingress_dedupe(db, dedupe_key: str) -> None:
    await db.execute("DELETE FROM message_ingress_dedupe WHERE dedupe_key=?", (dedupe_key,))


async def insert_bookkeeping_record(
    db,
    *,
    record_id: str,
    record_type: str,
    amount: float,
    description: str,
    created_at: float,
) -> None:
    await db.execute(
        "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
        (record_id, record_type, amount, description, created_at),
    )


async def insert_moment(
    db,
    *,
    moment_id: str,
    author: str,
    content: str,
    source_conv: str,
    source_msg_id: str,
    expect_reply: int,
    created_at: float,
) -> None:
    await db.execute(
        "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) VALUES (?,?,?,?,?,?,?)",
        (moment_id, author, content, source_conv, source_msg_id, expect_reply, created_at),
    )


async def insert_memory(
    db,
    *,
    memory_id: str,
    content: str,
    memory_type: str,
    created_at: float,
    source_conv: str,
    embedding,
    keywords: str,
    importance: float,
    source_start_ts,
    source_end_ts,
    unresolved: int,
) -> None:
    await db.execute(
        "INSERT INTO memories (id, content, type, created_at, source_conv, embedding, keywords, importance, source_start_ts, source_end_ts, unresolved) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (memory_id, content, memory_type, created_at, source_conv,
         embedding, keywords, importance, source_start_ts, source_end_ts, unresolved),
    )
