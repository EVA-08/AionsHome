"""Chatroom turn orchestration: send, reply-once, AI-to-AI rounds, state,
regenerate, edit-resend and abort.

Send / reply / AI-chat moved from ``routes.chatroom.legacy`` in ticket #87;
regenerate / edit-resend / abort followed in ticket #88.  This module owns
queues and background turn startup but imports no FastAPI types;
``routes.chatroom.ai_turns`` wraps the returned queue in an SSE response.
"""

from __future__ import annotations

import asyncio
import json
import random
import time

from active_window_state import record_chatroom_active
from book import load_reading_selection_context
from camera import cam
from cancelled_reply import save_cancelled_replies
from chatroom import get_chatroom_names, load_chatroom_config
from database import get_db
from generation_control import (
    GenerationQueue,
    cancel_generation,
    generation_status,
    spawn_generation_task,
)
from message_dedup import build_message_dedupe_key
from message_reactions import (
    broadcast_reaction_update,
    build_user_read_stamp_notice,
    clear_message_reactions_and_reads,
)
from repositories import chatroom_repository as repository
from rps import (
    attach_to_message,
    notification_message,
    reply_round_id,
    validate_send,
)
from services.chatroom_messages import (
    load_room_and_messages as _load_room_and_messages,
    save_message as _save_msg,
)
from services.chatroom_replies import (
    _generate_connor_reply,
    _generate_group_replies,
    _reply_aion,
    _reply_connor,
)
from services.chatroom_turn_stream import (
    TRANSFER_CMD_PATTERN,
    _save_chatroom_generation_failure,
    _visible_chatroom_text,
)
from services.connor import _resolve_aion_chat_model, _resolve_connor_chat_model
from sync_events import broadcast_synced
from ws import manager


