"""Idle-event writes plus family-dynamics text and snapshots."""

from __future__ import annotations

import json
import time
from contextvars import ContextVar
from typing import Any

import aiosqlite

from autonomy.state import wake_summary_timeline_title
from autonomy_niches import archive_album_event
from config import load_worldbook
from database import get_db
from ws import manager


SEEKY_EVENT_PHRASES = {
    "feed": "投喂了",
    "clean": "清理了",
    "play": "玩耍了",
    "tease": "逗弄了",
    "scare": "吓唬了",
    "tap_glass": "拍打了玻璃",
    "threaten": "威胁了",
}

_AUTONOMY_WAKE_INTERNAL = ContextVar("autonomy_wake_internal", default=False)


def _clip(text: str, limit: int = 260) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


def _names() -> tuple[str, str, str]:
    try:
        from chatroom import get_chatroom_names
        return get_chatroom_names()
    except Exception:
        wb = load_worldbook()
        return wb.get("user_name", "用户"), wb.get("ai_name", "AI"), "第二位AI"


def _actor_label(actor: str) -> str:
    user_name, ai_name, connor_name = _names()
    if actor in ("aion", "assistant"):
        return ai_name
    if actor == "connor":
        return connor_name
    if actor == "user":
        return user_name
    return actor or "未知"


def _idle_event_home_title(row, shown_diary_ids: set[str], shown_moment_ids: set[str]) -> str | None:
    action = str(row["action"] or "")
    result_type = str(row["result_type"] or "")
    result_id = str(row["result_id"] or "")
    try:
        meta = json.loads(row["metadata"] or "{}")
    except Exception:
        meta = {}

    if meta.get("autonomy_wake_internal"):
        return None

    if action == "select":
        return None
    if action == "wake_summary":
        return wake_summary_timeline_title(
            row["title"],
            _actor_label(row["actor"]),
            meta,
        )
    if action == "seeky_interaction":
        phrase = SEEKY_EVENT_PHRASES.get(str(meta.get("seeky_action") or ""))
        return f"{_actor_label(row['actor'])}对Seeky{phrase}" if phrase else row["title"]
    if action == "home_dynamics_result":
        return None
    if action in ("billiards_invite", "billiards_result"):
        return row["title"]
    if action.endswith("_result") and result_type == "message":
        return None
    if action == "memory_browse_result":
        if result_type == "diary" and result_id in shown_diary_ids:
            return None
        if result_type == "moment" and result_id in shown_moment_ids:
            return None
        if result_type not in ("diary", "moment"):
            return None
    if action not in (
        "home_dynamics",
        "memory_browse",
        "memory_browse_result",
        "private_chat",
        "seeky_interaction",
        "role_chat",
        "cam_check",
        "web_roam",
        "wish_pool",
        "xhs_roam",
        "friend_visit_completed",
        "friend_visit_interrupted",
        "error",
    ):
        return None
    return row["title"]


async def append_idle_event(
    actor: str,
    action: str,
    title: str,
    detail: str = "",
    *,
    target_type: str = "",
    target_id: str = "",
    result_type: str = "",
    result_id: str = "",
    metadata: dict | None = None,
) -> dict:
    now = time.time()
    metadata = metadata or {}
    if _AUTONOMY_WAKE_INTERNAL.get() and not metadata.get("autonomy_public_summary"):
        metadata = {**metadata, "autonomy_wake_internal": True}
    if action == "select" and metadata.get("selected_action") == "seeky_interaction":
        title = f"{_actor_label(actor)}和 Seeky 进行了互动"
    elif action == "seeky_interaction":
        seeky_action = str(metadata.get("seeky_action") or "").strip()
        action_phrase = SEEKY_EVENT_PHRASES.get(seeky_action)
        if action_phrase:
            title = f"{_actor_label(actor)}对Seeky{action_phrase}"
    event = {
        "id": f"idle_{int(now * 1000)}_{time.time_ns() % 100000}",
        "actor": actor,
        "action": action,
        "title": title,
        "detail": detail,
        "target_type": target_type,
        "target_id": target_id,
        "result_type": result_type,
        "result_id": result_id,
        "metadata": metadata,
        "created_at": now,
    }
    async with get_db() as db:
        await db.execute(
            "INSERT INTO idle_events "
            "(id, actor, action, title, detail, target_type, target_id, result_type, result_id, metadata, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                event["id"], actor, action, title, detail, target_type, target_id,
                result_type, result_id, json.dumps(event["metadata"], ensure_ascii=False), now,
            ),
        )
        await archive_album_event(event, db)
        await db.commit()
    await manager.broadcast({"type": "idle_event", "data": event})
    return event


