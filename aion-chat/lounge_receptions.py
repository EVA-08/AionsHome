"""Read existing local Visitor Lounge conversations without modifying its DB."""

from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from config import BASE_DIR


RECEPTION_PREFIX = "reception:"
LOUNGE_DATABASE_PATH = BASE_DIR.parent / "AionsHome-Visitor-Lounge/data/visitor-lounge.sqlite3"
_VALID_ACTORS = frozenset({"connor", "aion"})

# Lounge messages belong to a visitor rather than a visit. Bound each conversation
# by its start/end and the next visit, so repeat visits never mix their messages.
# Identity claiming saves the first welcome before the first visit is opened.
_MESSAGES_IN_VISIT = """
    m.visitor_id = v.visitor_id AND m.delivery_status = 'accepted'
    AND (julianday(m.created_at) >= julianday(v.started_at) OR NOT EXISTS (
        SELECT 1 FROM visits previous_visit
        WHERE previous_visit.visitor_id = v.visitor_id
          AND julianday(previous_visit.started_at) < julianday(v.started_at)
    ))
    AND (v.ended_at IS NULL OR julianday(m.created_at) <= julianday(v.ended_at))
    AND NOT EXISTS (
        SELECT 1 FROM visits next_visit
        WHERE next_visit.visitor_id = v.visitor_id
          AND julianday(next_visit.started_at) > julianday(v.started_at)
          AND julianday(next_visit.started_at) <= julianday(m.created_at)
    )
"""
def _generated_reply_exists_sql(*, has_generation_jobs: bool, alias: str = "m") -> str:
    if not has_generation_jobs:
        return "0"
    return (
        f"EXISTS (SELECT 1 FROM generation_jobs gj "
        f"WHERE gj.response_message_id = {alias}.id)"
    )


def _visit_select(
    actor_id: str, *, has_host_id: bool, has_generation_jobs: bool = False
) -> str:
    if has_host_id:
        if actor_id == "aion":
            turn_count_expr = (
                f"(SELECT COUNT(*) FROM messages m WHERE {_MESSAGES_IN_VISIT} "
                "AND m.sender = 'host' AND m.host_id = 'aion')"
            )
            visit_filter = (
                f"EXISTS (SELECT 1 FROM messages m WHERE {_MESSAGES_IN_VISIT} "
                "AND m.sender = 'host' AND m.host_id = 'aion')"
            )
        else:
            has_explicit = (
                f"EXISTS (SELECT 1 FROM messages m2 WHERE m2.visitor_id = v.visitor_id "
                "AND m2.delivery_status = 'accepted' AND m2.sender = 'host' "
                "AND m2.host_id IN ('connor', 'aion') "
                "AND (julianday(m2.created_at) >= julianday(v.started_at) OR NOT EXISTS ("
                "SELECT 1 FROM visits pv WHERE pv.visitor_id = v.visitor_id "
                "AND julianday(pv.started_at) < julianday(v.started_at))) "
                "AND (v.ended_at IS NULL OR julianday(m2.created_at) <= julianday(v.ended_at)) "
                "AND NOT EXISTS (SELECT 1 FROM visits nv WHERE nv.visitor_id = v.visitor_id "
                "AND julianday(nv.started_at) > julianday(v.started_at) "
                "AND julianday(nv.started_at) <= julianday(m2.created_at)))"
            )
            is_legacy_reply = _generated_reply_exists_sql(
                has_generation_jobs=has_generation_jobs, alias="m"
            )
            turn_count_expr = (
                f"(SELECT COUNT(*) FROM messages m WHERE {_MESSAGES_IN_VISIT} "
                "AND m.sender = 'host' AND (m.host_id = 'connor' "
                f"OR (m.host_id IS NULL AND (NOT {has_explicit} OR {is_legacy_reply}))))"
            )
            visit_filter = (
                f"(EXISTS (SELECT 1 FROM messages m WHERE {_MESSAGES_IN_VISIT} "
                "AND m.sender = 'host' AND COALESCE(m.host_id, 'connor') = 'connor') "
                f"OR NOT EXISTS (SELECT 1 FROM messages m WHERE {_MESSAGES_IN_VISIT} "
                "AND m.sender = 'host'))"
            )
    else:
        turn_count_expr = (
            f"(SELECT COUNT(*) FROM messages m WHERE {_MESSAGES_IN_VISIT} AND m.sender = 'host')"
        )
        visit_filter = "1=1" if actor_id == "connor" else "1=0"
    return f"""
        SELECT v.id, v.started_at, v.ended_at, p.display_name,
               {turn_count_expr} AS turn_count
        FROM visits v JOIN visitors p ON p.id = v.visitor_id
        WHERE {visit_filter}
    """


def _timestamp(value):
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _visit(row, actor_id: str = "connor", *, host_ids: list[str] | None = None):
    return {
        "id": RECEPTION_PREFIX + row[0],
        "actor_id": actor_id,
        "direction": "inbound",
        "partner_name": row[3] or "访客",
        "friend_id": "",
        "topic": "来家里做客",
        "status": "running" if row[2] is None else "ended",
        "turn_count": row[4],
        "host_ids": host_ids if host_ids else ["connor"],
        "started_at": _timestamp(row[1]),
        "finished_at": _timestamp(row[2]),
    }


