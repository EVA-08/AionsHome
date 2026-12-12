"""Business operations for chatroom uploads, image saving and image retry.

File-type validation and on-disk saving live here together with the failed-image
retry flow.  The frozen request snapshot itself stays in the independent
``chatroom_image_retry`` module; this service only stores and serves it.  Every
chatroom-image SQL statement goes through ``repositories.chatroom_repository``,
and this module imports no FastAPI types.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import time
from datetime import date
from pathlib import Path

import httpx

import chatroom_image_retry as image_retry
from chat_image_delivery import image_result
from config import CODEX_UPLOADS_DIR
from database import get_db
from repositories import chatroom_repository as repository
from services.chatroom_messages import _chatroom_message_dict
from sync_events import broadcast_synced
from ws import manager


ALLOWED_IMG_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
ALLOWED_AUDIO_TYPES = {"audio/webm", "audio/wav", "audio/mp4", "audio/mpeg", "audio/ogg", "audio/x-wav"}
ALLOWED_VIDEO_TYPES = {"video/mp4", "video/webm", "video/quicktime"}
ALLOWED_UPLOAD_TYPES = ALLOWED_IMG_TYPES | ALLOWED_AUDIO_TYPES | ALLOWED_VIDEO_TYPES

_IMG_URL_RE = re.compile(r'(https?://\S+\.(?:jpg|jpeg|png|gif|webp)(?:\?\S*)?)', re.IGNORECASE)
_MD_IMG_RE = re.compile(r'!\[.*?\]\((https?://\S+?)\)')


class ChatroomUploadError(Exception):
    """Domain failure carrying the HTTP status the route should map to."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _cr_upload_dir() -> Path:
    """返回当天的聊天室图片目录 Connor-Codex/uploads/YYYY-MM-DD/"""
    day_dir = CODEX_UPLOADS_DIR / date.today().isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    return day_dir


async def extract_and_save_images(text: str) -> list[str]:
    """从文本中提取图片 URL，下载并保存到本地，返回本地 URL 列表"""
    urls = set(_IMG_URL_RE.findall(text)) | set(_MD_IMG_RE.findall(text))
    if not urls:
        return []
    saved = []
    day_dir = _cr_upload_dir()
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        for url in urls:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                ct = resp.headers.get("content-type", "")
                if not ct.startswith("image/"):
                    continue
                ext = mimetypes.guess_extension(ct.split(";")[0].strip()) or ".jpg"
                if ext == ".jpe":
                    ext = ".jpg"
                fname = f"{int(time.time()*1000)}{ext}"
                fpath = day_dir / fname
                fpath.write_bytes(resp.content)
                local_url = f"/cr-uploads/{date.today().isoformat()}/{fname}"
                saved.append(local_url)
            except Exception:
                continue
    return saved


async def save_upload(*, content: bytes, content_type: str | None, filename: str | None) -> dict:
    """Validate and persist a chatroom attachment, returning its public URL."""
    base_type = (content_type or "").split(";")[0].strip()
    if base_type not in ALLOWED_UPLOAD_TYPES:
        return {"error": f"不支持的文件类型: {content_type}"}
    ext = mimetypes.guess_extension(base_type) or ".jpg"
    if ext == ".jpe":
        ext = ".jpg"
    if len(content) > 100 * 1024 * 1024:
        return {"error": "文件太大，最大 100MB"}
    day_dir = _cr_upload_dir()
    fname = f"{int(time.time()*1000)}{ext}"
    fpath = day_dir / fname
    fpath.write_bytes(content)
    url = f"/cr-uploads/{date.today().isoformat()}/{fname}"
    return {"url": url, "type": content_type, "name": filename}


async def _editable_image_retry(db, room_id, msg_id):
    row = await repository.get_message_in_room(db, room_id, msg_id)
    if not row or row['sender'] not in ('aion', 'connor'):
        raise ChatroomUploadError(404, '未找到这条生图消息')
    msg = _chatroom_message_dict(row)
    mark = next((a for a in msg['attachments']
                 if isinstance(a, dict) and a.get('type') == 'chatroom_image_retry'), None)
    if not mark:
        raise ChatroomUploadError(409, '这条消息已无法编辑生图提示词')
    if mark['running']:
        raise ChatroomUploadError(409, '图片正在生成，请结束后再编辑提示词')
    saved = await repository.get_image_retry_snapshot(db, msg_id)
    if not saved:
        raise ChatroomUploadError(409, '这张图片没有保存可重试的原始请求')
    return msg, mark, saved['snapshot']


