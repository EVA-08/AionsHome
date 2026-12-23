"""Chatroom room CRUD and room-settings endpoints."""

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from services import chatroom_rooms

from .settings import ChatroomSettingsUpdate

router = APIRouter()


class RoomCreate(BaseModel):
    title: str = "新聊天室"
    type: str = "group"  # "group" | "connor_1v1"


class RoomUpdate(BaseModel):
    title: Optional[str] = None
    context_limit: Optional[int] = None
    # Backward compatibility: the DB column and older clients still use this name,
    # but the value is a message count, not minutes.
    context_minutes: Optional[int] = None
    ai_chat_rounds: Optional[int] = None


@router.get("/rooms")
async def list_rooms():
    return await chatroom_rooms.list_rooms()


@router.get("/rooms/{room_id}/settings")
async def get_room_settings(room_id: str):
    """One RTT for the setting panel's authoritative room and global values."""
    payload = await chatroom_rooms.get_room_settings(room_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="房间不存在")
    return payload


@router.patch("/rooms/{room_id}/settings")
async def patch_room_settings(room_id: str, body: ChatroomSettingsUpdate):
    """Save all visible setting fields in one idempotent request."""
    payload = await chatroom_rooms.patch_room_settings(room_id, body.model_dump())
    if payload is None:
        raise HTTPException(status_code=404, detail="房间不存在")
    return {"ok": True, **payload}


@router.post("/rooms")
async def create_room(body: RoomCreate):
    if body.type not in ("group", "connor_1v1"):
        raise HTTPException(status_code=422, detail="不支持的房间类型")
    if body.type == "connor_1v1":
        from chatroom import load_chatroom_config
        if not load_chatroom_config().get("connor_enabled", True):
            raise HTTPException(status_code=400, detail="第二 AI 已关闭")
    return await chatroom_rooms.create_room(body.title, body.type)


@router.put("/rooms/{room_id}")
async def update_room(room_id: str, body: RoomUpdate):
    await chatroom_rooms.update_room(room_id, body.model_dump(exclude_none=True))
    return {"ok": True}


@router.delete("/rooms/{room_id}")
async def delete_room(room_id: str):
    await chatroom_rooms.delete_room(room_id)
    return {"ok": True}


@router.get("/rooms/{room_id}")
async def get_room(room_id: str):
    room = await chatroom_rooms.get_room(room_id)
    if room is None:
        return {"error": "房间不存在"}
    return room
