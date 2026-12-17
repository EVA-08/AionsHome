"""Private-chat regenerate orchestration plus generation status and abort.

The route layer parses HTTP and wraps the returned queue in an SSE response;
this module rebuilds the context, streams a fresh reply through the same shared
helpers used by the send path, and owns task cancellation.  It imports no
FastAPI types, and message SQL goes through ``repositories.chat_repository``.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from chat_runtime import CLI_STATUS_PREFIX, stream_ai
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
from generation_control import GenerationQueue, cancel_generation, spawn_generation_task
from generation_control import generation_status as _generation_status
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
    intercept_reaction_stream,
    latest_user_msg_id,
    upsert_message_reaction,
)
from repositories import chat_repository as repository
from reply_timing import model_started
from rps import process_rps_commands
from schedule import process_schedule_commands
from services import chat_context
from stream_safety import StreamActivity
from services.chat_attachments import (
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


def generation_status(conv_id: str, generation_id: str):
    """Return the private-chat generation status payload."""
    return _generation_status("private", conv_id, generation_id)


async def abort_generation(conv_id: str, generation_id: str | None = None):
    """Cancel the owned private-chat generation, keeping the legacy event path."""
    # Older callers have no generation id; keep their event-based stop usable.
    if not generation_id:
        evt = active_generations.get(conv_id)
        if evt:
            evt.set()
    return await cancel_generation("private", conv_id, generation_id)


async def regenerate_message(
    conv_id: str,
    context_limit: int = 30,
    whisper_mode: bool = False,
    fast_mode: bool = False,
    temperature=None,
    max_tokens=None,
    tts_enabled: bool = False,
    tts_voice: str = "",
):
    """Rebuild the context and return the SSE queue for a new reply."""
    async with get_db() as db:
        conv = await repository.get_conversation_model(db, conv_id)
        model_key, aion_from_pool = chat_context._resolve_private_chat_model(conv["model"] if conv else default_model_key(), allow_random=True)

    # ── 合并私聊 + 群聊消息为统一时间线 ──
    merged = await fetch_merged_timeline("aion", context_limit, conv_id=conv_id)
    history = render_merged_timeline(await with_family_dynamics(merged), "aion")
    user_ref_images = collect_user_reference_images(history)

    # 图片保留最近一轮用户上下文 + 语音消息处理（与 send_message 一致）
    last_user_idx = -1
    for i in range(len(history) - 1, -1, -1):
        if history[i]["role"] == "user":
            last_user_idx = i
            break
    lounge_request_text = (
        history[last_user_idx].get("content", "") if last_user_idx >= 0 else ""
    )
    _process_voice_attachments_in_history(history, keep_idx=last_user_idx)

    # 本地前置路由：取最近实际对话用于记忆查询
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

    # ── 构建注入块（顺序：prefix → 系统能力 → 当前时间 → 背景记忆 → 相关记忆 → 上下文）──
    cap_idx = len(prefix) if prefix else 0
    inject_offset = 0

    regen_allow_emoji = is_capability_enabled(EMOJI_REACTION_CAPABILITY_KEY)
    regen_target_user_msg_id = latest_user_msg_id(
        [m for m in merged if m.get("source") == "private"]
    )

    inject_offset = await _insert_private_ability_block(
        history,
        cap_idx,
        inject_offset,
        user_name=user_name,
        ai_name=ai_name,
        model_key=model_key,
        whisper_mode=whisper_mode,
        conv_id=conv_id,
        excluded_capabilities={AUTONOMOUS_NO_REPLY_CAPABILITY_KEY},
    )

    # 2. 本地前置路由 + 记忆召回（fast_mode 时跳过）
    recall_keywords_str = ""
    recalled = []
    detail_text = ""
    topic = ""
    is_search_needed = False
    recall_query = ""
    debug_top6 = []
    debug_top6_data = []
    debug_recalled = []

    if fast_mode:
        # ── 快速模式：仅注入当前时间 ──
        now_str = datetime.now().strftime("%Y年%m月%d日  %H:%M:%S")
        bg_block = f"系统当前的准确时间是 {now_str}"
        health_text = await build_health_summary()
        if health_text:
            bg_block += health_text
        history.insert(cap_idx + inject_offset, {"role": "user", "content": bg_block})
        history.insert(cap_idx + inject_offset + 1, {"role": "assistant", "content": "收到。"})
        inject_offset += 2
    else:
        # ── 正常模式：本地路由 + 完整 RAG 流程 ──
        digest_result = await instant_digest(actual_recent)
        recall_keywords = digest_result.get("keywords", [])
        recall_keywords_str = "、".join(recall_keywords) if recall_keywords else ""
        topic = digest_result.get("topic", "")
        is_search_needed = digest_result.get("is_search_needed", False)

        # 3. 注入当前时间（缓存分界点）+ 背景记忆（动态内容）
        surfaced, surfaced_ids = await build_surfacing_memories(topic, recall_keywords)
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

        # 4. RAG 精确召回（与背景记忆去重）
        recall_query = _build_recall_query(
            topic,
            recall_keywords,
            query_text=next((m.get("content", "") for m in reversed(actual_recent) if m.get("role") == "user"), ""),
            recent_messages=actual_recent,
            status=digest_result.get("status", ""),
        )

        if recall_query:
            recalled, debug_top6 = await recall_memories(recall_query, query_keywords=recall_keywords, min_results=3)
        else:
            debug_top6 = []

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
        # 5. 注入相关记忆（在背景记忆之后）
        if recalled:
            mem_lines = format_recalled_memories_for_prompt(recalled)
            mem_block = f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"
            if detail_text:
                mem_block += f"\n\n[记忆来源原文]\n以下是相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文：\n{detail_text}"
            history.insert(cap_idx + inject_offset, {"role": "user", "content": mem_block})
            history.insert(cap_idx + inject_offset + 1, {"role": "assistant", "content": "收到，我会自然地参考这些记忆。"})

    ai_msg_id = f"msg_{int(time.time()*1000)}"
    usage_meta: dict = {"_log_extra": {"model_key": model_key, "random_pool": aion_from_pool}}

    # ── 后台任务 + SSE 转发：AI 生成和保存在后台任务中完成，即使客户端断开也不丢失 ──
    _q: asyncio.Queue = GenerationQueue()

    # 取消事件
    cancel_event = asyncio.Event()
    active_generations[conv_id] = cancel_event

    # 创建 TTS streamer（如果请求方开了 TTS）
    regen_tts = None
    if tts_enabled and tts_voice:
        regen_tts = TTSStreamer(
            ai_msg_id,
            tts_voice,
            manager,
            low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
        )
    manager.set_tts_fallback(tts_enabled, tts_voice)

    async def _bg_generate():
        """后台任务：AI 流式生成 → 后处理 → 存 DB → WS 广播。始终运行到结束。"""
        full_text = ""
        visible_text = ""
        has_error = False
        error_text = None
        emitted_emoji: list[str] = []
        try:
            await _q.put({"id": ai_msg_id, "type": "start"})
            kitchen_state = {}

            async def _on_stream_emoji(emoji_val: str):
                if not regen_target_user_msg_id:
                    return
                emitted_emoji[:] = [emoji_val]
                state = await upsert_message_reaction("private", regen_target_user_msg_id, "aion", emoji_val)
                await broadcast_reaction_update("private", conv_id, regen_target_user_msg_id, state, queue=_q)

            async def content_stream():
                async def _raw_stream():
                    _mark_first_text = model_started()
                    async for chunk in kitchen_stream(history,
                            lambda prompts: stream_ai(prompts, model_key, usage_meta, temperature, max_tokens=max_tokens, cancel_event=cancel_event),
                            actor='aion', scope='private', parent_id=conv_id, query=lounge_request_text, queue=_q, state=kitchen_state, model_key=model_key):
                        if chunk.startswith(CLI_STATUS_PREFIX):
                            await _q.put({"type": "cli_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                            yield StreamActivity()
                            continue
                        _mark_first_text(chunk)
                        yield chunk

                async for out_chunk in intercept_reaction_stream(
                    _raw_stream(),
                    allow_emoji=regen_allow_emoji,
                    allow_no_reply=False,
                    on_emoji=_on_stream_emoji,
                ):
                    yield out_chunk

            stream_result, visible_text, _used_fallback, manual_retry = await _consume_chat_realtime_stream(
                content_stream,
                _q,
                model_key=model_key,
                tts_streamer=regen_tts,
            )
            if manual_retry:
                await _save_stopped_chat_reply(conv_id, ai_msg_id, visible_text, stream_result, _q)
                return
            full_text = stream_result.committed_text
            safety_notice = stream_result.notice
            has_error = stream_result.stop_reason is not None
            error_text = stream_result.diagnostic_error or stream_result.stop_reason

            # 检查 AI 返回的错误文本
            stripped = full_text.strip()
            if not has_error and _is_ai_error_text(stripped):
                has_error = True
                error_text = stripped
            if not has_error:
                resolved_text = await _finalize_private_reactions(
                    full_text,
                    conv_id=conv_id,
                    target_user_msg_id=regen_target_user_msg_id,
                    allow_emoji=regen_allow_emoji,
                    allow_no_reply=False,
                    queue=_q,
                    ai_msg_id=ai_msg_id,
                    tts_streamer=regen_tts,
                    emitted_emoji=emitted_emoji,
                )
                if resolved_text is not None:
                    full_text = resolved_text
            if safety_notice:
                full_text = f"{full_text}\n\n[{safety_notice}]".strip()

            if not has_error and await chat_context._start_private_memory_search_if_requested(
                full_text, conv_id=conv_id, model_key=model_key,
                original_question=lounge_request_text, queue=_q, ai_msg_id=ai_msg_id,
            ):
                return

            # 检测 [MUSIC:xxx] 指令 → 搜索歌曲并推送卡片数据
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

            # 检测 [TOY:x] 指令
            from svakom_ai import process_commands as process_svakom_commands
            full_text = await process_svakom_commands(full_text, ai_msg_id, conv_id=conv_id)
            from ankni_ai import process_commands as process_ankni_commands
            full_text = await process_ankni_commands(full_text, ai_msg_id, conv_id=conv_id)
            full_text, toy_matches = strip_toy_commands(full_text)
            full_text, pet_matches = strip_pet_commands(full_text)

            full_text, _followups = chat_context.extract_followup_triggers(full_text)

            # 检测 [视频电话] 指令
            full_text, video_call_triggered = strip_video_call_command(full_text)

            # 检测 [SELFIE:xxx] / [DRAW:xxx] 生图指令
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

            # 检测日程指令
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
                user_text=lounge_request_text,
                conv_id=conv_id,
                ai_msg_id=ai_msg_id,
            )

            # 检测 [MOMENT:...] 朋友圈指令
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

            # 检测 [MEMORY:xxx] 记忆录入指令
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
                        print(f"[MEMORY] AI 主动录入记忆: {mem_content[:50]}")

            full_text = await process_wish_commands(
                full_text,
                author="aion",
                source_type="chat_command",
                source_ref=f"{conv_id}:{ai_msg_id}",
            )

            # 检测 [转账：N元] 指令 — AI 转账入账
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

            # 清洗 AI 回复中模仿产生的 <meta> 标签
            full_text, kitchen_atts = await finish_kitchen_reply(full_text, actor='aion', state=kitchen_state)
            full_text = await process_widget_control_commands(full_text, "aion")
            full_text = _visible_ai_text(full_text)

            # 将音乐点歌信息存入 attachments，刷新后可显示胶囊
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
            await export_conversation(conv_id)

            # 推送 [TOY:x] 指令到前端
            if toy_matches and allow_legacy_toy():
                await publish_toy_command(_q, conv_id, ai_msg_id, toy_matches)

            # 推送 [PET:xxx] 桌宠指令到前端
            await publish_pet_command(pet_matches)

            await chat_context.dispatch_followup_triggers(
                _followups, conv_id=conv_id, model_key=model_key,
                ai_msg_id=ai_msg_id, queue=_q,
            )

            # [视频电话] 延迟 10 秒后定向推送到最后发消息的客户端
            if video_call_triggered:
                await publish_video_call(_q, conv_id, ai_msg_id)

            # 推送音乐卡片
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
            if regen_tts:
                try:
                    await regen_tts.flush()
                except Exception:
                    pass
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    return _q
