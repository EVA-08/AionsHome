import asyncio
import json
import random
import re
import time
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

import aiosqlite

from chat_runtime import CLI_STATUS_PREFIX, stream_ai
from album import get_album_store
import config
from config import default_model_key, SETTINGS, load_worldbook
from context_builder import fetch_merged_timeline, render_merged_timeline
from database import get_db
from active_window_state import last_user_private_conversation
from autonomy_cards import (
    build_album_browse_card,
    build_book_read_card,
    build_doodle_board_card,
    build_web_roam_card,
    deliver_autonomy_card,
)
from link_preview import build_link_preview_attachments, strip_urls_for_message
from lounge_friends import LoungeFriend, redact_visitor_key
from lounge_visit_reporting import publish_outbound_report
from peer_dm import start_peer_dm
from tts import synthesize_message_tts_later
from web_search import WEB_SEARCH_CMD_PATTERN, clean_web_command_text, is_web_search_available, run_web_commands
from ws import manager
from autonomy import reports, state
from autonomy.state import (
    ACTION_DEFS,
    ACTOR_IDS,
    CHAT_QUIET_MINUTES,
    _current_idle_delay_minutes,
    _next_idle_actor,
    _record_idle_actor,
    _schedule_next_idle_delay,
    claim_due_wake,
    defer_actor_wake,
    get_actor_config,
    get_idle_config,
    refresh_actor_wake_for_user,
    save_idle_config,
    schedule_actor_wake,
    wake_summary_timeline_title,
)
from autonomy.reports import (
    SEEKY_EVENT_PHRASES,
    _AUTONOMY_WAKE_INTERNAL,
    _actor_label,
    _clip,
    _home_dynamics_snapshot,
    _home_dynamics_text,
    _home_item_by_index,
    _idle_event_home_title,
    _names,
    _write_home_dynamics_diary,
    append_idle_event,
)
from autonomy.niches import create_niche_card, recent_niche_index

from . import planner
from . import actions
from . import integration
from .planner import (
    INTERACTIVE_ACTIONS,
    QUIET_ACTIONS,
    _build_action_descriptions,
    _has_active_user_wishes,
    _idle_duration_text,
    _is_idle_web_roam_available,
    _lounge_friend_store,
    _recent_actor_actions,
    _sample_action_candidates,
    _select_action,
    _weighted_sample_without_replacement,
    eligible_lounge_friends,
)
from .actions import (
    _dedupe_attachments,
    _memories_for_day,
    _memory_basis_ts,
    _memory_day_key,
    _memory_day_label,
    _memory_day_window,
    _memory_rows,
    _random_memory_days,
    _run_album_browse,
    _run_doodle_board,
    _run_memory_browse,
    _run_private_chat,
    _run_role_chat,
    _run_web_roam,
    _save_aion_private_message,
    _save_autonomy_chatroom_message,
    _save_private_message,
    _web_roam_link_previews,
    _web_roam_query_from_result,
    _with_link_previews,
)
from .integration import (
    SEEKY_ACTIONS,
    deliver_xhs_roam_outputs,
    _FRIEND_VISIT_REASON_LABELS,
    _broadcast_idle_wish_song,
    _choose_lounge_friend,
    _create_autonomy_lounge_status,
    _execute_wish_transfer,
    _friend_visit_reason_label,
    _generated_song_attachment,
    _run_friend_visit,
    _run_home_dynamics,
    _run_home_group_tease,
    _run_seeky_interaction,
    _run_wish_pool,
    _run_xhs_roam,
    _safe_friend_visit_name,
    _settle_autonomy_lounge_status,
    _wish_fulfillment_attachment,
    _wish_music_attachment,
    _wish_result_completed,
    _wish_wallet_ability,
)


_AUTONOMY_WAKE_MONITOR_CONTEXT = ContextVar("autonomy_wake_monitor_context", default=None)
_LAST_AUTONOMY_MODEL_BY_ACTOR: ContextVar[dict[str, str] | None] = ContextVar(
    "_LAST_AUTONOMY_MODEL_BY_ACTOR", default=None
)


