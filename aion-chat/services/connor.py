"""Aion / Connor model-key resolution and Connor stream routing.

This is the stable home for the model resolution that used to live in
``routes.chatroom``. Background capabilities (for example the camera sentinel)
depend on this module instead of importing the HTTP route module. The route
module re-exports these names for import compatibility.
"""

from config import default_model_key, model_catalog_entries
from chatroom import (
    load_chatroom_config,
    pick_random_model_from_pool,
    stream_connor_cli,
)
from chat_runtime import stream_ai


def _resolve_aion_model(model_key: str | None = None) -> str:
    """群聊配置优先，避免旧页面把私聊模型带进群聊。"""
    configured = (load_chatroom_config().get("aion_model") or "").strip()
    return configured or (model_key or "").strip() or default_model_key()


def _resolve_connor_model(model_key: str | None = None) -> str:
    catalog = model_catalog_entries()
    requested = (model_key or "").strip()
    if requested and (requested != "Codex" or requested in catalog):
        return requested

    configured = (load_chatroom_config().get("connor_model") or "").strip()
    if configured and configured in catalog:
        return configured
    if configured and configured != "Codex":
        return configured

    # No implicit Codex fallback. When the operator runs without Codex, Connor
    # follows the same operator default as the rest of the app (or returns the
    # explicit request so the normal "unknown model" error is visible).
    fallback = default_model_key()
    if fallback:
        return fallback
    return requested or configured


def resolve_connor_model(model_key: str | None = None) -> str:
    """Public Connor model resolver.

    Delegates at call time so callers and tests that patch the historical
    private name continue to work.
    """
    return _resolve_connor_model(model_key)


def _resolve_aion_chat_model(
    model_key: str | None = None,
    *,
    allow_random: bool = True,
    require_vision: bool = False,
) -> tuple[str, bool]:
    if allow_random:
        picked = pick_random_model_from_pool(
            "aion",
            load_chatroom_config(),
            available_models=model_catalog_entries(),
            require_vision=require_vision,
        )
        if picked:
            return picked, True
    return _resolve_aion_model(model_key), False


def _resolve_connor_chat_model(
    model_key: str | None = None,
    *,
    allow_random: bool = True,
    require_vision: bool = False,
) -> tuple[str, bool]:
    if allow_random:
        picked = pick_random_model_from_pool(
            "connor",
            load_chatroom_config(),
            available_models=model_catalog_entries(),
            require_vision=require_vision,
        )
        if picked:
            return _resolve_connor_model(picked), True
    return _resolve_connor_model(model_key), False


async def _stream_connor_model(messages: list[dict], model_key: str | None = None, meta: dict | None = None):
    """Connor 默认走 Codex CLI；选择其他模型时复用统一模型线路。"""
    key = _resolve_connor_model(model_key)
    if key == "Codex":
        async for chunk in stream_connor_cli(messages=messages, meta=meta):
            yield chunk
    else:
        async for chunk in stream_ai(messages, key, meta if meta is not None else {}):
            yield chunk
