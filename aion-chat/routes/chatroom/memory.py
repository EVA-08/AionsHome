"""Chatroom memory HTTP endpoints: list, create, update, sources and digest.

Request parsing and response shapes live here.  Every operation goes through
``services.chatroom_memory`` and ``repositories.chatroom_repository``; this
submodule contains no SQL.
"""

from typing import List, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from services import chatroom_memory

router = APIRouter()


class DigestTrigger(BaseModel):
    connor_model: Optional[str] = None


class MemoryCreate(BaseModel):
    content: str
    keywords: str = ""
    importance: float = 0.5
    memory_kind: str = "long_term"
    evidence_summary: str = ""


class MemoryUpdate(BaseModel):
    content: Optional[str] = None
    keywords: Optional[str] = None
    importance: Optional[float] = None
    memory_kind: Optional[str] = None
    unresolved: Optional[int] = None
    evidence_summary: Optional[str] = None


class MemorySourceSelection(BaseModel):
    source_message_ids: List[str] = []


@router.get("/rooms/{room_id}/memories")
async def list_room_memories(room_id: str):
    return await chatroom_memory.list_memories()


@router.post("/rooms/{room_id}/digest")
async def trigger_digest(room_id: str, body: Optional[DigestTrigger] = None):
    return await chatroom_memory.trigger_digest(body.connor_model if body else None)


@router.post("/rooms/{room_id}/memories")
async def create_memory(room_id: str, body: MemoryCreate):
    mem_id = await chatroom_memory.create_memory(
        room_id,
        content=body.content,
        keywords=body.keywords,
        importance=body.importance,
        memory_kind=body.memory_kind,
        evidence_summary=body.evidence_summary,
    )
    return {"ok": True, "id": mem_id}


@router.put("/memories/{mem_id}")
async def update_memory(mem_id: str, body: MemoryUpdate):
    await chatroom_memory.update_memory(
        mem_id,
        content=body.content,
        keywords=body.keywords,
        importance=body.importance,
        memory_kind=body.memory_kind,
        unresolved=body.unresolved,
        evidence_summary=body.evidence_summary,
    )
    return {"ok": True}


@router.patch("/memories/{mem_id}/unresolved")
async def toggle_memory_unresolved(mem_id: str):
    return await chatroom_memory.toggle_memory_unresolved(mem_id)


@router.get("/memories/{mem_id}/source-legacy")
async def get_memory_source_legacy(mem_id: str):
    """追溯聊天室记忆对应的原始聊天记录（私聊+群聊）"""
    return await chatroom_memory.get_memory_source_legacy(mem_id)


@router.get("/memories/{mem_id}/source")
async def get_memory_source(mem_id: str):
    return await chatroom_memory.get_memory_source(mem_id)


@router.post("/memories/{mem_id}/source-selection")
async def save_memory_source_selection(mem_id: str, body: MemorySourceSelection):
    return await chatroom_memory.save_memory_source_selection(
        mem_id, body.source_message_ids
    )


@router.delete("/memories/{mem_id}")
async def delete_memory(mem_id: str):
    return await chatroom_memory.delete_memory(mem_id)
