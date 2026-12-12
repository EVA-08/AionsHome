"""Private-chat send route: HTTP parsing and the SSE response wrapper.

The orchestration and domain events live in ``services.chat_send``; this module
only validates the guess-paper round, hands the request to the service and
serializes the returned generation queue exactly as before.
"""

from __future__ import annotations

from typing import Any, List, Optional

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from book import ReadingContextRef
from generation_control import cancellable, stream_generation_queue
from rps import validate_send
from services import chat_send

from . import legacy

router = APIRouter()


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


# ── 发送消息 + AI 回复（SSE 流式） ────────────────
@router.post("/api/conversations/{conv_id}/send")
@cancellable("private", legacy._save_cancelled_reply)
async def send_message(conv_id: str, body: MsgCreate):
    await validate_send('private', conv_id, body.rps_round_id)
    queue = await chat_send.send_message(conv_id, body)
    if queue is None:
        return legacy._done_streaming_response()
    return StreamingResponse(
        stream_generation_queue(queue),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
