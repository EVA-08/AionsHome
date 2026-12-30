"""
摄像头唤醒：Core 与 peer 唤醒、``[CAM_CHECK]`` 取图与受限检查。

哨兵分析、布局提示与分发策略位于 ``sentinel`` 子模块；采集与监控循环
位于 ``capture`` / ``monitor``。
"""

import asyncio
import json
import re
import time

import aiosqlite

from active_window_state import last_user_private_conversation
from chat_runtime import CLI_STATUS_PREFIX, stream_ai
from config import (
    SETTINGS,
    load_worldbook,
)
from database import get_db
from phone_camera import phone_camera
from tts import TTSStreamer
from web_search import WebCommandStreamFilter
from ws import manager

from .availability import (
    camera_unavailable_reason,
    unavailable_monitor_result,
    unavailable_prompt_context,
)
from .capture import save_monitor_camera_snapshot, save_monitor_screenshot
from .logs import (
    append_monitor_log,
    async_get_last_aion_timeline_user_msg_time,
    read_logs_since,
)
from .sentinel import (
    build_monitor_alert_data,
    build_monitor_layout_guidance,
    resolve_sentinel_wake_targets,
)
from .types import (
    MonitorImageResult,
    MonitorPromptContext,
    PHONE_CAMERA_NO_IMAGE_CONTEXT,
    resolve_monitor_cam as _monitor_cam,
)
from .wake_core import WakeCoreMixin


class WakeMixin(WakeCoreMixin):
    async def _handle_monitor_no_image(self, image_result):
        """Keep the patrol notification flow alive without inventing a picture."""
        last_user_ts = await async_get_last_aion_timeline_user_msg_time(None)
        recent_logs = read_logs_since(time.time() - 3600 * 6)
        error = image_result.error or image_result.status or "unknown"
        monitoring_log = (
            f"{image_result.no_image_context or PHONE_CAMERA_NO_IMAGE_CONTEXT}\n"
            f"本次哨兵巡逻取图结果：{error}。"
        )
        wake_targets = resolve_sentinel_wake_targets(
            True,
            self.cfg.get("wake_mode", "aion"),
            "main_ai",
        )
        now = time.time()
        log_entry = {
            "timestamp": now,
            "time": time.strftime("%H:%M:%S", time.localtime(now)),
            "date": time.strftime("%Y-%m-%d", time.localtime(now)),
            "monitoringlog": monitoring_log,
            "summary": "本次外出监控没有成功取得手机摄像头画面。",
            "call_core": True,
            "core_reason": "监控事件已触发，但手机画面获取失败，需要明确告知用户。",
            "camera_observation": "无图像附件，无法观察。",
            "device_activity": "",
            "inference": "不得根据缺失画面推断用户状态。",
            "confidence": "low",
            "screenshot": "",
            "sentinel_wake_target": "main_ai",
            "final_wake_targets": wake_targets,
            "wake_reason": "取图失败时沿用主 AI 安全回退。",
            "wake_confidence": "low",
        }
        append_monitor_log(log_entry)
        await manager.broadcast({"type": "monitor_log", "data": log_entry})
        await self._wake_core_targets(
            wake_targets,
            monitoring_log,
            last_user_ts,
            log_entry["summary"],
            log_entry["core_reason"],
            recent_logs,
            "",
            wake_id=image_result.request_id or str(now),
        )


    async def _resolve_actor_target(self, actor: str) -> dict | None:
        actor = "connor" if actor == "connor" else "aion"
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            if actor == "aion":
                active = manager.get_aion_last_active()
                if active and active.startswith("chatroom:"):
                    room_id = active.split(":", 1)[1]
                    cur = await db.execute(
                        "SELECT id, type FROM chatroom_rooms WHERE id=? AND type='group'",
                        (room_id,),
                    )
                    room = await cur.fetchone()
                    if room:
                        return {
                            "type": "chatroom",
                            "room_id": room["id"],
                            "room_type": room["type"],
                        }
                conv = await last_user_private_conversation(db)
                return (
                    {"type": "private", "conv_id": conv["id"]}
                    if conv else None
                )

            active_room_id = manager.get_connor_last_active()
            if active_room_id:
                cur = await db.execute(
                    "SELECT id, type FROM chatroom_rooms "
                    "WHERE id=? AND type IN ('group','connor_1v1')",
                    (active_room_id,),
                )
                room = await cur.fetchone()
                if room:
                    return {
                        "type": "chatroom",
                        "room_id": room["id"],
                        "room_type": room["type"],
                    }
            cur = await db.execute(
                "SELECT id, type FROM chatroom_rooms "
                "WHERE type='connor_1v1' ORDER BY updated_at DESC LIMIT 1"
            )
            room = await cur.fetchone()
            return (
                {
                    "type": "chatroom",
                    "room_id": room["id"],
                    "room_type": room["type"],
                }
                if room else None
            )


    async def _call_core_for_actor(
        self,
        actor: str,
        target: dict,
        *args,
        **kwargs,
    ):
        if actor == "connor":
            return await self._call_connor_core(target, *args, **kwargs)
        return await self._call_core(*args, target_override=target, **kwargs)


    async def _wake_core_targets(self, actors: list[str], *args, **kwargs) -> dict:
        ordered_actors = [a for a in ("aion", "connor") if a in actors]
        targets = {
            actor: await self._resolve_actor_target(actor)
            for actor in ordered_actors
        }
        results: dict[str, dict] = {}

        async def wake_one(actor: str):
            target = targets.get(actor)
            if not target:
                results[actor] = {"ok": False, "error": "没有可用的回复窗口"}
                return
            try:
                await self._call_core_for_actor(actor, target, *args, **kwargs)
                results[actor] = {"ok": True, "target": target}
                try:
                    from user_mood_status import mark_mood_status_responded
                    await mark_mood_status_responded()
                except Exception:
                    pass
            except Exception as exc:
                print(f"[Monitor] 唤醒 {actor} 失败: {exc}")
                results[actor] = {
                    "ok": False,
                    "target": target,
                    "error": str(exc),
                }

        same_group = (
            len(ordered_actors) == 2
            and targets.get("aion")
            and targets.get("connor")
            and targets["aion"].get("type") == "chatroom"
            and targets["connor"].get("type") == "chatroom"
            and targets["aion"].get("room_type") == "group"
            and targets["connor"].get("room_type") == "group"
            and targets["aion"].get("room_id") == targets["connor"].get("room_id")
        )
        if same_group:
            for actor in ordered_actors:
                await wake_one(actor)
        else:
            await asyncio.gather(*(wake_one(actor) for actor in ordered_actors))
        return results


