"""Business logic for chatroom global configuration.

Request parsing (Pydantic models) and HTTP status mapping stay in
``routes.chatroom.settings``.  This module imports no FastAPI types.
"""

from __future__ import annotations

from chatroom import (
    load_chatroom_config,
    normalize_random_model_pool,
    save_chatroom_config,
)


def _clamp_int(value, default: int, min_value: int, max_value: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(min_value, min(max_value, n))


def apply_config_update(cfg: dict, values: dict) -> dict:
    non_none = {key: value for key, value in values.items() if value is not None}
    allowed = {
        "connor_enabled",
        "connor_url", "connor_poll_interval", "connor_poll_timeout", "connor_name",
        "connor_persona", "connor_persona_sections", "connor_persona_evolution_enabled",
        "connor_persona_extra", "connor_persona_extra_enabled", "tts_enabled",
        "tts_aion_voice", "tts_connor_voice", "connor_model", "aion_model",
        "aion_random_model_enabled", "connor_random_model_enabled",
        "ambient_voice_enabled", "ambient_voice_wake_word", "ambient_voice_stop_word",
        "ambient_voice_min_chars", "ambient_voice_interval_seconds", "ambient_voice_cooldown_seconds",
    }
    for key in allowed:
        if key in non_none:
            cfg[key] = bool(non_none[key]) if key == "connor_enabled" else non_none[key]
    if values.get("connor_persona") is not None and values.get("connor_persona_sections") is None:
        cfg["connor_persona_sections"] = {}
    if values.get("reply_order") in ("aion", "connor", "random", "manual"):
        cfg["reply_order"] = values["reply_order"]
    if values.get("connor_model") is not None:
        cfg["connor_model"] = values["connor_model"] or "Codex"
    if values.get("aion_random_models") is not None:
        cfg["aion_random_models"] = normalize_random_model_pool(values["aion_random_models"])
    if values.get("connor_random_models") is not None:
        cfg["connor_random_models"] = normalize_random_model_pool(values["connor_random_models"])
    if values.get("ambient_voice_wake_word") is not None:
        cfg["ambient_voice_wake_word"] = (values["ambient_voice_wake_word"] or "").strip() or "现在立刻唤醒"
    if values.get("ambient_voice_stop_word") is not None:
        cfg["ambient_voice_stop_word"] = (values["ambient_voice_stop_word"] or "").strip() or "结束立刻唤醒"
    if values.get("ambient_voice_min_chars") is not None:
        cfg["ambient_voice_min_chars"] = _clamp_int(values["ambient_voice_min_chars"], 500, 80, 2000)
    if values.get("ambient_voice_interval_seconds") is not None:
        cfg["ambient_voice_interval_seconds"] = _clamp_int(values["ambient_voice_interval_seconds"], 120, 20, 600)
    if values.get("ambient_voice_cooldown_seconds") is not None:
        cfg["ambient_voice_cooldown_seconds"] = _clamp_int(values["ambient_voice_cooldown_seconds"], 180, 30, 1800)
    return cfg


def public_config(cfg: dict) -> dict:
    from config import load_worldbook
    wb = load_worldbook()
    return {
        **cfg,
        "connor_online": None,
        "ai_name": wb.get("ai_name", "AI"),
        "user_name": wb.get("user_name", "你"),
    }


def update_config(values: dict) -> dict:
    cfg = apply_config_update(load_chatroom_config(), values)
    save_chatroom_config(cfg)
    return cfg
