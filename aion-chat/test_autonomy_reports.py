"""Characterization tests for autonomy idle-event and family-dynamics writers.

These assert the externally observable write format and timeline text that
P4-T09 must preserve verbatim when the writers move into the ``autonomy``
package. They use the real isolated database rather than patching internal
``get_db`` bindings, so they keep working wherever the implementation lives.
"""

import asyncio
import json
import time

import aiosqlite
import pytest

import autonomy
import database


def _run(coro):
    return asyncio.run(coro)


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    async def fetch():
        async with aiosqlite.connect(database.DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            return [dict(row) for row in await cur.fetchall()]

    return _run(fetch())


@pytest.fixture
def autonomy_db(isolated_data_dir):
    _run(database.init_db())
    return isolated_data_dir


def test_append_idle_event_writes_the_stable_row_shape(autonomy_db):
    event = _run(autonomy.append_idle_event(
        "aion",
        "private_chat",
        "Aion说了一句话",
        "刚刚想到你。",
        target_type="user",
        target_id="u1",
        result_type="message",
        result_id="m1",
        metadata={"reason": "想你了"},
    ))

    assert event["actor"] == "aion"
    assert event["action"] == "private_chat"
    assert event["title"] == "Aion说了一句话"
    assert event["detail"] == "刚刚想到你。"
    assert event["target_type"] == "user"
    assert event["target_id"] == "u1"
    assert event["result_type"] == "message"
    assert event["result_id"] == "m1"
    assert event["metadata"] == {"reason": "想你了"}
    assert isinstance(event["created_at"], float)
    assert event["id"].startswith(f"idle_{int(event['created_at'] * 1000)}_")

    row = _rows("SELECT * FROM idle_events WHERE id=?", (event["id"],))[0]
    assert row["actor"] == "aion"
    assert row["action"] == "private_chat"
    assert row["title"] == "Aion说了一句话"
    assert row["detail"] == "刚刚想到你。"
    assert row["target_type"] == "user"
    assert row["target_id"] == "u1"
    assert row["result_type"] == "message"
    assert row["result_id"] == "m1"
    assert json.loads(row["metadata"]) == {"reason": "想你了"}
    assert row["created_at"] == event["created_at"]


def test_internal_wake_metadata_is_added_and_hides_the_timeline_title(autonomy_db):
    token = autonomy._AUTONOMY_WAKE_INTERNAL.set(True)
    try:
        event = _run(autonomy.append_idle_event("connor", "cam_check", "查看了监控"))
    finally:
        autonomy._AUTONOMY_WAKE_INTERNAL.reset(token)

    assert event["metadata"]["autonomy_wake_internal"] is True
    row = {
        "action": "cam_check",
        "result_type": "",
        "result_id": "",
        "metadata": json.dumps(event["metadata"]),
        "actor": "connor",
        "title": event["title"],
    }
    assert autonomy._idle_event_home_title(row, set(), set()) is None


def test_public_wake_summary_is_not_marked_internal(autonomy_db):
    token = autonomy._AUTONOMY_WAKE_INTERNAL.set(True)
    try:
        event = _run(autonomy.append_idle_event(
            "connor",
            "wake_summary",
            "Connor休息了一会儿",
            metadata={"autonomy_public_summary": True, "selected_action": "rest"},
        ))
    finally:
        autonomy._AUTONOMY_WAKE_INTERNAL.reset(token)

    assert "autonomy_wake_internal" not in event["metadata"]
    row = {
        "action": "wake_summary",
        "result_type": "",
        "result_id": "",
        "metadata": json.dumps(event["metadata"]),
        "actor": "connor",
        "title": event["title"],
    }
    assert autonomy._idle_event_home_title(row, set(), set()) == "Connor休息了一会儿"


def test_seeky_interaction_title_uses_the_phrase_table(autonomy_db):
    event = _run(autonomy.append_idle_event(
        "aion",
        "seeky_interaction",
        "ignored title",
        metadata={"seeky_action": "feed"},
    ))

    assert event["title"].endswith("对Seeky投喂了")


def test_home_dynamics_snapshot_orders_and_indexes_mixed_family_items(autonomy_db):
    now = time.time()

    async def seed():
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute(
                "INSERT INTO moments(id,author,content,created_at) VALUES(?,?,?,?)",
                ("mo1", "aion", "今天一起散步", now - 30),
            )
            await db.execute(
                "INSERT INTO diary_entries(id,author,title,content,created_at) VALUES(?,?,?,?,?)",
                ("di1", "connor", "起风了", "窗外的树叶在响", now - 20),
            )
            await db.execute(
                "INSERT INTO gifts(id,image_path,sender,message,created_at) VALUES(?,?,?,?,?)",
                ("gi1", "uploads/gift.png", "connor", "送了一朵花", now - 10),
            )
            await db.execute(
                "INSERT INTO idle_events(id,actor,action,title,detail,metadata,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("ev1", "aion", "private_chat", "Aion说了一句话", "", "{}", now),
            )
            await db.commit()

    _run(seed())

    text, items = _run(autonomy._home_dynamics_snapshot(6))

    assert [item["kind"] for item in items] == ["moment", "diary", "gift", "idle_event"]
    assert [item["index"] for item in items] == [1, 2, 3, 4]
    assert "发布了朋友圈" in items[0]["title"]
    assert "发布了日记" in items[1]["title"]
    assert "送出了礼物" in items[2]["title"]
    assert items[3]["title"] == "Aion说了一句话"

    lines = text.splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("1. [")
    assert lines[3].startswith("4. [")
    assert lines[3].endswith("Aion说了一句话")


def test_home_dynamics_text_matches_the_snapshot_titles(autonomy_db):
    now = time.time()

    async def seed():
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute(
                "INSERT INTO moments(id,author,content,created_at) VALUES(?,?,?,?)",
                ("mo2", "connor", "今天的云很好看", now - 5),
            )
            await db.commit()

    _run(seed())

    text = _run(autonomy._home_dynamics_text(6))

    assert text.startswith("[")
    assert "发布了朋友圈：今天的云很好看" in text
