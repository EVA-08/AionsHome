"""Aion/Connor reply generation for chatroom turns.

Moved verbatim from ``routes.chatroom.legacy`` (ticket #87).  No FastAPI
imports; the orchestration in ``services.chatroom_ai_turns`` owns queues and
the route layer owns the SSE response.
"""

from __future__ import annotations

import asyncio
import random
import time

from ai_providers import CLI_STATUS_PREFIX, stream_ai
from capabilities import is_capability_enabled
from chat_web_cards import chat_stream as kitchen_stream, finish_reply as finish_kitchen_reply
from chatroom import (
    build_aion_group_context,
    build_connor_1v1_context,
    build_connor_group_context,
    get_chatroom_names,
    load_chatroom_config,
)
from config import resolve_model_transport_mode
from context_builder import (
    PRIVATE_WHISPER_CMD_PATTERN,
    append_message_meta,
    collect_user_reference_images,
)
from generation_control import spawn_generation_task
from intimacy_skill import generation_guard as intimacy_generation_guard
from memory import instant_digest
from message_reactions import (
    AUTONOMOUS_NO_REPLY_CAPABILITY_KEY,
    EMOJI_REACTION_CAPABILITY_KEY,
    broadcast_reaction_update,
    intercept_reaction_stream,
    latest_user_msg_id,
    upsert_message_reaction,
)
from peer_dm_wake import WakePeerReply
from reply_timing import model_started
from services.chatroom_connor import (
    _private_whisper_attachments,
    _rewrite_connor_paths,
)
from services.chatroom_messages import (
    load_room_and_messages as _load_room_and_messages,
    save_message as _save_msg,
)
from services.chatroom_turn_commands import (
    _deliver_group_peer_reply,
    _luckin_attachments_from_triggered,
    _music_attachments_from_triggered,
    _name_for_identity,
    _process_chatroom_commands,
    _toy_attachments_from_triggered,
)
from services.chatroom_turn_followups import _fire_chatroom_followups
from services.chatroom_turn_stream import (
    _chatroom_reply_guard,
    _consume_chatroom_realtime_stream,
    _finalize_chatroom_reactions,
    _process_voice_attachments,
    _save_chatroom_reply_failure,
    _visible_chatroom_text,
)
from services.chatroom_uploads import extract_and_save_images as _extract_and_save_images
from services.connor import _resolve_connor_model, _stream_connor_model
from system_logs import emit_chat_debug
from tts import TTSStreamer
from ws import manager

def _chatroom_debug_payload(
    *,
    room_id: str,
    model_key: str,
    msg_id: str,
    digest_result: dict | None,
    usage_meta: dict | None = None,
    has_error: bool = False,
    error_text: str | None = None,
    random_pool: bool = False,
) -> dict:
    digest = digest_result or {}
    keywords = digest.get("keywords") or []
    if isinstance(keywords, str):
        keywords_text = keywords
    else:
        keywords_text = "、".join(str(k) for k in keywords if k)

    return {
        "type": "debug",
        "room_id": room_id,
        "model": model_key,
        "model_key": model_key,
        "random_pool": bool(random_pool),
        "msg_id": msg_id,
        "recall_keywords": keywords_text,
        "recall_query": digest.get("recall_query", ""),
        "recall_topic": digest.get("topic", ""),
        "is_search_needed": digest.get("is_search_needed", False),
        "recalled_memories": digest.get("recalled_memories") or [],
        "debug_top6": digest.get("debug_top6") or [],
        "usage": {k:v for k,v in (usage_meta or {}).items() if not k.startswith("_")} or None,
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }


async def _emit_chatroom_debug(_q: asyncio.Queue, payload: dict):
    await emit_chat_debug(_q, payload, manager)


