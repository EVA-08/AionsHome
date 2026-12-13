"""Business operations for chatroom memories and source evidence.

Memory list/create/update, unresolved toggling, legacy/new source views,
source selection, deletion and digest triggering live here.  Every
chatroom-memory SQL statement goes through
``repositories.chatroom_repository``; this module imports no FastAPI types, so
request parsing and response shapes stay in ``routes.chatroom.memory``.
"""

from __future__ import annotations

import json
import time

from chatroom import digest_chatroom, get_chatroom_names, save_chatroom_memory
from database import get_db
from memory import _memory_time_payload, _pack_embedding, get_embedding
from repositories import chatroom_repository as repository
from services.connor import _resolve_connor_model


def _json_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return [text]


def _source_ids_for_chatroom_memory(mem) -> list[str]:
    ids = []
    for raw in _json_list(mem["source_msg_id"] if "source_msg_id" in mem.keys() else ""):
        source_id = str(raw).strip()
        if not source_id:
            continue
        if ":" not in source_id:
            source_id = f"chatroom:{source_id}"
        ids.append(source_id)
    return ids


def _chatroom_content_needles(content: str) -> list[str]:
    text = "".join(ch.lower() for ch in content if not ch.isspace())
    needles = set()
    for size in (6, 4):
        for start in range(0, max(0, len(text) - size + 1)):
            part = text[start:start + size]
            if len(part) == size and not part.isdigit():
                needles.add(part)
        if len(needles) >= 12:
            break
    return list(needles)[:24]


def _chatroom_keyword_list(value: str) -> list[str]:
    parts = []
    for raw in _json_list(value):
        text = str(raw).strip().lower()
        if len(text) >= 2:
            parts.append(text)
    if isinstance(value, str) and not parts:
        for raw in value.replace("，", ",").split(","):
            text = raw.strip().lower()
            if len(text) >= 2:
                parts.append(text)
    return parts


def _chatroom_source_score(mem, row, keywords: list[str], needles: list[str]) -> float:
    text = (row.get("content") or "").lower()
    if not text:
        return 0.0
    score = 0.0
    for kw in keywords:
        if kw and kw in text:
            score += 4.0
    for needle in needles:
        if needle and needle in text:
            score += 1.0
    mem_text = (mem["content"] if "content" in mem.keys() else "").lower()
    if mem_text and text and (mem_text in text or text in mem_text):
        score += 3.0
    return score


async def _ensure_chatroom_memory_source_column():
    async with get_db() as db:
        await repository.ensure_memory_source_columns(db)


async def list_memories() -> list[dict]:
    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        rows = await repository.list_memories(db)
        result = []
        for row in rows:
            item = dict(row)
            if not item.get("memory_kind"):
                item["memory_kind"] = "daily" if (
                    item.get("source_start_ts") and item.get("source_end_ts")
                    and not str(item.get("source_msg_id") or "").strip()
                ) else "long_term"
            item["memory_kind_label"] = {'daily':'日常','friend':'朋友记忆','long_term':'长期重要'}.get(item['memory_kind'],'长期重要')
            explicit_source = bool(str(item.get("source_msg_id") or "").strip())
            source_ids = _source_ids_for_chatroom_memory(item)
            if explicit_source:
                item["source_count"] = len(source_ids)
            elif item.get("source_start_ts") and item.get("source_end_ts"):
                item["source_count"] = await repository.count_source_messages(
                    db, item["source_start_ts"], item["source_end_ts"]
                )
            else:
                item["source_count"] = 0
            item.update(_memory_time_payload(item))
            result.append(item)
    return result


async def create_memory(
    room_id: str,
    *,
    content: str,
    keywords: str,
    importance: float,
    memory_kind: str,
    evidence_summary: str,
) -> str:
    await _ensure_chatroom_memory_source_column()
    # 确定 scope
    async with get_db() as db:
        room = await repository.get_room_type(db, room_id)
    scope = "connor" if room and room["type"] == "connor_1v1" else "group"

    return await save_chatroom_memory(
        room_id=room_id,
        scope=scope,
        content=content,
        keywords=keywords,
        importance=importance,
        memory_kind=memory_kind if memory_kind in ('daily','friend') else 'long_term',
        evidence_summary=evidence_summary,
    )


