import asyncio
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.lounge_context_bridge import create_router


def test_host_context_bridge_requires_local_bearer_and_returns_trusted_context():
    builder = AsyncMock(return_value=[
        {
            "role": "user",
            "content": "persona",
            "lounge_context_kind": "persona",
        },
        {
            "role": "user",
            "content": "related memory",
            "lounge_context_kind": "memory_summary",
        },
    ])
    app = FastAPI()
    app.include_router(
        create_router(token_provider=lambda: "bridge-secret", context_builder=builder)
    )
    client = TestClient(app)

    denied = client.post(
        "/api/internal/lounge/host-context",
        json={"actor_id": "connor", "query_text": "hello", "recent_messages": []},
    )
    allowed = client.post(
        "/api/internal/lounge/host-context",
        headers={"Authorization": "Bearer bridge-secret"},
        json={"actor_id": "connor", "query_text": "hello", "recent_messages": []},
    )

    assert denied.status_code == 401
    assert allowed.status_code == 200
    assert allowed.json() == {
        "trusted_home_context_blocks": [
            {"kind": "persona", "content": "persona"},
            {"kind": "memory_summary", "content": "related memory"},
        ]
    }
    assert "bridge-secret" not in allowed.text


def test_host_context_bridge_allows_aion_and_rejects_other_actor():
    builder = AsyncMock(return_value=[])
    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=builder,
        )
    )
    client = TestClient(app)
    allowed = client.post(
        "/api/internal/lounge/host-context",
        headers={"Authorization": "Bearer bridge-secret"},
        json={"actor_id": "aion", "query_text": "hello", "recent_messages": []},
    )
    rejected = client.post(
        "/api/internal/lounge/host-context",
        headers={"Authorization": "Bearer bridge-secret"},
        json={"actor_id": "unknown", "query_text": "hello", "recent_messages": []},
    )
    assert allowed.status_code == 200
    assert rejected.status_code == 404
    assert builder.await_args.args[0] == "aion"


def test_reception_report_uses_same_credential_and_inbound_publisher():
    publisher = AsyncMock(return_value={"id": "report-message"})
    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
            inbound_publisher=publisher,
        )
    )
    response = TestClient(app).post(
        "/api/internal/lounge/reception-report",
        headers={"Authorization": "Bearer bridge-secret"},
        json={
            "visitor_name": "来访朋友",
            "status": "completed",
            "turn_count": 1,
            "messages": [{"direction": "inbound", "content": "你好"}],
        },
    )
    assert response.status_code == 200
    assert publisher.await_count == 1
    assert publisher.await_args.args[:2] == ("connor", "来访朋友")


def test_reception_report_rejects_unknown_terminal_status():
    publisher = AsyncMock(return_value={"id": "must-not-publish"})
    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
            inbound_publisher=publisher,
        )
    )

    response = TestClient(app).post(
        "/api/internal/lounge/reception-report",
        headers={"Authorization": "Bearer bridge-secret"},
        json={
            "visitor_name": "来访朋友",
            "status": "running",
            "turn_count": 1,
            "messages": [],
        },
    )

    assert response.status_code == 422
    publisher.assert_not_awaited()


def test_interrupted_reception_report_forwards_stable_reason():
    publisher = AsyncMock(return_value={"id": "report-message"})
    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
            inbound_publisher=publisher,
        )
    )

    response = TestClient(app).post(
        "/api/internal/lounge/reception-report",
        headers={"Authorization": "Bearer bridge-secret"},
        json={
            "visitor_name": "Visitor",
            "status": "interrupted",
            "reason": "request_timeout",
            "turn_count": 0,
            "messages": [],
        },
    )

    assert response.status_code == 200
    assert publisher.await_args.kwargs["reason"] == "request_timeout"


def test_host_reply_requires_bearer_and_only_accepts_aion():
    import json

    async def fake_streamer(prompt: str, developer_instructions: str):
        assert prompt == "hello aion"
        assert "Visitor Lounge" in developer_instructions
        yield {"kind": "text", "text": "你好，我是 Aion。"}
        yield {"kind": "usage", "usage": {"input_tokens": 11, "output_tokens": 5}}
        yield {"kind": "done"}

    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
            inbound_publisher=AsyncMock(),
            reply_streamer=fake_streamer,
        )
    )
    client = TestClient(app)
    payload = {
        "actor_id": "aion",
        "prompt": "hello aion",
        "developer_instructions": "Visitor Lounge rule",
    }

    denied = client.post("/api/internal/lounge/host-reply", json=payload)
    connor = client.post(
        "/api/internal/lounge/host-reply",
        headers={"Authorization": "Bearer bridge-secret"},
        json={**payload, "actor_id": "connor"},
    )
    unknown = client.post(
        "/api/internal/lounge/host-reply",
        headers={"Authorization": "Bearer bridge-secret"},
        json={**payload, "actor_id": "nobody"},
    )
    empty_prompt = client.post(
        "/api/internal/lounge/host-reply",
        headers={"Authorization": "Bearer bridge-secret"},
        json={**payload, "prompt": ""},
    )
    reply = client.post(
        "/api/internal/lounge/host-reply",
        headers={"Authorization": "Bearer bridge-secret"},
        json=payload,
    )

    assert denied.status_code == 401
    assert connor.status_code == 422
    assert unknown.status_code == 422
    assert empty_prompt.status_code == 422
    assert reply.status_code == 200
    assert reply.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in reply.text.splitlines() if line.strip()]
    assert events == [
        {"kind": "text", "text": "你好，我是 Aion。"},
        {"kind": "usage", "usage": {"input_tokens": 11, "output_tokens": 5}},
        {"kind": "done"},
    ]


