"""
唤醒核心：Core 与 Connor 的模型上下文、流式回复与落库。

从 ``wake`` 再拆一层以满足单文件规模上限；``WakeMixin`` 组合本模块的
``WakeCoreMixin``，包根仍导出同样的公开名字。
"""

import json
import time

import aiosqlite

from active_window_state import last_user_private_conversation
from chat_runtime import CLI_STATUS_PREFIX, stream_ai
from config import (
    SCREENSHOTS_DIR,
    SETTINGS,
    default_model_key,
    load_worldbook,
    model_catalog_entries,
    resolve_model_transport_mode,
)
from database import get_db
from memory import format_recalled_memories_for_prompt, recall_memories
from peer_dm import PEER_DM_HINT
from peer_dm_wake import WakePeerReply
from tts import TTSStreamer
from ws import manager

from .capture import save_monitor_camera_snapshot
from .logs import (
    _strip_leading_cli_role_header,
    append_monitor_log,
    read_logs_since,
)

def _load_connor_model_resolver():
    """Load the stable service-owned Connor model resolver without a startup cycle."""
    from services.connor import _resolve_connor_model

    return _resolve_connor_model


class WakeCoreMixin:
    async def _call_connor_core(
        self,
        target: dict,
        trigger_log: str,
        last_user_ts: float,
        summary: str = "",
        core_reason: str = "",
        cached_logs: list = None,
        screenshot_filename: str = "",
        camera_jpeg: bytes | None = None,
        *,
        wake_id: str = "",
    ):
        if target.get("type") != "chatroom" or not target.get("room_id"):
            raise RuntimeError("第二 AI 没有可用的聊天室窗口")

        from app_supervision_ai import inject_app_supervision_context
        from chatroom import (
            build_connor_1v1_context,
            build_connor_group_context,
            get_chatroom_names,
            load_chatroom_config,
            stream_connor_cli,
        )
        from schedule import (
            _broadcast_trigger_debug,
            _consume_background_realtime_stream,
            _new_background_meta,
            _process_background_reply_commands,
            _tts_voice_for_target,
            broadcast_background_music,
            extract_background_music,
            schedule_mgr,
        )

        user_name, _, connor_name = get_chatroom_names()
        room_id = target["room_id"]
        room_type = target.get("room_type") or "group"
        if last_user_ts > 0:
            elapsed = time.time() - last_user_ts
            hours = int(elapsed // 3600)
            minutes = int((elapsed % 3600) // 60)
            time_ago = f"{hours}小时{minutes}分钟" if hours > 0 else f"{minutes}分钟"
        else:
            time_ago = "很长时间"

        all_logs = (
            cached_logs[-24:]
            if cached_logs is not None
            else read_logs_since(
                last_user_ts if last_user_ts > 0 else time.time() - 3600 * 6
            )[-24:]
        )
        recent_detail = "\n".join(
            f"[{entry.get('time', '')}] {entry.get('monitoringlog', '')}"
            for entry in all_logs[-5:]
        ) or trigger_log

        core_parts = [f"【{user_name}】已经{time_ago}没有和你说话了。"]
        if core_reason:
            core_parts.append(f"哨兵唤醒你的原因：{core_reason}")
        if summary:
            core_parts.append(f"这段时间{user_name}的整体状况：{summary}")
        core_parts.append(
            f"最新一条监控日志原文（哨兵看到的画面完整描述）：{trigger_log}"
        )
        core_parts.append(f"最近的监控记录：\n{recent_detail}")
        from activity import get_monitor_activity_for_prompt
        device_activity = get_monitor_activity_for_prompt()
        if device_activity:
            core_parts.append(device_activity)
        contact_scene = (
            "群聊里"
            if room_type == "group"
            else f"{connor_name} 与 {user_name} 的私聊里"
        )
        core_parts.append(
            f"想联系{user_name}时，你的回复会发到{contact_scene}。"
            "只用你自己的口吻回复，不要续写、复述或模仿历史里的角色标签，"
            "也不要替其他角色发言。"
        )
        core_parts.append(PEER_DM_HINT)
        try:
            from location import format_location_for_prompt
            loc_info = format_location_for_prompt()
            if loc_info:
                core_parts.append(f"\n{loc_info}")
        except Exception:
            pass
        try:
            from health_context import build_heart_rate_prompt_block
            core_parts.append(await build_heart_rate_prompt_block(user_name))
        except Exception:
            pass
        try:
            from user_mood_status import build_mood_status_prompt_block
            mood_block = await build_mood_status_prompt_block()
            if mood_block:
                core_parts.append(mood_block)
        except Exception:
            pass
        core_prompt = "\n".join(core_parts)

        if room_type == "connor_1v1":
            messages, digest_result = await build_connor_1v1_context(
                room_id,
                [],
                query_text=core_prompt,
                include_image_attachments=False,
            )
        else:
            messages, digest_result = await build_connor_group_context(
                room_id,
                [],
                query_text=core_prompt,
                include_image_attachments=False,
            )

        fresh_fname = ""
        if screenshot_filename:
            src_path = SCREENSHOTS_DIR / screenshot_filename
            if src_path.exists():
                fresh_fname = screenshot_filename
        trigger_message = {"role": "user", "content": core_prompt}
        if fresh_fname:
            trigger_message["attachments"] = [f"/screenshots/{fresh_fname}"]
            trigger_message["content"] += (
                "\n\n（附带了最新的监控截图，请结合画面内容回应。）"
            )
        messages.append(trigger_message)
        from autonomy.state import inject_autonomy_ability
        await inject_autonomy_ability(messages, "connor")
        inject_app_supervision_context(messages)
        from desktop_presence import inject_desktop_presence_ability
        inject_desktop_presence_ability(messages, user_name)

        from chatroom import pick_random_model_from_pool

        _resolve_connor_model = _load_connor_model_resolver()
        cfg = load_chatroom_config()
        picked = pick_random_model_from_pool("connor", cfg, available_models=model_catalog_entries(), require_vision=bool(fresh_fname))
        model_key = _resolve_connor_model(picked or cfg.get("connor_model"))
        core_msg_id = f"cm_{int(time.time() * 1000)}_cr"
        usage_meta = _new_background_meta()
        core_tts = None
        tts_voice = _tts_voice_for_target(True, "connor")
        if tts_voice:
            core_tts = TTSStreamer(
                core_msg_id,
                tts_voice,
                manager,
                low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
            )

        if model_key == "Codex":
            async def content_stream():
                async for chunk in stream_connor_cli(
                    messages=messages,
                    meta=usage_meta,
                ):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    yield chunk
        else:
            temperature = SETTINGS.get("temperature")

            async def content_stream():
                async for chunk in stream_ai(
                    messages,
                    model_key,
                    meta=usage_meta,
                    temperature=temperature,
                ):
                    if chunk.startswith(CLI_STATUS_PREFIX):
                        continue
                    yield chunk

        peer_reply = WakePeerReply()
        transport_outcome = await _consume_background_realtime_stream(
            lambda: peer_reply.public_stream(content_stream()),
            model_key=model_key,
            tts_streamer=core_tts,
        )
        if transport_outcome.manual_retry_required:
            return
        stream_result = transport_outcome.result
        await peer_reply.dispatch("connor", f"patrol:{wake_id or screenshot_filename}:connor", stream_result, usage_meta)
        full_text = _strip_leading_cli_role_header(stream_result.committed_text)
        safety_notice = stream_result.notice
        if not full_text.strip() and not safety_notice:
            return
        full_text, music_cards, music_atts = await extract_background_music(full_text)
        full_text = await _process_background_reply_commands(
            full_text,
            target=target,
            conv_id=None,
            sender="connor",
            ai_msg_id=core_msg_id,
        )
        if safety_notice:
            full_text = f"{full_text}\n\n[{safety_notice}]".strip()
        if not full_text.strip() and not music_atts:
            return ""
        att_json = json.dumps(music_atts, ensure_ascii=False) if music_atts else "[]"
        reasoning_content = (usage_meta.get("reasoning_content") or "").strip()
        snapshot_attachment = save_monitor_camera_snapshot(camera_jpeg, "sentinel")
        system_atts = [snapshot_attachment] if snapshot_attachment else []
        await schedule_mgr._save_to_chatroom(
            room_id,
            "connor",
            f"{connor_name}偷偷查看了监控",
            full_text,
            core_msg_id,
            att_json,
            music_atts,
            reasoning_content,
            system_atts=system_atts,
            model_key=model_key,
        )
        await broadcast_background_music(
            music_cards, ai_msg_id=core_msg_id, sender="connor", is_chatroom=True
        )
        await _broadcast_trigger_debug(
            msg_id=core_msg_id,
            model_key=model_key,
            usage_meta=usage_meta,
            prompt_messages=messages,
            recalled_memories=[],
            has_error=stream_result.stop_reason is not None,
            error_text=(
                stream_result.diagnostic_error or stream_result.stop_reason
            ),
        )
        if core_tts:
            try:
                await core_tts.flush()
            except Exception:
                pass
        now = time.time()
        core_log = {
            "timestamp": now,
            "time": time.strftime("%H:%M:%S", time.localtime(now)),
            "date": time.strftime("%Y-%m-%d", time.localtime(now)),
            "monitoringlog": f"🧠 {connor_name}已唤醒并回复：{full_text[:80]}...",
            "call_core": False,
            "screenshot": "",
        }
        append_monitor_log(core_log)
        await manager.broadcast({"type": "monitor_log", "data": core_log})
        return full_text


    async def _call_core(
        self,
        trigger_log: str,
        last_user_ts: float,
        summary: str = "",
        core_reason: str = "",
        cached_logs: list = None,
        screenshot_filename: str = "",
        camera_jpeg: bytes | None = None,
        *,
        target_override: dict | None = None,
        wake_id: str = "",
    ):
        wb = load_worldbook()
        user_name = wb.get("user_name", "你")
        ai_name = wb.get("ai_name", "AI")

        if last_user_ts > 0:
            elapsed = time.time() - last_user_ts
            hours = int(elapsed // 3600)
            minutes = int((elapsed % 3600) // 60)
            time_ago = f"{hours}小时{minutes}分钟" if hours > 0 else f"{minutes}分钟"
        else:
            time_ago = "很长时间"

        # 复用 _analyze_and_log 已加载的日志，避免重复读文件
        if cached_logs is not None:
            all_logs = cached_logs[-24:]
        else:
            all_logs = read_logs_since(last_user_ts if last_user_ts > 0 else time.time() - 3600 * 6)
            all_logs = all_logs[-24:]
        recent_detail = "\n".join([f"[{e.get('time','')}] {e.get('monitoringlog','')}" for e in all_logs[-5:]])
        if not recent_detail:
            recent_detail = trigger_log

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            conv = await last_user_private_conversation(db)
            if not conv:
                return
            conv_id = conv["id"]
            model_key = conv["model"] or default_model_key()

        from schedule import (
            _broadcast_trigger_debug,
            _consume_background_realtime_stream,
            _new_background_meta,
            _process_background_reply_commands,
            _tts_voice_for_target,
            broadcast_background_music,
            extract_background_music,
            schedule_mgr,
        )
        target = target_override or schedule_mgr._resolve_target({"origin": "aion"})
        is_chatroom = target["type"] == "chatroom"
        from chatroom import insert_private_assistant_message, load_chatroom_config, resolve_aion_model_with_pool
        if is_chatroom:
            try:
                chatroom_model = (load_chatroom_config().get("aion_model") or "").strip()
                if chatroom_model:
                    model_key = chatroom_model
            except Exception:
                pass
        model_key, _ = resolve_aion_model_with_pool(model_key, allow_random=True, require_vision=True)

        # 统一时间线：合并私聊 + 群聊消息
        from context_builder import fetch_merged_timeline, render_merged_timeline
        merged = await fetch_merged_timeline("aion", 20, conv_id=conv_id)
        history = render_merged_timeline(
            merged,
            "aion",
            include_image_attachments=False,
        )

        prefix = []
        if wb.get("ai_persona"):
            prefix.append({"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
            prefix.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})
        if wb.get("user_persona"):
            prefix.append({"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
            prefix.append({"role": "assistant", "content": "收到，我会记住你的信息。"})

        core_parts = [f"【{user_name}】已经{time_ago}没有和你说话了。"]
        if core_reason:
            core_parts.append(f"哨兵唤醒你的原因：{core_reason}")
        if summary:
            core_parts.append(f"这段时间{user_name}的整体状况：{summary}")
        core_parts.append(f"最新一条监控日志原文（哨兵看到的画面完整描述）：{trigger_log}")
        core_parts.append(f"最近的监控记录：\n{recent_detail}")
        from activity import get_monitor_activity_for_prompt
        device_activity = get_monitor_activity_for_prompt()
        if device_activity:
            core_parts.append(device_activity)
        contact_scene = "群聊里" if is_chatroom else f"{ai_name} 与 {user_name} 的私聊里"
        core_parts.append(
            f"想联系{user_name}时，你的回复会发到{contact_scene}。"
            "只用你自己的口吻回复，不要续写、复述或模仿历史里的 [其他角色名]:、[Assistant]、[User] 等角色标签，"
            "也不要替 其他角色 发言。"
        )
        core_parts.append(PEER_DM_HINT)
        # 注入位置和天气信息
        try:
            from location import format_location_for_prompt
            loc_info = format_location_for_prompt()
            if loc_info:
                core_parts.append(f"\n{loc_info}")
        except Exception:
            pass
        try:
            from health_context import build_heart_rate_prompt_block
            core_parts.append(await build_heart_rate_prompt_block(user_name))
        except Exception:
            pass
        try:
            from user_mood_status import build_mood_status_prompt_block
            mood_block = await build_mood_status_prompt_block()
            if mood_block:
                core_parts.append(mood_block)
        except Exception:
            pass
        core_prompt = "\n".join(core_parts)

        recall_query = core_prompt[:300]
        recalled, _ = await recall_memories(recall_query)
        mem_inject = []
        if recalled:
            mem_lines = format_recalled_memories_for_prompt(recalled)
            mem_inject = [
                {"role": "user", "content": f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"},
                {"role": "assistant", "content": "收到，我会自然地参考这些记忆。"}
            ]

        # 直接使用哨兵已截取的画面（提示音已在截图前播放）
        fresh_fname = ""
        if screenshot_filename:
            src_path = SCREENSHOTS_DIR / screenshot_filename
            if src_path.exists():
                fresh_fname = screenshot_filename

        last_msg = {"role": "user", "content": core_prompt}
        if fresh_fname:
            last_msg["attachments"] = [f"/screenshots/{fresh_fname}"]
            core_prompt += "\n\n（附带了最新的监控截图，请结合画面内容回应。）"
            last_msg["content"] = core_prompt

        from capabilities import build_band_note_ability_text
        passive_band_ability = build_band_note_ability_text(user_name, passive=True)
        passive_band_messages = []
        if passive_band_ability:
            passive_band_messages = [
                {"role": "user", "content": f"[系统能力]\n{passive_band_ability}"},
                {"role": "assistant", "content": "收到，需要时我会使用手环纸条提醒。"},
            ]
        messages = prefix + mem_inject + history + passive_band_messages + [last_msg]
        from proactive_companionship import inject_proactive_ability
        inject_proactive_ability(messages, "aion")
        from autonomy.state import inject_autonomy_ability
        await inject_autonomy_ability(messages, "aion")
        from app_supervision_ai import inject_app_supervision_context
        inject_app_supervision_context(messages)
        from desktop_presence import inject_desktop_presence_ability
        inject_desktop_presence_ability(messages, user_name)

        # 预生成 msg_id（TTS 分段文件命名需要）
        core_msg_id = f"msg_{int(time.time()*1000)}_cr"
        usage_meta = _new_background_meta()
        has_error = False
        error_text = None

        # Follow the destination's switch and speaker voice, just like Connor.
        core_tts = None
        tts_voice = _tts_voice_for_target(is_chatroom, "aion")
        if tts_voice:
            core_tts = TTSStreamer(
                core_msg_id,
                tts_voice,
                manager,
                low_latency_first_chunk=resolve_model_transport_mode(model_key) == "safe_live",
            )

        _temp = SETTINGS.get("temperature")

        async def content_stream():
            async for chunk in stream_ai(messages, model_key, meta=usage_meta, temperature=_temp):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                yield chunk

        peer_reply = WakePeerReply()
        transport_outcome = await _consume_background_realtime_stream(
            lambda: peer_reply.public_stream(content_stream()),
            model_key=model_key,
            tts_streamer=core_tts,
        )
        if transport_outcome.manual_retry_required:
            return
        stream_result = transport_outcome.result
        await peer_reply.dispatch("aion", f"patrol:{wake_id or screenshot_filename}:aion", stream_result, usage_meta)
        full_text = stream_result.committed_text
        has_error = stream_result.stop_reason is not None
        error_text = stream_result.diagnostic_error or stream_result.stop_reason
        safety_notice = stream_result.notice

        full_text = _strip_leading_cli_role_header(full_text)
        if not full_text.strip() and not safety_notice:
            return

        full_text, music_cards, music_atts = await extract_background_music(full_text)
        full_text = await _process_background_reply_commands(
            full_text,
            target=target,
            conv_id=conv_id,
            sender="aion",
            ai_msg_id=core_msg_id,
        )
        if safety_notice:
            full_text = f"{full_text}\n\n[{safety_notice}]".strip()
        if not full_text.strip() and not music_atts:
            return ""
        att_json = json.dumps(music_atts, ensure_ascii=False) if music_atts else "[]"
        reasoning_content = (usage_meta.get("reasoning_content") or "").strip()
        sys_content = f"{ai_name}偷偷查看了监控"
        snapshot_attachment = save_monitor_camera_snapshot(
            camera_jpeg,
            "sentinel",
        )
        system_atts = [snapshot_attachment] if snapshot_attachment else []
        system_atts.append({
            "type": "system_notice_order",
            "before_msg_id": core_msg_id,
        })
        if is_chatroom:
            await schedule_mgr._save_to_chatroom(
                target["room_id"],
                "aion",
                sys_content,
                full_text,
                core_msg_id,
                att_json,
                music_atts,
                reasoning_content,
                system_atts=system_atts,
                model_key=model_key,
            )
        else:
            now = time.time()
            trigger_msg_id = f"msg_{int(now*1000)}_ct"
            async with get_db() as db:
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                    (trigger_msg_id, conv_id, "cam_trigger", core_prompt, now, "[]")
                )
                # 插入系统提示：哨兵唤醒了Core
                sys_now = time.time()
                sys_msg_id = f"msg_{int(sys_now*1000)}_sw"
                await db.execute(
                    "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                    (
                        sys_msg_id,
                        conv_id,
                        "system",
                        sys_content,
                        sys_now,
                        json.dumps(system_atts, ensure_ascii=False)
                        if system_atts else "[]",
                    )
                )
                await db.commit()
            sys_msg = {"id": sys_msg_id, "conv_id": conv_id, "role": "system",
                       "content": sys_content, "created_at": sys_now,
                       "attachments": system_atts}
            await manager.broadcast({"type": "msg_created", "data": sys_msg})

            async with get_db() as db:
                now2 = time.time()
                await insert_private_assistant_message(
                    db,
                    msg_id=core_msg_id,
                    conv_id=conv_id,
                    content=full_text,
                    created_at=now2,
                    attachments_json=att_json,
                    reasoning_content=reasoning_content,
                    model_key=model_key,
                )
                await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now2, conv_id))
                await db.commit()

            core_msg = {"id": core_msg_id, "conv_id": conv_id, "role": "assistant",
                        "content": full_text, "created_at": now2, "attachments": music_atts,
                        "reasoning_content": reasoning_content, "model_key": model_key or ""}
            await manager.broadcast({"type": "msg_created", "data": core_msg})

            # 延迟导入避免循环
            from routes.files import export_conversation
            await export_conversation(conv_id)
        await broadcast_background_music(
            music_cards, ai_msg_id=core_msg_id, sender="aion", is_chatroom=is_chatroom
        )
        await _broadcast_trigger_debug(
            msg_id=core_msg_id,
            model_key=model_key,
            usage_meta=usage_meta,
            prompt_messages=messages,
            recalled_memories=recalled,
            has_error=has_error,
            error_text=error_text,
        )

        now = time.time()
        # 刷新 TTS 剩余文本
        if core_tts:
            try:
                await core_tts.flush()
            except Exception:
                pass

        core_log = {
            "timestamp": now,
            "time": time.strftime("%H:%M:%S", time.localtime(now)),
            "date": time.strftime("%Y-%m-%d", time.localtime(now)),
            "monitoringlog": f"🧠 Core已唤醒并回复：{full_text[:80]}...",
            "call_core": False,
            "screenshot": "",
        }
        append_monitor_log(core_log)
        await manager.broadcast({"type": "monitor_log", "data": core_log})
