"""Chatroom upload and failed-image retry HTTP endpoints.

Request parsing, ``HTTPException`` mapping and response shapes live here.  File
validation, on-disk saving and the retry orchestration live in
``services.chatroom_uploads``; the frozen request format stays in the shared
``chatroom_image_retry`` module.
"""

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

from services import chatroom_uploads

router = APIRouter()


class ImageRetryClick(BaseModel):
    attempt: int = Field(ge=0)


class ImageRetryPrompt(ImageRetryClick):
    prompt: str = Field(min_length=1)


def _raise_http(exc: chatroom_uploads.ChatroomUploadError):
    raise HTTPException(exc.status_code, exc.detail)


@router.get('/rooms/{room_id}/messages/{msg_id}/retry-image')
async def get_room_image_prompt(room_id: str, msg_id: str):
    try:
        return await chatroom_uploads.get_image_prompt(room_id, msg_id)
    except chatroom_uploads.ChatroomUploadError as exc:
        _raise_http(exc)


@router.put('/rooms/{room_id}/messages/{msg_id}/retry-image')
async def update_room_image_prompt(room_id: str, msg_id: str, body: ImageRetryPrompt):
    try:
        return await chatroom_uploads.update_image_prompt(
            room_id, msg_id, prompt=body.prompt, attempt=body.attempt
        )
    except chatroom_uploads.ChatroomUploadError as exc:
        _raise_http(exc)


@router.post('/rooms/{room_id}/messages/{msg_id}/retry-image', status_code=202)
async def retry_room_image(room_id: str, msg_id: str, body: ImageRetryClick):
    try:
        return await chatroom_uploads.retry_image(room_id, msg_id, attempt=body.attempt)
    except chatroom_uploads.ChatroomUploadError as exc:
        _raise_http(exc)


# ══════════════════════════════════════════════════
#  聊天室附件上传
# ══════════════════════════════════════════════════

@router.post("/upload")
async def chatroom_upload(file: UploadFile = File(...)):
    """聊天室专用附件上传，保存到 Connor-Codex/uploads/YYYY-MM-DD/"""
    content = await file.read()
    return await chatroom_uploads.save_upload(
        content=content,
        content_type=file.content_type,
        filename=file.filename,
    )