def _phone_result_to_monitor(
    result,
    *,
    force_pc_screen: bool = False,
    phone_screen_after: float | None = None,
) -> MonitorImageResult:
    import cv2
    import numpy as np

    if result.status == "ready" and result.path and result.path.is_file():
        try:
            payload = result.path.read_bytes()
        except OSError as error:
            return MonitorImageResult(
                status="unavailable",
                source="phone",
                request_id=result.request_id,
                no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
                error=f"read_failed:{type(error).__name__}",
            )
        if payload:
            frame = cv2.imdecode(
                np.frombuffer(payload, dtype=np.uint8),
                cv2.IMREAD_COLOR,
            )
            if frame is None or frame.size == 0:
                return MonitorImageResult(
                    status="unavailable",
                    source="phone",
                    request_id=result.request_id,
                    no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
                    error="jpeg_decode_failed",
                )
            combined = _monitor_cam()._combine_with_screen(
                frame,
                force_pc_screen=force_pc_screen,
                phone_screen_after=phone_screen_after,
            )
            ok, encoded = cv2.imencode(
                ".jpg",
                combined,
                [cv2.IMWRITE_JPEG_QUALITY, 82],
            )
            if not ok:
                return MonitorImageResult(
                    status="unavailable",
                    source="phone",
                    request_id=result.request_id,
                    no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
                    error="combined_jpeg_encode_failed",
                )
            return MonitorImageResult(
                status="ready",
                source="phone",
                jpeg=encoded.tobytes(),
                camera_jpeg=payload,
                request_id=result.request_id,
            )
    return MonitorImageResult(
        status=result.status,
        source="phone",
        request_id=result.request_id,
        no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
        error=result.error,
    )


