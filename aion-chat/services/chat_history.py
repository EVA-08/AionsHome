"""Business operations for private-chat conversation and message history.

This layer owns the order of database work, broadcasts and the reuse of shared
private-chat helpers.  It deliberately imports no FastAPI types: request
validation and ``HTTPException`` mapping stay in ``routes.chat.history``.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from active_window_state import record_aion_private_active
from chat_runtime import CLI_STATUS_PREFIX, stream_ai
from camera import cam
from capabilities import is_capability_enabled, process_pat_commands
from chat_ambience import process_ambience_commands
from chat_web_cards import chat_stream as kitchen_stream
from chat_web_cards import finish_reply as finish_kitchen_reply
from desktop_presence import process_desktop_commands
from services.chat_commands import desktop_presence_sys_msg
from config import default_model_key, load_worldbook, resolve_model_key, resolve_model_transport_mode
from context_builder import (
    append_message_meta,
    build_health_summary,
    fetch_merged_timeline,
    render_merged_timeline,
    with_family_dynamics,
)
from database import get_db
from generation_control import GenerationQueue, spawn_generation_task
from link_preview import strip_urls_for_message
from message_reactions import (
    AUTONOMOUS_NO_REPLY_CAPABILITY_KEY,
    EMOJI_REACTION_CAPABILITY_KEY,
    attach_reactions_to_messages,
    broadcast_reaction_update,
    build_user_read_stamp_notice,
    clear_message_reactions_and_reads,
    intercept_reaction_stream,
    record_message_read,
    remove_message_read,
    remove_message_reaction,
    upsert_message_reaction,
)
from repositories import chat_repository as repository
from reply_timing import model_started
from services import chat_context
from services.chat_attachments import (
    decode_message_attachments,
    dedupe_attachments as _dedupe_attachments,
    extract_reply_image_attachments as _extract_reply_image_attachments,
    process_voice_attachments_in_history as _process_voice_attachments_in_history,
    with_link_previews as _with_link_previews,
)
from services.chat_stream import (
    _consume_chat_realtime_stream,
    _finalize_private_reactions,
    _insert_private_ability_block,
    _is_ai_error_text,
    _save_stopped_chat_reply,
    active_generations,
)
from stream_safety import StreamActivity
from system_logs import emit_chat_debug
from tts import TTSStreamer
from widget_control import process_widget_control_commands
from ws import manager


def _conversation_dict(row) -> dict:
    data = dict(row)
    data["model"] = resolve_model_key(data.get("model"))
    return data


def _message_dict(row) -> dict:
    data = dict(row)
    data["attachments"] = decode_message_attachments(data.get("attachments"))
    return data


def _listed_message_dict(row) -> dict:
    data = _message_dict(row)
    data["starred"] = data.get("starred") or 0
    return data


async def list_conversations() -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_conversations(db)
    return [_conversation_dict(row) for row in rows]


async def create_conversation(title: str, model: str) -> dict:
    now = time.time()
    conv_id = f"conv_{int(now * 1000)}"
    resolved_model = resolve_model_key(model)
    async with get_db() as db:
        await repository.insert_conversation(
            db, conv_id=conv_id, title=title, model=resolved_model, now=now
        )
        await db.commit()
    conv = {
        "id": conv_id,
        "title": title,
        "model": resolved_model,
        "created_at": now,
        "updated_at": now,
    }
    await manager.broadcast({"type": "conv_created", "data": conv})
    return conv


async def update_conversation(conv_id: str, *, title: str | None = None, model: str | None = None) -> dict:
    resolved_model = resolve_model_key(model) if model is not None else None
    now = time.time()
    async with get_db() as db:
        if title is not None:
            await repository.set_conversation_title(db, conv_id, title, now)
        if resolved_model is not None:
            await repository.set_conversation_model(db, conv_id, resolved_model, now)
        await db.commit()
    payload: dict = {}
    if title is not None:
        payload["title"] = title
    if resolved_model is not None:
        payload["model"] = resolved_model
    await manager.broadcast({"type": "conv_updated", "data": {"id": conv_id, **payload}})
    return payload


async def delete_conversation(conv_id: str) -> None:
    async with get_db() as db:
        await repository.delete_conversation(db, conv_id)
        await db.commit()
    await manager.broadcast({"type": "conv_deleted", "data": {"id": conv_id}})


async def list_messages(conv_id: str, *, limit: int, before: float | None = None) -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_messages(db, conv_id, limit=limit, before=before)
        result = [_listed_message_dict(row) for row in rows]
        await attach_reactions_to_messages(db, "private", result)
        return result


async def get_message(msg_id: str):
    async with get_db() as db:
        return await repository.get_message(db, msg_id)


async def delete_message(msg_id: str) -> str | None:
    async with get_db() as db:
        row = await repository.get_message(db, msg_id)
        if not row:
            return None
        conv_id = row["conv_id"]
        await repository.delete_message(db, msg_id)
        await clear_message_reactions_and_reads(db, "private", [msg_id])
        await db.commit()
    await manager.broadcast({"type": "msg_deleted", "data": {"id": msg_id, "conv_id": conv_id}})
    return conv_id


async def update_message_content(msg_id: str, content: str) -> dict:
    async with get_db() as db:
        await repository.update_message_content(db, msg_id, content)
        await db.commit()
        row = await repository.get_message(db, msg_id)
        data = _message_dict(row)
        data["content"] = content
        await manager.broadcast({"type": "msg_updated", "data": data})
    return data


async def toggle_star(msg_id: str) -> int | None:
    async with get_db() as db:
        row = await repository.get_message_starred(db, msg_id)
        if not row:
            return None
        new_value = 0 if row["starred"] else 1
        await repository.set_message_starred(db, msg_id, new_value)
        await db.commit()
        message = await repository.get_message(db, msg_id)
        await manager.broadcast({"type": "msg_updated", "data": _message_dict(message)})
    return new_value


async def update_feedback(
    msg_id: str,
    rating: str,
    reason: str,
    *,
    existing_created_at: float | None,
) -> dict:
    now = time.time()
    created_at = existing_created_at or now
    async with get_db() as db:
        await repository.set_message_feedback(
            db,
            msg_id,
            rating=rating,
            reason=reason,
            created_at=created_at,
            updated_at=now,
        )
        await db.commit()
        message = await repository.get_message(db, msg_id)
        data = _message_dict(message)
        await manager.broadcast({"type": "msg_updated", "data": data})
    return data


async def list_starred_messages() -> list[dict]:
    async with get_db() as db:
        rows = await repository.list_starred_messages(db)
        result = [_message_dict(row) for row in rows]
        await attach_reactions_to_messages(db, "private", result)
        return result


async def messages_around(conv_id: str, msg_id: str, *, limit: int) -> list[dict]:
    async with get_db() as db:
        rows = await repository.messages_around(db, conv_id, msg_id, limit=limit)
        result = [_message_dict(row) for row in rows]
        await attach_reactions_to_messages(db, "private", result)
        return result


async def get_conversation_model(conv_id: str) -> str | None:
    async with get_db() as db:
        row = await repository.get_conversation_model(db, conv_id)
    return row["model"] if row else None


async def set_user_reaction(msg_id: str, conv_id: str, emoji: str) -> dict:
    state = await upsert_message_reaction("private", msg_id, "user", emoji)
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state


async def clear_user_reaction(msg_id: str, conv_id: str) -> dict:
    state = await remove_message_reaction("private", msg_id, "user")
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state


async def clear_user_read(msg_id: str, conv_id: str) -> dict:
    state = await remove_message_read("private", msg_id, "user")
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state


async def mark_user_read(msg_id: str, conv_id: str) -> dict:
    state = await record_message_read("private", msg_id, "user", silent_skip=True)
    await broadcast_reaction_update("private", conv_id, msg_id, state)
    return state


async def stream_read_stamp_reply(*, target, conv_model, body, state) -> asyncio.Queue:
    """Run the AI acknowledgement for a user read stamp and return its event queue.

    The route owns the SSE ``StreamingResponse`` wrapper; this service only
    validates nothing, owns the background generation and returns the queue
    (mirroring the other private-chat generation services).
    """
    conv_id = target["conv_id"]
    await record_aion_private_active()
    cam.reset_patrol_timer()

    user_emoji = ""
    for item in state.get("reactions") or []:
        if item.get("actor") == "user" and item.get("emoji"):
            user_emoji = str(item["emoji"])
            break

    model_key, aion_from_pool = chat_context._resolve_private_chat_model(
        conv_model or default_model_key(),
        allow_random=True,
    )
    merged = await fetch_merged_timeline("aion", body.context_limit, conv_id=conv_id)
    history = render_merged_timeline(await with_family_dynamics(merged), "aion")
    _process_voice_attachments_in_history(history)

    wb = load_worldbook()
    ai_name = wb.get("ai_name") or "AI"
    user_name = wb.get("user_name") or "用户"
    prefix = []
    if wb.get("ai_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
    if wb.get("user_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
    if wb.get("system_prompt") and wb.get("system_prompt_enabled", True):
        prefix.append({"role": "system", "content": f"[系统提示]\n{wb['system_prompt']}"})
    if prefix:
        history = prefix + history

    cap_idx = len(prefix) if prefix else 0
    inject_offset = 0
    allow_no_reply = is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
    excluded_caps = {EMOJI_REACTION_CAPABILITY_KEY}
    if not allow_no_reply:
        excluded_caps.add(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)

    inject_offset = await _insert_private_ability_block(
        history,
        cap_idx,
        inject_offset,
        user_name=user_name,
        ai_name=ai_name,
        model_key=model_key,
        whisper_mode=body.whisper_mode,
        conv_id=conv_id,
        excluded_capabilities=excluded_caps,
    )

    now_str = datetime.now().strftime("%Y年%m月%d日  %H:%M:%S")
    bg_block = f"系统当前的准确时间是 {now_str}"
    health_text = await build_health_summary()
    if health_text:
        bg_block += health_text
    history.insert(cap_idx + inject_offset, {"role": "user", "content": bg_block})
    history.insert(cap_idx + inject_offset + 1, {"role": "assistant", "content": "收到。"})

    stamp_notice = build_user_read_stamp_notice(user_name, target["content"] or "", emoji=user_emoji)
    history.append({
        "role": "user",
        "content": append_message_meta(stamp_notice, time.time(), "已阅通知"),
    })

    ai_msg_id = f"msg_{int(time.time()*1000)}_ai"
    usage_meta: dict = {"_chat_log": {"conv_id": conv_id, "msg_id": ai_msg_id, "model_key": model_key, "random_pool": bool(aion_from_pool)}}
    cancel_event = asyncio.Event()
    active_generations[conv_id] = cancel_event
    _q: asyncio.Queue = GenerationQueue()
    stamp_tts = None
    if body.tts_enabled and body.tts_voice:
        stamp_tts = TTSStreamer(
            ai_msg_id,
            body.tts_voice,
            manager,
            low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
        )
    manager.set_tts_fallback(body.tts_enabled, body.tts_voice)

    async def _bg_generate():
        full_text = ""
        visible_text = ""
        has_error = False
        error_text = None
        try:
            await _q.put({"id": ai_msg_id, "type": "start"})
            kitchen_state = {}

            async def content_stream():
                async def _raw_stream():
                    _mark_first_text = model_started()
                    async for chunk in kitchen_stream(
                        history,
                        lambda prompts: stream_ai(prompts, model_key, usage_meta, cancel_event=cancel_event),
                        actor="aion",
                        scope="private",
                        parent_id=conv_id,
                        query=stamp_notice,
                        queue=_q,
                        state=kitchen_state,
                        model_key=model_key,
                    ):
                        if chunk.startswith(CLI_STATUS_PREFIX):
                            await _q.put({"type": "cli_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                            yield StreamActivity()
                            continue
                        _mark_first_text(chunk)
                        yield chunk

                async for out_chunk in intercept_reaction_stream(
                    _raw_stream(),
                    allow_emoji=False,
                    allow_no_reply=allow_no_reply,
                ):
                    yield out_chunk

            stream_result, visible_text, _used_fallback, manual_retry = await _consume_chat_realtime_stream(
                content_stream,
                _q,
                model_key=model_key,
                tts_streamer=stamp_tts,
            )
            if manual_retry:
                await _save_stopped_chat_reply(conv_id, ai_msg_id, visible_text, stream_result, _q)
                return
            full_text = stream_result.committed_text
            safety_notice = stream_result.notice
            has_error = stream_result.stop_reason is not None
            error_text = stream_result.diagnostic_error or stream_result.stop_reason

            stripped = full_text.strip()
            if not has_error and _is_ai_error_text(stripped):
                has_error = True
                error_text = stripped
            if not has_error:
                resolved_text = await _finalize_private_reactions(
                    full_text,
                    conv_id=conv_id,
                    target_user_msg_id="",
                    allow_emoji=False,
                    allow_no_reply=allow_no_reply,
                    queue=_q,
                    ai_msg_id=ai_msg_id,
                    tts_streamer=stamp_tts,
                )
                if resolved_text is None:
                    return
                full_text = resolved_text
            if safety_notice:
                full_text = f"{full_text}\n\n[{safety_notice}]".strip()

            full_text = await process_pat_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_ambience_commands(full_text, sender="aion")
            full_text = await process_desktop_commands(
                full_text,
                sender="aion",
                save_system_message=lambda text: desktop_presence_sys_msg(
                    conv_id, text, after_msg_id=ai_msg_id
                ),
            )
            full_text, kitchen_atts = await finish_kitchen_reply(full_text, actor="aion", state=kitchen_state)
            full_text = await process_widget_control_commands(full_text, "aion")
            full_text = chat_context._visible_ai_text(full_text)
            full_text, image_atts = _extract_reply_image_attachments(full_text)
            reply_atts = _dedupe_attachments(image_atts + kitchen_atts)
            reply_atts = await _with_link_previews(full_text, reply_atts)
            full_text = strip_urls_for_message(full_text)
            att_json = json.dumps(reply_atts, ensure_ascii=False) if reply_atts else ""

            now2 = time.time()
            async with get_db() as db2:
                await repository.insert_private_assistant_message(
                    db2,
                    msg_id=ai_msg_id,
                    conv_id=conv_id,
                    content=full_text,
                    created_at=now2,
                    attachments_json=att_json,
                    reasoning_content=usage_meta.get("reasoning_content", "").strip(),
                    model_key=model_key,
                )
                await repository.touch_conversation(db2, conv_id, now2)
                await db2.commit()

            ai_msg = {
                "id": ai_msg_id,
                "conv_id": conv_id,
                "role": "assistant",
                "content": full_text,
                "created_at": now2,
                "attachments": reply_atts,
                "reasoning_content": usage_meta.get("reasoning_content", "").strip(),
                "model_key": model_key,
            }
            await manager.broadcast({"type": "msg_created", "data": ai_msg})
            await chat_context.export_conversation(conv_id)

            debug_data = {
                "type": "debug",
                "model": model_key,
                "model_key": model_key,
                "random_pool": aion_from_pool,
                "msg_id": ai_msg_id,
                "usage": {k: v for k, v in usage_meta.items() if not k.startswith("_")} or None,
                "has_error": has_error,
                "error_text": error_text if has_error else None,
            }
            await emit_chat_debug(_q, debug_data, manager)
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            if active_generations.get(conv_id) is cancel_event:
                active_generations.pop(conv_id, None)
            if stamp_tts:
                try:
                    await stamp_tts.flush()
                except Exception:
                    pass
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q