async def _home_dynamics_text(hours: int = 6, limit: int = 80) -> str:
    cutoff = time.time() - hours * 3600
    items: list[tuple[float, str]] = []
    shown_moment_ids: set[str] = set()
    shown_diary_ids: set[str] = set()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, author, content, created_at FROM moments WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            shown_moment_ids.add(str(r["id"]))
            items.append((r["created_at"], f"{_actor_label(r['author'])}发布了朋友圈：{_clip(r['content'], 120)}"))
        cur = await db.execute(
            "SELECT id, author, title, content, created_at FROM diary_entries WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            shown_diary_ids.add(str(r["id"]))
            items.append((r["created_at"], f"{_actor_label(r['author'])}发布了日记：{_clip(r['title'] or r['content'], 120)}"))
        cur = await db.execute(
            "SELECT sender, message, created_at FROM gifts WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            items.append((r["created_at"], f"{_actor_label(r['sender'] or 'aion')}送出了礼物：{_clip(r['message'], 120)}"))
        cur = await db.execute(
            "SELECT actor, action, title, result_type, result_id, metadata, created_at FROM idle_events WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            title = _idle_event_home_title(r, shown_diary_ids, shown_moment_ids)
            if title:
                items.append((r["created_at"], title))
    from memory_compression import list_compression_events
    for event in await list_compression_events(since=cutoff, limit=limit):
        text = event["title"] + (f"：{event['reflection']}" if event["reflection"] else "")
        items.append((event["timestamp"], text))
    if not items:
        return "（近6小时暂无家庭动态）"
    items.sort(key=lambda x: x[0])
    return "\n".join(f"[{time.strftime('%H:%M', time.localtime(ts))}] {text}" for ts, text in items[-limit:])


async def _home_dynamics_snapshot(hours: int = 6, limit: int = 80) -> tuple[str, list[dict]]:
    cutoff = time.time() - hours * 3600
    items: list[dict] = []
    shown_moment_ids: set[str] = set()
    shown_diary_ids: set[str] = set()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, author, content, created_at FROM moments "
            "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            actor_name = _actor_label(r["author"])
            shown_moment_ids.add(str(r["id"]))
            items.append({
                "kind": "moment",
                "id": r["id"],
                "author": r["author"],
                "created_at": r["created_at"],
                "title": f"{actor_name}发布了朋友圈：{_clip(r['content'], 120)}",
            })

        cur = await db.execute(
            "SELECT id, author, title, content, created_at FROM diary_entries "
            "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            actor_name = _actor_label(r["author"])
            shown_diary_ids.add(str(r["id"]))
            items.append({
                "kind": "diary",
                "id": r["id"],
                "author": r["author"],
                "created_at": r["created_at"],
                "title": f"{actor_name}发布了日记：{_clip(r['title'] or r['content'], 120)}",
            })

        cur = await db.execute(
            "SELECT id, image_path, message, created_at, sender FROM gifts "
            "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            actor = r["sender"] or "aion"
            items.append({
                "kind": "gift",
                "id": r["id"],
                "author": actor,
                "created_at": r["created_at"],
                "title": f"{_actor_label(actor)}送出了礼物：{_clip(r['message'], 120)}",
            })

        cur = await db.execute(
            "SELECT id, actor, action, title, result_type, result_id, metadata, created_at FROM idle_events "
            "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
            (cutoff, limit),
        )
        for r in await cur.fetchall():
            title = _idle_event_home_title(r, shown_diary_ids, shown_moment_ids)
            if title:
                items.append({
                    "kind": "idle_event",
                    "id": r["id"],
                    "author": r["actor"],
                    "created_at": r["created_at"],
                    "title": title,
                })

    from memory_compression import list_compression_events
    for event in await list_compression_events(since=cutoff, limit=limit):
        items.append({
            "kind": event["kind"], "id": event["source_id"], "author": event["author"],
            "created_at": event["timestamp"],
            "title": event["title"] + (f"：{event['reflection']}" if event["reflection"] else ""),
        })
    items.sort(key=lambda x: x["created_at"])
    items = items[-limit:]
    for idx, item in enumerate(items, 1):
        item["index"] = idx
    if not items:
        return "（近6小时暂无家庭动态）", []
    text = "\n".join(
        f"{item['index']}. [{time.strftime('%H:%M', time.localtime(item['created_at']))}] {item['title']}"
        for item in items
    )
    return text, items


def _home_item_by_index(items: list[dict], index: Any, *, kind: str | None = None, exclude_author: str | None = None) -> dict | None:
    try:
        idx = int(index)
    except Exception:
        idx = 0
    candidates = [item for item in items if (not kind or item.get("kind") == kind)]
    if exclude_author:
        candidates = [item for item in candidates if item.get("author") != exclude_author]
    for item in candidates:
        if item.get("index") == idx:
            return item
    return candidates[-1] if candidates else None


async def _write_home_dynamics_diary(actor: str, result: dict, text: str) -> dict | None:
    from diary import save_diary_entry
    title = str(result.get("diary_title") or "").strip() or "看了看家里的近况"
    content = str(result.get("diary_content") or "").strip()
    if not content:
        content = f"刚刚翻看了近6小时的家庭动态，心里留下了一点想法。\n\n{text}"
    diary = await save_diary_entry(
        author=actor,
        title=title,
        content=content,
        mood=str(result.get("diary_mood") or "").strip(),
        source_type="idle_home_dynamics",
        source_ref="home_dynamics",
    )
    if diary:
        await append_idle_event(
            actor, "home_dynamics_result", f"{_actor_label(actor)}根据家庭动态写了日记",
            _clip(diary.get("title") or diary.get("content") or ""), result_type="diary", result_id=diary["id"],
        )
    return diary
