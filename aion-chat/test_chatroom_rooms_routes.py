"""HTTP characterization for chatroom room CRUD, room settings and global config.

These tests exercise the behaviour through ``app_client`` (the ``main.app``
FastAPI seam) so the routes.chatroom package split can move code without
changing the observable HTTP contract.
"""

from __future__ import annotations


def _create_room(app_client, **overrides):
    body = {"title": "测试房间", "type": "group", **overrides}
    response = app_client.post("/api/chatroom/rooms", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_create_list_get_and_delete_room(app_client):
    created = _create_room(app_client, title="房间 A")

    assert created["title"] == "房间 A"
    assert created["type"] == "group"
    assert created["context_limit"] == 30
    assert created["context_minutes"] == 30
    assert created["ai_chat_rounds"] == 1
    assert created["message_count"] == 0

    listed = app_client.get("/api/chatroom/rooms")
    assert listed.status_code == 200
    assert created["id"] in {room["id"] for room in listed.json()}
    listed_room = next(room for room in listed.json() if room["id"] == created["id"])
    assert listed_room["context_limit"] == 30

    fetched = app_client.get(f"/api/chatroom/rooms/{created['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["title"] == "房间 A"
    assert fetched.json()["context_limit"] == 30

    deleted = app_client.delete(f"/api/chatroom/rooms/{created['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}

    missing = app_client.get(f"/api/chatroom/rooms/{created['id']}")
    assert missing.status_code == 200
    assert missing.json() == {"error": "房间不存在"}


def test_create_room_rejects_unknown_type(app_client):
    response = app_client.post(
        "/api/chatroom/rooms", json={"title": "坏房间", "type": "solo"}
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "不支持的房间类型"


def test_update_room_accepts_context_limit_and_legacy_context_minutes(app_client):
    room = _create_room(app_client)

    updated = app_client.put(
        f"/api/chatroom/rooms/{room['id']}",
        json={"title": "新标题", "context_limit": 40, "ai_chat_rounds": 2},
    )
    assert updated.status_code == 200
    assert updated.json() == {"ok": True}

    fetched = app_client.get(f"/api/chatroom/rooms/{room['id']}").json()
    assert fetched["title"] == "新标题"
    assert fetched["context_minutes"] == 40
    assert fetched["context_limit"] == 40
    assert fetched["ai_chat_rounds"] == 2

    legacy = app_client.put(
        f"/api/chatroom/rooms/{room['id']}", json={"context_minutes": 55}
    )
    assert legacy.status_code == 200
    fetched = app_client.get(f"/api/chatroom/rooms/{room['id']}").json()
    assert fetched["context_minutes"] == 55
    assert fetched["context_limit"] == 55


def test_room_settings_get_and_patch_are_aggregate(app_client, monkeypatch):
    from services import chatroom_rooms

    def close_background_task(coroutine, *, background=False):
        # The settings save fires its websocket broadcasts as untracked
        # background tasks.  ``app_client`` uses a bare ``TestClient``, so each
        # request's portal loop closes as soon as the response returns; a task
        # still opening its aiosqlite connection would be cancelled with the
        # loop and its worker thread would later report "Event loop is closed".
        # The broadcasts are outside this HTTP-contract assertion, so release
        # them deterministically instead of detaching them from the loop.
        coroutine.close()

    monkeypatch.setattr(
        chatroom_rooms, "spawn_generation_task", close_background_task
    )
    room = _create_room(app_client)

    settings = app_client.get(f"/api/chatroom/rooms/{room['id']}/settings")
    assert settings.status_code == 200
    payload = settings.json()
    assert payload["room"]["id"] == room["id"]
    assert payload["room"]["context_limit"] == 30
    assert "reply_order" in payload["config"]
    assert "ai_name" in payload["config"]
    assert "user_name" in payload["config"]

    patched = app_client.patch(
        f"/api/chatroom/rooms/{room['id']}/settings",
        json={
            "title": "设置后的标题",
            "context_limit": 60,
            "ai_chat_rounds": 4,
            "reply_order": "connor",
        },
    )
    assert patched.status_code == 200
    result = patched.json()
    assert result["ok"] is True
    assert result["room_id"] == room["id"]
    assert result["room"]["title"] == "设置后的标题"
    assert result["room"]["context_limit"] == 60
    assert result["room"]["ai_chat_rounds"] == 4
    assert result["config"]["reply_order"] == "connor"

    again = app_client.get(f"/api/chatroom/rooms/{room['id']}/settings").json()
    assert again["room"]["title"] == "设置后的标题"
    assert again["room"]["context_limit"] == 60
    assert again["config"]["reply_order"] == "connor"


def test_room_settings_missing_room_is_404(app_client):
    fetched = app_client.get("/api/chatroom/rooms/missing-room/settings")
    assert fetched.status_code == 404
    assert fetched.json()["detail"] == "房间不存在"

    patched = app_client.patch(
        "/api/chatroom/rooms/missing-room/settings", json={"title": "x"}
    )
    assert patched.status_code == 404
    assert patched.json()["detail"] == "房间不存在"


def test_disabling_ambient_voice_clears_active_listener(app_client):
    enabled = app_client.put("/api/chatroom/config", json={"ambient_voice_enabled": True})
    assert enabled.status_code == 200

    claimed = app_client.post(
        "/api/chatroom/ambient-voice/claim",
        json={"client_id": "test-listener", "source": "browser", "takeover": True},
    )
    assert claimed.status_code == 200
    assert claimed.json()["claimed"] is True
    active = app_client.get("/api/chatroom/ambient-voice/listener").json()
    assert active["listener"]["active"] is True

    disabled = app_client.put(
        "/api/chatroom/config", json={"ambient_voice_enabled": False}
    )
    assert disabled.status_code == 200
    cleared = app_client.get("/api/chatroom/ambient-voice/listener").json()
    assert cleared["listener"]["active"] is False


def test_global_config_get_and_update(app_client):
    initial = app_client.get("/api/chatroom/config")
    assert initial.status_code == 200
    assert "reply_order" in initial.json()

    updated = app_client.put("/api/chatroom/config", json={"reply_order": "connor"})
    assert updated.status_code == 200
    body = updated.json()
    assert body["ok"] is True
    assert body["config"]["reply_order"] == "connor"

    persisted = app_client.get("/api/chatroom/config").json()
    assert persisted["reply_order"] == "connor"
    assert "ai_name" in persisted
    assert "user_name" in persisted
