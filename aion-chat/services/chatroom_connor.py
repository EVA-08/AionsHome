"""Business logic for chatroom Connor state, private whispers and helpers.

Model resolution and Connor stream routing are delegated to the stable
``services.connor`` module from T01.  ``routes.chatroom.connor`` only wires the
Connor status HTTP endpoint and imports this module directly; it does not
re-export the pre-split helper names.

HTTP parsing, Pydantic models and ``HTTPException`` mapping stay in the route
layer.  This module imports no FastAPI types, and it never imports a route
module.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import aiosqlite

from config import ALBUM_IMAGES_DIR, CODEX_UPLOADS_DIR, default_model_key
from chatroom import check_connor_online, get_chatroom_names
from database import get_db
from services.connor import (
    _resolve_aion_chat_model,
    _resolve_aion_model,
    _resolve_connor_chat_model,
    _resolve_connor_model,
    _stream_connor_model,
)
from sync_events import broadcast_synced
from ws import manager


# ══════════════════════════════════════════════════
#  Connor 状态
# ══════════════════════════════════════════════════

async def connor_status() -> dict:
    online = await check_connor_online()
    return {"online": online}


# ══════════════════════════════════════════════════
#  私聊耳语
# ══════════════════════════════════════════════════

async def _get_or_create_aion_private_conv() -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id FROM conversations ORDER BY updated_at DESC LIMIT 1")
        row = await cur.fetchone()
        if row:
            return row["id"]

        now = time.time()
        conv_id = f"conv_{time.time_ns()}"
        await db.execute(
            "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
            (conv_id, "悄悄话", default_model_key(), now, now),
        )
        await db.commit()

    conv = {"id": conv_id, "title": "悄悄话", "model": default_model_key(), "created_at": now, "updated_at": now}
    await manager.broadcast({"type": "conv_created", "data": conv})
    return conv_id


async def _send_aion_private_whisper(content: str):
    content = content.strip()
    if not content:
        return

    conv_id = await _get_or_create_aion_private_conv()
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_whisper"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "assistant", content, now, "[]"),
        )
        await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conv_id))
        await db.commit()

    msg = {"id": msg_id, "conv_id": conv_id, "role": "assistant", "content": content, "created_at": now, "attachments": []}
    await broadcast_synced(manager, {"type": "msg_created", "data": msg})
    return {"target_type": "conversation", "target_id": conv_id}


async def _get_or_create_connor_private_room() -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id FROM chatroom_rooms WHERE type = 'connor_1v1' ORDER BY updated_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
        if row:
            return row["id"]

        now = time.time()
        room_id = f"cr_{time.time_ns()}"
        connor_name = get_chatroom_names()[2]
        title = f"和 {connor_name} 私聊"
        await db.execute(
            "INSERT INTO chatroom_rooms (id, title, type, aion_persona, connor_persona, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (room_id, title, "connor_1v1", "", "", now, now),
        )
        await db.commit()

    room = {
        "id": room_id, "title": title, "type": "connor_1v1",
        "aion_persona": "", "connor_persona": "",
        "context_minutes": 30, "ai_chat_rounds": 1,
        "created_at": now, "updated_at": now, "message_count": 0,
    }
    await manager.broadcast({"type": "chatroom_room_created", "data": room})
    return room_id


async def _send_connor_private_whisper(content: str, *, save_message):
    content = content.strip()
    if not content:
        return

    private_room_id = await _get_or_create_connor_private_room()
    # The originating group reply owns playback, preserving its text order.
    await save_message(private_room_id, "connor", content, msg_id=f"cm_{time.time_ns()}_w", auto_tts=False)
    return {"target_type": "room", "target_id": private_room_id}


def _private_whisper_attachments(triggered: dict) -> list[dict]:
    count = triggered.get("private_whisper_count", 0)
    # UI receipt only; no private content or display text enters model history.
    target = triggered.get("private_whisper_target") or {}
    return [{"type": "private_whisper_sent", "count": count, **target}] if count else []


# ══════════════════════════════════════════════════
#  Connor 群内回复辅助
# ══════════════════════════════════════════════════

_CONNOR_IMG_TAG_RE = re.compile(r'\[\[image:/uploads/(?!album/)')


def _rewrite_connor_paths(text: str) -> str:
    """将 Connor 回复中的 [[image:/uploads/...]] 重写为 [[image:/cr-uploads/...]]
    Connor 端 /uploads/ 对应本地 Connor-Codex/uploads/，
    aion-chat 端挂载在 /cr-uploads/"""
    return _CONNOR_IMG_TAG_RE.sub('[[image:/cr-uploads/', text)


def _attachments_to_connor_images(attachments: list) -> list[dict]:
    """将 /cr-uploads/... 附件列表转为 Connor 需要的 {url, path} 格式"""
    images = []
    for att in (attachments or []):
        url = att if isinstance(att, str) else (att.get("url") or "")
        if not url:
            continue
        # /cr-uploads/2026-05-07/xxx.jpg → Connor-Codex/uploads/2026-05-07/xxx.jpg
        if url.startswith("/uploads/album/"):
            abs_path = str(ALBUM_IMAGES_DIR / Path(url).name)
        elif url.startswith("/cr-uploads/"):
            rel = url[len("/cr-uploads/"):]
            abs_path = str(CODEX_UPLOADS_DIR / rel).replace("/", "\\")
        else:
            abs_path = url
        images.append({"url": url, "path": abs_path})
    return images


def _collect_last_user_images(msgs: list[dict]) -> list[dict]:
    """从消息列表中提取最后一条用户消息的图片，转为 Connor images 格式"""
    for m in reversed(msgs):
        if m.get("sender") == "user":
            atts = m.get("attachments", [])
            if isinstance(atts, str):
                try: atts = json.loads(atts) if atts else []
                except: atts = []
            if atts:
                return _attachments_to_connor_images(atts)
            break
    return []
