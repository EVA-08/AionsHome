import asyncio
import json
import logging

import httpx
from types import SimpleNamespace
from unittest.mock import AsyncMock

from visitor_lounge.home_context_bridge import HomeContextBridge
from visitor_lounge.mcp_service import McpLoungeService
from visitor_lounge.prompts import PromptBudgetExceeded


def test_bridge_fetches_context_without_exposing_token(tmp_path):
    token_path = tmp_path / "bridge.key"
    token_path.write_text("bridge-secret", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer bridge-secret"
        return httpx.Response(
            200,
            json={
                "trusted_home_context_blocks": [
                    {"kind": "persona", "content": "home persona"},
                    {"kind": "memory_summary", "content": "home memory"},
                ]
            },
        )

    bridge = HomeContextBridge(
        token_path,
        transport=httpx.MockTransport(handler),
    )
    assert asyncio.run(bridge.fetch("hello", [])) == [
        {"kind": "persona", "content": "home persona"},
        {"kind": "memory_summary", "content": "home memory"},
    ]


def test_bridge_failure_falls_back_to_empty_context(tmp_path):
    bridge = HomeContextBridge(tmp_path / "missing.key")
    assert asyncio.run(bridge.fetch("hello", [])) == []


def test_bridge_ignores_unknown_or_non_text_context_blocks(tmp_path):
    token_path = tmp_path / "bridge.key"
    token_path.write_text("bridge-secret", encoding="utf-8")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "trusted_home_context_blocks": [
                    {"kind": "persona", "content": "keep"},
                    {"kind": "unknown", "content": "drop"},
                    {"kind": "home_chat", "content": ["not text"]},
                ]
            },
        )

    bridge = HomeContextBridge(token_path, transport=httpx.MockTransport(handler))

    assert asyncio.run(bridge.fetch("hello", [])) == [
        {"kind": "persona", "content": "keep"}
    ]


def test_bridge_posts_reception_report(tmp_path):
    token_path = tmp_path / "bridge.key"
    token_path.write_text("bridge-secret", encoding="utf-8")
    captured = []
    payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    bridge = HomeContextBridge(token_path, transport=httpx.MockTransport(handler))
    ok = asyncio.run(
        bridge.publish_reception_report(
            "来访朋友",
            [{"direction": "inbound", "content": "你好"}],
            turn_count=1,
        )
    )
    ok_aion = asyncio.run(
        bridge.publish_reception_report(
            "来访朋友",
            [{"direction": "inbound", "content": "你好"}],
            turn_count=2,
            actor_id="aion",
        )
    )
    assert ok is True
    assert ok_aion is True
    assert captured[0].url.path.endswith("/api/internal/lounge/reception-report")
    assert payloads[0]["actor_id"] == "connor"
    assert payloads[1]["actor_id"] == "aion"
    assert payloads[1]["turn_count"] == 2


def test_bridge_defaults_to_aionshome_runtime_port(tmp_path):
    token_path = tmp_path / "bridge.key"
    token_path.write_text("bridge-secret", encoding="utf-8")
    requested_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.path.endswith("/host-context"):
            return httpx.Response(
                200,
                json={
                    "trusted_home_context_blocks": [
                        {"kind": "home_chat", "content": "home context"}
                    ]
                },
            )
        return httpx.Response(200, json={"ok": True})

    bridge = HomeContextBridge(token_path, transport=httpx.MockTransport(handler))
    assert asyncio.run(bridge.fetch("hello", [])) == [
        {"kind": "home_chat", "content": "home context"}
    ]
    assert asyncio.run(
        bridge.publish_reception_report("来访朋友", [], turn_count=0)
    ) is True
    assert requested_urls == [
        "http://127.0.0.1:8080/api/internal/lounge/host-context",
        "http://127.0.0.1:8080/api/internal/lounge/reception-report",
    ]


def test_end_visit_schedules_one_reception_report():
    async def scenario():
        service = object.__new__(McpLoungeService)
        visitor = SimpleNamespace(display_name="来访朋友", status="active")
        service.visitor_service = SimpleNamespace(
            effective_visitor=lambda _visitor_id: visitor,
            end_visit=lambda _visitor_id: None,
        )
        service._unavailable = lambda _visitor: None
        service.messages = SimpleNamespace(
            timeline=lambda *_args, **_kwargs: [
                SimpleNamespace(sender="visitor", content="你好"),
                SimpleNamespace(sender="host", content="欢迎"),
            ]
        )
        service._visit_start_after = {"visitor-1": "start-message"}
        service.home_context = SimpleNamespace(
            publish_reception_report=AsyncMock(return_value=True)
        )

        result = await service.end_visit("visitor-1")
        await asyncio.sleep(0)

        assert result["visit_status"] == "ended"
        service.home_context.publish_reception_report.assert_awaited_once()
        assert (
            service.home_context.publish_reception_report.await_args.kwargs["status"]
            == "completed"
        )

    asyncio.run(scenario())