async def acquire_monitor_image(
    reason: str,
    *,
    force_pc_screen: bool = False,
    timeout_seconds: float = 45.0,
    retry_after_seconds: float = 15.0,
) -> MonitorImageResult:
    if camera_unavailable_reason():
        return unavailable_monitor_result()
    if _monitor_cam().cfg.get("active_source", "local") == "phone":
        phone_screen_requested_at = time.time()
        try:
            result = await phone_camera.request_capture(
                reason,
                manager.send_to_client,
                timeout_seconds=timeout_seconds,
                retry_after_seconds=retry_after_seconds,
                mute_alert_sound=_monitor_cam().is_alert_sound_muted(),
            )
        except RuntimeError as error:
            return MonitorImageResult(
                status="unavailable",
                source="phone",
                no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
                error=str(error),
            )
        if result.status == "ready":
            from phone_screen import wait_for_phone_screen_after
            await wait_for_phone_screen_after(
                phone_screen_requested_at,
                timeout_seconds=min(10.0, timeout_seconds),
            )
        return _phone_result_to_monitor(
            result,
            force_pc_screen=force_pc_screen,
            phone_screen_after=phone_screen_requested_at,
        )

    jpg, camera_jpg = _monitor_cam().get_capture_jpegs(force_pc_screen=force_pc_screen)
    if jpg:
        return MonitorImageResult(
            status="ready",
            source="camera",
            jpeg=jpg,
            camera_jpeg=camera_jpg,
        )
    jpg = _monitor_cam().get_screen_only_jpeg(force_pc_screen=force_pc_screen)
    if jpg:
        return MonitorImageResult(status="ready", source="device", jpeg=jpg)
    return MonitorImageResult(status="unavailable", source="device")


async def acquire_prompt_monitor_context(
    reason: str,
    *,
    alert_content: str,
    alert_extra: dict | None = None,
) -> MonitorPromptContext:
    """Play the standard monitor alert and capture one fresh model context."""
    if camera_unavailable_reason():
        return unavailable_prompt_context()
    await manager.broadcast({
        "type": "monitor_alert",
        "data": build_monitor_alert_data(alert_content, **(alert_extra or {})),
    })

    if _monitor_cam().cfg.get("active_source", "local") == "phone":
        image_result = await acquire_monitor_image(reason)
    else:
        phone_screen_requested_at = time.time()
        from phone_screen import wait_for_phone_screen_after
        await wait_for_phone_screen_after(phone_screen_requested_at)
        jpg_bytes, camera_jpeg = _monitor_cam().get_capture_jpegs(
            phone_screen_after=phone_screen_requested_at,
        )
        if jpg_bytes:
            image_result = MonitorImageResult(
                status="ready",
                source="camera",
                jpeg=jpg_bytes,
                camera_jpeg=camera_jpeg,
            )
        else:
            jpg_bytes = _monitor_cam().get_screen_only_jpeg(
                phone_screen_after=phone_screen_requested_at,
            )
            image_result = (
                MonitorImageResult(status="ready", source="device", jpeg=jpg_bytes)
                if jpg_bytes else MonitorImageResult(status="unavailable", source="device")
            )

    prompt_attachment = ""
    payload = bytes(image_result.jpeg or b"")
    if payload:
        safe_reason = re.sub(r"[^A-Za-z0-9_-]+", "_", str(reason or "capture"))[:40]
        filename = f"monitor_{safe_reason}_{time.time_ns()}.jpg"
        save_monitor_screenshot(payload, filename)
        prompt_attachment = f"/screenshots/{filename}"

    return MonitorPromptContext(
        image_result=image_result,
        prompt_attachment=prompt_attachment,
        snapshot_attachment=save_monitor_camera_snapshot(
            image_result.camera_jpeg,
            reason,
        ),
    )