class ChatroomAIError(Exception):
    """Turn failure that the HTTP layer maps to a status code and detail."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _is_manual_group_reply_mode() -> bool:
    return load_chatroom_config().get("reply_order", "random") == "manual"


async def _save_cancelled_reply(scope):
    return await save_cancelled_replies(scope, _visible_chatroom_text)


def get_generation_status(room_id: str, generation_id: str) -> dict:
    return generation_status("chatroom", room_id, generation_id)


async def send_message(room_id: str, body):
    """用户发消息，触发 AI 回复"""
    await validate_send('chatroom', room_id, body.rps_round_id)

    # 保存用户消息（语音消息保存完整附件元数据）
    save_atts = body.voice_attachments if body.voice_attachments else body.attachments
    dedupe_key = build_message_dedupe_key(
        target_type="chatroom",
        target_id=room_id,
        sender="user",
        content=body.content,
        attachments=save_atts + ([{'type': 'rps_dedupe', 'round_id': body.rps_round_id}] if body.rps_round_id else []),
    )
    rps_actor = None
    if body.rps_event_id:
        user_msg, rps_actor = await notification_message("chatroom", room_id, body.rps_event_id)
        body.content = user_msg["content"]
    else:
        user_msg = await _save_msg(
            room_id,
            "user",
            body.content,
            attachments=save_atts,
            dedupe_key=dedupe_key,
            dedupe_target_type="chatroom",
            dedupe_target_id=room_id,
        )
    if user_msg.get("duplicate"):
        duplicate_data = dict(user_msg)
        duplicate_data.pop("duplicate", None)
        await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": duplicate_data})
        return None

    if not body.rps_event_id:
        user_msg, rps_actor = await attach_to_message('chatroom', room_id, user_msg, body.rps_round_id)

    # 检测用户消息中的 [转账给XXX：N元] 或 [转账：N元] → 根据收款人路由到对应钱包
    if body.content:
        user_transfer_matches = TRANSFER_CMD_PATTERN.findall(body.content)
        _, ai_name, connor_name = get_chatroom_names()
        for t_recipient, t_amount_str in user_transfer_matches:
            try:
                t_val = float(t_amount_str)
                # 判断收款人：匹配 Aion 名字则进 Aion 钱包，否则默认 Connor 钱包
                recipient_stripped = (t_recipient or "").strip()
                is_aion = recipient_stripped and recipient_stripped == ai_name
                if is_aion:
                    # Aion 钱包
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"wt_{int(t_now*1000)}"
                        await repository.insert_bookkeeping(
                            t_db,
                            entry_id=t_id,
                            record_type='wallet_user',
                            amount=t_val,
                            description=f'用户转账给{ai_name} {t_val}元',
                            now=t_now,
                        )
                        await t_db.commit()
                    await manager.broadcast({"type": "wallet_update"})
                    print(f"[WALLET] 用户转账给{ai_name}: {t_val}元")
                else:
                    # Connor 钱包（默认）
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"cwt_{int(t_now*1000)}"
                        await repository.insert_bookkeeping(
                            t_db,
                            entry_id=t_id,
                            record_type='connor_wallet_user',
                            amount=t_val,
                            description=f'用户转账给{connor_name} {t_val}元',
                            now=t_now,
                        )
                        await t_db.commit()
                    await manager.broadcast({"type": "connor_wallet_update"})
                    print(f"[CONNOR_WALLET] 用户转账给{connor_name}: {t_val}元")
            except (ValueError, Exception):
                pass

    # 加载房间信息
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    await record_chatroom_active(room_id, room_type)
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)

    # ── 更新用户最后活跃窗口追踪 ──
    if room_type == "group":
        # 群聊：两侧都更新为群聊
        # 用户在 Aion 参与的群聊发消息时，也视为正在聊天，推迟哨兵巡逻。
        cam.reset_patrol_timer()
    context_limit = room.get("context_minutes", 30)

    # TTS 参数
    tts_enabled = body.tts_enabled
    tts_aion_voice = body.tts_aion_voice
    tts_connor_voice = body.tts_connor_voice
    whisper_mode = body.whisper_mode

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == "connor_1v1":
                # Connor 单聊：只请求 Connor
                connor_reading_ctx = await load_reading_selection_context(body.reading_ref, actor="connor") if body.reading_ref else ""
                await _generate_connor_reply(room_id, room, msgs, _q, context_limit,
                                             connor_model_key=connor_model_key,
                                             tts_enabled=tts_enabled, tts_connor_voice=tts_connor_voice,
                                             whisper_mode=whisper_mode,
                                             random_pool=connor_from_pool,
                                             allow_no_reply_override=False if (body.rps_round_id or body.rps_event_id) else None,
                                             **({"reading_context": connor_reading_ctx} if connor_reading_ctx else {}))
            elif rps_actor:
                if rps_actor == "aion":
                    aion_reading_ctx = await load_reading_selection_context(body.reading_ref, actor="aion") if body.reading_ref else ""
                    await _reply_aion(room_id, msgs, context_limit, body.content, model_key, _q,
                                      tts_enabled=tts_enabled, tts_voice=tts_aion_voice,
                                      whisper_mode=whisper_mode,
                                      random_pool=aion_from_pool,
                                      allow_no_reply_override=False,
                                      **({"reading_context": aion_reading_ctx} if aion_reading_ctx else {}))
                else:
                    connor_reading_ctx = await load_reading_selection_context(body.reading_ref, actor="connor") if body.reading_ref else ""
                    await _reply_connor(room_id, msgs, context_limit, body.content, _q,
                                        connor_model_key=connor_model_key, tts_enabled=tts_enabled,
                                        tts_voice=tts_connor_voice, whisper_mode=whisper_mode,
                                        random_pool=connor_from_pool,
                                        allow_no_reply_override=False,
                                        **({"reading_context": connor_reading_ctx} if connor_reading_ctx else {}))
            elif _is_manual_group_reply_mode():
                return
            else:
                # 群聊：Aion 和 Connor 都回复
                aion_reading_ctx, connor_reading_ctx = (
                    await asyncio.gather(
                        load_reading_selection_context(body.reading_ref, actor="aion"),
                        load_reading_selection_context(body.reading_ref, actor="connor"),
                    )
                    if body.reading_ref else ("", "")
                )
                await _generate_group_replies(room_id, room, msgs, model_key, connor_model_key, _q, context_limit,
                                              tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
                                              whisper_mode=whisper_mode,
                                              aion_from_pool=aion_from_pool,
                                              connor_from_pool=connor_from_pool,
                                              **({"aion_reading_context": aion_reading_ctx} if aion_reading_ctx else {}),
                                              **({"connor_reading_context": connor_reading_ctx} if connor_reading_ctx else {}))
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    token = reply_round_id.set(body.rps_round_id or reply_round_id.get())
    try:
        spawn_generation_task(_bg_generate())
    finally:
        reply_round_id.reset(token)

    return _q


async def reply_once(room_id: str, body):
    """指定群聊中的某一位 AI 单独回复一次。"""
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}
    if room["type"] != "group":
        return {"error": "仅群聊支持指定回复"}

    speaker = (body.speaker or "").strip().lower()
    if speaker not in ("aion", "connor"):
        return {"error": "speaker must be 'aion' or 'connor'"}

    cam.reset_patrol_timer()

    context_limit = room.get("context_minutes", 30)
    query_text = msgs[-1]["content"] if msgs else ""
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if speaker == "aion":
                await _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=aion_from_pool,
                    allow_no_reply_override=False,
                )
            else:
                await _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=connor_from_pool,
                    allow_no_reply_override=False,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q


async def trigger_ai_chat(room_id: str, body):
    """触发 AI 互聊（Aion 和 Connor 轮流对话）"""
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    max_rounds = body.rounds or room.get("ai_chat_rounds", 1)
    context_limit = room.get("context_minutes", 30)
    tts_enabled = body.tts_enabled
    tts_aion_voice = body.tts_aion_voice
    tts_connor_voice = body.tts_connor_voice

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_ai_chat():
        nonlocal msgs
        try:
            digest = None
            reply_order = load_chatroom_config().get("reply_order", "random")
            for round_num in range(max_rounds):
                await _q.put({"type": "round_start", "round": round_num + 1, "total": max_rounds})

                query_text = msgs[-1]["content"] if msgs else ""

                # 决定回复顺序
                if reply_order == "connor":
                    aion_first = False
                elif reply_order == "aion":
                    aion_first = True
                else:
                    aion_first = random.choice([True, False])

                if aion_first:
                    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
                    digest = await _reply_aion(
                        room_id, msgs, context_limit, query_text, model_key, _q,
                        tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest,
                        random_pool=aion_from_pool,
                        allow_no_reply_override=False,
                    )
                    _, msgs = await _load_room_and_messages(room_id)
                    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
                    digest = await _reply_connor(
                        room_id, msgs, context_limit, query_text, _q,
                        connor_model_key=connor_model_key,
                        tts_enabled=tts_enabled, tts_voice=tts_connor_voice, digest_result=digest,
                        random_pool=connor_from_pool,
                        allow_no_reply_override=False,
                    )
                else:
                    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
                    digest = await _reply_connor(
                        room_id, msgs, context_limit, query_text, _q,
                        connor_model_key=connor_model_key,
                        tts_enabled=tts_enabled, tts_voice=tts_connor_voice, digest_result=digest,
                        random_pool=connor_from_pool,
                        allow_no_reply_override=False,
                    )
                    _, msgs = await _load_room_and_messages(room_id)
                    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
                    digest = await _reply_aion(
                        room_id, msgs, context_limit, query_text, model_key, _q,
                        tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest,
                        random_pool=aion_from_pool,
                        allow_no_reply_override=False,
                    )

                # 重新加载消息
                _, msgs = await _load_room_and_messages(room_id)

        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_ai_chat())

    return _q


async def read_stamp_reply(*, target, target_actor, body, state):
    """Start the AI acknowledgement for a user read stamp and return its queue."""
    room_id = target["room_id"]

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        raise ChatroomAIError(404, "房间不存在")

    room_type = room["type"]
    await record_chatroom_active(room_id, room_type)
    if room_type == "group":
        cam.reset_patrol_timer()

    user_name, _, _ = get_chatroom_names()
    user_emoji = ""
    for item in state.get("reactions") or []:
        if item.get("actor") == "user" and item.get("emoji"):
            user_emoji = str(item["emoji"])
            break
    stamp_notice = build_user_read_stamp_notice(user_name, target["content"] or "", emoji=user_emoji)

    context_limit = room.get("context_minutes", 30)
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == "connor_1v1":
                await _generate_connor_reply(
                    room_id, room, msgs, _q, context_limit,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    stamp_context=stamp_notice,
                    random_pool=connor_from_pool,
                )
            elif target_actor == "aion":
                await _reply_aion(
                    room_id, msgs, context_limit, stamp_notice, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                    stamp_context=stamp_notice,
                    random_pool=aion_from_pool,
                )
            else:
                await _reply_connor(
                    room_id, msgs, context_limit, stamp_notice, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    stamp_context=stamp_notice,
                    random_pool=connor_from_pool,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q


async def abort_generation(room_id: str, generation_id: str | None = None):
    """Cancel the owned chatroom generation for a room."""
    return await cancel_generation("chatroom", room_id, generation_id)


async def edit_resend_message(msg_id: str, body):
    """编辑用户消息后重发：更新内容，删除后续消息，再按房间类型重新生成回复。"""
    async with get_db() as db:
        orig = await repository.get_message(db, msg_id)
        if not orig:
            return {"error": "message not found"}
        if orig["sender"] != "user":
            return {"error": "only user messages can be edited"}
        room_id = orig["room_id"]
        msg_created_at = orig["created_at"]
        resent_at = time.time()
        later_ids = await repository.message_ids_after(db, room_id, msg_created_at)
        await repository.delete_messages_after(db, room_id, msg_created_at)
        await repository.update_message_content_and_created_at(
            db, msg_id, content=body.content, created_at=resent_at
        )
        await repository.touch_room(db, room_id, resent_at)
        cleared_ids = [msg_id] + later_ids
        await clear_message_reactions_and_reads(db, "chatroom", cleared_ids)
        await db.commit()

    updated = dict(orig)
    updated["content"] = body.content
    updated["created_at"] = resent_at
    updated["reactions"] = []
    updated["read_receipts"] = []
    try:
        updated["attachments"] = json.loads(updated.get("attachments") or "[]") if updated.get("attachments") else []
    except Exception:
        updated["attachments"] = []
    await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": updated})
    await broadcast_reaction_update("chatroom", room_id, msg_id, {"reactions": [], "read_receipts": []})
    for later_id in later_ids:
        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": later_id, "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    await record_chatroom_active(room_id, room_type)
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
    context_limit = room.get("context_minutes", 30)
    if room_type == "group":
        cam.reset_patrol_timer()

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == "connor_1v1":
                await _generate_connor_reply(
                    room_id, room, msgs, _q, context_limit,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=connor_from_pool,
                )
            elif _is_manual_group_reply_mode():
                return
            else:
                await _generate_group_replies(
                    room_id, room, msgs, model_key, connor_model_key, _q, context_limit,
                    tts_enabled=body.tts_enabled,
                    tts_aion_voice=body.tts_aion_voice,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    aion_from_pool=aion_from_pool,
                    connor_from_pool=connor_from_pool,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q


async def regenerate_message(msg_id: str, body):
    """重新生成一条 AI 消息：删除该消息及其后的消息，再让同一位 AI 重答。"""
    async with get_db() as db:
        target = await repository.get_message(db, msg_id)
        if not target:
            return {"error": "message not found"}
        if target["sender"] not in ("aion", "connor"):
            return {"error": "only AI messages can be regenerated"}
        room_id = target["room_id"]
        msg_created_at = target["created_at"]
        later_ids = await repository.message_ids_after(
            db, room_id, msg_created_at, inclusive=True
        )
        await repository.delete_messages_after(
            db, room_id, msg_created_at, inclusive=True
        )
        await repository.touch_room(db, room_id, time.time())
        await db.commit()

    for later_id in later_ids:
        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": later_id, "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    context_limit = room.get("context_minutes", 30)
    query_text = msgs[-1]["content"] if msgs else ""
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model, allow_random=True)
    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if target["sender"] == "aion":
                await _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=aion_from_pool,
                    allow_no_reply_override=False,
                )
            else:
                await _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    random_pool=connor_from_pool,
                    allow_no_reply_override=False,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q