async def get_image_prompt(room_id: str, msg_id: str) -> dict:
    async with get_db() as db:
        _, mark, snapshot = await _editable_image_retry(db, room_id, msg_id)
    return {'prompt': image_retry.read_prompt(snapshot), 'attempt': mark['attempt']}


async def update_image_prompt(room_id: str, msg_id: str, *, prompt: str, attempt: int) -> dict:
    if not prompt.strip():
        raise ChatroomUploadError(400, '提示词不能为空')
    async with get_db() as db:
        await repository.begin_immediate(db)
        msg, mark, snapshot = await _editable_image_retry(db, room_id, msg_id)
        if mark['attempt'] != attempt:
            raise ChatroomUploadError(409, '生图请求已更新，请重新打开编辑')
        updated = image_retry.replace_prompt(snapshot, prompt)
        if updated == snapshot:
            return {'message': msg}
        # Invalidate stale edit forms and retry clicks on other devices.
        msg.update(content='提示词已更新', attachments=[image_retry.marker(mark['attempt'] + 1)])
        await repository.update_image_retry_snapshot(db, msg_id, updated)
        await repository.update_message_content_and_attachments(
            db, msg_id, content=msg['content'], attachments_json=json.dumps(msg['attachments'])
        )
        await db.commit()
    try:
        await broadcast_synced(manager, {'type': 'chatroom_msg_updated', 'data': msg})
    except Exception as exc:
        print(f'[CHATROOM_IMG_GEN] 提示词更新广播失败：{exc}')
    return {'message': msg}


async def _run_image_retry(message, attempt, snapshot):
    from image_gen import generated_image_attachment
    try:
        await broadcast_synced(manager, {'type': 'chatroom_msg_updated', 'data': message})
    except Exception as exc:
        print(f'[CHATROOM_IMG_GEN] 重试状态广播失败：{exc}')

    async def remember_snapshot(updated):
        async with get_db() as db:
            await repository.update_image_retry_snapshot(db, message['id'], updated)
            await db.commit()

    filename, error = await image_result(image_retry.generate(snapshot, on_snapshot=remember_snapshot))
    attachments = [generated_image_attachment(filename)] if filename else [image_retry.marker(attempt)]
    async with get_db() as db:
        claimed = await repository.claim_image_retry(
            db,
            message['id'],
            message['room_id'],
            attempt=attempt,
            content=error,
            attachments_json=json.dumps(attachments),
        )
        if not claimed:
            return
        if filename:
            await repository.delete_image_retry(db, message['id'])
        row = await repository.get_message(db, message['id'])
        await db.commit()
    await broadcast_synced(manager, {'type': 'chatroom_msg_updated', 'data': _chatroom_message_dict(row)})


_image_retry_tasks = set()


async def retry_image(room_id: str, msg_id: str, *, attempt: int) -> dict:
    from capabilities import is_capability_enabled
    if not is_capability_enabled('image_gen'):
        raise ChatroomUploadError(409, '请先开启生图功能')
    async with get_db() as db:
        await repository.begin_immediate(db)
        row = await repository.get_message_in_room(db, room_id, msg_id)
        if not row or row['sender'] not in ('aion', 'connor'):
            raise ChatroomUploadError(404, '未找到这条生图消息')
        msg = _chatroom_message_dict(row)
        mark = next((a for a in msg['attachments'] if isinstance(a, dict) and a.get('type') == 'chatroom_image_retry'), None)
        if not mark or mark['running'] or mark['attempt'] != attempt:
            return {'accepted': False, 'message': msg}
        saved = await repository.get_image_retry_snapshot(db, msg_id)
        if not saved:
            raise ChatroomUploadError(409, '这张图片没有保存可重试的原始请求')
        next_attempt = attempt + 1
        msg.update(content='正在重新生成图片', attachments=[image_retry.marker(next_attempt, True)])
        await repository.update_message_content_and_attachments(
            db, msg_id, content=msg['content'], attachments_json=json.dumps(msg['attachments'])
        )
        await db.commit()
    task = asyncio.create_task(_run_image_retry(msg, next_attempt, saved['snapshot']))
    _image_retry_tasks.add(task)
    task.add_done_callback(_image_retry_tasks.discard)
    return {'accepted': True}
