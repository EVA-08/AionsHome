"""HTTP characterization for private-chat attachments (ticket #76).

These tests observe the externally visible behavior of the attachment pipeline
through ``app_client``: the user attachments persisted by ``POST /send``, the
voice transcript/audio retention seen by the model, and the image references
turned into assistant attachments.  They stay valid while the implementation
moves from ``routes.chat.legacy`` into ``services.chat_attachments``.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from unittest.mock import AsyncMock, Mock, patch

import database
import services.chat_send as chat_send


def _run(coro):
    return asyncio.run(coro)


def seed_conversation(conv_id: str = "conv_attach", model: str = "unit-model") -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) "
                "VALUES (?,?,?,?,?)",
                (conv_id, "Attachments", model, 1.0, 1.0),
            )
            await db.commit()

    _run(run())


def _send_patches(*, history=None, stream_text="好的", captured=None):
    """Patch the provider/prompt pipeline so the HTTP send route runs offline."""

    async def fake_stream_ai(messages, *args, **kwargs):
        if captured is not None:
            captured.append([dict(message) for message in messages])
        yield stream_text

    async def fake_kitchen_stream(messages, stream_factory, **kwargs):
        async for chunk in stream_factory(messages):
            yield chunk

    rendered = history if history is not None else [{"role": "user", "content": "你好", "attachments": []}]

    return [
        patch("routes.chat.send.validate_send", new=AsyncMock()),
        patch(
            "services.chat_send.attach_to_message",
            new=AsyncMock(side_effect=lambda _t, _id, msg, _r: (msg, None)),
        ),
        patch("services.chat_send.record_aion_private_active", new=AsyncMock()),
        patch("services.chat_context.resolve_model_key", return_value="unit-model"),
        patch("services.chat_context.pick_random_model_from_pool", return_value=None),
        patch("services.chat_send.fetch_merged_timeline", new=AsyncMock(return_value=[])),
        patch(
            "services.chat_send.render_merged_timeline",
            side_effect=lambda *a, **k: [dict(message) for message in rendered],
        ),
        patch("services.chat_send.with_family_dynamics", new=AsyncMock(side_effect=lambda merged: merged)),
        patch("services.chat_send.load_worldbook", return_value={}),
        patch("services.chat_send._insert_private_ability_block", new=AsyncMock(return_value=0)),
        patch("services.chat_send.build_health_summary", new=AsyncMock(return_value="")),
        patch("services.chat_send.instant_digest", new=AsyncMock(return_value={
            "keywords": [],
            "topic": "",
            "is_search_needed": False,
            "require_detail": False,
            "status": "",
        })),
        patch("services.chat_send.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
        patch("services.chat_send.recall_memories", new=AsyncMock(return_value=([], []))),
        patch("services.chat_send.fetch_source_details", new=AsyncMock(return_value="")),
        patch("services.chat_send.stream_ai", new=fake_stream_ai),
        patch("services.chat_send.kitchen_stream", new=fake_kitchen_stream),
        patch("services.chat_send.process_schedule_commands", new=AsyncMock(side_effect=lambda text, *a, **k: text)),
        patch("services.chat_send.process_home_commands", new=AsyncMock(side_effect=lambda text: text)),
        patch("services.chat_send.handle_luckin_commands", new=AsyncMock(side_effect=lambda text: (text, []))),
        patch("services.chat_send.process_wish_commands", new=AsyncMock(side_effect=lambda text, **k: text)),
        patch("services.chat_send_persistence.luckin_payment_attachments", return_value=[]),
        patch(
            "services.chat_send_persistence.with_band_vibration_attachment",
            new=AsyncMock(side_effect=lambda _id, attachments: attachments),
        ),
        patch("services.chat_send_persistence.chat_context.export_conversation", new=AsyncMock()),
        patch("services.chat_send.manager.broadcast", new=AsyncMock()),
        patch("services.chat_send.manager.set_tts_fallback", new=Mock()),
        patch.object(chat_send.cam, "reset_patrol_timer", new=Mock()),
    ]


def _post_send(client, conv_id, body):
    with client.stream("POST", f"/api/conversations/{conv_id}/send", json=body) as response:
        assert response.status_code == 200
        return "".join(response.iter_text())


def _messages(client, conv_id):
    response = client.get(f"/api/conversations/{conv_id}/messages?limit=50")
    assert response.status_code == 200
    return response.json()


def test_request_attachments_are_normalized_at_the_route_boundary():
    from routes.chat import send as send_route
    from routes.chat.attachments import parse_request_attachments
    import services.chat_attachments as attachment_service

    assert parse_request_attachments is send_route.parse_request_attachments
    assert not hasattr(attachment_service, "parse_request_attachments")
    assert parse_request_attachments(None) == []
    assert parse_request_attachments({"not": "a list"}) == []
    assert parse_request_attachments(["/uploads/a.png"]) == ["/uploads/a.png"]


def test_send_dedupes_user_attachments_and_keeps_order(app_client):
    seed_conversation()
    body = {
        "content": "看看这些图",
        "attachments": ["/uploads/a.png", "/uploads/a.png", "/uploads/b.png", "/uploads/a.png"],
        "fast_mode": True,
    }

    with ExitStack() as stack:
        for item in _send_patches():
            stack.enter_context(item)
        _post_send(app_client, "conv_attach", body)

    user = next(message for message in _messages(app_client, "conv_attach") if message["role"] == "user")
    assert user["attachments"] == ["/uploads/a.png", "/uploads/b.png"]


def test_send_turns_reply_image_refs_into_assistant_attachments(app_client):
    seed_conversation()
    body = {"content": "来张图", "attachments": [], "fast_mode": True}

    with ExitStack() as stack:
        for item in _send_patches(stream_text="这是图 ![封面](/uploads/reply.png)"):
            stack.enter_context(item)
        _post_send(app_client, "conv_attach", body)

    assistant = next(message for message in _messages(app_client, "conv_attach") if message["role"] == "assistant")
    assert assistant["attachments"] == ["/uploads/reply.png"]
    assert assistant["content"] == "这是图"


def test_send_injects_voice_transcripts_and_keeps_latest_audio(app_client):
    seed_conversation()
    captured: list = []
    history = [
        {
            "role": "user",
            "content": "",
            "attachments": [
                {"type": "voice", "url": "/uploads/old.wav", "transcript": "旧语音"},
                {"type": "video_clip", "url": "/uploads/old.mp4", "transcript": "旧视频"},
            ],
        },
        {"role": "assistant", "content": "收到"},
        {
            "role": "user",
            "content": "",
            "attachments": [{"type": "voice", "url": "/uploads/new.wav", "transcript": "新语音"}],
        },
    ]
    body = {"content": "继续", "attachments": [], "fast_mode": True}

    with ExitStack() as stack:
        for item in _send_patches(history=history, captured=captured):
            stack.enter_context(item)
        _post_send(app_client, "conv_attach", body)

    assert captured, "the prompt should reach the model"
    prompt = captured[-1]
    old_voice = next(message for message in prompt if "旧语音" in str(message.get("content", "")))
    assert "[语音消息] 旧语音" in old_voice["content"]
    assert "[视频通话] 旧视频" in old_voice["content"]
    assert old_voice["attachments"] == []
    latest_voice = next(message for message in prompt if message.get("attachments"))
    assert latest_voice["attachments"] == [
        {"type": "voice", "url": "/uploads/new.wav", "transcript": "新语音"}
    ]
    assert "[语音消息] 新语音" in latest_voice["content"]
