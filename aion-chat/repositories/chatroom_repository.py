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


async def latest_group_room_id(db) -> str | None:
    cursor = await db.execute(
        "SELECT id FROM chatroom_rooms WHERE type='group' ORDER BY updated_at DESC LIMIT 1"
    )
    row = await cursor.fetchone()
    return str(row[0]) if row else None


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


# ── Edit-resend / regeneration ──────────────────────────────────────────────

async def message_ids_after(
    db, room_id: str, created_at: float, *, inclusive: bool = False
) -> list[str]:
    operator = ">=" if inclusive else ">"
    cursor = await db.execute(
        f"SELECT id FROM chatroom_messages WHERE room_id=? AND created_at{operator}?",
        (room_id, created_at),
    )
    return [row[0] for row in await cursor.fetchall()]


async def delete_messages_after(
    db, room_id: str, created_at: float, *, inclusive: bool = False
) -> None:
    operator = ">=" if inclusive else ">"
    await db.execute(
        f"DELETE FROM chatroom_messages WHERE room_id=? AND created_at{operator}?",
        (room_id, created_at),
    )


async def update_message_content_and_created_at(
    db, msg_id: str, *, content: str, created_at: float
) -> None:
    await db.execute(
        "UPDATE chatroom_messages SET content=?, created_at=? WHERE id=?",
        (content, created_at, msg_id),
    )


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


# ── AI turn side effects ─────────────────────────────────────────────────────

async def insert_system_message(
    db,
    *,
    msg_id: str,
    room_id: str,
    content: str,
    now: float,
    attachments_json: str,
) -> None:
    await db.execute(
        "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at, attachments) "
        "VALUES (?,?,?,?,?,?)",
        (msg_id, room_id, "system", content, now, attachments_json),
    )


async def get_system_message(db, room_id: str, msg_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT content, created_at, attachments FROM chatroom_messages "
        "WHERE id=? AND room_id=? AND sender='system'",
        (msg_id, room_id),
    )
    return await cursor.fetchone()


async def update_system_message_attachments(
    db, msg_id: str, room_id: str, attachments_json: str
) -> None:
    await db.execute(
        "UPDATE chatroom_messages SET attachments=? WHERE id=? AND room_id=?",
        (attachments_json, msg_id, room_id),
    )


async def update_system_message_content(
    db, msg_id: str, room_id: str, content: str
) -> None:
    await db.execute(
        "UPDATE chatroom_messages SET content=? WHERE id=? AND room_id=? AND sender='system'",
        (content, msg_id, room_id),
    )


async def get_system_message_status(db, msg_id: str, room_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT created_at, attachments FROM chatroom_messages "
        "WHERE id=? AND room_id=? AND sender='system'",
        (msg_id, room_id),
    )
    return await cursor.fetchone()


async def insert_main_memory(
    db,
    *,
    mem_id: str,
    content: str,
    now: float,
    source_conv: str,
    embedding_blob,
    source_msg_id: str,
) -> None:
    await db.execute(
        "INSERT INTO memories "
        "(id, content, type, created_at, source_conv, embedding, keywords, importance, "
        "source_start_ts, source_end_ts, unresolved, source_msg_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            mem_id, content, "重要事件", now, source_conv,
            embedding_blob, "", 0.5,
            None, None, 0, source_msg_id,
        ),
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
    now: float,
) -> None:
    await db.execute(
        "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (moment_id, author, content, source_conv, source_msg_id, expect_reply, now),
    )


async def insert_bookkeeping(
    db,
    *,
    entry_id: str,
    record_type: str,
    amount: float,
    description: str,
    now: float,
) -> None:
    await db.execute(
        "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
        (entry_id, record_type, amount, description, now),
    )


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


# ── Memories ─────────────────────────────────────────────────────────────────

async def ensure_memory_source_columns(db) -> None:
    try:
        await db.execute("ALTER TABLE chatroom_memories ADD COLUMN source_msg_id TEXT")
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE chatroom_memories ADD COLUMN memory_kind TEXT DEFAULT 'long_term'")
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_summary TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_detail_level TEXT DEFAULT 'summary'")
    except Exception:
        pass
    await db.execute(
        "UPDATE chatroom_memories SET memory_kind='daily' "
        "WHERE (memory_kind IS NULL OR memory_kind='' OR memory_kind='long_term') "
        "AND source_start_ts IS NOT NULL AND source_end_ts IS NOT NULL "
        "AND (source_msg_id IS NULL OR TRIM(source_msg_id)='')"
    )
    await db.commit()