def acquire_monitor_image_sync(
    reason: str,
    *,
    send_command=None,
    should_continue=None,
    force_pc_screen: bool = False,
    timeout_seconds: float = 45.0,
    retry_after_seconds: float = 15.0,
) -> MonitorImageResult:
    if camera_unavailable_reason():
        return unavailable_monitor_result()
    if _monitor_cam().cfg.get("active_source", "local") == "phone":
        phone_screen_requested_at = time.time()
        if send_command is None:
            if _monitor_cam()._loop is None:
                return MonitorImageResult(
                    status="unavailable",
                    source="phone",
                    no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
                    error="event_loop_unavailable",
                )

            def send_command(client_id, event):
                future = asyncio.run_coroutine_threadsafe(
                    manager.send_to_client(client_id, event),
                    _monitor_cam()._loop,
                )
                return future.result(timeout=5)

        try:
            result = phone_camera.request_capture_sync(
                reason,
                send_command,
                timeout_seconds=timeout_seconds,
                retry_after_seconds=retry_after_seconds,
                should_continue=should_continue,
                mute_alert_sound=_monitor_cam().is_alert_sound_muted(),
            )
        except RuntimeError as error:
            return MonitorImageResult(
                status="unavailable",
                source="phone",
                no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
                error=str(error),
            )
        if result.status == "ready":
            from phone_screen import wait_for_phone_screen_after_sync
            wait_for_phone_screen_after_sync(
                phone_screen_requested_at,
                timeout_seconds=min(10.0, timeout_seconds),
                should_continue=should_continue,
            )
        return _phone_result_to_monitor(
            result,
            force_pc_screen=force_pc_screen,
            phone_screen_after=phone_screen_requested_at,
        )

    jpg, camera_jpg = _monitor_cam().get_capture_jpegs(force_pc_screen=force_pc_screen)
    if jpg:
        return MonitorImageResult(
            status="ready",
            source="camera",
            jpeg=jpg,
            camera_jpeg=camera_jpg,
        )
    jpg = _monitor_cam().get_screen_only_jpeg(force_pc_screen=force_pc_screen)
    if jpg:
        return MonitorImageResult(status="ready", source="device", jpeg=jpg)
    return MonitorImageResult(status="unavailable", source="device")


