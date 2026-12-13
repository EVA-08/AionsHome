"""Chatroom intimacy routes (remaining legacy surface).

Tickets #87 / #89 moved send, single reply, AI chat, generation status and
ambient voice into ``routes.chatroom.ai_turns``; ticket #88 moved regenerate,
edit-resend and abort there as well.  Intimacy stays here for the final
chatroom ticket.  Route submodules do HTTP only.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from intimacy_skill import (
    get_card_preview as get_intimacy_preview,
    get_state as get_intimacy_state,
    set_enabled as set_intimacy_enabled,
    start_session as start_intimacy_session,
)
from services.chatroom_messages import load_room_and_messages as _load_room_and_messages


router = APIRouter()


class IntimacyToggle(BaseModel):
    enabled: bool


@router.get("/rooms/{room_id}/intimacy")
async def get_room_intimacy(room_id: str):
    return get_intimacy_state("room", room_id)


@router.get("/rooms/{room_id}/intimacy/preview")
async def get_room_intimacy_preview(room_id: str):
    return get_intimacy_preview("room", room_id)


@router.put("/rooms/{room_id}/intimacy")
async def update_room_intimacy(room_id: str, body: IntimacyToggle):
    return set_intimacy_enabled("room", room_id, body.enabled)


@router.post("/rooms/{room_id}/intimacy/start")
async def start_room_intimacy(room_id: str):
    room, _messages = await _load_room_and_messages(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="room not found")
    mode = "group" if room.get("type") == "group" else "private"
    try:
        return start_intimacy_session("room", room_id, mode)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