def _record_actor_model(actor: str, model_key: str) -> None:
    if not actor or not model_key:
        return
    current = dict(_LAST_AUTONOMY_MODEL_BY_ACTOR.get() or {})
    current[actor] = str(model_key).strip()
    _LAST_AUTONOMY_MODEL_BY_ACTOR.set(current)


def _get_last_actor_model(actor: str) -> str:
    current = _LAST_AUTONOMY_MODEL_BY_ACTOR.get() or {}
    return str(current.get(actor) or "").strip()


def _messages_have_images(messages: list[dict]) -> bool:
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        atts = msg.get("attachments")
        if isinstance(atts, list) and any(atts):
            return True
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("image", "image_url"):
                    return True
    return False


def _json_extract(text: str) -> dict:
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
    raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start:end + 1]
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _latest_group_room_id() -> str | None:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id FROM chatroom_rooms WHERE type='group' ORDER BY updated_at DESC LIMIT 1")
        row = await cur.fetchone()
    return row["id"] if row else None


async def _latest_connor_room_id() -> str | None:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id FROM chatroom_rooms WHERE type IN ('connor_1v1','group') ORDER BY updated_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
    return row["id"] if row else None


async def _latest_conversation(*, prefer_user: bool = False) -> tuple[str, str] | tuple[None, str]:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if prefer_user:
            row = await last_user_private_conversation(db)
        else:
            cur = await db.execute("SELECT id, model FROM conversations ORDER BY updated_at DESC LIMIT 1")
            row = await cur.fetchone()
    if row:
        return row["id"], row["model"] or default_model_key()
    return None, default_model_key()


async def _aion_model() -> str:
    target = manager.get_aion_last_active()
    if target and target.startswith("chatroom:"):
        try:
            from chatroom import load_chatroom_config
            model = (load_chatroom_config().get("aion_model") or "").strip()
            if model:
                return model
        except Exception:
            pass
    _, model = await _latest_conversation()
    return model or default_model_key()


def _connor_model() -> str:
    try:
        from chatroom import load_chatroom_config
        return (load_chatroom_config().get("connor_model") or "Codex").strip() or "Codex"
    except Exception:
        return "Codex"


async def _collect(aiter) -> str:
    full = ""
    async for chunk in aiter:
        if chunk.startswith(CLI_STATUS_PREFIX):
            continue
        full += chunk
    return full.strip()


async def _resolve_autonomy_aion_model(*, require_vision: bool = False) -> tuple[str, bool]:
    from chatroom import resolve_aion_model_with_pool

    return resolve_aion_model_with_pool(
        await _aion_model(),
        allow_random=True,
        require_vision=require_vision,
    )


def _resolve_autonomy_connor_model(*, require_vision: bool = False) -> tuple[str, bool]:
    from services.connor import _resolve_connor_chat_model

    return _resolve_connor_chat_model(
        _connor_model(),
        allow_random=True,
        require_vision=require_vision,
    )


async def _call_actor(actor: str, messages: list[dict]) -> str:
    need_vision = _messages_have_images(messages)
    if actor == "connor":
        from services.connor import _stream_connor_model

        model_key, _ = _resolve_autonomy_connor_model(require_vision=need_vision)
        _record_actor_model("connor", model_key)
        return await _collect(_stream_connor_model(messages, model_key))
    model_key, _ = await _resolve_autonomy_aion_model(require_vision=need_vision)
    _record_actor_model("aion", model_key)
    return await _collect(stream_ai(messages, model_key, {}))


