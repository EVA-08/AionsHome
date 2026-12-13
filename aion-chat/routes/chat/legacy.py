"""Private-chat endpoints still owned by this submodule.

Intimacy, Luckin order lookup and the shared cancellation helper stay here.
The read-stamp generation workflow moved to ``services.chat_history``; this
route package contains no SQL and no database handle.
"""

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from context_builder import BAND_VIBRATE_CMD_PATTERN
from services import chat_context
from cancelled_reply import save_cancelled_replies
from intimacy_skill import (
    get_card_preview as get_intimacy_preview,
    get_state as get_intimacy_state,
    set_enabled as set_intimacy_enabled,
    start_session as start_intimacy_session,
)
from luckin import (
    LuckinOrderError,
    query_luckin_order_detail,
)

router = APIRouter()


def _extract_mi_band_commands(text: str) -> tuple[str, list[str]]:
    """Extract supported vibration commands before the visible reply is cleaned."""
    commands = [value.lower() for value in BAND_VIBRATE_CMD_PATTERN.findall(text or "")]
    return BAND_VIBRATE_CMD_PATTERN.sub("", text or "").strip(), commands


def _done_streaming_response() -> StreamingResponse:
    async def generate():
        for _chunk in ():
            yield _chunk

    return StreamingResponse(generate(), media_type="text/event-stream")


# ── Pydantic 模型 ─────────────────────────────────

class IntimacyToggle(BaseModel):
    enabled: bool

@router.get("/api/conversations/{conv_id}/intimacy")
async def get_private_intimacy(conv_id: str):
    return get_intimacy_state("private", conv_id)


@router.get("/api/conversations/{conv_id}/intimacy/preview")
async def get_private_intimacy_preview(conv_id: str):
    return get_intimacy_preview("private", conv_id)


@router.put("/api/conversations/{conv_id}/intimacy")
async def update_private_intimacy(conv_id: str, body: IntimacyToggle):
    return set_intimacy_enabled("private", conv_id, body.enabled)


@router.post("/api/conversations/{conv_id}/intimacy/start")
async def start_private_intimacy(conv_id: str):
    try:
        return start_intimacy_session("private", conv_id, "private")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))




@router.get("/api/luckin/order/{order_id}")
async def get_luckin_order_detail(order_id: str):
    try:
        return await query_luckin_order_detail(order_id)
    except LuckinOrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))




async def _save_cancelled_reply(scope):
    return await save_cancelled_replies(scope, chat_context._visible_ai_text)
