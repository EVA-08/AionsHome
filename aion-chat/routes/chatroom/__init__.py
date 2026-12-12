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

