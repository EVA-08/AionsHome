"""Credential-protected, loopback-oriented Visitor Lounge context and reply routes."""

from __future__ import annotations

import hmac
import json
from typing import Callable, Literal

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from lounge_context_bridge import build_host_context, get_bridge_token
from lounge_visit_reporting import publish_inbound_report
from services.lounge_host_reply import default_aion_reply_streamer


_ALLOWED_ACTORS = frozenset({"connor", "aion"})


class ContextMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: str = "inbound"
    content: str = Field(max_length=500)


class HostContextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_id: str
    query_text: str = Field(max_length=500)
    recent_messages: list[ContextMessage] = Field(default_factory=list, max_length=6)


class HostReplyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_id: Literal["aion"]
    prompt: str = Field(min_length=1, max_length=120000)
    developer_instructions: str = Field(default="", max_length=4000)


class ReceptionReportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_id: Literal["connor", "aion"] = "connor"
    visitor_name: str = Field(min_length=1, max_length=80)
    status: Literal["completed", "interrupted"] = "completed"
    reason: str | None = Field(default=None, max_length=80)
    turn_count: int = Field(default=0, ge=0, le=100)
    messages: list[ContextMessage] = Field(default_factory=list, max_length=16)


def create_router(
    *,
    token_provider: Callable[[], str] = get_bridge_token,
    context_builder: Callable = build_host_context,
    inbound_publisher: Callable = publish_inbound_report,
    reply_streamer: Callable = default_aion_reply_streamer,
) -> APIRouter:
    router = APIRouter(tags=["lounge-context-bridge"])

    @router.post("/api/internal/lounge/host-context")
    async def host_context(
        body: HostContextBody,
        authorization: str = Header(default=""),
    ):
        expected = f"Bearer {token_provider()}"
        if not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="Unauthorized")
        if body.actor_id not in _ALLOWED_ACTORS:
            raise HTTPException(status_code=404, detail="Actor not found")
        timeline = [
            item.model_dump() if hasattr(item, "model_dump") else item.dict()
            for item in body.recent_messages
        ]
        context = await context_builder(body.actor_id, body.query_text, timeline)
        trusted_blocks = [
            {
                "kind": str(item.get("lounge_context_kind") or "home_chat"),
                "content": str(item.get("content") or "")[:12000],
            }
            for item in context
            if item.get("content")
        ]
        return {"trusted_home_context_blocks": trusted_blocks}

    @router.post("/api/internal/lounge/host-reply")
    async def host_reply(
        body: HostReplyBody,
        authorization: str = Header(default=""),
    ):
        expected = f"Bearer {token_provider()}"
        if not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="Unauthorized")

        async def _ndjson_stream():
            try:
                async for event in reply_streamer(
                    body.prompt, body.developer_instructions
                ):
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            except Exception as exc:
                yield json.dumps(
                    {
                        "kind": "error",
                        "detail": str(exc)[:240] or type(exc).__name__,
                    },
                    ensure_ascii=False,
                ) + "\n"

        return StreamingResponse(_ndjson_stream(), media_type="application/x-ndjson")

    @router.post("/api/internal/lounge/reception-report")
    async def reception_report(
        body: ReceptionReportBody,
        authorization: str = Header(default=""),
    ):
        expected = f"Bearer {token_provider()}"
        if not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="Unauthorized")
        messages = [
            item.model_dump() if hasattr(item, "model_dump") else item.dict()
            for item in body.messages
        ]
        message = await inbound_publisher(
            body.actor_id,
            body.visitor_name,
            messages,
            status=body.status,
            turn_count=body.turn_count,
            reason=body.reason,
        )
        return {"ok": True, "message_id": (message or {}).get("id", "")}

    return router


router = create_router()
