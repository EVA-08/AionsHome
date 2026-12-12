"""Chatroom Connor HTTP endpoint.

Connor model resolution and stream routing live in ``services.connor``, while
private-whisper delivery, Connor state and Connor reply helpers live in
``services.chatroom_connor``.  This submodule only wires the HTTP route; patch
targets must point at those defining services rather than this route module.
"""

from fastapi import APIRouter

from services import chatroom_connor

router = APIRouter()


@router.get("/connor-status")
async def connor_status():
    return await chatroom_connor.connor_status()