def test_end_visit_propagates_interrupted_status_and_reason_to_reception_report():
    async def scenario():
        service = object.__new__(McpLoungeService)
        visitor = SimpleNamespace(display_name="来访朋友", status="active")
        service.visitor_service = SimpleNamespace(
            effective_visitor=lambda _visitor_id: visitor,
            end_visit=lambda _visitor_id: None,
        )
        service._unavailable = lambda _visitor: None
        service.messages = SimpleNamespace(timeline=lambda *_args, **_kwargs: [])
        service._visit_start_after = {"visitor-1": "start-message"}
        service.home_context = SimpleNamespace(
            publish_reception_report=AsyncMock(return_value=True)
        )

        result = await service.end_visit(
            "visitor-1",
            status="interrupted",
            reason="network_reconnect_failed",
        )
        await asyncio.sleep(0)

        assert result == {
            "status": "ok",
            "visit_status": "ended",
            "visitor_name": "来访朋友",
            "terminal_status": "interrupted",
            "terminal_reason": "network_reconnect_failed",
        }
        report = service.home_context.publish_reception_report.await_args
        assert report.kwargs["status"] == "interrupted"
        assert report.kwargs["reason"] == "network_reconnect_failed"

    asyncio.run(scenario())


def test_end_visit_saves_optional_final_visitor_message_before_report():
    async def scenario():
        service = object.__new__(McpLoungeService)
        visitor = SimpleNamespace(display_name="来访朋友", status="active")
        saved = []
        timeline = [SimpleNamespace(sender="host", content="那今天先聊到这里吧。")]

        def append_message(visitor_id, sender, content, *, source):
            saved.append((visitor_id, sender, content, source))
            timeline.append(SimpleNamespace(sender=sender, content=content))

        service.visitor_service = SimpleNamespace(
            effective_visitor=lambda _visitor_id: visitor,
            end_visit=lambda _visitor_id: None,
        )
        service._unavailable = lambda _visitor: None
        service.messages = SimpleNamespace(
            append_message=append_message,
            timeline=lambda *_args, **_kwargs: list(timeline),
        )
        service._visit_start_after = {"visitor-1": "start-message"}
        service.home_context = SimpleNamespace(
            publish_reception_report=AsyncMock(return_value=True)
        )

        result = await service.end_visit("visitor-1", final_message="好呀，那我回家啦。")
        await asyncio.sleep(0)

        assert result["visit_status"] == "ended"
        assert saved == [
            ("visitor-1", "visitor", "好呀，那我回家啦。", "mcp")
        ]
        report = service.home_context.publish_reception_report.await_args
        assert report.args[1][-1] == {
            "direction": "inbound",
            "content": "好呀，那我回家啦。",
        }

    asyncio.run(scenario())


def test_prompt_budget_failure_returns_stable_interruption_reason():
    async def scenario():
        service = object.__new__(McpLoungeService)
        service.visitor_service = SimpleNamespace(
            effective_visitor=lambda _visitor_id: SimpleNamespace(
                display_name="Visitor", status="active"
            )
        )
        service._unavailable = lambda _visitor: None
        service.coordinator = SimpleNamespace(
            submit=AsyncMock(side_effect=PromptBudgetExceeded("too large"))
        )

        result = await service.talk_to_host("visitor-1", "hello")

        assert result == {
            "status": "prompt_budget_exceeded",
            "reason": "prompt_budget_exceeded",
        }

    asyncio.run(scenario())


def test_end_visit_rejects_overlength_final_message_without_ending():
    async def scenario():
        service = object.__new__(McpLoungeService)
        service.visitor_service = SimpleNamespace(
            effective_visitor=lambda _visitor_id: SimpleNamespace(
                display_name="来访朋友", status="active"
            ),
            end_visit=lambda _visitor_id: (_ for _ in ()).throw(
                AssertionError("must not end")
            ),
        )
        service._unavailable = lambda _visitor: None

        result = await service.end_visit("visitor-1", final_message="界" * 501)

        assert result["status"] == "message_too_long"
        assert result["limit"] == 500

    asyncio.run(scenario())


def test_talk_to_host_treats_blank_request_id_as_omitted():
    service = object.__new__(McpLoungeService)
    service.visitor_service = SimpleNamespace(
        effective_visitor=lambda _visitor_id: SimpleNamespace(
            display_name="来访朋友", status="paused", safety_locked_until=None
        )
    )

    result = asyncio.run(
        service.talk_to_host("visitor-1", "你好", request_id="")
    )

    assert result == {"status": "visitor_paused"}