async def _has_host_id_column(db: aiosqlite.Connection) -> bool:
    cursor = await db.execute("PRAGMA table_info(messages)")
    columns = {row[1] for row in await cursor.fetchall()}
    return "host_id" in columns


async def _has_generation_jobs_table(db: aiosqlite.Connection) -> bool:
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='generation_jobs'"
    )
    return await cursor.fetchone() is not None


async def _visit_host_ids(
    db: aiosqlite.Connection,
    visit_id: str,
    *,
    has_host_id: bool,
    has_generation_jobs: bool = False,
) -> list[str]:
    if not has_host_id:
        return ["connor"]
    legacy_reply = _generated_reply_exists_sql(
        has_generation_jobs=has_generation_jobs, alias="m"
    )
    cursor = await db.execute(
        f"""SELECT CASE WHEN m.host_id IN ('connor', 'aion') THEN m.host_id ELSE 'connor' END
            FROM visits v JOIN messages m ON {_MESSAGES_IN_VISIT}
            WHERE v.id = ? AND m.sender = 'host'
              AND (m.host_id IN ('connor', 'aion') OR (m.host_id IS NULL AND {legacy_reply}))
            ORDER BY m.rowid ASC""",
        (visit_id,),
    )
    ordered = list(dict.fromkeys(str(row[0]) for row in await cursor.fetchall()))
    return ordered or ["connor"]


class LoungeReceptionHistory:
    def __init__(self, path: Path = LOUNGE_DATABASE_PATH):
        self.path = path

    def _connect(self):
        # mode=ro also prevents accidentally creating a blank lounge database.
        return aiosqlite.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)

    async def recent(self, actor_id: str, limit: int = 50) -> list[dict]:
        if actor_id not in _VALID_ACTORS or not self.path.is_file():
            return []
        async with self._connect() as db:
            has_host_id = await _has_host_id_column(db)
            has_generation_jobs = has_host_id and await _has_generation_jobs_table(db)
            sql = _visit_select(
                actor_id,
                has_host_id=has_host_id,
                has_generation_jobs=has_generation_jobs,
            )
            cursor = await db.execute(
                sql + " ORDER BY julianday(v.started_at) DESC, v.id DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            )
            rows = await cursor.fetchall()
            visits: list[dict] = []
            for row in rows:
                host_ids = await _visit_host_ids(
                    db,
                    str(row[0]),
                    has_host_id=has_host_id,
                    has_generation_jobs=has_generation_jobs,
                )
                visits.append(_visit(row, actor_id, host_ids=host_ids))
            return visits

    async def get(self, actor_id: str, visit_id: str) -> dict | None:
        if (
            actor_id not in _VALID_ACTORS
            or not visit_id.startswith(RECEPTION_PREFIX)
            or not self.path.is_file()
        ):
            return None
        local_id = visit_id[len(RECEPTION_PREFIX):]
        async with self._connect() as db:
            has_host_id = await _has_host_id_column(db)
            has_generation_jobs = has_host_id and await _has_generation_jobs_table(db)
            sql = _visit_select(
                actor_id,
                has_host_id=has_host_id,
                has_generation_jobs=has_generation_jobs,
            )
            cursor = await db.execute(sql + " AND v.id = ?", (local_id,))
            row = await cursor.fetchone()
            if row is None:
                return None
            host_ids = await _visit_host_ids(
                db,
                local_id,
                has_host_id=has_host_id,
                has_generation_jobs=has_generation_jobs,
            )
            visit = _visit(row, actor_id, host_ids=host_ids)
            legacy_reply = _generated_reply_exists_sql(
                has_generation_jobs=has_generation_jobs, alias="m"
            )
            select_cols = (
                "m.id, m.sender, m.content, m.created_at, m.host_id, "
                f"CASE WHEN m.host_id IS NULL AND {legacy_reply} THEN 1 ELSE 0 END"
                if has_host_id
                else "m.id, m.sender, m.content, m.created_at, NULL, 0"
            )
            cursor = await db.execute(
                f"""SELECT {select_cols}
                    FROM visits v JOIN messages m ON {_MESSAGES_IN_VISIT}
                    WHERE v.id = ? ORDER BY m.rowid ASC""",
                (local_id,),
            )
            message_rows = await cursor.fetchall()
            has_explicit_host = any(
                item[1] == "host" and item[4] in ("connor", "aion")
                for item in message_rows
            )
            formatted: list[dict] = []
            for message in message_rows:
                is_host = message[1] == "host"
                raw_host_id = message[4] if message[4] in ("connor", "aion") else None
                is_legacy_reply = bool(message[5])
                entry: dict[str, object] = {
                    "id": message[0],
                    "direction": "outbound" if is_host else "inbound",
                    "content": message[2],
                    "created_at": _timestamp(message[3]),
                }
                if is_host:
                    if raw_host_id is not None:
                        entry["speaker_id"] = raw_host_id
                    elif not has_explicit_host or is_legacy_reply:
                        entry["speaker_id"] = "connor"
                    else:
                        entry["speaker_id"] = "system"
                elif raw_host_id is not None:
                    entry["target_host_id"] = raw_host_id
                formatted.append(entry)
            visit["messages"] = formatted
            return visit
