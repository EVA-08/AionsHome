"""HTTP characterization for chatroom uploads, image download/save and image retry.

These tests pin the externally visible behaviour of ``POST /api/chatroom/upload``
and the three ``retry-image`` endpoints before ticket #84 moves them into
``routes.chatroom.uploads`` and ``services.chatroom_uploads``.  They go through
``app_client`` on an isolated database, so they stay valid regardless of the
package layout.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import database


def _run(coro):
    return asyncio.run(coro)


def create_room(app_client, *, title: str = "上传房间", room_type: str = "group") -> str:
    response = app_client.post(
        "/api/chatroom/rooms", json={"title": title, "type": room_type}
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def seed_message(
    msg_id: str,
    room_id: str,
    *,
    sender: str = "aion",
    content: str = "生成图片",
    attachments: list | None = None,
) -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages "
                "(id, room_id, sender, content, attachments, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    msg_id,
                    room_id,
                    sender,
                    content,
                    json.dumps(attachments or [], ensure_ascii=False),
                    100.0,
                ),
            )
            await db.commit()

    _run(run())


def _uploaded_file(url: str) -> Path:
    """Resolve ``/cr-uploads/<day>/<name>`` to its on-disk path."""
    import config

    _prefix, day, name = url.strip("/").split("/")
    return Path(config.CODEX_UPLOADS_DIR) / day / name


def test_upload_endpoint_accepts_video_and_persists_it(app_client):
    payload = b"v" * (21 * 1024 * 1024)

    response = app_client.post(
        "/api/chatroom/upload",
        files={"file": ("latest.mp4", payload, "video/mp4")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "video/mp4"
    assert body["name"] == "latest.mp4"
    assert body["url"].startswith("/cr-uploads/")
    saved = _uploaded_file(body["url"])
    try:
        assert saved.read_bytes() == payload
    finally:
        saved.unlink(missing_ok=True)


def test_upload_endpoint_rejects_unsupported_type(app_client):
    response = app_client.post(
        "/api/chatroom/upload",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )

    assert response.status_code == 200
    assert response.json() == {"error": "不支持的文件类型: text/plain"}


def test_retry_image_errors_are_stable_for_missing_and_unmarked_messages(app_client):
    room_id = create_room(app_client)
    seed_message("user-msg", room_id, sender="user")
    seed_message("plain-ai", room_id, sender="aion")
    seed_message(
        "marked-ai",
        room_id,
        sender="aion",
        attachments=[{"type": "chatroom_image_retry", "attempt": 0, "running": False}],
    )
    base = f"/api/chatroom/rooms/{room_id}/messages"

    missing = app_client.get(f"{base}/user-msg/retry-image")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "未找到这条生图消息"

    unmarked = app_client.get(f"{base}/plain-ai/retry-image")
    assert unmarked.status_code == 409
    assert unmarked.json()["detail"] == "这条消息已无法编辑生图提示词"

    blank_prompt = app_client.put(
        f"{base}/marked-ai/retry-image", json={"prompt": " ", "attempt": 0}
    )
    assert blank_prompt.status_code == 400
    assert blank_prompt.json()["detail"] == "提示词不能为空"

    no_snapshot = app_client.put(
        f"{base}/marked-ai/retry-image", json={"prompt": "新场景", "attempt": 0}
    )
    assert no_snapshot.status_code == 409
    assert no_snapshot.json()["detail"] == "这张图片没有保存可重试的原始请求"


def test_retry_image_post_requires_the_image_capability(app_client):
    room_id = create_room(app_client)
    seed_message(
        "marked-ai",
        room_id,
        attachments=[{"type": "chatroom_image_retry", "attempt": 0, "running": False}],
    )

    response = app_client.post(
        f"/api/chatroom/rooms/{room_id}/messages/marked-ai/retry-image",
        json={"attempt": 0},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "请先开启生图功能"