async def update_memory(
    mem_id: str,
    *,
    content: str | None,
    keywords: str | None,
    importance: float | None,
    memory_kind: str | None,
    unresolved: int | None,
    evidence_summary: str | None,
) -> None:
    await _ensure_chatroom_memory_source_column()
    sets, vals = [], []
    if content is not None:
        sets.append("content=?")
        vals.append(content)
    if keywords is not None:
        sets.append("keywords=?")
        vals.append(keywords)
    if importance is not None:
        sets.append("importance=?")
        vals.append(importance)
    if memory_kind is not None:
        sets.append("memory_kind=?")
        vals.append(memory_kind if memory_kind in ('daily','friend') else 'long_term')
    if unresolved is not None:
        sets.append("unresolved=?")
        vals.append(1 if unresolved else 0)
    if evidence_summary is not None:
        sets.append("evidence_summary=?")
        vals.append(str(evidence_summary or "").strip())
    if sets:
        async with get_db() as db:
            await repository.update_memory_fields(db, mem_id, sets=sets, values=vals)
            await db.commit()

            # 如果内容修改了，重新生成 embedding
            if content is not None:
                emb = await get_embedding(content)
                if emb:
                    await repository.update_memory_embedding(
                        db, mem_id, _pack_embedding(emb)
                    )
                    await db.commit()


async def toggle_memory_unresolved(mem_id: str) -> dict:
    async with get_db() as db:
        row = await repository.get_memory_unresolved(db, mem_id)
        if not row:
            return {"ok": False, "message": "Memory not found"}
        new_val = 0 if row["unresolved"] else 1
        await repository.set_memory_unresolved(db, mem_id, new_val)
        await db.commit()
    return {"ok": True, "unresolved": new_val}


async def get_memory_source_legacy(mem_id: str) -> dict:
    """追溯聊天室记忆对应的原始聊天记录（私聊+群聊）"""
    async with get_db() as db:
        mem = await repository.get_memory_source_window(db, mem_id)
    if not mem or not mem["source_start_ts"] or not mem["source_end_ts"]:
        return {"ok": False, "message": "该记忆没有可追溯的原文"}

    user_name, ai_name, connor_name = get_chatroom_names()
    start_ts, end_ts = mem["source_start_ts"], mem["source_end_ts"]

    async with get_db() as db:
        rows = await repository.list_source_legacy_messages(db, start_ts, end_ts)

    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name}
    messages = []
    for r in rows:
        messages.append({
            "role": "assistant" if r["sender"] in ("aion", "connor") else "user",
            "name": name_map.get(r["sender"], r["sender"]),
            "content": r["content"],
            "created_at": r["created_at"],
        })
    return {"ok": True, "messages": messages}


