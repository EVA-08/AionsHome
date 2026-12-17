"""Private-chat edit-resend orchestration.

The route layer validates the request and wraps the returned queue in an SSE
response.  This module updates the edited turn, removes the replies that
followed it, rebuilds the context and streams a fresh reply through the same
shared helpers used by the send path.  It imports no FastAPI types, and message
SQL goes through ``repositories.chat_repository``.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from active_window_state import record_aion_private_active
from chat_runtime import CLI_STATUS_PREFIX, stream_ai
from app_supervision_ai import (
    broadcast_app_supervision_command,
    queue_app_supervision_reply_command,
)
from band_commands import process_band_vibration, with_band_vibration_attachment
from capabilities import is_capability_enabled, process_pat_commands
from chat_ambience import process_ambience_commands
from chat_web_cards import chat_stream as kitchen_stream
from chat_web_cards import finish_reply as finish_kitchen_reply
from compositions import process_compositions
from desktop_presence import process_desktop_commands
from config import default_model_key, load_worldbook, resolve_model_transport_mode
from context_builder import (
    _build_recall_query,
    build_health_summary,
    collect_user_reference_images,
    fetch_merged_timeline,
    render_merged_timeline,
    with_family_dynamics,
)
from database import get_db
from game_invites import process_game_invites
from generation_control import GenerationQueue, spawn_generation_task
from link_preview import strip_urls_for_message
from luckin import handle_luckin_commands, luckin_payment_attachments
from memory import (
    _pack_embedding,
    build_surfacing_memories,
    fetch_source_details,
    format_recalled_memories_for_prompt,
    get_embedding,
    instant_digest,
    recall_memories,
)
from message_reactions import (
    AUTONOMOUS_NO_REPLY_CAPABILITY_KEY,
    EMOJI_REACTION_CAPABILITY_KEY,
    broadcast_reaction_update,
    clear_message_reactions_and_reads,
    intercept_reaction_stream,
    upsert_message_reaction,
)
from repositories import chat_repository as repository
from reply_timing import model_started
from rps import process_rps_commands
from schedule import process_schedule_commands
from services import chat_context
from stream_safety import StreamActivity
from services.chat_attachments import (
    decode_message_attachments,
    dedupe_attachments as _dedupe_attachments,
    extract_reply_image_attachments as _extract_reply_image_attachments,
    process_voice_attachments_in_history as _process_voice_attachments_in_history,
    with_link_previews as _with_link_previews,
)
from services.chat_commands import (
    desktop_presence_sys_msg,
    process_home_commands,
    process_lounge_visit_commands,
    process_pillow_commands,
    process_private_wechat_commands,
    process_wish_commands,
    publish_music_cards,
    publish_pet_command,
    publish_toy_command,
    publish_video_call,
    search_music_commands,
    strip_pet_commands,
    strip_toy_commands,
    strip_video_call_command,
)
from services.chat_context import TRANSFER_CMD_PATTERN, _visible_ai_text, export_conversation
from services.chat_stream import (
    DRAW_CMD_PATTERN,
    MEMORY_CMD_PATTERN,
    MOMENT_CMD_PATTERN,
    SELFIE_CMD_PATTERN,
    _consume_chat_realtime_stream,
    _do_image_gen,
    _do_song_gen,
    _extract_song_gen_prompt,
    _finalize_private_reactions,
    _insert_private_ability_block,
    _is_ai_error_text,
    _save_stopped_chat_reply,
    active_generations,
)
from song_gen import clean_song_visible_reply
from system_logs import emit_chat_debug
from toy_profiles import allow_legacy as allow_legacy_toy
from tts import TTSStreamer
from widget_control import process_widget_control_commands
from ws import manager


async def edit_resend_message(msg_id: str, body):
    """Update a user turn, delete later messages and stream a fresh reply."""
    if body.client_id:
        manager.set_last_sender(body.client_id)
    # Aion 侧：用户在 Aion 私聊发消息

    # 1. 查出原消息信息
    async with get_db() as db:
        orig = await repository.get_message(db, msg_id)
        if not orig:
            return {"error": "message not found"}
        conv_id = orig["conv_id"]
        msg_created_at = orig["created_at"]
        resent_at = time.time()

        # 2. 先按原发送时间删除后续消息
        later_msgs = await repository.list_message_ids_after(db, conv_id, msg_created_at)
        if later_msgs:
            await repository.delete_messages_after(db, conv_id, msg_created_at)
        # 3. 编辑确认等同重新发送，内容和发送时间一起更新
        await repository.set_message_content_and_created_at(
            db, msg_id, body.content, resent_at
        )
        await repository.touch_conversation(db, conv_id, resent_at)
        cleared_ids = [msg_id] + [lm["id"] for lm in later_msgs]
        await clear_message_reactions_and_reads(db, "private", cleared_ids)
        await db.commit()

    # 广播更新和删除事件
    await record_aion_private_active()
    updated_d = dict(orig)
    updated_d["content"] = body.content
    updated_d["created_at"] = resent_at
    updated_d["reactions"] = []
    updated_d["read_receipts"] = []
    updated_d["attachments"] = decode_message_attachments(updated_d.get("attachments"))
    await manager.broadcast({"type": "msg_updated", "data": updated_d})
    await broadcast_reaction_update("private", conv_id, msg_id, {"reactions": [], "read_receipts": []})
    for lm in later_msgs:
        await manager.broadcast({"type": "msg_deleted", "data": {"id": lm["id"], "conv_id": conv_id}})

    # 4. 重新构建上下文并调用 AI（复用 send_message 的逻辑）
    async with get_db() as db:
        conv = await repository.get_conversation_model(db, conv_id)
        model_key, aion_from_pool = chat_context._resolve_private_chat_model(conv["model"] if conv else default_model_key(), allow_random=True)

    # ── 合并私聊 + 群聊消息为统一时间线 ──
    merged = await fetch_merged_timeline("aion", body.context_limit, conv_id=conv_id)
    history = render_merged_timeline(await with_family_dynamics(merged), "aion")
    user_ref_images = collect_user_reference_images(history)

    # 图片保留最近一轮用户上下文 + 语音消息处理
    _process_voice_attachments_in_history(history)

    actual_recent = [m for m in history if m["role"] in ("user", "assistant")
                     and not m.get("_family_dynamic") and m.get("_timeline_source") != "peer_dm"][-3:]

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

    allow_emoji = is_capability_enabled(EMOJI_REACTION_CAPABILITY_KEY)
    allow_no_reply = is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)
    private_excluded_caps = (
        {AUTONOMOUS_NO_REPLY_CAPABILITY_KEY} if not allow_no_reply else None
    )

    inject_offset = await _insert_private_ability_block(
        history,
        cap_idx,
        inject_offset,
        user_name=user_name,
        ai_name=ai_name,
        model_key=model_key,
        whisper_mode=body.whisper_mode,
        conv_id=conv_id,
        excluded_capabilities=private_excluded_caps,
    )

    # RAG 记忆召回
    recall_keywords_str = ""
    recalled = []
    detail_text = ""
    topic = ""
    is_search_needed = False
    recall_query = ""
    debug_top6 = []
    debug_top6_data = []
    debug_recalled = []

    digest_result = await instant_digest(actual_recent)
    recall_keywords = digest_result.get("keywords", [])
    recall_keywords_str = "、".join(recall_keywords) if recall_keywords else ""
    topic = digest_result.get("topic", "")
    is_search_needed = digest_result.get("is_search_needed", False)

    recall_query = _build_recall_query(
        topic,
        recall_keywords,
        query_text=body.content,
        recent_messages=actual_recent,
        status=digest_result.get("status", ""),
    )

    async def _do_surfacing():
        return await build_surfacing_memories(topic, recall_keywords)
    async def _do_recall():
        if recall_query:
            return await recall_memories(recall_query, query_keywords=recall_keywords, min_results=3)
        return [], []

    (surfaced, surfaced_ids), (recalled, debug_top6) = await asyncio.gather(
        _do_surfacing(), _do_recall()
    )

    now_str = datetime.now().strftime("%Y年%m月%d日  %H:%M:%S")
    bg_block = f"系统当前的准确时间是 {now_str}"
    health_text = await build_health_summary()
    if health_text:
        bg_block += health_text
    if surfaced:
        unresolved_lines = [
            f"📌 {format_recalled_memories_for_prompt([m])[2:]}（还没做/还没去）"
            for m in surfaced
            if m.get("unresolved")
        ]
        normal_lines = [
            format_recalled_memories_for_prompt([m])
            for m in surfaced
            if not m.get("unresolved")
        ]
        mem_text = "\n".join(unresolved_lines + normal_lines)
        bg_block += f"\n\n[背景记忆]\n以下是你记得的近期事件和需要关注的事项，在对话中如果有关联可以自然提起：\n{mem_text}"
    history.insert(cap_idx + inject_offset, {"role": "user", "content": bg_block})
    history.insert(cap_idx + inject_offset + 1, {"role": "assistant", "content": "收到，我会在合适的时候自然提及。"})
    inject_offset += 2

    if recall_query:
        recalled = [r for r in recalled if r["id"] not in surfaced_ids][:5]
        if (is_search_needed or digest_result.get("require_detail")) and recalled:
            detail_text = await fetch_source_details(recalled, recall_keywords)

    debug_recalled = [{"content": m["content"], "type": m["type"], "score": m["score"],
                       "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                       "importance": m.get("importance")} for m in recalled] if recalled else []
    debug_top6_data = [{"content": m["content"], "score": m["score"],
                        "vec_sim": m.get("vec_sim"), "kw_score": m.get("kw_score"),
                        "importance": m.get("importance")} for m in debug_top6] if debug_top6 else []
    if recalled:
        mem_lines = format_recalled_memories_for_prompt(recalled)
        mem_block = f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"
        if detail_text:
            mem_block += f"\n\n[记忆来源原文]\n以下是相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文：\n{detail_text}"
        history.insert(cap_idx + inject_offset, {"role": "user", "content": mem_block})
        history.insert(cap_idx + inject_offset + 1, {"role": "assistant", "content": "收到，我会自然地参考这些记忆。"})


    ai_msg_id = f"msg_{int(time.time()*1000)}"
    usage_meta: dict = {"_log_extra": {"model_key": model_key, "random_pool": aion_from_pool}}

    _q: asyncio.Queue = GenerationQueue()

    # 取消事件
    cancel_event = asyncio.Event()
    active_generations[conv_id] = cancel_event

    tts_streamer = None
    if body.tts_enabled and body.tts_voice:
        tts_streamer = TTSStreamer(
            ai_msg_id,
            body.tts_voice,
            manager,
            low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
        )
    manager.set_tts_fallback(body.tts_enabled, body.tts_voice)

    allow_emoji = is_capability_enabled(EMOJI_REACTION_CAPABILITY_KEY)
    allow_no_reply = is_capability_enabled(AUTONOMOUS_NO_REPLY_CAPABILITY_KEY)

    async def _bg_generate():
        full_text = ""
        visible_text = ""
        has_error = False
        error_text = None
        emitted_emoji: list[str] = []
        try:
            await _q.put({"id": ai_msg_id, "type": "start"})
            kitchen_state = {}

            async def _on_stream_emoji(emoji_val: str):
                emitted_emoji[:] = [emoji_val]
                state = await upsert_message_reaction("private", msg_id, "aion", emoji_val)
                await broadcast_reaction_update("private", conv_id, msg_id, state, queue=_q)

            async def content_stream():
                async def _raw_stream():
                    _mark_first_text = model_started()
                    async for chunk in kitchen_stream(history,
                            lambda prompts: stream_ai(prompts, model_key, usage_meta, max_tokens=body.max_tokens, cancel_event=cancel_event),
                            actor='aion', scope='private', parent_id=conv_id, query=body.content, queue=_q, state=kitchen_state, model_key=model_key):
                        if chunk.startswith(CLI_STATUS_PREFIX):
                            await _q.put({"type": "cli_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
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

            stream_result, visible_text, _used_fallback, manual_retry = await _consume_chat_realtime_stream(
                content_stream,
                _q,
                model_key=model_key,
                tts_streamer=tts_streamer,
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
                    target_user_msg_id=msg_id,
                    allow_emoji=allow_emoji,
                    allow_no_reply=allow_no_reply,
                    queue=_q,
                    ai_msg_id=ai_msg_id,
                    tts_streamer=tts_streamer,
                    emitted_emoji=emitted_emoji,
                )
                if resolved_text is None:
                    return
                full_text = resolved_text
            if safety_notice:
                full_text = f"{full_text}\n\n[{safety_notice}]".strip()

            if not has_error and await chat_context._start_private_memory_search_if_requested(
                full_text, conv_id=conv_id, model_key=model_key,
                original_question=body.content, queue=_q, ai_msg_id=ai_msg_id,
            ):
                return

            full_text, music_matches, music_cards = await search_music_commands(full_text)

            full_text = await process_pat_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_rps_commands(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_game_invites(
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
            full_text = await process_compositions(
                full_text, source_type="private", source_id=conv_id,
                sender="aion", source_msg_id=ai_msg_id,
            )
            full_text = await process_band_vibration(
                full_text,
                source_type="private",
                source_id=conv_id,
                source_msg_id=ai_msg_id,
            )
            full_text = await process_pillow_commands(
                full_text, conv_id=conv_id, ai_msg_id=ai_msg_id
            )

            from svakom_ai import process_commands as process_svakom_commands
            full_text = await process_svakom_commands(full_text, ai_msg_id, conv_id=conv_id)
            from ankni_ai import process_commands as process_ankni_commands
            full_text = await process_ankni_commands(full_text, ai_msg_id, conv_id=conv_id)
            full_text, toy_matches = strip_toy_commands(full_text)
            full_text, pet_matches = strip_pet_commands(full_text)

            full_text, _followups = chat_context.extract_followup_triggers(full_text)

            full_text, video_call_triggered = strip_video_call_command(full_text)

            selfie_match = SELFIE_CMD_PATTERN.search(full_text)
            draw_match = DRAW_CMD_PATTERN.search(full_text)
            image_gen_prompt = None
            image_gen_is_selfie = False
            if selfie_match:
                image_gen_prompt = selfie_match.group(1).strip()
                image_gen_is_selfie = True
                full_text = SELFIE_CMD_PATTERN.sub("", full_text).strip()
            elif draw_match:
                image_gen_prompt = draw_match.group(1).strip()
                full_text = DRAW_CMD_PATTERN.sub("", full_text).strip()

            full_text, song_gen_prompt = _extract_song_gen_prompt(full_text)
            if song_gen_prompt:
                full_text = clean_song_visible_reply(full_text)

            full_text = await process_schedule_commands(full_text, conv_id, after_msg_id=ai_msg_id)
            full_text = await process_home_commands(full_text)
            full_text, luckin_results = await handle_luckin_commands(full_text)
            full_text = await process_private_wechat_commands(full_text, conv_id, ai_msg_id)
            full_text = await process_lounge_visit_commands(
                full_text,
                actor_id="aion",
                user_text=body.content,
                conv_id=conv_id,
                ai_msg_id=ai_msg_id,
            )

            moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
            if moment_matches:
                full_text = MOMENT_CMD_PATTERN.sub("", full_text).strip()
                for mt_content, mt_reply in moment_matches:
                    mt_content = mt_content.strip()
                    if mt_content:
                        mt_now = time.time()
                        mt_id = f"mt_{int(mt_now*1000)}"
                        expect = 1 if mt_reply == "true" else 0
                        async with get_db() as mt_db:
                            await repository.insert_moment(
                                mt_db,
                                moment_id=mt_id,
                                author="aion",
                                content=mt_content,
                                source_conv=conv_id,
                                source_msg_id=ai_msg_id,
                                expect_reply=expect,
                                created_at=mt_now,
                            )
                            await mt_db.commit()
                        mt_data = {"type": "moment_new", "data": {
                            "id": mt_id, "author": "aion", "content": mt_content,
                            "expect_reply": expect, "created_at": mt_now,
                            "comments": [], "reactions": [],
                        }}
                        await _q.put(mt_data)
                        await manager.broadcast(mt_data)
                        if expect:
                            from routes.moments import _trigger_ai_replies
                            spawn_generation_task(_trigger_ai_replies(mt_id, exclude_author="aion"), background=True)

            memory_matches = MEMORY_CMD_PATTERN.findall(full_text)
            if memory_matches:
                full_text = MEMORY_CMD_PATTERN.sub("", full_text).strip()
                for mem_content in memory_matches:
                    mem_content = mem_content.strip()
                    if mem_content:
                        mem_now = time.time()
                        mem_id = f"mem_{int(mem_now*1000)}"
                        vec = await get_embedding(mem_content)
                        async with get_db() as mem_db:
                            await repository.insert_memory(
                                mem_db,
                                memory_id=mem_id,
                                content=mem_content,
                                memory_type="重要事件",
                                created_at=mem_now,
                                source_conv=conv_id,
                                embedding=_pack_embedding(vec) if vec else None,
                                keywords='',
                                importance=0.5,
                                source_start_ts=None,
                                source_end_ts=None,
                                unresolved=0,
                            )
                            await mem_db.commit()
                        mem_data = {"id": mem_id, "content": mem_content, "type": "重要事件",
                                    "created_at": mem_now, "keywords": "", "importance": 0.5,
                                    "source_start_ts": None, "source_end_ts": None}
                        await manager.broadcast({"type": "memory_added", "data": mem_data})
                        mr_data = {'type': 'memory_record', 'msg_id': ai_msg_id, 'content': mem_content, 'mem_id': mem_id}
                        await _q.put(mr_data)
                        await manager.broadcast({"type": "memory_record", "data": mr_data})

            full_text = await process_wish_commands(
                full_text,
                author="aion",
                source_type="chat_command",
                source_ref=f"{conv_id}:{ai_msg_id}",
            )

            full_text, supervision_command = await queue_app_supervision_reply_command(
                full_text,
                source_message_id=ai_msg_id,
                role_id="aion",
                source_kind="private",
                source_ref=conv_id,
            )

            full_text, kitchen_atts = await finish_kitchen_reply(full_text, actor='aion', state=kitchen_state)
            full_text = await process_widget_control_commands(full_text, "aion")
            full_text = _visible_ai_text(full_text)

            # 检测 [转账：N元] 指令 — AI 转账入账（不从 full_text 中剥离，前端渲染卡片需要）
            transfer_matches = TRANSFER_CMD_PATTERN.findall(full_text)
            for t_amount_str in transfer_matches:
                try:
                    t_val = float(t_amount_str)
                    if t_val > 0:
                        _a_n = wb.get('ai_name', 'AI')
                        _u_n = wb.get('user_name', '用户')
                        async with get_db() as t_db:
                            t_now = time.time()
                            t_id = f"wt_{int(t_now*1000)}"
                            await repository.insert_bookkeeping_record(
                                t_db,
                                record_id=t_id,
                                record_type='wallet_ai',
                                amount=-t_val,
                                description=f'{_a_n}转账给{_u_n} {t_val}元',
                                created_at=t_now,
                            )
                            await t_db.commit()
                        await manager.broadcast({"type": "wallet_update"})
                        print(f"[WALLET] AI 转账: -{t_val}元")
                except (ValueError, Exception):
                    pass

            music_atts = [{"type": "music", "name": s["name"], "artist": s["artist"], "id": s["id"]} for s in music_cards] if music_cards else []
            full_text, image_atts = _extract_reply_image_attachments(full_text)
            reply_atts = _dedupe_attachments(music_atts + luckin_payment_attachments(luckin_results) + image_atts + kitchen_atts)
            reply_atts = await _with_link_previews(full_text, reply_atts)
            full_text = strip_urls_for_message(full_text)
            reply_atts = await with_band_vibration_attachment(ai_msg_id, reply_atts)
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

            ai_msg = {"id": ai_msg_id, "conv_id": conv_id, "role": "assistant", "content": full_text, "created_at": now2, "attachments": reply_atts, "reasoning_content": usage_meta.get("reasoning_content", "").strip(), "model_key": model_key}
            await manager.broadcast({"type": "msg_created", "data": ai_msg})
            await broadcast_app_supervision_command(supervision_command)
            await export_conversation(conv_id)

            if toy_matches and allow_legacy_toy():
                await publish_toy_command(_q, conv_id, ai_msg_id, toy_matches)

            await publish_pet_command(pet_matches)

            await chat_context.dispatch_followup_triggers(
                _followups, conv_id=conv_id, model_key=model_key,
                ai_msg_id=ai_msg_id, queue=_q,
            )

            if video_call_triggered:
                await publish_video_call(_q, conv_id, ai_msg_id)

            if music_cards:
                await publish_music_cards(_q, conv_id, ai_msg_id, music_cards)

            if image_gen_prompt:
                spawn_generation_task(_do_image_gen(conv_id, ai_msg_id, image_gen_prompt, image_gen_is_selfie, user_references=user_ref_images), background=True)

            if song_gen_prompt:
                sg_data = {'type': 'song_gen_start', 'conv_id': conv_id, 'msg_id': ai_msg_id}
                await _q.put(sg_data)
                await manager.broadcast({"type": "song_gen_start", "data": sg_data})
                spawn_generation_task(_do_song_gen(conv_id, ai_msg_id, song_gen_prompt), background=True)

            debug_data = {
                "type": "debug",
                "model": model_key,
                "model_key": model_key,
                "random_pool": aion_from_pool,
                "msg_id": ai_msg_id,
                "recall_keywords": recall_keywords_str,
                "recall_query": recall_query,
                "recall_topic": topic,
                "is_search_needed": is_search_needed,
                "recalled_memories": debug_recalled,
                "debug_top6": debug_top6_data,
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
            if tts_streamer:
                try:
                    await tts_streamer.flush()
                except Exception:
                    pass
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q
