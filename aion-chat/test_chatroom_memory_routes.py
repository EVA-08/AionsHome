"""HTTP characterization for chatroom memory list/create/update/source/digest.

These tests pin the externally visible behaviour of the endpoints that move
from ``routes.chatroom.legacy`` into ``routes.chatroom.memory`` (ticket #85)
plus the matching service/repository split.  They run against the real
application through ``app_client`` on an isolated database, so they stay valid
regardless of how the package is laid out internally.
"""

from __future__ import annotations

import asyncio
import json

import database


def _run(coro):
    return asyncio.run(coro)


def create_room(app_client, *, title: str = "记忆房间", room_type: str = "group") -> str:
    response = app_client.post(
        "/api/chatroom/rooms", json={"title": title, "type": room_type}
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def seed_message(
    msg_id: str,
    room_id: str,
    *,
    sender: str = "user",
    content: str = "正文",
    created_at: float = 100.0,
) -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages "
                "(id, room_id, sender, content, attachments, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (msg_id, room_id, sender, content, "[]", created_at),
            )
            await db.commit()

    _run(run())


def seed_memory(
    mem_id: str,
    room_id: str,
    *,
    content: str,
    keywords: str = "",
    importance: float = 0.5,
    created_at: float = 500.0,
    source_start_ts: float | None = None,
    source_end_ts: float | None = None,
    source_msg_id: str | None = None,
    memory_kind: str = "long_term",
) -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_memories "
                "(id, room_id, scope, content, keywords, importance, created_at, "
                "source_start_ts, source_end_ts, source_msg_id, memory_kind) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mem_id,
                    room_id,
                    "group",
                    content,
                    keywords,
                    importance,
                    created_at,
                    source_start_ts,
                    source_end_ts,
                    source_msg_id,
                    memory_kind,
                ),
            )
            await db.commit()

    _run(run())


def test_memory_create_list_update_and_unresolved(app_client):
    room_id = create_room(app_client)
    private_room_id = create_room(app_client, title="Connor", room_type="connor_1v1")

    created = app_client.post(
        f"/api/chatroom/rooms/{room_id}/memories",
        json={
            "content": "周末去了花市",
            "keywords": "花市,周末",
            "importance": 0.8,
            "memory_kind": "friend",
            "evidence_summary": "用户周末提到花市",
        },
    )
    assert created.status_code == 200
    assert created.json()["ok"] is True
    memory_id = created.json()["id"]
    assert memory_id.startswith("crm_")

    private_created = app_client.post(
        f"/api/chatroom/rooms/{private_room_id}/memories",
        json={"content": "私聊记忆", "memory_kind": "daily"},
    )
    assert private_created.status_code == 200
    private_memory_id = private_created.json()["id"]

    listed = app_client.get(f"/api/chatroom/rooms/{room_id}/memories")
    assert listed.status_code == 200
    items = {item["id"]: item for item in listed.json()}
    item = items[memory_id]
    assert item["room_id"] == room_id
    assert item["scope"] == "group"
    assert item["content"] == "周末去了花市"
    assert item["keywords"] == "花市,周末"
    assert item["importance"] == 0.8
    assert item["unresolved"] == 0
    assert item["memory_kind"] == "friend"
    assert item["memory_kind_label"] == "朋友记忆"
    assert item["evidence_summary"] == "用户周末提到花市"
    assert item["source_count"] == 0
    assert item["memory_time_label"].startswith("记录：")
    assert items[private_memory_id]["scope"] == "connor"

    updated = app_client.put(
        f"/api/chatroom/memories/{memory_id}",
        json={
            "content": "周末去花市买了花",
            "keywords": "花市",
            "importance": 0.9,
            "memory_kind": "daily",
            "unresolved": 1,
            "evidence_summary": "修正后的证据",
        },
    )
    assert updated.status_code == 200
    assert updated.json() == {"ok": True}

    refreshed = {
        item["id"]: item
        for item in app_client.get(
            f"/api/chatroom/rooms/{room_id}/memories"
        ).json()
    }[memory_id]
    assert refreshed["content"] == "周末去花市买了花"
    assert refreshed["keywords"] == "花市"
    assert refreshed["importance"] == 0.9
    assert refreshed["memory_kind"] == "daily"
    assert refreshed["memory_kind_label"] == "日常"
    assert refreshed["evidence_summary"] == "修正后的证据"
    assert refreshed["unresolved"] == 1

    toggled_off = app_client.patch(
        f"/api/chatroom/memories/{memory_id}/unresolved"
    )
    assert toggled_off.status_code == 200
    assert toggled_off.json() == {"ok": True, "unresolved": 0}
    toggled_on = app_client.patch(f"/api/chatroom/memories/{memory_id}/unresolved")
    assert toggled_on.json() == {"ok": True, "unresolved": 1}

    missing = app_client.patch("/api/chatroom/memories/nope/unresolved")
    assert missing.status_code == 200
    assert missing.json() == {"ok": False, "message": "Memory not found"}


