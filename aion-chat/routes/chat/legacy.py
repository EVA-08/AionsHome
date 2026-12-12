"""
聊天核心路由：亲密关系、订单、已读回应（生成状态/中止、编辑重发、regenerate 已迁至 send）
"""

import json, time, asyncio
from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from config import default_model_key, load_worldbook, resolve_model_transport_mode
from services.chat_attachments import (
    dedupe_attachments as _dedupe_attachments,
    extract_reply_image_attachments as _extract_reply_image_attachments,
    process_voice_attachments_in_history as _process_voice_attachments_in_history,
    with_link_previews as _with_link_previews,
)
from capabilities import is_capability_enabled, process_pat_commands
from message_reactions import (
    AUTONOMOUS_NO_REPLY_CAPABILITY_KEY,
    EMOJI_REACTION_CAPABILITY_KEY,
    build_user_read_stamp_notice,
    intercept_reaction_stream,
)
from database import get_db
from services import chat_context
from services.chat_context import _visible_ai_text
from ws import manager
from system_logs import emit_chat_debug

from repositories.chat_repository import insert_private_assistant_message as _insert_private_assistant_message
from services.chat_stream import (
    _consume_chat_realtime_stream,
    _do_image_gen,
    _finalize_private_reactions,
    _insert_private_ability_block,
    _is_ai_error_text,
    _save_stopped_chat_reply,
    active_generations,
)
from reply_timing import model_started
from generation_control import (GenerationQueue, spawn_generation_task, stream_generation_queue)
from cancelled_reply import save_cancelled_replies
from active_window_state import record_aion_private_active
from ai_providers import stream_ai, CLI_STATUS_PREFIX
from chat_web_cards import chat_stream as kitchen_stream, finish_reply as finish_kitchen_reply
from camera import cam
from routes.files import export_conversation
from widget_control import process_widget_control_commands
from stream_safety import StreamActivity
from tts import TTSStreamer
from chat_ambience import process_ambience_commands
from intimacy_skill import (
    get_card_preview as get_intimacy_preview,
    get_state as get_intimacy_state,
    set_enabled as set_intimacy_enabled,
    start_session as start_intimacy_session,
)
from context_builder import (
    fetch_merged_timeline, render_merged_timeline, with_family_dynamics, build_health_summary,
    BAND_VIBRATE_CMD_PATTERN,
)
from luckin import (
    LuckinOrderError,
    query_luckin_order_detail,
)
from link_preview import strip_urls_for_message

from .commands import (
    hug_pillow_sys_msg as _hug_pillow_sys_msg,
    process_home_commands as _process_home_commands,
)

ACTIVITY_CHECK_PATTERN = chat_context.ACTIVITY_CHECK_PATTERN

# 允许进入上下文的 system 消息关键词（点歌、查看监控、查看动态）
_SYSTEM_MSG_CONTEXT_KEYWORDS = ('查看了监控', '搜索了', '点歌', '点了一首', '推荐了', '查看了动态', '视频通话', '本条为微信消息')


router = APIRouter()

POI_SEARCH_PATTERN = chat_context.POI_SEARCH_PATTERN


def _extract_mi_band_commands(text: str) -> tuple[str, list[str]]:
    """Extract supported vibration commands before the visible reply is cleaned."""
    commands = [value.lower() for value in BAND_VIBRATE_CMD_PATTERN.findall(text or "")]
    return BAND_VIBRATE_CMD_PATTERN.sub("", text or "").strip(), commands


def _done_streaming_response() -> StreamingResponse:
    async def generate():
        if False:
            yield ""

    return StreamingResponse(generate(), media_type="text/event-stream")


# ── Pydantic 模型 ─────────────────────────────────

class IntimacyToggle(BaseModel):
    enabled: bool

@router.get("/api/conversations/{conv_id}/intimacy")
async def get_private_intimacy(conv_id: str):
    return get_intimacy_state("private", conv_id)


@router.get("/api/conversations/{conv_id}/intimacy/preview")
async def get_private_intimacy_preview(conv_id: str):
    return get_intimacy_preview("private", conv_id)


@router.put("/api/conversations/{conv_id}/intimacy")
async def update_private_intimacy(conv_id: str, body: IntimacyToggle):
    return set_intimacy_enabled("private", conv_id, body.enabled)


@router.post("/api/conversations/{conv_id}/intimacy/start")
async def start_private_intimacy(conv_id: str):
    try:
        return start_intimacy_session("private", conv_id, "private")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))




@router.get("/api/luckin/order/{order_id}")
async def get_luckin_order_detail(order_id: str):
    try:
        return await query_luckin_order_detail(order_id)
    except LuckinOrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))




async def _save_cancelled_reply(scope):
    return await save_cancelled_replies(scope, _visible_ai_text)


async def stream_read_stamp_reply(*, target, conv_model, body, state) -> StreamingResponse:
    """Stream the AI acknowledgement for a user read stamp (moved from the endpoint)."""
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
            full_text, kitchen_atts = await finish_kitchen_reply(full_text, actor="aion", state=kitchen_state)
            full_text = await process_widget_control_commands(full_text, "aion")
            full_text = _visible_ai_text(full_text)
            full_text, image_atts = _extract_reply_image_attachments(full_text)
            reply_atts = _dedupe_attachments(image_atts + kitchen_atts)
            reply_atts = await _with_link_previews(full_text, reply_atts)
            full_text = strip_urls_for_message(full_text)
            att_json = json.dumps(reply_atts, ensure_ascii=False) if reply_atts else ""

            now2 = time.time()
            async with get_db() as db2:
                await _insert_private_assistant_message(
                    db2,
                    msg_id=ai_msg_id,
                    conv_id=conv_id,
                    content=full_text,
                    created_at=now2,
                    attachments_json=att_json,
                    reasoning_content=usage_meta.get("reasoning_content", "").strip(),
                    model_key=model_key,
                )
                await db2.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now2, conv_id))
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
            await export_conversation(conv_id)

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

    return StreamingResponse(
        stream_generation_queue(_q),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