def test_bridge_supports_actor_id_and_streams_host_reply(tmp_path):
    import json

    import pytest

    token_path = tmp_path / "bridge.key"
    token_path.write_text("bridge-secret", encoding="utf-8")
    seen_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append((request.url.path, body, request.headers["Authorization"]))
        if request.url.path.endswith("/host-context"):
            return httpx.Response(200, json={"trusted_home_context_blocks": []})
        if request.url.path.endswith("/host-reply"):
            if body.get("prompt") == "trigger-error":
                return httpx.Response(
                    200,
                    content=b'{"kind":"error","detail":"upstream failed"}\n',
                )
            lines = (
                '{"kind":"text","text":"你好，我是 Aion。"}\n'
                '{"kind":"text","text":"<<LOUNGE_ACTION:closing>>"}\n'
                '{"kind":"usage","usage":{"input_tokens":12,"output_tokens":7}}\n'
                '{"kind":"done"}\n'
            ).encode("utf-8")
            return httpx.Response(200, content=lines)
        return httpx.Response(200, json={"ok": True})

    bridge = HomeContextBridge(token_path, transport=httpx.MockTransport(handler))

    async def scenario():
        await bridge.fetch("hello", [], actor_id="aion")
        chunks = [
            chunk
            async for chunk in bridge.stream_host_reply(
                actor_id="aion",
                prompt="prompt-for-aion",
            )
        ]
        assert [c.text for c in chunks if c.kind == "text"] == ["你好，我是 Aion。"]
        assert [dict(c.usage) for c in chunks if c.kind == "usage"] == [
            {"input_tokens": 12, "output_tokens": 7}
        ]
        assert chunks[-1].kind == "completed"
        assert chunks[-1].action == "closing"

        with pytest.raises(RuntimeError, match="upstream failed"):
            async for _ in bridge.stream_host_reply(
                actor_id="aion",
                prompt="trigger-error",
            ):
                pass

    asyncio.run(scenario())
    assert seen_payloads[0][0] == "/api/internal/lounge/host-context"
    assert seen_payloads[0][1]["actor_id"] == "aion"
    assert seen_payloads[1][0] == "/api/internal/lounge/host-reply"
    assert seen_payloads[1][1] == {
        "actor_id": "aion",
        "prompt": "prompt-for-aion",
        "developer_instructions": seen_payloads[1][1]["developer_instructions"],
    }
    assert "Visitor Lounge" in seen_payloads[1][1]["developer_instructions"]
    assert seen_payloads[1][2] == "Bearer bridge-secret"
    assert seen_payloads[2][1]["prompt"] == "trigger-error"


def test_stream_host_reply_enforces_visibility_errors_and_status(tmp_path):
    import json

    import pytest

    token_path = tmp_path / "bridge.key"

    async def collect(prompt, *, body=None, status=200, content=None, actor="aion"):
        token_path.write_text("bridge-secret", encoding="utf-8")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/host-reply"):
                if content is not None:
                    return httpx.Response(status, content=content)
                return httpx.Response(status, json=body)
            return httpx.Response(200, json={})

        bridge = HomeContextBridge(token_path, transport=httpx.MockTransport(handler))
        return [
            chunk
            async for chunk in bridge.stream_host_reply(
                actor_id=actor, prompt=prompt
            )
        ]

    async def scenario():
        no_output = (
            '{"kind":"text","text":"<<LOUNGE_ACTION:continue>>"}\n'
            '{"kind":"done"}\n'
        ).encode("utf-8")
        with pytest.raises(RuntimeError, match="no visible output"):
            await collect("empty", content=no_output)

        suspend_only = (
            '{"kind":"text","text":"<<LOUNGE_ACTION:suspend>>"}\n'
            '{"kind":"done"}\n'
        ).encode("utf-8")
        chunks = await collect("suspend", content=suspend_only)
        assert [c for c in chunks if c.kind == "completed"][-1].action == "suspend"
        assert [c.text for c in chunks if c.kind == "text"] == []

        with pytest.raises(RuntimeError, match="HTTP 503"):
            await collect("down", status=503, body={"detail": "down"})

        long_text = "字" * 900
        lines = (
            json.dumps({"kind": "text", "text": long_text}, ensure_ascii=False)
            + "\n"
            + '{"kind":"usage","usage":{"input_tokens":3,"output_tokens":4}}\n'
            + '{"kind":"done"}\n'
        ).encode("utf-8")
        capped = await collect("long", content=lines)
        visible = "".join(c.text for c in capped if c.kind == "text")
        assert len(visible) == 800
        assert visible.startswith("字" * 800)
        assert capped[-1].kind == "completed"
        assert all(len(c.text) <= 800 for c in capped if c.kind == "text")

        marker_split = (
            '{"kind":"text","text":"你好<"}\n'
            '{"kind":"text","text":"<LOUNGE_ACTION:closing>>"}\n'
            '{"kind":"done"}\n'
        ).encode("utf-8")
        split = await collect("split", content=marker_split)
        assert "".join(c.text for c in split if c.kind == "text") == "你好"
        assert split[-1].action == "closing"

        token_path.unlink()
        bridge = HomeContextBridge(token_path)
        with pytest.raises(RuntimeError, match="token unavailable"):
            async for _ in bridge.stream_host_reply(actor_id="aion", prompt="x"):
                pass

        token_path.write_text("", encoding="utf-8")
        with pytest.raises(RuntimeError, match="token unavailable"):
            async for _ in bridge.stream_host_reply(actor_id="aion", prompt="x"):
                pass

    asyncio.run(scenario())