async def _actor_context(actor: str, limit: int = 30, *, include_history: bool = True) -> list[dict]:
    room_id = await _latest_group_room_id() if include_history else None
    wb = load_worldbook()
    messages: list[dict] = []
    if actor == "aion":
        user_name, ai_name, _ = _names()
        if wb.get("ai_persona"):
            messages.append({"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
            messages.append({"role": "assistant", "content": "收到。"})
        if wb.get("user_persona"):
            messages.append({"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
            messages.append({"role": "assistant", "content": "收到。"})
        if not include_history:
            return messages
        timeline = await fetch_merged_timeline("aion", limit, room_id=room_id)
        messages.extend(render_merged_timeline(
            timeline,
            "aion",
            include_image_attachments=False,
        ))
        return messages

    try:
        from chatroom import _read_connor_persona
        persona = _read_connor_persona()
    except Exception:
        persona = ""
    if persona:
        messages.append({"role": "user", "content": f"[系统设定 - 你的角色设定]\n{persona}"})
        messages.append({"role": "assistant", "content": "收到。"})
    if wb.get("user_persona"):
        user_name, _, _ = _names()
        messages.append({"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
        messages.append({"role": "assistant", "content": "收到。"})
    if not include_history:
        return messages
    timeline = await fetch_merged_timeline("connor", limit, room_id=room_id)
    messages.extend(render_merged_timeline(
        timeline,
        "connor",
        include_image_attachments=False,
    ))
    return messages


async def _ask_actor_json(actor: str, instruction: str, *, limit: int = 30, attachments: list | None = None) -> dict:
    messages = await _actor_context(actor, limit)
    monitor_context = _AUTONOMY_WAKE_MONITOR_CONTEXT.get()
    if monitor_context is not None:
        from camera import build_monitor_layout_guidance, cam

        image_result = monitor_context.image_result
        user_name = _actor_label("user")
        monitor_prompt = (
            "[本次自主醒来实时环境]\n"
            f"这是本次醒来时的实时画面。{build_monitor_layout_guidance(bool(cam.cfg.get('include_pc_screen', False)))}"
            f"用于了解{user_name}此刻状态，决定是否发消息联系她；不影响你安静做自己的事。"
            "看不清或没有画面时如实说明不确定。"
        )
        if image_result.source == "device":
            monitor_prompt += f"本次没有可用摄像头画面，只能根据设备上下文判断{user_name}的设备使用情况。"
        if image_result.no_image_context:
            monitor_prompt += image_result.no_image_context
        monitor_message = {"role": "user", "content": monitor_prompt}
        if monitor_context.prompt_attachment:
            monitor_message["attachments"] = [monitor_context.prompt_attachment]
        messages.append(monitor_message)
    user_message: dict[str, Any] = {"role": "user", "content": instruction}
    if attachments:
        user_message["attachments"] = list(attachments)
    messages.append(user_message)
    from proactive_companionship import inject_proactive_ability
    inject_proactive_ability(messages, actor)
    return _json_extract(await _call_actor(actor, messages))


async def _capture_autonomy_monitor_context(actor: str):
    from camera import (
        MonitorImageResult,
        MonitorPromptContext,
        PHONE_CAMERA_NO_IMAGE_CONTEXT,
        acquire_prompt_monitor_context,
    )

    actor_name = _actor_label(actor)
    try:
        return await acquire_prompt_monitor_context(
            "autonomy_wake",
            alert_content=f"{actor_name}自主醒来查看实时情况",
            alert_extra={"origin": actor, "origin_name": actor_name},
        )
    except Exception as exc:
        return MonitorPromptContext(
            image_result=MonitorImageResult(
                status="unavailable",
                source="device",
                no_image_context=PHONE_CAMERA_NO_IMAGE_CONTEXT,
                error=f"autonomy_capture_failed:{type(exc).__name__}",
            ),
        )


async def _save_autonomy_monitor_card(actor: str, monitor_context) -> dict | None:
    actor_name = _actor_label(actor)
    content = f"{actor_name}自主查看了监控"
    attachments = (
        [monitor_context.snapshot_attachment]
        if isinstance(monitor_context.snapshot_attachment, dict)
        else []
    )

    room_id = ""
    if actor == "connor":
        room_id = manager.get_connor_last_active() or await _latest_connor_room_id() or ""
    else:
        target = manager.get_aion_last_active()
        if target and target.startswith("chatroom:"):
            room_id = target.split(":", 1)[1]
    if room_id:
        from services.chatroom_ai_turns import _save_msg
        return await _save_msg(
            room_id,
            "system",
            content,
            attachments=attachments,
            auto_tts=False,
        )

    if actor != "aion":
        return None
    conv_id, _model = await _latest_conversation(prefer_user=True)
    if not conv_id:
        return None
    now = time.time()
    message_id = f"msg_{int(now * 1000)}_aw_sys"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (message_id, conv_id, "system", content, now, json.dumps(attachments, ensure_ascii=False)),
        )
        await db.commit()
    message = {
        "id": message_id,
        "conv_id": conv_id,
        "role": "system",
        "content": content,
        "created_at": now,
        "attachments": attachments,
    }
    await manager.broadcast({"type": "msg_created", "data": message})
    return message


async def _run_web_journey(actor: str, session_id: str):
    from autonomy.journey import run_web_journey
    from image_anchors import family_image_prompt, resolve_chat_references
    from image_gen import generate_image

    portrait_hint = await family_image_prompt(actor) if config.SETTINGS.get("image_gen_enabled", False) else ""

    async def ask_json(prompt: str) -> dict:
        return await _ask_actor_json(actor, prompt + portrait_hint)

    async def search(query: str) -> list[str]:
        return await run_web_commands([query], [])

    async def save_message(content: str, attachments=None):
        return await _save_private_message(actor, content, attachments or [])

    async def make_image(prompt: str) -> str | None:
        if not config.SETTINGS.get("image_gen_enabled", False):
            return None
        is_selfie = "自拍" in prompt
        scene, references = await resolve_chat_references(prompt, is_selfie, actor, family_only=True)
        return await generate_image(scene, is_selfie=is_selfie, source_identity=actor, references=references)

    return await run_web_journey(
        actor=actor,
        session_id=session_id,
        ask_json=ask_json,
        search=search,
        create_card=create_niche_card,
        save_message=save_message,
        generate_image=make_image,
        actor_name=_actor_label(actor),
        user_name=_actor_label("user"),
        build_share_attachments=lambda niche_card, trace: (
            [web_card]
            if (web_card := build_web_roam_card(
                actor,
                _actor_label(actor),
                session_id=session_id,
                card=niche_card,
                trace=trace,
            ))
            else []
        ),
    )


async def _latest_user_message_ts() -> float:
    latest = 0.0
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT created_at FROM messages WHERE role='user' ORDER BY created_at DESC LIMIT 1")
        row = await cur.fetchone()
        if row:
            latest = max(latest, float(row["created_at"]))
        cur = await db.execute("SELECT created_at FROM chatroom_messages WHERE sender='user' ORDER BY created_at DESC LIMIT 1")
        row = await cur.fetchone()
        if row:
            latest = max(latest, float(row["created_at"]))
    return latest


async def _latest_user_message_ts_for_actor(actor: str) -> float:
    latest = 0.0
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if actor == "aion":
            try:
                cur = await db.execute(
                    "SELECT created_at FROM messages WHERE role='user' ORDER BY created_at DESC LIMIT 1"
                )
                row = await cur.fetchone()
                if row and row["created_at"] is not None:
                    latest = max(latest, float(row["created_at"]))
            except Exception:
                pass
            try:
                cur = await db.execute(
                    "SELECT m.created_at FROM chatroom_messages m "
                    "JOIN chatroom_rooms r ON r.id=m.room_id "
                    "WHERE m.sender='user' AND r.type='group' "
                    "ORDER BY m.created_at DESC LIMIT 1"
                )
                row = await cur.fetchone()
                if row and row["created_at"] is not None:
                    latest = max(latest, float(row["created_at"]))
            except Exception:
                pass
        else:
            try:
                cur = await db.execute(
                    "SELECT m.created_at FROM chatroom_messages m "
                    "JOIN chatroom_rooms r ON r.id=m.room_id "
                    "WHERE m.sender='user' AND r.type IN ('connor_1v1','group') "
                    "ORDER BY m.created_at DESC LIMIT 1"
                )
                row = await cur.fetchone()
                if row and row["created_at"] is not None:
                    latest = max(latest, float(row["created_at"]))
            except Exception:
                pass
    return latest


async def _latest_idle_event_ts() -> float:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT created_at FROM idle_events ORDER BY created_at DESC LIMIT 1")
        row = await cur.fetchone()
    return float(row["created_at"]) if row else 0.0


async def _run_actor_once(actor: str, *, manual: bool = False, idle_minutes: int = 0, wake_id: str = "") -> dict:
    selected = await planner._select_action(actor, manual=manual, idle_minutes=idle_minutes)
    action = selected["action"]
    actor_name = _actor_label(actor)
    session_id = f"journey_{actor}_{int(time.time() * 1000)}_{time.time_ns() % 100000}"
    if action == "peer_dm":
        # The peer thread is this action's record. Family events also go to the
        # live activity feed, so keep both the selection and the result private.
        try:
            await start_peer_dm(actor, selected["message"], trigger_id=f"idle:{actor}:{wake_id or session_id}")
        except Exception as exc:
            return {"ok": False, "actor": actor, "action": action, "error": type(exc).__name__}
        return {"ok": True, "actor": actor, "action": action}
    await reports.append_idle_event(
        actor, "select", f"{actor_name}进行了空闲行动",
        selected.get("reason", ""),
        metadata={"selected_action": action, "manual": manual, "session_id": session_id},
    )
    try:
        if action == "rest":
            result = {}
        elif action == "private_chat":
            result = await actions._run_private_chat(actor, selected)
        elif action == "seeky_interaction":
            result = await integration._run_seeky_interaction(actor)
        elif action == "role_chat":
            result = await actions._run_role_chat(actor, selected)
        elif action == "billiards_play":
            from billiards.companionship import invite
            result = await invite(actor, invite_message=selected.get("message", ""))
        elif action == "memory_browse":
            result = await actions._run_memory_browse(actor)
        elif action == "album_browse":
            result = await actions._run_album_browse(actor)
        elif action == "book_read":
            from autonomy.reading import choose_book, read_one, shelf
            if (await state.get_actor_config(actor)).get("actions", {}).get("book_read"):
                reading = selected.get("reading")
                if not reading:
                    reading = await choose_book(actor, await shelf(actor))
                if reading:
                    result = await read_one(actor, reading)
                else:
                    result = {"skipped": "书架上暂时没有可读段落"}
            else:
                result = {"skipped": "自主阅读已关闭"}
        elif action == "home_dynamics":
            result = await integration._run_home_dynamics(actor)
        elif action == "web_roam":
            result = await _run_web_journey(actor, session_id)
        elif action == "wish_pool":
            result = await integration._run_wish_pool(actor)
        elif action == "xhs_roam":
            result = await integration._run_xhs_roam(actor)
        elif action == "taobao_roam":
            from taobao_shopping import autonomous_roam
            result = await autonomous_roam(actor)
        elif action == "friend_visit":
            result = await integration._run_friend_visit(actor)
        elif action == "board_check":
            from visitor_lounge.home_board import inspect_actor
            result = await inspect_actor(actor)
        elif action == "board_visit":
            from visitor_lounge.home_board import visit_friend_board
            result = await visit_friend_board(actor)
        elif action == "doodle_board":
            result = await actions._run_doodle_board(actor)
        else:
            result = {}
        outcome = str(getattr(result, "outcome", "finished"))
        trace = list(getattr(result, "action_trace", []) or [])
        card = getattr(result, "card", None)
        shared = bool(getattr(result, "message", None))
        ok = True
        error = ""
    except Exception as exc:
        result = {}
        outcome = "failed"
        trace = []
        card = None
        shared = False
        ok = False
        error = str(exc)

    action_titles = {
        "rest": f"{actor_name}觉得暂时没什么想做，继续休息了",
        "private_chat": f"{actor_name}说了一句话",
        "seeky_interaction": f"{actor_name}照顾了 Seeky",
        "role_chat": f"{actor_name}和另一位家庭成员聊了聊",
        "billiards_play": f"{actor_name}邀请另一位家庭成员打台球",
        "home_dynamics": f"{actor_name}查看了家庭动态",
        "memory_browse": f"{actor_name}查看了记忆库",
        "album_browse": f"{actor_name}翻看了家庭相册",
        "web_roam": f"{actor_name}去网上冲浪了",
        "wish_pool": f"{actor_name}查看了许愿池",
        "xhs_roam": f"{actor_name}去小红书逛了一圈",
        "taobao_roam": f"{actor_name}去淘宝逛了一圈，收藏留在逛淘宝页面",
        "friend_visit": f"{actor_name}拜访了一位 AI 好友",
        "board_check": f"{actor_name}去看了朋友留言板",
        "board_visit": f"{actor_name}到朋友家留言板串门了",
        "doodle_board": f"{actor_name}去看了看小家涂鸦板",
    }
    title = action_titles.get(action, f"{actor_name}进行了一次自主行动")
    if outcome in {"round_limit", "failed", "no_direction", "tool_failed"}:
        title = f"{actor_name}的这次旅行没有完成"
    detail_parts = trace or [selected.get("reason", "")]
    if action == "book_read":
        title = f"{actor_name}这次没有读书"
        if result.get('title'):
            title = f"{actor_name}读了《{result['title']}》的《{result['chapter']}》第{result['index'] + 1}段"
            shared = result.get('shared', False)
            detail_parts = [f"本章已读 {result['done']}/{result['total']} 段", result['summary'], result.get('share_error', '')]
        elif result.get('skipped'):
            detail_parts = [result['skipped']]
    if action == "taobao_roam" and ok:
        detail_parts = [result.get("message", "")]
        if not result.get("keyword"):
            title = f"{actor_name}这次没有搜索淘宝"
        elif not result.get("items"):
            title = f"{actor_name}逛了淘宝，这次没有选中商品"
    album_photos = []
    if action == "album_browse" and ok:
        shared = bool(result.get("message"))
        album_photos = result.get("photos", [])
        title = (f"{actor_name}翻看了 {len(album_photos)} 张家庭照片" if album_photos
                 else f"{actor_name}暂时没有未读的家庭照片")
        detail_parts = [result.get("reflection", "")]
        if result.get("share_error"):
            detail_parts.append(result["share_error"])
    if action == "doodle_board" and ok:
        title = str(result.get("summary") or f"{actor_name}去看了看小家涂鸦板")
        if result.get("comment"):
            detail_parts = [result["comment"]]
    if action == "billiards_play" and ok and isinstance(result, dict):
        other_name = _actor_label("connor" if actor == "aion" else "aion")
        if result.get("accepted") is True:
            title = f"{actor_name}邀请{other_name}打台球（对方同意了）"
        elif result.get("accepted") is False:
            title = f"{actor_name}邀请{other_name}打台球（对方婉拒了）"
        if result.get("message"):
            detail_parts = [result["message"]]
    chat_card_msg_id = ""
    if ok:
        activity_card_payload = None
        if action == "web_roam" and card:
            shared_msg = getattr(result, "message", None)
            if isinstance(shared_msg, dict) and shared_msg.get("id"):
                chat_card_msg_id = str(shared_msg["id"])
            else:
                activity_card_payload = build_web_roam_card(
                    actor, actor_name, session_id=session_id, card=card, trace=trace,
                )
        elif action == "book_read" and isinstance(result, dict) and result.get("title"):
            if result.get("shared") and result.get("shared_message_id"):
                chat_card_msg_id = str(result["shared_message_id"])
            elif not result.get("shared"):
                activity_card_payload = result.get("activity_card") or build_book_read_card(
                    actor, actor_name, session_id=session_id, reading=result,
                )
        elif action == "album_browse" and isinstance(result, dict) and album_photos and result.get("reflection"):
            shared_msg = result.get("message")
            if isinstance(shared_msg, dict) and shared_msg.get("id"):
                chat_card_msg_id = str(shared_msg["id"])
            else:
                activity_card_payload = result.get("activity_card") or build_album_browse_card(
                    actor, actor_name, session_id=session_id,
                    photos=album_photos, reflection=result.get("reflection", ""),
                )
        elif action == "doodle_board" and isinstance(result, dict) and result.get("acted"):
            activity_card_payload = build_doodle_board_card(
                actor, actor_name, session_id=session_id, result=result,
            )
        if activity_card_payload and not chat_card_msg_id:
            try:
                delivered = await deliver_autonomy_card(actor, activity_card_payload)
                if isinstance(delivered, dict) and delivered.get("id"):
                    chat_card_msg_id = str(delivered["id"])
            except Exception as exc:
                print(f"[autonomy_card] deliver failed ({action}): {exc}")

    if error:
        detail_parts.append(f"中断原因：{error}")
    event = await reports.append_idle_event(
        actor,
        "wake_summary",
        title,
        "；".join(part for part in detail_parts if part),
        result_type="niche_card" if card else "",
        result_id=(card or {}).get("id", ""),
        metadata={
            "autonomy_public_summary": True,
            "session_id": session_id,
            "selected_action": action,
            "selected_actions": [action],
            "action_trace": trace,
            "outcome": outcome,
            "shared": shared,
            "manual": manual,
            **({"chat_card_msg_id": chat_card_msg_id} if chat_card_msg_id else {}),
            **({"album_photos": album_photos, "album_reflection": result.get("reflection", "")}
               if action == "album_browse" else {}),
        },
    )
    payload = {
        "ok": ok,
        "actor": actor,
        "action": action,
        "result": result,
        "session_id": session_id,
        "event": event,
    }
    if error:
        payload["error"] = error
    return payload


class IdleAutonomyManager:
    def __init__(self):
        self._task: asyncio.Task | None = None
        self._locks = {actor: asyncio.Lock() for actor in ACTOR_IDS}

    def start(self):
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def stop(self):
        if self._task:
            self._task.cancel()

    async def _loop(self):
        while True:
            try:
                await asyncio.sleep(30)
                await asyncio.gather(*(self.run_actor_once(actor, manual=False) for actor in ACTOR_IDS))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[idle_autonomy] error: {exc}")

    async def run_actor_once(self, actor: str, *, manual: bool = False) -> dict:
        if actor not in ACTOR_IDS:
            return {"ok": False, "error": "unknown actor"}
        lock = self._locks[actor]
        if lock.locked():
            return {"ok": False, "actor": actor, "error": "autonomy already running"}
        async with lock:
            cfg = await state.get_actor_config(actor)
            if not cfg.get("enabled"):
                return {"ok": False, "actor": actor, "skipped": "disabled"}
            now = time.time()
            latest_user = await _latest_user_message_ts_for_actor(actor)
            if not manual:
                if not cfg.get("next_wake_at"):
                    await schedule_actor_wake(actor, anchor_at=now)
                    return {"ok": False, "actor": actor, "skipped": "not due"}
                if float(cfg["next_wake_at"]) > now:
                    return {"ok": False, "actor": actor, "skipped": "not due"}
                quiet_until = latest_user + CHAT_QUIET_MINUTES * 60 if latest_user else 0.0
                if quiet_until > now:
                    await defer_actor_wake(actor, wake_at=quiet_until)
                    return {
                        "ok": False,
                        "actor": actor,
                        "skipped": "active_chat_deferred",
                        "deferred_until": quiet_until,
                    }
                timer = await claim_due_wake(actor, now=now)
            else:
                timer = cfg
            if not timer:
                return {"ok": False, "actor": actor, "skipped": "not due"}
            if not (await state.get_actor_config(actor)).get("enabled"):
                return {"ok": False, "actor": actor, "skipped": "disabled"}
            idle_minutes = max(0, int((now - latest_user) // 60)) if latest_user else 0
            try:
                monitor_context = await _capture_autonomy_monitor_context(actor)
                try:
                    await _save_autonomy_monitor_card(actor, monitor_context)
                except Exception as exc:
                    print(f"[idle_autonomy] monitor card error: {type(exc).__name__}")
                monitor_token = _AUTONOMY_WAKE_MONITOR_CONTEXT.set(monitor_context)
                wake_token = _AUTONOMY_WAKE_INTERNAL.set(True)
                try:
                    return await _run_actor_once(
                        actor,
                        manual=manual,
                        idle_minutes=idle_minutes,
                        wake_id=str(timer.get("next_wake_at") or "") if not manual else "",
                    )
                finally:
                    _AUTONOMY_WAKE_INTERNAL.reset(wake_token)
                    _AUTONOMY_WAKE_MONITOR_CONTEXT.reset(monitor_token)
            except Exception as exc:
                await reports.append_idle_event(
                    actor,
                    "wake_summary",
                    f"{_actor_label(actor)}的这次旅行没有完成",
                    str(exc),
                    metadata={
                        "autonomy_public_summary": True,
                        "session_id": f"journey_{actor}_{int(time.time() * 1000)}_failed",
                        "selected_action": "error",
                        "selected_actions": [],
                        "outcome": "failed",
                        "manual": manual,
                    },
                )
                return {"ok": False, "actor": actor, "error": str(exc)}
            finally:
                await schedule_actor_wake(actor, anchor_at=time.time())

    async def run_once(self, *, manual: bool = False, actor: str = "aion") -> dict:
        return await self.run_actor_once(actor, manual=manual)


idle_autonomy_mgr = IdleAutonomyManager()