async def perform_cam_check(conv_id: str, model_key: str):
    """Core 在聊天中主动请求查看监控画面：截图 → 发给 Core → 保存为新消息"""
    image_result = await acquire_monitor_image(
        "ai_cam_check",
        force_pc_screen=True,
    )
    jpg_bytes = image_result.jpeg
    frame_source = image_result.source
    fname = None

    if jpg_bytes:
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"cam_check_{ts}_{time.time_ns()}.jpg"
        save_monitor_screenshot(jpg_bytes, fname)

    wb = load_worldbook()
    user_name = wb.get("user_name") or "用户"
    ai_name = wb.get("ai_name") or "AI"

    # 构建人设前缀
    prefix = []
    if wb.get("ai_persona"):
        prefix.append({"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
        prefix.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})
    if wb.get("user_persona"):
        prefix.append({"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
        prefix.append({"role": "assistant", "content": "收到，我会记住你的信息。"})

    # 获取最近对话上下文（统一时间线：合并私聊 + 群聊消息）
    from context_builder import fetch_merged_timeline, render_merged_timeline
    merged = await fetch_merged_timeline("aion", 6, conv_id=conv_id)
    recent = render_merged_timeline(
        merged,
        "aion",
        include_image_attachments=False,
    )

    layout_guidance = build_monitor_layout_guidance(
        bool(_monitor_cam().cfg.get("include_pc_screen", False))
    )

    cam_prompt = (
        f"你刚才想看看{user_name}在干什么，这是系统抓取的实时监控画面。"
        f"{layout_guidance}如果没有CAMERA VIEW，就只根据设备上下文说明设备使用情况，不要推断身体位置。"
        f"请根据画面内容，自然地描述你看到的情况并和{user_name}互动。"
        f"不需要再说\"让我看看\"之类的话，直接说你看到了什么。"
    )
    if frame_source == "device":
        if _monitor_cam().cfg.get("include_pc_screen", False):
            cam_prompt += "本次没有可用摄像头画面，系统改用电脑桌面和/或手机屏幕截图。"
        else:
            cam_prompt += "本次没有可用摄像头画面，仅附带了手机屏幕设备上下文。"
    if image_result.no_image_context:
        cam_prompt += image_result.no_image_context
    try:
        from health_context import build_heart_rate_prompt_block
        cam_prompt += await build_heart_rate_prompt_block(user_name)
    except Exception:
        pass
    from capabilities import build_band_note_ability_text
    passive_band_ability = build_band_note_ability_text(user_name, passive=True)
    passive_band_messages = []
    if passive_band_ability:
        passive_band_messages = [
            {"role": "user", "content": f"[系统能力]\n{passive_band_ability}"},
            {"role": "assistant", "content": "收到，需要时我会使用手环纸条提醒。"},
        ]
    cam_message = {"role": "user", "content": cam_prompt}
    if fname:
        cam_message["attachments"] = [f"/screenshots/{fname}"]
    messages = prefix + recent + passive_band_messages + [cam_message]
    from proactive_companionship import inject_proactive_ability
    inject_proactive_ability(messages, "aion")
    from autonomy.state import inject_autonomy_ability
    await inject_autonomy_ability(messages, "aion")
    from app_supervision_ai import inject_app_supervision_context
    inject_app_supervision_context(messages)
    from desktop_presence import inject_desktop_presence_ability
    inject_desktop_presence_ability(messages, user_name)

    # 预生成 msg_id（TTS 分段文件命名需要）
    msg_id = f"msg_{int(time.time()*1000)}_cc"
    from schedule import (
        _broadcast_trigger_debug,
        _consume_background_stream,
        _new_background_meta,
        _process_background_reply_commands,
        broadcast_background_music,
        extract_background_music,
    )
    usage_meta = _new_background_meta()
    has_error = False
    error_text = None

    # TTS：检查是否有前端开了 TTS
    cam_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            cam_tts = TTSStreamer(msg_id, tts_voice, manager)

    cam_command_filter = WebCommandStreamFilter()
    _temp = SETTINGS.get("temperature")

    async def content_stream():
        async for chunk in stream_ai(messages, model_key, meta=usage_meta, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            yield chunk

    stream_result = await _consume_background_stream(
        content_stream(),
        cam_command_filter,
        cam_tts,
    )
    full_text = stream_result.committed_text
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    safety_notice = stream_result.notice

    if not full_text.strip() and not safety_notice:
        return

    full_text, music_cards, music_atts = await extract_background_music(full_text)
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "private"},
        conv_id=conv_id,
        sender="aion",
        ai_msg_id=msg_id,
    )
    if safety_notice:
        full_text = f"{full_text}\n\n[{safety_notice}]".strip()
    att_json = json.dumps(music_atts, ensure_ascii=False) if music_atts else "[]"
    reasoning_content = (usage_meta.get("reasoning_content") or "").strip()
    snapshot_attachment = save_monitor_camera_snapshot(
        image_result.camera_jpeg,
        "cam_check",
    )
    system_atts = [snapshot_attachment] if snapshot_attachment else []
    system_atts.append({
        "type": "system_notice_order",
        "before_msg_id": msg_id,
    })
    # 插入系统提示：查看了监控画面
    sys_now = time.time()
    sys_msg_id = f"msg_{int(sys_now*1000)}_cc_sys"
    sys_content = f"{ai_name}查看了监控画面"
    async with get_db() as db:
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

    from chatroom import insert_private_assistant_message
    now = time.time()
    async with get_db() as db:
        await insert_private_assistant_message(
            db,
            msg_id=msg_id,
            conv_id=conv_id,
            content=full_text,
            created_at=now,
            attachments_json=att_json,
            reasoning_content=reasoning_content,
            model_key=model_key,
        )
        await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conv_id))
        await db.commit()

    ai_msg = {"id": msg_id, "conv_id": conv_id, "role": "assistant",
              "content": full_text, "created_at": now, "attachments": music_atts,
              "reasoning_content": reasoning_content, "model_key": model_key or ""}
    await manager.broadcast({"type": "msg_created", "data": ai_msg})
    await broadcast_background_music(
        music_cards, ai_msg_id=msg_id, sender="aion", is_chatroom=False
    )
    await _broadcast_trigger_debug(
        msg_id=msg_id,
        model_key=model_key,
        usage_meta=usage_meta,
        prompt_messages=messages,
        recalled_memories=[],
        has_error=has_error,
        error_text=error_text,
    )

    # 刷新 TTS 剩余文本
    if cam_tts:
        try:
            await cam_tts.flush()
        except Exception:
            pass

    from routes.files import export_conversation
    await export_conversation(conv_id)