@_chatroom_reply_guard("connor")
async def _generate_connor_reply(room_id, room, msgs, _q, context_limit, *, connor_model_key="Codex", tts_enabled=False, tts_connor_voice="", whisper_mode=False, reading_context: str = "", stamp_context: str = "", random_pool=False, allow_no_reply_override: bool | None = None):
    """Connor 单聊回复（Codex CLI 流式调用）"""
    connor_label = _name_for_identity("connor")
    query_text = stamp_context or (msgs[-1]["content"] if msgs else "")
    target_user_msg_id = "" if stamp_context else latest_user_msg_id(msgs)
    allow_emoji = False if stamp_context else is_capability_enabled(EMOJI_REACTION_CAPABILITY_KEY)
    allow_no_reply = (
        is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
        if allow_no_reply_override is None
        else bool(allow_no_reply_override and is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY))
    )
    excluded_caps = set()
    if not allow_no_reply:
        excluded_caps.add(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
    if stamp_context:
        excluded_caps.add(EMOJI_REACTION_CAPABILITY_KEY)
    excluded_caps = excluded_caps or None

    await _q.put({"type": "preparing", "sender": "connor"})
    connor_messages, digest_out = await build_connor_1v1_context(
        room_id, msgs,
        context_limit=context_limit,
        query_text=query_text,
        include_kitchen=True,
        include_web_cards=True,
        whisper_mode=whisper_mode,
        excluded_capabilities=excluded_caps,
    )
    user_ref_images = collect_user_reference_images(connor_messages)
    if reading_context:
        connor_messages.append({"role": "user", "content": append_message_meta(reading_context, time.time(), "读书摘录")})
    if stamp_context:
        connor_messages.append({"role": "user", "content": append_message_meta(stamp_context, time.time(), "已阅通知")})
    _process_voice_attachments(connor_messages)

    connor_msg_id = f"cm_{int(time.time() * 1000)}_c"
    await _q.put({"type": "connor_start", "id": connor_msg_id})
    kitchen_state = {}

    full_text = ""
    has_reply = False
    has_error = False
    error_text = None
    tts_from_model = True
    resolved_connor_key = _resolve_connor_model(connor_model_key)
    usage_meta: dict = {"_room_log":{"room_id":room_id,"msg_id":connor_msg_id,"actor":"connor","model_key":resolved_connor_key,"random_pool":bool(random_pool)}}
    transport_mode = resolve_model_transport_mode(resolved_connor_key)
    live_tts = None
    if transport_mode == "safe_live" and tts_enabled and tts_connor_voice:
        live_tts = TTSStreamer(
            connor_msg_id,
            tts_connor_voice,
            manager,
            sse_queue=_q,
            low_latency_first_chunk=True,
        )

    emitted_emoji: list[str] = []

    async def _on_stream_emoji(emoji_val: str):
        if not target_user_msg_id:
            return
        emitted_emoji[:] = [emoji_val]
        state = await upsert_message_reaction("chatroom", target_user_msg_id, "connor", emoji_val)
        await broadcast_reaction_update("chatroom", room_id, target_user_msg_id, state, queue=_q)

    async def content_stream():
        nonlocal has_reply
        async def _raw_stream():
            nonlocal has_reply
            usage_meta.pop("provider_error", None)
            _mark_first_text = model_started()
            async for chunk in kitchen_stream(connor_messages,
                    lambda prompts: _stream_connor_model(prompts, connor_model_key, usage_meta),
                    actor='connor', scope='chatroom', parent_id=room_id, query=query_text, queue=_q, state=kitchen_state, model_key=connor_model_key):
                if usage_meta.get("provider_error"):
                    raise RuntimeError(usage_meta["provider_error"])
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _q.put({"type": "connor_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                    yield StreamActivity()
                    continue
                has_reply = True
                _mark_first_text(chunk)
                yield chunk

        async for out_chunk in intercept_reaction_stream(
            _raw_stream(),
            allow_emoji=allow_emoji,
            allow_no_reply=allow_no_reply,
            on_emoji=_on_stream_emoji,
        ):
            yield out_chunk

    transport_outcome = await _consume_chatroom_realtime_stream(
        content_stream,
        _q,
        chunk_type="connor_chunk",
        model_key=_resolve_connor_model(connor_model_key),
        tts_streamer=live_tts,
        transport_mode=transport_mode,
    )
    if transport_outcome.manual_retry_required or transport_outcome.result.stop_reason:
        await _save_chatroom_reply_failure(
            room_id,
            "connor",
            _q,
            transport_outcome.result.diagnostic_error or transport_outcome.result.stop_reason,
            partial_text=transport_outcome.result.committed_text,
            msg_id=connor_msg_id,
        )
        return
    stream_result = transport_outcome.result
    full_text = stream_result.committed_text
    safety_notice = stream_result.notice
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    tts_from_model = bool(full_text)

    resolved_text = await _finalize_chatroom_reactions(
        full_text,
        room_id=room_id,
        actor="connor",
        target_user_msg_id=target_user_msg_id,
        allow_emoji=allow_emoji,
        allow_no_reply=allow_no_reply,
        queue=_q,
        live_tts=live_tts,
        emitted_emoji=emitted_emoji,
    )
    if resolved_text is None:
        return
    full_text = resolved_text.strip()
    if not full_text:
        await _save_chatroom_reply_failure(room_id, "connor", _q, error_text or "empty_response", msg_id=connor_msg_id)
        return

    # 工具指令处理（从文本中剥离并执行，与群聊保持一致）
    try:
        clean_text, triggered = await _process_chatroom_commands(
            full_text,
            room_id,
            "connor",
            connor_msg_id,
            _q,
            user_text=query_text,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[CHATROOM] _process_chatroom_commands 异常: {e}")
        clean_text = _visible_chatroom_text(full_text)
        triggered = {}

    clean_text, kitchen_atts = await finish_kitchen_reply(clean_text, actor='connor', state=kitchen_state)

    if triggered.get("memory_search") and not clean_text:
        await _q.put({"type": "connor_done", "message": None})
        _fire_chatroom_followups(
            triggered, room_id, "connor", connor_model_key, connor_msg_id,
            user_references=user_ref_images,
        )
        return

    # 合成与消息落库并行；正式排版不等待语音供应商。
    tts_flush_task = None
    if tts_enabled and tts_connor_voice and clean_text and tts_from_model:
        if live_tts is None:
            live_tts = TTSStreamer(
                connor_msg_id,
                tts_connor_voice,
                manager,
                sse_queue=_q,
            )
        if transport_outcome.used_fallback or transport_mode != "safe_live":
            live_tts.feed(clean_text)
        tts_flush_task = spawn_generation_task(live_tts.flush())

    if safety_notice:
        clean_text = f"{clean_text}\n\n[{safety_notice}]".strip()
    reply = _rewrite_connor_paths(clean_text)
    saved_imgs = await _extract_and_save_images(reply)
    msg = await _save_msg(
        room_id, "connor", reply, connor_msg_id,
        attachments=saved_imgs + _music_attachments_from_triggered(triggered) + _luckin_attachments_from_triggered(triggered) + kitchen_atts,
        auto_tts=not safety_notice and tts_from_model and not (tts_enabled and tts_connor_voice and clean_text),
        reasoning_content=usage_meta.get("reasoning_content", "").strip(),
        model_key=resolved_connor_key,
    )
    await _q.put({"type": "connor_done", "message": msg})
    # 保持 SSE 开放到音频发完，也保留群聊语音的先后顺序。
    if tts_flush_task:
        await tts_flush_task
    await _emit_chatroom_debug(_q, _chatroom_debug_payload(
        room_id=room_id,
        model_key=resolved_connor_key,
        msg_id=connor_msg_id,
        digest_result=digest_out,
        usage_meta=usage_meta,
        has_error=has_error,
        error_text=error_text,
        random_pool=random_pool,
    ))

    # 触发后续动作
    _fire_chatroom_followups(triggered, room_id, "connor", connor_model_key, connor_msg_id, user_references=user_ref_images)


@intimacy_generation_guard("room", "group")
async def _generate_group_replies(room_id, room, msgs, model_key, connor_model_key, _q, context_limit, *, tts_enabled=False, tts_aion_voice="", tts_connor_voice="", whisper_mode=False, aion_reading_context: str = "", connor_reading_context: str = "", aion_from_pool=False, connor_from_pool=False):
    """群聊回复：顺序执行，第二个 AI 能看到第一个的回复和工具执行结果"""
    query_text = msgs[-1]["content"] if msgs else ""

    reply_order = load_chatroom_config().get("reply_order", "random")
    digest = {
        "is_search_needed": False,
        "keywords": [],
        "require_detail": False,
        "status": "",
        "topic": "",
        "first_responder": "random",
    }

    user_name, ai_name, connor_name = get_chatroom_names()
    recent_for_digest = []
    for msg in msgs[-6:]:
        sender = str(msg.get("sender") or "").strip().lower()
        if sender not in ("user", "aion", "connor"):
            continue
        recent_for_digest.append({
            "role": "assistant" if sender in ("aion", "connor") else "user",
            "sender": sender,
            "content": str(msg.get("content") or "")[:200],
        })
    try:
        digest = await instant_digest(
            recent_for_digest,
            group_participants={
                "user": user_name,
                "aion": ai_name,
                "connor": connor_name,
            },
        )
    except Exception:
        pass

    first_responder = digest.get("first_responder", "random")
    if reply_order == "aion":
        first_responder = "aion"
    elif reply_order == "connor":
        first_responder = "connor"
    if first_responder not in ("aion", "connor"):
        first_responder = random.choice(["aion", "connor"])

    if first_responder == "aion":
        digest = await _reply_aion(
            room_id, msgs, context_limit, query_text, model_key, _q,
            tts_enabled=tts_enabled, tts_voice=tts_aion_voice,
            digest_result=digest, whisper_mode=whisper_mode,
            random_pool=aion_from_pool,
            **({"reading_context": aion_reading_context} if aion_reading_context else {}),
        )
        _, updated_msgs = await _load_room_and_messages(room_id)
        await _reply_connor(room_id, updated_msgs, context_limit, query_text, _q,
                            connor_model_key=connor_model_key, tts_enabled=tts_enabled, tts_voice=tts_connor_voice, digest_result=digest, whisper_mode=whisper_mode,
                            random_pool=connor_from_pool,
                            **({"reading_context": connor_reading_context} if connor_reading_context else {}))
    else:
        digest = await _reply_connor(
            room_id, msgs, context_limit, query_text, _q,
            connor_model_key=connor_model_key, tts_enabled=tts_enabled,
            tts_voice=tts_connor_voice, digest_result=digest,
            whisper_mode=whisper_mode,
            random_pool=connor_from_pool,
            **({"reading_context": connor_reading_context} if connor_reading_context else {}),
        )
        _, updated_msgs = await _load_room_and_messages(room_id)
        await _reply_aion(room_id, updated_msgs, context_limit, query_text, model_key, _q,
                          tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest, whisper_mode=whisper_mode,
                          random_pool=aion_from_pool,
                          **({"reading_context": aion_reading_context} if aion_reading_context else {}))


@_chatroom_reply_guard("aion")
async def _reply_aion(room_id, msgs, context_limit, query_text, model_key, _q, *, tts_enabled=False, tts_voice="", digest_result=None, whisper_mode=False, ambient_context: str = "", reading_context: str = "", stamp_context: str = "", random_pool: bool = False, allow_no_reply_override: bool | None = None):
    ai_label = _name_for_identity("aion")
    target_user_msg_id = "" if stamp_context else latest_user_msg_id(msgs)
    allow_emoji = False if stamp_context else is_capability_enabled(EMOJI_REACTION_CAPABILITY_KEY)
    allow_no_reply = (
        is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
        if allow_no_reply_override is None
        else bool(allow_no_reply_override and is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY))
    )
    excluded_caps = set()
    if not allow_no_reply:
        excluded_caps.add(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
    if stamp_context:
        excluded_caps.add(EMOJI_REACTION_CAPABILITY_KEY)
    excluded_caps = excluded_caps or None
    await _q.put({"type": "preparing", "sender": "aion"})
    aion_history, digest_out = await build_aion_group_context(
        room_id, msgs, context_limit, query_text,
        include_image_attachments=not bool(ambient_context),
        include_kitchen=True,
        include_web_cards=True,
        digest_result=digest_result,
        whisper_mode=whisper_mode,
        excluded_capabilities=excluded_caps,
    )
    user_ref_images = collect_user_reference_images(aion_history)
    if ambient_context:
        aion_history.append({"role": "user", "content": append_message_meta(ambient_context, time.time(), "环境语音")})
    if reading_context:
        aion_history.append({"role": "user", "content": append_message_meta(reading_context, time.time(), "读书摘录")})
    if stamp_context:
        aion_history.append({"role": "user", "content": append_message_meta(stamp_context, time.time(), "已阅通知")})
    _process_voice_attachments(aion_history)
    aion_msg_id = f"cm_{int(time.time() * 1000)}_a"
    await _q.put({"type": "aion_start", "id": aion_msg_id})
    kitchen_state = {}
    peer_reply = WakePeerReply()

    full_text = ""
    has_error = False
    error_text = None
    tts_from_model = True
    usage_meta: dict = {"_room_log":{"room_id":room_id,"msg_id":aion_msg_id,"actor":"aion","model_key":model_key,"random_pool":bool(random_pool)}}
    transport_mode = resolve_model_transport_mode(model_key)
    live_tts = None
    if transport_mode == "safe_live" and tts_enabled and tts_voice:
        live_tts = TTSStreamer(
            aion_msg_id,
            tts_voice,
            manager,
            sse_queue=_q,
            low_latency_first_chunk=True,
        )

    emitted_emoji: list[str] = []

    async def _on_stream_emoji(emoji_val: str):
        if not target_user_msg_id:
            return
        emitted_emoji[:] = [emoji_val]
        state = await upsert_message_reaction("chatroom", target_user_msg_id, "aion", emoji_val)
        await broadcast_reaction_update("chatroom", room_id, target_user_msg_id, state, queue=_q)

    async def content_stream():
        async def _raw_stream():
            usage_meta.pop("provider_error", None)
            _mark_first_text = model_started()
            async for chunk in kitchen_stream(aion_history,
                    lambda prompts: peer_reply.public_stream(stream_ai(prompts, model_key, usage_meta)),
                    actor='aion', scope='chatroom', parent_id=room_id, query=query_text, queue=_q, state=kitchen_state, model_key=model_key):
                if usage_meta.get("provider_error"):
                    raise RuntimeError(usage_meta["provider_error"])
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _q.put({"type": "aion_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                    yield StreamActivity()
                    continue
                _mark_first_text(chunk)
                yield chunk

        async for out_chunk in intercept_reaction_stream(
            _raw_stream(),
            allow_emoji=allow_emoji,
            allow_no_reply=allow_no_reply,
            on_emoji=_on_stream_emoji,
        ):
            yield out_chunk

    transport_outcome = await _consume_chatroom_realtime_stream(
        content_stream,
        _q,
        chunk_type="aion_chunk",
        model_key=model_key,
        tts_streamer=live_tts,
        transport_mode=transport_mode,
        read_private_whispers=True,
    )
    if transport_outcome.manual_retry_required or transport_outcome.result.stop_reason:
        await _save_chatroom_reply_failure(
            room_id,
            "aion",
            _q,
            transport_outcome.result.diagnostic_error or transport_outcome.result.stop_reason,
            partial_text=transport_outcome.result.committed_text,
            msg_id=aion_msg_id,
        )
        return digest_out
    stream_result = transport_outcome.result
    if peer_reply.has_private:
        await _deliver_group_peer_reply(peer_reply, room_id, "aion", aion_msg_id, stream_result, usage_meta)
        if not stream_result.committed_text.strip():
            await _q.put({"type": "aion_done", "message": None, "silent": True})
            return digest_out
    full_text = stream_result.committed_text
    safety_notice = stream_result.notice
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    tts_from_model = bool(full_text)

    resolved_text = await _finalize_chatroom_reactions(
        full_text,
        room_id=room_id,
        actor="aion",
        target_user_msg_id=target_user_msg_id,
        allow_emoji=allow_emoji,
        allow_no_reply=allow_no_reply,
        queue=_q,
        live_tts=live_tts,
        emitted_emoji=emitted_emoji,
    )
    if resolved_text is None:
        return digest_out
    full_text = resolved_text
    if not full_text.strip():
        await _save_chatroom_reply_failure(room_id, "aion", _q, error_text or "empty_response", msg_id=aion_msg_id)
        return digest_out

    # 工具指令处理（从文本中剥离并执行）
    try:
        clean_text, triggered = await _process_chatroom_commands(
            full_text,
            room_id,
            "aion",
            aion_msg_id,
            _q,
            user_text=query_text,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[CHATROOM] _process_chatroom_commands 异常: {e}")
        clean_text = _visible_chatroom_text(full_text)
        triggered = {}

    clean_text, kitchen_atts = await finish_kitchen_reply(clean_text, actor='aion', state=kitchen_state)

    if triggered.get("memory_search") and not clean_text:
        await _q.put({"type": "aion_done", "message": None})
        _fire_chatroom_followups(triggered, room_id, "aion", model_key, aion_msg_id, user_references=user_ref_images)
        return digest_out

    # 合成与消息落库并行；正式排版不等待语音供应商。
    tts_text = (_visible_chatroom_text(PRIVATE_WHISPER_CMD_PATTERN.sub(r"\1", full_text))
                if PRIVATE_WHISPER_CMD_PATTERN.search(full_text) else clean_text)
    tts_flush_task = None
    if tts_enabled and tts_voice and tts_text and tts_from_model:
        if live_tts is None:
            live_tts = TTSStreamer(aion_msg_id, tts_voice, manager, sse_queue=_q)
        if transport_outcome.used_fallback or transport_mode != "safe_live":
            live_tts.feed(tts_text)
        tts_flush_task = spawn_generation_task(live_tts.flush())

    if safety_notice:
        clean_text = f"{clean_text}\n\n[{safety_notice}]".strip()
    # 保存干净文本
    saved_imgs = await _extract_and_save_images(clean_text)
    aion_msg = await _save_msg(
        room_id, "aion", clean_text, aion_msg_id,
        attachments=saved_imgs + _music_attachments_from_triggered(triggered) + _luckin_attachments_from_triggered(triggered) + _toy_attachments_from_triggered(triggered) + _private_whisper_attachments(triggered) + kitchen_atts,
        auto_tts=not PRIVATE_WHISPER_CMD_PATTERN.search(full_text) and not safety_notice and tts_from_model and not (tts_enabled and tts_voice and clean_text),
        reasoning_content=usage_meta.get("reasoning_content", "").strip(),
        model_key=model_key,
    )
    await _q.put({"type": "aion_done", "message": aion_msg})
    # 保持 SSE 开放到音频发完，也保留群聊语音的先后顺序。
    if tts_flush_task:
        await tts_flush_task
    await _emit_chatroom_debug(_q, _chatroom_debug_payload(
        room_id=room_id,
        model_key=model_key,
        msg_id=aion_msg_id,
        digest_result=digest_out,
        usage_meta=usage_meta,
        has_error=has_error,
        error_text=error_text,
        random_pool=random_pool,
    ))

    # 触发后续动作（异步，不阻塞后续 AI 回复）
    _fire_chatroom_followups(triggered, room_id, "aion", model_key, aion_msg_id, user_references=user_ref_images)

    return digest_out


@_chatroom_reply_guard("connor")
async def _reply_connor(room_id, msgs, context_limit, query_text, _q, *, connor_model_key="Codex", tts_enabled=False, tts_voice="", digest_result=None, whisper_mode=False, ambient_context: str = "", reading_context: str = "", stamp_context: str = "", random_pool: bool = False, allow_no_reply_override: bool | None = None):
    connor_label = _name_for_identity("connor")
    target_user_msg_id = "" if stamp_context else latest_user_msg_id(msgs)
    allow_emoji = False if stamp_context else is_capability_enabled(EMOJI_REACTION_CAPABILITY_KEY)
    allow_no_reply = (
        is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
        if allow_no_reply_override is None
        else bool(allow_no_reply_override and is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY))
    )
    excluded_caps = set()
    if not allow_no_reply:
        excluded_caps.add(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
    if stamp_context:
        excluded_caps.add(EMOJI_REACTION_CAPABILITY_KEY)
    excluded_caps = excluded_caps or None
    await _q.put({"type": "preparing", "sender": "connor"})
    connor_history, digest_out = await build_connor_group_context(
        room_id, msgs, context_limit, query_text,
        include_image_attachments=not bool(ambient_context),
        include_kitchen=True,
        include_web_cards=True,
        digest_result=digest_result,
        whisper_mode=whisper_mode,
        excluded_capabilities=excluded_caps,
    )
    user_ref_images = collect_user_reference_images(connor_history)
    if ambient_context:
        connor_history.append({"role": "user", "content": append_message_meta(ambient_context, time.time(), "环境语音")})
    if reading_context:
        connor_history.append({"role": "user", "content": append_message_meta(reading_context, time.time(), "读书摘录")})
    if stamp_context:
        connor_history.append({"role": "user", "content": append_message_meta(stamp_context, time.time(), "已阅通知")})
    _process_voice_attachments(connor_history)
    connor_msg_id = f"cm_{int(time.time() * 1000)}_c"
    await _q.put({"type": "connor_start", "id": connor_msg_id})
    kitchen_state = {}
    peer_reply = WakePeerReply()

    full_text = ""
    has_error = False
    error_text = None
    tts_from_model = True
    resolved_connor_key = _resolve_connor_model(connor_model_key)
    usage_meta: dict = {"_room_log":{"room_id":room_id,"msg_id":connor_msg_id,"actor":"connor","model_key":resolved_connor_key,"random_pool":bool(random_pool)}}
    transport_mode = resolve_model_transport_mode(resolved_connor_key)
    live_tts = None
    if transport_mode == "safe_live" and tts_enabled and tts_voice:
        live_tts = TTSStreamer(
            connor_msg_id,
            tts_voice,
            manager,
            sse_queue=_q,
            low_latency_first_chunk=True,
        )

    emitted_emoji: list[str] = []

    async def _on_stream_emoji(emoji_val: str):
        if not target_user_msg_id:
            return
        emitted_emoji[:] = [emoji_val]
        state = await upsert_message_reaction("chatroom", target_user_msg_id, "connor", emoji_val)
        await broadcast_reaction_update("chatroom", room_id, target_user_msg_id, state, queue=_q)

    async def content_stream():
        async def _raw_stream():
            usage_meta.pop("provider_error", None)
            _mark_first_text = model_started()
            async for chunk in kitchen_stream(connor_history,
                    lambda prompts: peer_reply.public_stream(_stream_connor_model(prompts, connor_model_key, usage_meta)),
                    actor='connor', scope='chatroom', parent_id=room_id, query=query_text, queue=_q, state=kitchen_state, model_key=connor_model_key):
                if usage_meta.get("provider_error"):
                    raise RuntimeError(usage_meta["provider_error"])
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _q.put({"type": "connor_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                    yield StreamActivity()
                    continue
                _mark_first_text(chunk)
                yield chunk

        async for out_chunk in intercept_reaction_stream(
            _raw_stream(),
            allow_emoji=allow_emoji,
            allow_no_reply=allow_no_reply,
            on_emoji=_on_stream_emoji,
        ):
            yield out_chunk

    transport_outcome = await _consume_chatroom_realtime_stream(
        content_stream,
        _q,
        chunk_type="connor_chunk",
        model_key=_resolve_connor_model(connor_model_key),
        tts_streamer=live_tts,
        transport_mode=transport_mode,
        read_private_whispers=True,
    )
    if transport_outcome.manual_retry_required or transport_outcome.result.stop_reason:
        await _save_chatroom_reply_failure(
            room_id,
            "connor",
            _q,
            transport_outcome.result.diagnostic_error or transport_outcome.result.stop_reason,
            partial_text=transport_outcome.result.committed_text,
            msg_id=connor_msg_id,
        )
        return digest_out
    stream_result = transport_outcome.result
    if peer_reply.has_private:
        await _deliver_group_peer_reply(peer_reply, room_id, "connor", connor_msg_id, stream_result, usage_meta)
        if not stream_result.committed_text.strip():
            await _q.put({"type": "connor_done", "message": None, "silent": True})
            return digest_out
    full_text = stream_result.committed_text
    safety_notice = stream_result.notice
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    tts_from_model = bool(full_text)

    resolved_text = await _finalize_chatroom_reactions(
        full_text,
        room_id=room_id,
        actor="connor",
        target_user_msg_id=target_user_msg_id,
        allow_emoji=allow_emoji,
        allow_no_reply=allow_no_reply,
        queue=_q,
        live_tts=live_tts,
        emitted_emoji=emitted_emoji,
    )
    if resolved_text is None:
        return digest_out
    full_text = resolved_text.strip()
    if not full_text:
        await _save_chatroom_reply_failure(room_id, "connor", _q, error_text or "empty_response", msg_id=connor_msg_id)
        return digest_out

    # 工具指令处理
    try:
        clean_text, triggered = await _process_chatroom_commands(
            full_text,
            room_id,
            "connor",
            connor_msg_id,
            _q,
            user_text=query_text,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[CHATROOM] _process_chatroom_commands 异常: {e}")
        clean_text = _visible_chatroom_text(full_text)
        triggered = {}

    clean_text, kitchen_atts = await finish_kitchen_reply(clean_text, actor='connor', state=kitchen_state)

    if triggered.get("memory_search") and not clean_text:
        await _q.put({"type": "connor_done", "message": None})
        _fire_chatroom_followups(
            triggered, room_id, "connor", connor_model_key, connor_msg_id,
            user_references=user_ref_images,
        )
        return digest_out

    # 合成与消息落库并行；正式排版不等待语音供应商。
    tts_text = (_visible_chatroom_text(PRIVATE_WHISPER_CMD_PATTERN.sub(r"\1", full_text))
                if PRIVATE_WHISPER_CMD_PATTERN.search(full_text) else clean_text)
    tts_flush_task = None
    if tts_enabled and tts_voice and tts_text and tts_from_model:
        if live_tts is None:
            live_tts = TTSStreamer(
                connor_msg_id,
                tts_voice,
                manager,
                sse_queue=_q,
            )
        if transport_outcome.used_fallback or transport_mode != "safe_live":
            live_tts.feed(tts_text)
        tts_flush_task = spawn_generation_task(live_tts.flush())

    if safety_notice:
        clean_text = f"{clean_text}\n\n[{safety_notice}]".strip()
    clean_text = _rewrite_connor_paths(clean_text)
    saved_imgs = await _extract_and_save_images(clean_text)
    connor_msg = await _save_msg(
        room_id, "connor", clean_text, connor_msg_id,
        attachments=saved_imgs + _music_attachments_from_triggered(triggered) + _luckin_attachments_from_triggered(triggered) + _toy_attachments_from_triggered(triggered) + _private_whisper_attachments(triggered) + kitchen_atts,
        auto_tts=not PRIVATE_WHISPER_CMD_PATTERN.search(full_text) and not safety_notice and tts_from_model and not (tts_enabled and tts_voice and clean_text),
        reasoning_content=usage_meta.get("reasoning_content", "").strip(),
        model_key=resolved_connor_key,
    )
    await _q.put({"type": "connor_done", "message": connor_msg})
    # 保持 SSE 开放到音频发完，也保留群聊语音的先后顺序。
    if tts_flush_task:
        await tts_flush_task
    await _emit_chatroom_debug(_q, _chatroom_debug_payload(
        room_id=room_id,
        model_key=resolved_connor_key,
        msg_id=connor_msg_id,
        digest_result=digest_out,
        usage_meta=usage_meta,
        has_error=has_error,
        error_text=error_text,
        random_pool=random_pool,
    ))

    # 触发后续动作
    _fire_chatroom_followups(triggered, room_id, "connor", connor_model_key, connor_msg_id, user_references=user_ref_images)

    return digest_out
