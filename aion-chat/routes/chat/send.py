"""Private-chat send routes: HTTP parsing and the SSE response wrapper.

The send, regenerate, edit-resend and abort orchestration lives in the
matching service modules; this module only validates the guess-paper round,
hands the request to the service and serializes the returned generation queue
exactly as before.
"""

from __future__ import annotations

from typing import Any, List, Optional

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from book import ReadingContextRef
from generation_control import cancellable, stream_generation_queue
from rps import validate_send
from services import chat_edit_resend, chat_generation, chat_send

from . import legacy
from .attachments import parse_request_attachments

router = APIRouter()


def _sse_response(queue) -> StreamingResponse:
    return StreamingResponse(
        stream_generation_queue(queue),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class MsgCreate(BaseModel):
    content: str
    rps_event_id: str = ""
    rps_round_id: str = ""
    context_limit: int = 30
    attachments: List[Any] = []
    whisper_mode: bool = False
    fast_mode: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    tts_enabled: bool = False
    tts_voice: str = ""
    client_id: str = ""
    theater_session_id: str = ""
    reading_ref: Optional[ReadingContextRef] = None


class MsgEditResend(BaseModel):
    content: str
    context_limit: int = 30
    whisper_mode: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    tts_enabled: bool = False
    tts_voice: str = ""
    client_id: str = ""


# ── 发送消息 + AI 回复（SSE 流式） ────────────────
@router.post("/api/conversations/{conv_id}/send")
@cancellable("private", legacy._save_cancelled_reply)
async def send_message(conv_id: str, body: MsgCreate):
    await validate_send('private', conv_id, body.rps_round_id)
    body.attachments = parse_request_attachments(body.attachments)
    queue = await chat_send.send_message(conv_id, body)
    if queue is None:
        return legacy._done_streaming_response()
    return _sse_response(queue)


# ── 中止 AI 生成 ─────────────────────────────────
@router.get("/api/conversations/{conv_id}/generation-status")
async def get_generation_status(conv_id: str, generation_id: str = Query(..., max_length=128)):
    return chat_generation.generation_status(conv_id, generation_id)


@router.post("/api/conversations/{conv_id}/abort")
async def abort_generation(conv_id: str, generation_id: str | None = Query(None, max_length=128)):
    return await chat_generation.abort_generation(conv_id, generation_id)


# ── 编辑重新发送（更新消息 + 删后续 + AI 重新回复） ──
@router.post("/api/messages/{msg_id}/edit-resend")
@cancellable("private", legacy._save_cancelled_reply)
async def edit_resend_message(msg_id: str, body: MsgEditResend):
    """编辑用户消息后重新发送：更新内容 → 删除后续消息 → AI 重新回复"""
    queue = await chat_edit_resend.edit_resend_message(msg_id, body)
    if isinstance(queue, dict):
        return queue
    return _sse_response(queue)


# ── 重新生成 AI 回复 ──────────────────────────────
@router.post("/api/conversations/{conv_id}/regenerate")
@cancellable("private", legacy._save_cancelled_reply)
async def regenerate_message(conv_id: str, context_limit: int = 30, whisper_mode: bool = False, fast_mode: bool = False, temperature: Optional[float] = None, max_tokens: Optional[int] = None, tts_enabled: bool = False, tts_voice: str = ""):
    queue = await chat_generation.regenerate_message(
        conv_id,
        context_limit=context_limit,
        whisper_mode=whisper_mode,
        fast_mode=fast_mode,
        temperature=temperature,
        max_tokens=max_tokens,
        tts_enabled=tts_enabled,
        tts_voice=tts_voice,
    )
    return _sse_response(queue)