def test_host_reply_streamer_exception_becomes_error_event():
    import json

    async def failing_streamer(prompt: str, developer_instructions: str):
        yield {"kind": "text", "text": "partial"}
        raise RuntimeError("provider exploded")

    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
            reply_streamer=failing_streamer,
        )
    )
    reply = TestClient(app).post(
        "/api/internal/lounge/host-reply",
        headers={"Authorization": "Bearer bridge-secret"},
        json={"actor_id": "aion", "prompt": "hello"},
    )
    assert reply.status_code == 200
    events = [json.loads(line) for line in reply.text.splitlines() if line.strip()]
    assert events == [
        {"kind": "text", "text": "partial"},
        {"kind": "error", "detail": "provider exploded"},
    ]


def test_default_aion_streamer_uses_chat_runtime_and_filters_status_and_errors(monkeypatch):
    import json

    import autonomy
    import chat_runtime
    from unittest.mock import patch

    captured: dict[str, object] = {}

    async def fake_resolve(*, require_vision: bool = False):
        captured["require_vision"] = require_vision
        return ("resolved-model", True)

    async def fake_stream_ai(messages, model_key, meta, **kwargs):
        captured["messages"] = messages
        captured["model_key"] = model_key
        captured["kwargs"] = kwargs
        meta["prompt_tokens"] = 10
        meta["completion_tokens"] = 4
        yield chat_runtime.StreamActivity()
        yield chat_runtime.CLI_STATUS_PREFIX + "正在思考..."
        yield "你好，"
        yield "Aion。"

    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
        )
    )
    with patch("autonomy._resolve_autonomy_aion_model", new=fake_resolve), patch(
        "chat_runtime.stream_ai", new=fake_stream_ai
    ):
        reply = TestClient(app).post(
            "/api/internal/lounge/host-reply",
            headers={"Authorization": "Bearer bridge-secret"},
            json={
                "actor_id": "aion",
                "prompt": "你好",
                "developer_instructions": "Visitor Lounge rule",
            },
        )
    assert reply.status_code == 200
    events = [json.loads(line) for line in reply.text.splitlines() if line.strip()]
    assert events == [
        {"kind": "text", "text": "你好，"},
        {"kind": "text", "text": "Aion。"},
        {"kind": "usage", "usage": {"input_tokens": 10, "output_tokens": 4}},
        {"kind": "done"},
    ]
    assert captured["require_vision"] is False
    assert captured["model_key"] == "resolved-model"
    assert captured["messages"] == [
        {"role": "system", "content": "Visitor Lounge rule"},
        {"role": "user", "content": "你好"},
    ]
    assert captured["kwargs"]["include_device_context"] is False
    assert captured["kwargs"]["include_thoughts"] is False


def test_default_aion_streamer_maps_error_prefix_and_provider_error(monkeypatch):
    import json
    from unittest.mock import patch

    async def fake_resolve(*, require_vision: bool = False):
        return ("resolved-model", False)

    async def prefix_stream(messages, model_key, meta, **kwargs):
        yield "[CodexCLI错误] upstream unavailable"
        meta["prompt_tokens"] = 9

    async def error_meta_stream(messages, model_key, meta, **kwargs):
        meta["provider_error"] = "HTTP 503: overloaded"
        if False:
            yield ""

    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
        )
    )
    client = TestClient(app)
    with patch("autonomy._resolve_autonomy_aion_model", new=fake_resolve), patch(
        "chat_runtime.stream_ai", new=prefix_stream
    ):
        prefix_reply = client.post(
            "/api/internal/lounge/host-reply",
            headers={"Authorization": "Bearer bridge-secret"},
            json={"actor_id": "aion", "prompt": "hello"},
        )
    assert prefix_reply.status_code == 200
    assert [json.loads(line) for line in prefix_reply.text.splitlines() if line.strip()] == [
        {"kind": "error", "detail": "[CodexCLI错误] upstream unavailable"}
    ]
    with patch("autonomy._resolve_autonomy_aion_model", new=fake_resolve), patch(
        "chat_runtime.stream_ai", new=error_meta_stream
    ):
        meta_reply = client.post(
            "/api/internal/lounge/host-reply",
            headers={"Authorization": "Bearer bridge-secret"},
            json={"actor_id": "aion", "prompt": "hello"},
        )
    assert [json.loads(line) for line in meta_reply.text.splitlines() if line.strip()] == [
        {"kind": "error", "detail": "HTTP 503: overloaded"}
    ]


def test_reception_report_validates_actor_and_routes_to_host():
    publisher = AsyncMock(return_value={"id": "report-message"})
    app = FastAPI()
    app.include_router(
        create_router(
            token_provider=lambda: "bridge-secret",
            context_builder=AsyncMock(return_value=[]),
            inbound_publisher=publisher,
        )
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer bridge-secret"}
    payload = {
        "visitor_name": "来访朋友",
        "status": "completed",
        "turn_count": 1,
        "messages": [{"direction": "inbound", "content": "你好"}],
    }

    default_response = client.post(
        "/api/internal/lounge/reception-report", headers=headers, json=payload
    )
    aion_response = client.post(
        "/api/internal/lounge/reception-report",
        headers=headers,
        json={**payload, "actor_id": "aion"},
    )
    invalid_response = client.post(
        "/api/internal/lounge/reception-report",
        headers=headers,
        json={**payload, "actor_id": "unknown"},
    )

    assert default_response.status_code == 200
    assert aion_response.status_code == 200
    assert invalid_response.status_code == 422
    assert publisher.await_count == 2
    assert [call.args[0] for call in publisher.await_args_list] == ["connor", "aion"]