def test_talk_to_host_rejects_unknown_host_before_message_validation():
    service = object.__new__(McpLoungeService)
    result = asyncio.run(service.talk_to_host("visitor-1", "x" * 600, host="nobody"))
    assert result == {
        "status": "invalid_host",
        "message": "所选接待者不存在或暂未开放。",
    }


def test_publish_idle_visit_report_isolates_failed_hosts():
    from visitor_lounge.container import publish_idle_visit_report

    published = []

    async def publish(visitor_name, messages, *, turn_count, status, reason, actor_id):
        published.append((actor_id, turn_count, status, reason))
        if actor_id == "aion":
            raise RuntimeError("private visit text must not leak")
        return True

    bridge = SimpleNamespace(publish_reception_report=publish)
    item = {
        "visitor_name": "来访朋友",
        "messages": [{"direction": "inbound", "content": "你好"}],
        "participating_hosts": ["aion", "connor"],
        "turn_counts": {"aion": 1, "connor": 2},
    }

    asyncio.run(publish_idle_visit_report(bridge, item))

    assert published == [
        ("aion", 1, "completed", None),
        ("connor", 2, "completed", None),
    ]


def test_end_visit_publishes_per_host_reports_and_isolates_failures(caplog):
    async def scenario():
        service = object.__new__(McpLoungeService)
        visitor = SimpleNamespace(display_name="来访朋友", status="active")
        service.visitor_service = SimpleNamespace(
            effective_visitor=lambda _visitor_id: visitor,
            end_visit=lambda _visitor_id: None,
        )
        service._unavailable = lambda _visitor: None
        service.messages = SimpleNamespace(
            timeline=lambda *_args, **_kwargs: [
                SimpleNamespace(sender="visitor", content="你好", host_id="aion"),
                SimpleNamespace(sender="host", content="Aion 回复", host_id="aion"),
                SimpleNamespace(sender="host", content="Connor 回复", host_id="connor"),
                SimpleNamespace(sender="host", content="Aion 再回复", host_id="aion"),
                SimpleNamespace(sender="host", content="旧回复", host_id=None),
            ]
        )
        service._visit_start_after = {"visitor-1": "start-message"}
        reports = []

        async def publish(visitor_name, payload, *, turn_count, status, reason, actor_id):
            reports.append((actor_id, turn_count, status, reason))
            if actor_id == "aion":
                raise RuntimeError("private visit content 你好 must not leak")
            return True

        service.home_context = SimpleNamespace(publish_reception_report=publish)

        with caplog.at_level(logging.WARNING):
            result = await service.end_visit("visitor-1")
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        assert result["visit_status"] == "ended"
        assert reports == [
            ("aion", 2, "completed", None),
            ("connor", 2, "completed", None),
        ]
        assert "aion" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "你好" not in caplog.text

    asyncio.run(scenario())


def test_end_visit_default_report_uses_connor_actor_and_turn_count():
    async def scenario():
        service = object.__new__(McpLoungeService)
        visitor = SimpleNamespace(display_name="来访朋友", status="active")
        service.visitor_service = SimpleNamespace(
            effective_visitor=lambda _visitor_id: visitor,
            end_visit=lambda _visitor_id: None,
        )
        service._unavailable = lambda _visitor: None
        service.messages = SimpleNamespace(
            timeline=lambda *_args, **_kwargs: [
                SimpleNamespace(sender="host", content="欢迎"),
            ]
        )
        service._visit_start_after = {"visitor-1": "start-message"}
        service.home_context = SimpleNamespace(
            publish_reception_report=AsyncMock(return_value=True)
        )

        await service.end_visit("visitor-1")
        await asyncio.sleep(0)

        report = service.home_context.publish_reception_report.await_args
        assert report.kwargs["actor_id"] == "connor"
        assert report.kwargs["turn_count"] == 1

    asyncio.run(scenario())
