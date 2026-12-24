"""
摄像头监控日志与时间线：日志读写、清理、最近消息时间与最近聊天记录查询。
"""

import asyncio
import json
import re
import sqlite3
import time
from pathlib import Path

import aiosqlite

from active_window_state import last_user_private_conversation
from config import DB_PATH, MONITOR_LOGS_DIR
from database import get_db


# ── 监控日志文件读写 ──────────────────────────────
def _today_log_path() -> Path:
    return MONITOR_LOGS_DIR / f"{time.strftime('%Y-%m-%d')}.jsonl"


def append_monitor_log(entry: dict):
    path = _today_log_path()
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_monitor_logs(date_str: str = None) -> list:
    if not date_str:
        date_str = time.strftime('%Y-%m-%d')
    path = MONITOR_LOGS_DIR / f"{date_str}.jsonl"
    if not path.exists():
        return []
    entries = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except Exception:
                    pass
    return entries


def read_logs_since(since_ts: float) -> list:
    import datetime as _dt
    since_date = _dt.date.fromtimestamp(since_ts)
    result = []
    for logfile in sorted(MONITOR_LOGS_DIR.glob("*.jsonl")):
        # 按文件名日期跳过不可能包含目标时间戳的旧文件
        try:
            if _dt.date.fromisoformat(logfile.stem) < since_date:
                continue
        except ValueError:
            pass
        with open(logfile, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if entry.get("timestamp", 0) >= since_ts:
                        result.append(entry)
                except Exception:
                    pass
    return result


def cleanup_old_logs(keep_days: int = 3):
    import datetime
    cutoff = datetime.date.today() - datetime.timedelta(days=keep_days)
    for logfile in MONITOR_LOGS_DIR.glob("*.jsonl"):
        try:
            file_date = datetime.date.fromisoformat(logfile.stem)
            if file_date < cutoff:
                logfile.unlink()
        except Exception:
            pass


def get_last_user_msg_time() -> float:
    """同步版本（仅供非 async 上下文使用）"""
    conn = sqlite3.connect(str(DB_PATH))
    try:
        cur = conn.execute("SELECT created_at FROM messages WHERE role='user' ORDER BY created_at DESC LIMIT 1")
        row = cur.fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


async def async_get_last_user_msg_time() -> float:
    """异步版本，避免在事件循环中阻塞"""
    async with get_db() as db:
        cur = await db.execute("SELECT created_at FROM messages WHERE role='user' ORDER BY created_at DESC LIMIT 1")
        row = await cur.fetchone()
        return row[0] if row else 0


async def async_get_last_aion_timeline_user_msg_time(conv_id: str = None) -> float:
    """哨兵视角的最后用户发言时间：合并两位 AI 的活跃对话。"""
    latest_ts = 0.0
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if not conv_id:
            conv = await last_user_private_conversation(db)
            conv_id = conv["id"] if conv else None

        if conv_id:
            cur = await db.execute(
                "SELECT created_at FROM messages "
                "WHERE conv_id=? AND role='user' "
                "ORDER BY created_at DESC LIMIT 1",
                (conv_id,),
            )
            row = await cur.fetchone()
            if row and row["created_at"]:
                latest_ts = max(latest_ts, float(row["created_at"]))

        cur = await db.execute(
            "SELECT id FROM chatroom_rooms "
            "WHERE type='group' ORDER BY updated_at DESC LIMIT 1"
        )
        room = await cur.fetchone()
        if room:
            cur = await db.execute(
                "SELECT created_at FROM chatroom_messages "
                "WHERE room_id=? AND sender='user' "
                "ORDER BY created_at DESC LIMIT 1",
                (room["id"],),
            )
            row = await cur.fetchone()
            if row and row["created_at"]:
                latest_ts = max(latest_ts, float(row["created_at"]))

        cur = await db.execute(
            "SELECT id FROM chatroom_rooms "
            "WHERE type='connor_1v1' ORDER BY updated_at DESC LIMIT 1"
        )
        connor_room = await cur.fetchone()
        if connor_room:
            cur = await db.execute(
                "SELECT created_at FROM chatroom_messages "
                "WHERE room_id=? AND sender='user' "
                "ORDER BY created_at DESC LIMIT 1",
                (connor_room["id"],),
            )
            row = await cur.fetchone()
            if row and row["created_at"]:
                latest_ts = max(latest_ts, float(row["created_at"]))

    from external_activity import last_interaction
    outside_ts = await asyncio.to_thread(last_interaction, 'aion')
    return max(latest_ts, outside_ts)


async def async_get_recent_aion_timeline_text(
    conv_id: str = None,
    limit: int = 10,
    *,
    user_name: str = "用户",
    ai_name: str = "AI",
    connor_name: str = "AI",
) -> str:
    """给哨兵看的最近聊天记录，合并主私聊、群聊和第二 AI 私聊。"""
    rows = []
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if not conv_id:
            conv = await last_user_private_conversation(db)
            conv_id = conv["id"] if conv else None

        if conv_id:
            cur = await db.execute(
                "SELECT '私聊' AS source, role AS sender, content, created_at "
                "FROM messages "
                "WHERE conv_id=? AND role IN ('user','assistant') "
                "ORDER BY created_at DESC LIMIT ?",
                (conv_id, limit),
            )
            rows.extend(dict(r) for r in await cur.fetchall())

        cur = await db.execute(
            "SELECT id FROM chatroom_rooms "
            "WHERE type='connor_1v1' ORDER BY updated_at DESC LIMIT 1"
        )
        connor_room = await cur.fetchone()
        if connor_room:
            cur = await db.execute(
                "SELECT '第二AI私聊' AS source, sender, content, created_at "
                "FROM chatroom_messages "
                "WHERE room_id=? AND sender IN ('user','connor') "
                "ORDER BY created_at DESC LIMIT ?",
                (connor_room["id"], limit),
            )
            rows.extend(dict(r) for r in await cur.fetchall())

        cur = await db.execute(
            "SELECT id FROM chatroom_rooms "
            "WHERE type='group' ORDER BY updated_at DESC LIMIT 1"
        )
        room = await cur.fetchone()
        if room:
            cur = await db.execute(
                "SELECT '群聊' AS source, sender, content, created_at "
                "FROM chatroom_messages "
                "WHERE room_id=? AND sender IN ('user','aion','connor') "
                "ORDER BY created_at DESC LIMIT ?",
                (room["id"], limit),
            )
            rows.extend(dict(r) for r in await cur.fetchall())

    rows.sort(key=lambda r: r.get("created_at") or 0)
    rows = rows[-limit:]
    lines = []
    for r in rows:
        sender = r.get("sender")
        if sender == "user":
            name = user_name
        elif sender in ("assistant", "aion"):
            name = ai_name
        elif sender == "connor":
            name = connor_name
        else:
            name = str(sender or "unknown")
        content = (r.get("content") or "").strip()
        if sender in ("assistant", "aion"):
            content = _strip_leading_cli_role_header(content)
        content = re.sub(r"<meta>.*?</meta>", "", content, flags=re.S).strip()
        content = content[:200] + "..." if len(content) > 200 else content
        if content:
            lines.append(f"[{r.get('source')}] {name}: {content}")
    return "\n".join(lines)


def _strip_leading_cli_role_header(text: str) -> str:
    """去掉 CLI 偶尔回吐的续写角色标签，如开头的 [Assistant]。"""
    if not text:
        return text
    return re.sub(r"^\s*\[(?:Assistant|Model|AI|Aion)\]\s*", "", text, count=1).lstrip()