async def get_memory_source(mem_id: str) -> dict:
    from memory_compression import resolve_source_message_ids

    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        mem = await repository.get_memory_source_row(db, mem_id)
    if not mem:
        return {"ok": False, "message": "Memory not found"}
    selected_ids = set(_source_ids_for_chatroom_memory(mem))
    if not selected_ids and str(mem["compression_batch_id"] or "").strip():
        selected_ids.update(await resolve_source_message_ids("chatroom", mem_id))
    if not selected_ids and (not mem["source_start_ts"] or not mem["source_end_ts"]):
        return {"ok": False, "message": "No source messages for this memory"}

    user_name, ai_name, connor_name = get_chatroom_names()
    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name}
    messages = []
    if mem["source_start_ts"] and mem["source_end_ts"]:
        async with get_db() as db:
            rows = await repository.list_source_messages_between(
                db, mem["source_start_ts"], mem["source_end_ts"]
            )
        for row in rows:
            messages.append({
                "id": f"chatroom:{row['id']}",
                "role": "assistant" if row["sender"] in ("aion", "connor") else "user",
                "name": name_map.get(row["sender"], row["sender"]),
                "source": row["source"],
                "content": row["content"],
                "created_at": row["created_at"],
            })

    if selected_ids:
        existing = {m["id"] for m in messages}
        async with get_db() as db:
            extra_rows = await repository.source_rows_by_ids(
                db, list(selected_ids - existing)
            )
        extra = [{
            "id": f"chatroom:{row['id']}",
            "role": "assistant" if row["sender"] in ("aion", "connor") else "user",
            "name": name_map.get(row["sender"], row["sender"]),
            "source": row["source"],
            "content": row["content"],
            "created_at": row["created_at"],
        } for row in extra_rows]
        messages.extend([m for m in extra if m["id"] not in existing])
        messages = [m for m in messages if m["id"] in selected_ids]

    exact_mode = bool(selected_ids)
    keywords = _chatroom_keyword_list(mem["keywords"])
    needles = _chatroom_content_needles(mem["content"])
    scored = []
    for msg in messages:
        score = 1.0 if msg["id"] in selected_ids else _chatroom_source_score(mem, msg, keywords, needles)
        scored.append((score, msg["id"]))
    recommended_ids = selected_ids
    if not exact_mode and scored:
        positive = [(score, source_id) for score, source_id in scored if score > 0]
        positive.sort(key=lambda item: item[0], reverse=True)
        recommended_ids = {source_id for _, source_id in positive[:8]}

    messages.sort(key=lambda x: x["created_at"])
    for msg in messages:
        msg["selected"] = msg["id"] in recommended_ids
        msg["recommended"] = msg["selected"]
    return {
        "ok": True,
        "messages": messages,
        "selected_count": sum(1 for msg in messages if msg["selected"]),
        "selection_mode": "saved" if exact_mode else "suggested",
    }


async def save_memory_source_selection(mem_id: str, source_message_ids: list[str]) -> dict:
    await _ensure_chatroom_memory_source_column()
    source_ids = []
    seen = set()
    for source_id in source_message_ids:
        text = str(source_id).strip()
        if not text or ":" not in text or text in seen:
            continue
        prefix, raw_id = text.split(":", 1)
        if prefix != "chatroom" or not raw_id:
            continue
        source_ids.append(text)
        seen.add(text)

    async with get_db() as db:
        source_rows = await repository.source_rows_by_ids(db, source_ids)
    found_ids = {f"chatroom:{row['id']}" for row in source_rows}
    source_ids = [source_id for source_id in source_ids if source_id in found_ids]
    source_rows.sort(key=lambda row: row["created_at"])
    source_start = source_rows[0]["created_at"] if source_rows else None
    source_end = source_rows[-1]["created_at"] if source_rows else None
    source_text = json.dumps(source_ids, ensure_ascii=False)

    now = time.time()
    async with get_db() as db:
        before = await repository.get_memory_source_snapshot(db, mem_id)
        if not before:
            return {"ok": False, "message": "Memory not found"}
        await repository.ensure_memory_source_edit_log(db)
        before_dict = dict(before)
        after_dict = {
            "id": mem_id,
            "source_msg_id": source_text,
            "source_start_ts": source_start,
            "source_end_ts": source_end,
        }
        await repository.insert_memory_source_edit_log(
            db,
            log_id=f"chatroom_mem_source_edit_{time.time_ns()}",
            mem_id=mem_id,
            before_json=json.dumps(before_dict, ensure_ascii=False),
            after_json=json.dumps(after_dict, ensure_ascii=False),
            created_at=now,
        )
        await repository.set_memory_source(
            db,
            mem_id,
            source_msg_id=source_text,
            source_start_ts=source_start,
            source_end_ts=source_end,
        )
        await db.commit()
    return {
        "ok": True,
        "id": mem_id,
        "source_msg_id": source_text,
        "source_start_ts": source_start,
        "source_end_ts": source_end,
        "selected_count": len(source_ids),
        **_memory_time_payload({"source_start_ts": source_start, "source_end_ts": source_end}),
    }


async def delete_memory(mem_id: str) -> dict:
    async with get_db() as db:
        await repository.delete_memory(db, mem_id)
        await db.commit()
    return {"ok": True}


async def trigger_digest(connor_model: str | None = None) -> dict:
    connor_model_key = _resolve_connor_model(connor_model)
    return await digest_chatroom(model_key=connor_model_key)
