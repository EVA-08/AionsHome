"""End-to-end main-path smoke (#19) at the FastAPI HTTP boundary.

The app is served by a plain ``TestClient`` (never used as a context manager),
so the lifespan that starts cameras/schedules/QQ/funds does not run. The
``smoke_app`` fixture initializes the schema explicitly, and the
``smoke_fake_providers`` fixture replaces every external provider entry point.

Runs only with ``pytest -m smoke``; the default selection excludes it.

Masking of the seeded settings secrets is ticket #20's job. This file leaves
the seeded values reachable through the ``smoke_settings`` fixture and only
checks that the settings endpoint is usable.
"""

import asyncio
import json

import pytest

pytestmark = pytest.mark.smoke


def _sse_events(raw: str) -> list[dict]:
    """Parse the server-sent events out of a fully buffered stream body."""
    events = []
    for block in raw.split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        for line in block.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload:
                events.append(json.loads(payload))
    return events


async def _fetchall(query: str, params: tuple = ()):
    import database

    async with database.get_db() as db:
        cur = await db.execute(query, params)
        return await cur.fetchall()


async def _fetchone(query: str, params: tuple = ()):
    import aiosqlite
    import database

    async with database.get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(query, params)
        return await cur.fetchone()


def test_main_path_smoke(smoke_app, smoke_settings, smoke_fake_providers):
    client = smoke_app
    fakes = smoke_fake_providers

    # 1. A private streamed reply at the real HTTP boundary. ``fast_mode``
    #    skips RAG/sentinel/embedding calls, and plain text skips link previews.
    conversation = client.post("/api/conversations", json={"title": "smoke"})
    assert conversation.status_code == 200
    conv_id = conversation.json()["id"]

    stream = client.post(
        f"/api/conversations/{conv_id}/send",
        json={"content": "冒烟测试消息", "fast_mode": True},
    )
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")

    events = _sse_events(stream.text)
    visible_chunks = [
        event.get("content", "") for event in events if event.get("type") == "chunk"
    ]
    assert "".join(visible_chunks) == fakes.reply_text
    assert not [event for event in events if event.get("type") == "stream_error"]
    assert fakes.chat_calls == 1

    # The reply is committed before the stream closes, so a fully-read stream
    # guarantees the assistant row exists.
    rows = asyncio.run(
        _fetchall(
            "SELECT role, content FROM messages WHERE conv_id=? ORDER BY created_at, rowid",
            (conv_id,),
        )
    )
    assert [row[0] for row in rows] == ["user", "assistant"]
    assert rows[0][1] == "冒烟测试消息"
    assert rows[1][1] == fakes.reply_text

    # 2. Public TTS entry point returns the provider's fixed bytes.
    tts = client.post(
        "/api/tts",
        json={"text": "晚安。", "voice": "edge:zh-CN-XiaoxiaoNeural"},
    )
    assert tts.status_code == 200
    assert tts.headers["content-type"].startswith("audio/mpeg")
    assert tts.content == fakes.tts_bytes
    assert fakes.tts_calls == 1

    # 3. Image generation through the chat delivery path; the attachment is
    #    persisted on a message row.
    from chat_image_delivery import deliver_chat_image

    delivered = asyncio.run(deliver_chat_image(conv_id, "smoke draw", False))
    assert fakes.image_calls == 1
    assert delivered["conv_id"] == conv_id
    attachments = delivered["attachments"]
    assert len(attachments) == 1
    assert attachments[0]["type"] == "image"
    assert attachments[0]["url"] == f"/uploads/{fakes.image_filename}"

    stored = asyncio.run(
        _fetchone("SELECT attachments FROM messages WHERE id=?", (delivered["id"],))
    )
    assert stored is not None
    assert json.loads(stored["attachments"]) == attachments

    # 4. Memory write through the only write contract (memory-library), then
    #    read back through the legacy read API. Embeddings are faked off so the
    #    seeded API keys can never trigger a provider call.
    memory_token = "smoke-memory-roundtrip-42"
    created = client.post(
        "/api/memory-library/main",
        json={"content": memory_token, "memory_kind": "long_term"},
    )
    assert created.status_code == 200
    assert created.json()["ok"] is True
    assert fakes.embedding_calls == 1

    listing = client.get("/api/memories", params={"q": memory_token, "limit": 10})
    assert listing.status_code == 200
    assert [item["content"] for item in listing.json()["items"]] == [memory_token]

    # 5. Settings endpoint stays usable and every implanted secret is masked.
    #    Scan the whole serialized response, not individual fields, so a new
    #    leaking field cannot slip through.
    settings_response = client.get("/api/settings")
    assert settings_response.status_code == 200
    body = settings_response.json()
    assert isinstance(body, dict)
    assert body["image_gen_active_preset_id"] == smoke_settings["image_gen_active_preset_id"]
    assert body["image_gen_active_preset_id"] == "smoke"
    assert [preset["id"] for preset in body["image_gen_api_presets"]] == ["smoke"]
    assert [route["id"] for route in body["custom_model_routes"]] == ["smoke_route"]

    top_secret = smoke_settings["gemini_key"]
    short_secret = smoke_settings["siliconflow_key"]
    eight_secret = smoke_settings["tavily_api_key"]
    image_secret = smoke_settings["image_gen_api_presets"][0]["api_key"]
    route_secret = smoke_settings["custom_model_routes"][0]["api_key"]

    serialized = json.dumps(body, ensure_ascii=False)
    for raw in (top_secret, short_secret, eight_secret, image_secret, route_secret):
        assert raw not in serialized, raw

    def _assert_mask_covers(masked: str, raw: str, label: str) -> None:
        assert masked, label
        assert masked != raw, label
        assert raw not in masked, label
        assert masked.startswith(raw[:4]) and masked.endswith(raw[-4:]), label
        assert set(masked[4:-4]) == {"*"}, label

    _assert_mask_covers(body["gemini_key_masked"], top_secret, "gemini_key_masked")
    assert body["siliconflow_key_masked"] == "****"
    # Exactly 8 characters must also collapse to the fixed mask, never echo.
    assert body["tavily_api_key_masked"] == "****"
    # The retired legacy triple must not reappear, masked or raw.
    for legacy_field in (
        "image_gen_base_url",
        "image_gen_api_key",
        "image_gen_model",
        "image_gen_api_key_masked",
    ):
        assert legacy_field not in body

    preset = body["image_gen_api_presets"][0]
    assert "api_key" not in preset
    _assert_mask_covers(
        preset["api_key_masked"], image_secret, "image_gen_api_presets[0].api_key_masked"
    )
    route = body["custom_model_routes"][0]
    assert "api_key" not in route
    _assert_mask_covers(
        route["api_key_masked"], route_secret, "custom_model_routes[0].api_key_masked"
    )
