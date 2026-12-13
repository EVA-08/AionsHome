"""Debug payload builders for chatroom reply generation.

Moved verbatim out of ``services.chatroom_replies`` so the reply generators
stay focused.  ``chatroom_replies`` re-imports these names for its existing
call sites and patch points.
"""

from __future__ import annotations

import asyncio

from system_logs import emit_chat_debug
from ws import manager


def _chatroom_debug_payload(
    *,
    room_id: str,
    model_key: str,
    msg_id: str,
    digest_result: dict | None,
    usage_meta: dict | None = None,
    has_error: bool = False,
    error_text: str | None = None,
    random_pool: bool = False,
) -> dict:
    digest = digest_result or {}
    keywords = digest.get("keywords") or []
    if isinstance(keywords, str):
        keywords_text = keywords
    else:
        keywords_text = "、".join(str(k) for k in keywords if k)

    return {
        "type": "debug",
        "room_id": room_id,
        "model": model_key,
        "model_key": model_key,
        "random_pool": bool(random_pool),
        "msg_id": msg_id,
        "recall_keywords": keywords_text,
        "recall_query": digest.get("recall_query", ""),
        "recall_topic": digest.get("topic", ""),
        "is_search_needed": digest.get("is_search_needed", False),
        "recalled_memories": digest.get("recalled_memories") or [],
        "debug_top6": digest.get("debug_top6") or [],
        "usage": {k:v for k,v in (usage_meta or {}).items() if not k.startswith("_")} or None,
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }


async def _emit_chatroom_debug(_q: asyncio.Queue, payload: dict):
    await emit_chat_debug(_q, payload, manager)
