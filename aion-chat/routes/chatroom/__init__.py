"""Chatroom route package.

``router`` is the single assembly point consumed by ``main`` and therefore keeps
the public HTTP surface unchanged after the module became a package.  Rooms,
settings, messages, uploads, memory, Connor and AI-turn route submodules do HTTP
only; ambient voice, regenerate, edit-resend and abort live in ``ai_turns``;
intimacy still lives in ``legacy`` until the final chatroom ticket moves it.
"""

from fastapi import APIRouter, Depends, HTTPException, Request

from peer_dm import ROOM_ID as PEER_ROOM_ID

from . import ai_turns
from . import connor
from . import legacy
from . import memory
from . import messages
from . import rooms
from . import settings
from . import uploads
from services import (
    chatroom_ai_turns,
    chatroom_replies,
    chatroom_turn_commands,
    chatroom_turn_followups,
    chatroom_turn_stream,
)


async def _protect_peer_history(request: Request):
    params = request.path_params
    if request.method not in {"GET", "HEAD"} and (
        params.get("room_id") == PEER_ROOM_ID or params.get("msg_id", "").startswith("peer_")
    ):
        raise HTTPException(status_code=403, detail="这个私聊窗口仅供查看")


router = APIRouter(prefix="/api/chatroom", tags=["chatroom"], dependencies=[Depends(_protect_peer_history)])
router.include_router(settings.router)
router.include_router(messages.router)
router.include_router(uploads.router)
router.include_router(memory.router)
router.include_router(ai_turns.router)
router.include_router(legacy.router)
router.include_router(rooms.router)
router.include_router(connor.router)


def __getattr__(name):
    """Keep the pre-split import names available while callers migrate.

    This shim is for imports only.  Patch targets must point at the defining
    submodule (``routes.chatroom.legacy``, ``routes.chatroom.ai_turns``,
    ``routes.chatroom.memory``, ``routes.chatroom.messages``,
    ``routes.chatroom.rooms``, ``routes.chatroom.settings``,
    ``routes.chatroom.uploads``, ``routes.chatroom.connor``, or the owning
    service module).  ``legacy`` is searched first so lazy importers keep
    seeing the same attribute a test replaces there; moved definitions live in
    the service modules below.
    """
    for module in (legacy, ai_turns, memory, messages, rooms, settings, uploads, connor):
        if hasattr(module, name):
            return getattr(module, name)
    for module in (
        chatroom_ai_turns,
        chatroom_replies,
        chatroom_turn_commands,
        chatroom_turn_followups,
        chatroom_turn_stream,
    ):
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
