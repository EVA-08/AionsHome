"""Chatroom global configuration endpoints."""

from typing import Dict, List, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from chatroom import load_chatroom_config
from services import chatroom_settings
from services.chatroom_settings import (
    apply_config_update as _apply_config_update,
    public_config as _public_chatroom_config,
)
from sync_events import broadcast_synced
from ws import manager

router = APIRouter()


class ConfigUpdate(BaseModel):
    connor_url: Optional[str] = None
    connor_poll_interval: Optional[float] = None
    connor_poll_timeout: Optional[int] = None
    connor_name: Optional[str] = None
    connor_persona: Optional[str] = None
    connor_persona_sections: Optional[Dict[str, str]] = None
    connor_persona_evolution_enabled: Optional[bool] = None
    connor_persona_extra: Optional[str] = None
    connor_persona_extra_enabled: Optional[bool] = None
    tts_enabled: Optional[bool] = None
    tts_aion_voice: Optional[str] = None
    tts_connor_voice: Optional[str] = None
    reply_order: Optional[str] = None
    connor_model: Optional[str] = None
    aion_model: Optional[str] = None
    aion_random_model_enabled: Optional[bool] = None
    aion_random_models: Optional[List[str]] = None
    connor_random_model_enabled: Optional[bool] = None
    connor_random_models: Optional[List[str]] = None
    ambient_voice_enabled: Optional[bool] = None
    ambient_voice_wake_word: Optional[str] = None
    ambient_voice_stop_word: Optional[str] = None
    ambient_voice_min_chars: Optional[int] = None
    ambient_voice_interval_seconds: Optional[int] = None
    ambient_voice_cooldown_seconds: Optional[int] = None


class ChatroomSettingsUpdate(ConfigUpdate):
    title: Optional[str] = None
    context_limit: Optional[int] = None
    ai_chat_rounds: Optional[int] = None


@router.get("/config")
async def get_config():
    return chatroom_settings.public_config(load_chatroom_config())


@router.put("/config")
async def update_config(body: ConfigUpdate):
    cfg = chatroom_settings.update_config(body.model_dump())
    if body.ambient_voice_enabled is False:
        from . import legacy
        if legacy._AMBIENT_ACTIVE_LISTENER:
            legacy._AMBIENT_ACTIVE_LISTENER = {}
            await legacy._ambient_listener_broadcast()
    await broadcast_synced(manager, {
        "type": "chatroom_settings_updated",
        "data": {"room_id": None, "config": cfg},
    })
    return {"ok": True, "config": cfg}