def test_memory_source_views_and_selection(app_client):
    room_id = create_room(app_client)
    seed_message("m1", room_id, sender="user", content="我们去花市吧", created_at=100.0)
    seed_message("m2", room_id, sender="aion", content="好呀", created_at=110.0)
    seed_message("m3", room_id, sender="system", content="系统消息", created_at=115.0)
    seed_message("m4", room_id, sender="connor", content="后来买花了", created_at=400.0)

    created = app_client.post(
        f"/api/chatroom/rooms/{room_id}/memories",
        json={"content": "花市约定", "keywords": "花市"},
    )
    memory_id = created.json()["id"]

    empty = app_client.get(f"/api/chatroom/memories/{memory_id}/source")
    assert empty.status_code == 200
    assert empty.json() == {
        "ok": False,
        "message": "No source messages for this memory",
    }

    saved = app_client.post(
        f"/api/chatroom/memories/{memory_id}/source-selection",
        json={
            "source_message_ids": [
                "chatroom:m1",
                "chatroom:m2",
                "private:x",
                "bogus",
                "chatroom:m1",
                "chatroom:nope",
            ]
        },
    )
    assert saved.status_code == 200
    payload = saved.json()
    assert payload["ok"] is True
    assert payload["id"] == memory_id
    assert json.loads(payload["source_msg_id"]) == ["chatroom:m1", "chatroom:m2"]
    assert payload["source_start_ts"] == 100.0
    assert payload["source_end_ts"] == 110.0
    assert payload["selected_count"] == 2
    assert payload["memory_time"] == 100.0
    assert payload["memory_time_end"] == 110.0

    source = app_client.get(f"/api/chatroom/memories/{memory_id}/source")
    assert source.status_code == 200
    source_payload = source.json()
    assert source_payload["ok"] is True
    assert source_payload["selection_mode"] == "saved"
    assert source_payload["selected_count"] == 2
    assert [msg["id"] for msg in source_payload["messages"]] == [
        "chatroom:m1",
        "chatroom:m2",
    ]
    assert [msg["role"] for msg in source_payload["messages"]] == ["user", "assistant"]
    assert [msg["content"] for msg in source_payload["messages"]] == [
        "我们去花市吧",
        "好呀",
    ]
    assert all(msg["selected"] and msg["recommended"] for msg in source_payload["messages"])

    legacy = app_client.get(f"/api/chatroom/memories/{memory_id}/source-legacy")
    assert legacy.status_code == 200
    legacy_payload = legacy.json()
    assert legacy_payload["ok"] is True
    assert [msg["content"] for msg in legacy_payload["messages"]] == [
        "我们去花市吧",
        "好呀",
    ]
    assert [msg["role"] for msg in legacy_payload["messages"]] == ["user", "assistant"]

    resaved = app_client.post(
        f"/api/chatroom/memories/{memory_id}/source-selection",
        json={"source_message_ids": ["chatroom:m4"]},
    )
    assert resaved.json()["selected_count"] == 1
    assert resaved.json()["source_start_ts"] == 400.0
    assert resaved.json()["source_end_ts"] == 400.0
    only_m4 = app_client.get(f"/api/chatroom/memories/{memory_id}/source").json()
    assert [msg["id"] for msg in only_m4["messages"]] == ["chatroom:m4"]

    missing = app_client.post(
        "/api/chatroom/memories/nope/source-selection",
        json={"source_message_ids": ["chatroom:m1"]},
    )
    assert missing.status_code == 200
    assert missing.json() == {"ok": False, "message": "Memory not found"}


def test_memory_source_suggested_mode_uses_time_window(app_client):
    room_id = create_room(app_client)
    seed_message("m1", room_id, sender="user", content="我们去花市吧", created_at=100.0)
    seed_message("m2", room_id, sender="aion", content="好呀", created_at=110.0)
    seed_memory(
        "suggested",
        room_id,
        content="我们去花市吧",
        keywords="花市",
        source_start_ts=100.0,
        source_end_ts=110.0,
    )

    source = app_client.get("/api/chatroom/memories/suggested/source")
    assert source.status_code == 200
    payload = source.json()
    assert payload["ok"] is True
    assert payload["selection_mode"] == "suggested"
    assert [msg["id"] for msg in payload["messages"]] == [
        "chatroom:m1",
        "chatroom:m2",
    ]
    selected = {msg["id"]: msg["selected"] for msg in payload["messages"]}
    assert selected == {"chatroom:m1": True, "chatroom:m2": False}
    assert payload["selected_count"] == 1

    legacy = app_client.get("/api/chatroom/memories/suggested/source-legacy")
    assert legacy.status_code == 200
    assert [msg["content"] for msg in legacy.json()["messages"]] == [
        "我们去花市吧",
        "好呀",
    ]


def test_memory_digest_contract(app_client):
    room_id = create_room(app_client)

    response = app_client.post(f"/api/chatroom/rooms/{room_id}/digest", json={})
    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "message": "消息不足（0条），至少需要 40 条",
    }

    implicit = app_client.post(f"/api/chatroom/rooms/{room_id}/digest")
    assert implicit.status_code == 200
    assert implicit.json()["ok"] is False
    assert implicit.json()["message"].startswith("消息不足")
