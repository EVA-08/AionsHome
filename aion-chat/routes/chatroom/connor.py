"""Chatroom Connor endpoints and the pre-split Connor import surface.

Connor model resolution and stream routing live in ``services.connor`` (T01),
while private-whisper delivery, Connor state and Connor reply helpers live in
``services.chatroom_connor``.  This submodule only wires HTTP and keeps the
names that used to live in ``routes.chatroom.legacy`` importable from the
package root.

Patch targets must point at the defining module: ``services.connor`` for model
resolution / streaming and ``services.chatroom_connor`` for whisper and state.
"""

from fastapi import APIRouter

from chatroom import (
    _CONNOR_TIMEOUT_SENTINEL,
    check_connor_online,
    pick_random_model_from_pool,
    send_to_connor,
    stream_connor_cli,
)
from services import chatroom_connor
from services.chatroom_connor import (
    _attachments_to_connor_images,
    _collect_last_user_images,
    _get_or_create_aion_private_conv,
    _get_or_create_connor_private_room,
    _private_whisper_attachments,
    _resolve_aion_chat_model,
    _resolve_aion_model,
    _resolve_connor_chat_model,
    _resolve_connor_model,
    _rewrite_connor_paths,
    _send_aion_private_whisper,
    _stream_connor_model,
)

router = APIRouter()


async def _send_connor_private_whisper(content: str):
    # ``_save_msg`` stays in the message area until its ticket moves it; the
    # service takes it as an explicit callback so it never imports a route.
    from .legacy import _save_msg
    return await chatroom_connor._send_connor_private_whisper(content, save_message=_save_msg)


async def _send_private_whisper(who_identity: str, content: str):
    if who_identity == "connor":
        return await _send_connor_private_whisper(content)
    else:
        return await chatroom_connor._send_aion_private_whisper(content)


@router.get("/connor-status")
async def connor_status():
    return await chatroom_connor.connor_status()
