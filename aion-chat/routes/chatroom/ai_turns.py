"""Chatroom AI turn HTTP endpoints: send, reply-once, AI chat, state, abort,
regenerate, edit-resend and ambient voice.

Parsing, validation and SSE wrapping live here; turn orchestration lives in
``services.chatroom_ai_turns``, regenerate/edit-resend/abort in
``services.chatroom_regeneration`` and reply generation in
``services.chatroom_replies``.  This submodule contains no SQL.
"""

from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from book import ReadingContextRef
from config import default_model_key
from generation_control import cancellable, stream_generation_queue
from services import chatroom_ai_turns, chatroom_ambient_voice, chatroom_regeneration

router = APIRouter()


class MsgSend(BaseModel):
    content: str
    rps_event_id: str = ""
    rps_round_id: str = ""
    sender: str = "user"  # "user"
    model: str = Field(default_factory=default_model_key)
    connor_model: Optional[str] = None
    attachments: list = []
    voice_attachments: list = []  # [{type:'voice', url, duration, transcript}]
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False
    reading_ref: Optional[ReadingContextRef] = None


class AiChatTrigger(BaseModel):
    rounds: Optional[int] = None
    model: str = Field(default_factory=default_model_key)
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""


class ReplyOnceTrigger(BaseModel):
    speaker: str
    model: str = Field(default_factory=default_model_key)
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class MsgEditResend(BaseModel):
    content: str
    model: str = Field(default_factory=default_model_key)
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class MsgRegenerate(BaseModel):
    model: str = Field(default_factory=default_model_key)
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class AmbientVoiceEvaluate(BaseModel):
    transcript: str = ""
    events: List[Dict] = Field(default_factory=list, max_length=300)
    utc_offset_minutes: int = Field(default=480, ge=-720, le=840)
    forced: bool = False
    listener_client_id: str = ""
    listener_source: str = ""
    listener_label: str = ""
    model: str = Field(default_factory=default_model_key)
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""


class AmbientVoiceListenerClaim(BaseModel):
    client_id: str
    room_id: Optional[str] = None
    source: str = "browser"
    label: str = ""
    takeover: bool = False


class AmbientVoiceListenerRelease(BaseModel):
    client_id: str


def _done_streaming_response() -> StreamingResponse:
    async def generate():
        for _chunk in ():
            yield _chunk

    return StreamingResponse(generate(), media_type="text/event-stream")


def _streaming_response(queue) -> StreamingResponse:
    return StreamingResponse(
        stream_generation_queue(queue),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _turn_response(result):
    if result is None:
        return _done_streaming_response()
    if isinstance(result, dict):
        return result
    return _streaming_response(result)


@router.get("/rooms/{room_id}/generation-status")
async def get_generation_status(room_id: str, generation_id: str = Query(..., max_length=128)):
    return chatroom_ai_turns.get_generation_status(room_id, generation_id)


@router.post("/rooms/{room_id}/abort")
async def abort_generation(room_id: str, generation_id: str | None = Query(None, max_length=128)):
    return await chatroom_regeneration.abort_generation(room_id, generation_id)


@router.post("/rooms/{room_id}/send")
@cancellable("chatroom", chatroom_ai_turns._save_cancelled_reply)
async def send_message(room_id: str, body: MsgSend):
    """用户发消息，触发 AI 回复"""
    return _turn_response(await chatroom_ai_turns.send_message(room_id, body))


@router.post("/rooms/{room_id}/reply-once")
@cancellable("chatroom", chatroom_ai_turns._save_cancelled_reply)
async def reply_once(room_id: str, body: ReplyOnceTrigger):
    """指定群聊中的某一位 AI 单独回复一次。"""
    return _turn_response(await chatroom_ai_turns.reply_once(room_id, body))


@router.post("/rooms/{room_id}/ai-chat")
@cancellable("chatroom", chatroom_ai_turns._save_cancelled_reply)
async def trigger_ai_chat(room_id: str, body: AiChatTrigger):
    """触发 AI 互聊（Aion 和 Connor 轮流对话）"""
    return _turn_response(await chatroom_ai_turns.trigger_ai_chat(room_id, body))


@router.post("/messages/{msg_id}/edit-resend")
@cancellable("chatroom", chatroom_ai_turns._save_cancelled_reply)
async def edit_resend_chatroom_message(msg_id: str, body: MsgEditResend):
    """编辑用户消息后重发：更新内容，删除后续消息，再按房间类型重新生成回复。"""
    return _turn_response(await chatroom_regeneration.edit_resend_message(msg_id, body))


@router.post("/messages/{msg_id}/regenerate")
@cancellable("chatroom", chatroom_ai_turns._save_cancelled_reply)
async def regenerate_chatroom_message(msg_id: str, body: MsgRegenerate):
    """重新生成一条 AI 消息：删除该消息及其后的消息，再让同一位 AI 重答。"""
    return _turn_response(await chatroom_regeneration.regenerate_message(msg_id, body))


@router.get("/ambient-voice/listener")
async def ambient_voice_listener_state():
    return {"ok": True, "listener": chatroom_ambient_voice._ambient_listener_state()}


@router.post("/ambient-voice/claim")
async def ambient_voice_listener_claim(body: AmbientVoiceListenerClaim):
    try:
        return await chatroom_ambient_voice.claim_ambient_listener(body)
    except chatroom_ambient_voice.ChatroomAIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post("/ambient-voice/release")
async def ambient_voice_listener_release(body: AmbientVoiceListenerRelease):
    return await chatroom_ambient_voice.release_ambient_listener(body.client_id)


@router.post("/rooms/{room_id}/ambient-voice/evaluate")
async def ambient_voice_evaluate(room_id: str, body: AmbientVoiceEvaluate):
    """当前前端环境侦听：ASR 文本先经哨兵筛选，必要时随机唤醒一位群聊 AI。"""
    return await chatroom_ambient_voice.evaluate_ambient_voice(room_id, body)