async def list_memories(db):
    _rows(db)
    cursor = await db.execute(
        "SELECT id, room_id, scope, content, keywords, importance, created_at, unresolved, "
        "source_start_ts, source_end_ts, source_msg_id, memory_kind, evidence_summary, evidence_detail_level "
        "FROM chatroom_memories WHERE COALESCE(archive_state,'active')='active' "
        "ORDER BY COALESCE(source_end_ts, source_start_ts, created_at) DESC",
    )
    return await cursor.fetchall()


async def count_source_messages(db, start_ts: float, end_ts: float) -> int:
    cursor = await db.execute(
        "SELECT COUNT(*) FROM chatroom_messages "
        "WHERE sender != 'system' AND created_at >= ? AND created_at <= ?",
        (start_ts, end_ts),
    )
    return (await cursor.fetchone())[0]


async def update_memory_fields(db, mem_id: str, *, sets: list[str], values: list) -> None:
    await db.execute(
        f"UPDATE chatroom_memories SET {', '.join(sets)} WHERE id=?", [*values, mem_id]
    )


async def update_memory_embedding(db, mem_id: str, embedding_blob) -> None:
    await db.execute(
        "UPDATE chatroom_memories SET embedding=? WHERE id=?", (embedding_blob, mem_id)
    )


async def get_memory_unresolved(db, mem_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT unresolved FROM chatroom_memories WHERE id=?", (mem_id,)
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


async def set_memory_unresolved(db, mem_id: str, value: int) -> None:
    await db.execute(
        "UPDATE chatroom_memories SET unresolved=? WHERE id=?", (value, mem_id)
    )


async def get_memory_source_window(db, mem_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT source_start_ts, source_end_ts FROM chatroom_memories WHERE id=?",
        (mem_id,),
    )
    return await cursor.fetchone()


async def list_source_legacy_messages(db, start_ts: float, end_ts: float):
    _rows(db)
    cursor = await db.execute(
        "SELECT sender, content, created_at FROM chatroom_messages "
        "WHERE sender != 'system' AND created_at >= ? AND created_at <= ? "
        "ORDER BY created_at ASC",
        (start_ts, end_ts),
    )
    return await cursor.fetchall()


async def get_memory_source_row(db, mem_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT id, content, keywords, source_start_ts, source_end_ts, source_msg_id, "
        "compression_batch_id "
        "FROM chatroom_memories WHERE id=?",
        (mem_id,),
    )
    return await cursor.fetchone()


async def list_source_messages_between(db, start_ts: float, end_ts: float):
    _rows(db)
    cursor = await db.execute(
        "SELECT m.id, m.sender, m.content, m.created_at, r.type AS source FROM chatroom_messages m "
        "JOIN chatroom_rooms r ON r.id=m.room_id WHERE m.sender != 'system' AND m.created_at BETWEEN ? AND ? "
        "ORDER BY m.created_at ASC",
        (start_ts, end_ts),
    )
    return await cursor.fetchall()


async def source_rows_by_ids(db, source_ids: list[str]):
    _rows(db)
    rows = []
    for source_id in source_ids:
        if ":" not in source_id:
            continue
        prefix, raw_id = source_id.split(":", 1)
        if prefix != "chatroom":
            continue
        cursor = await db.execute(
            "SELECT m.id, m.sender, m.content, m.created_at, r.type AS source FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id=m.room_id WHERE m.id=? AND m.sender != 'system'",
            (raw_id,),
        )
        row = await cursor.fetchone()
        if row:
            rows.append(row)
    return rows


async def get_memory_source_snapshot(db, mem_id: str):
    _rows(db)
    cursor = await db.execute(
        "SELECT id, source_msg_id, source_start_ts, source_end_ts FROM chatroom_memories WHERE id=?",
        (mem_id,),
    )
    return await cursor.fetchone()


async def ensure_memory_source_edit_log(db) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS chatroom_memory_source_edit_log ("
        "id TEXT PRIMARY KEY, mem_id TEXT NOT NULL, before_json TEXT, after_json TEXT, created_at REAL NOT NULL)"
    )


async def insert_memory_source_edit_log(
    db,
    *,
    log_id: str,
    mem_id: str,
    before_json: str,
    after_json: str,
    created_at: float,
) -> None:
    await db.execute(
        "INSERT INTO chatroom_memory_source_edit_log (id, mem_id, before_json, after_json, created_at) VALUES (?,?,?,?,?)",
        (log_id, mem_id, before_json, after_json, created_at),
    )


async def set_memory_source(db, mem_id: str, *, source_msg_id: str, source_start_ts, source_end_ts) -> None:
    await db.execute(
        "UPDATE chatroom_memories SET source_msg_id=?, source_start_ts=?, source_end_ts=? WHERE id=?",
        (source_msg_id, source_start_ts, source_end_ts, mem_id),
    )


async def delete_memory(db, mem_id: str) -> None:
    await db.execute("DELETE FROM chatroom_memories WHERE id=?", (mem_id,))
