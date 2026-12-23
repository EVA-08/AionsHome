"""Chatroom ambient-voice listener state, sentinel judgement and reply flow.

Moved verbatim out of ``services.chatroom_ai_turns`` (ticket #89).  The HTTP
submodule only parses requests and maps domain errors; listener state, the
sentinel judgement, duplicate/cooldown gates, notice/prompt text and the
background reply orchestration live here.  No FastAPI imports.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time

from ambient_timeline import format_timeline
from camera import cam
from chatroom import get_chatroom_names, load_chatroom_config
from config import get_sentinel_config
from generation_control import GenerationQueue, spawn_generation_task
from services.chatroom_ai_turns import ChatroomAIError
from services.chatroom_messages import (
    load_room_and_messages as _load_room_and_messages,
    save_message as _save_msg,
)
from services.chatroom_replies import _reply_aion, _reply_connor
from services.chatroom_settings import _clamp_int
from services.connor import _resolve_aion_chat_model, _resolve_connor_chat_model
from ws import manager


# ── Ambient voice (ticket #89) ──────────────────────────────────────────────
#
# Moved verbatim from ``routes.chatroom.legacy``.  The route layer keeps only
# the Pydantic models and HTTP/exception mapping; listener state, sentinel
# judgement, reply orchestration and the notice/prompt text live here.

_AMBIENT_LAST_TRIGGER_BY_ROOM: dict[str, float] = {}


_AMBIENT_GENERATING_ROOMS: set[str] = set()


_AMBIENT_LISTENER_TTL = 18.0


_AMBIENT_ACTIVE_LISTENER: dict = {}


def _ambient_voice_debug_payload(
    *,
    room_id: str,
    transcript: str,
    decision: dict | None = None,
    skipped: str = "",
    forced: bool = False,
    speaker: str = "",
    has_error: bool = False,
    error_text: str | None = None,
) -> dict:
    scfg = get_sentinel_config()
    clean_transcript = _ambient_excerpt(transcript, 900)
    d = decision or {}
    should_wake = bool(d.get("should_wake")) if decision is not None else False
    return {
        "type": "debug",
        "log_kind": "ambient_voice",
        "room_id": room_id,
        "model": scfg.get("model") or "ambient-sentinel",
        "msg_id": f"ambient_{time.time_ns()}",
        "ambient_forced": forced,
        "ambient_skipped": skipped,
        "ambient_should_wake": should_wake,
        "ambient_speaker": speaker,
        "ambient_source": str(d.get("source_label") or d.get("source") or "")[:80],
        "ambient_topic": str(d.get("topic") or "")[:120],
        "ambient_reason": str(d.get("reason") or skipped or "")[:240],
        "ambient_importance": d.get("importance", 0.0) if decision is not None else 0.0,
        "ambient_summary": str(d.get("summary") or "")[:600],
        "ambient_transcript_chars": len(transcript or ""),
        "prompt_messages": [
            {"role": "user", "content": f"ASR 转写：\n{clean_transcript}"}
        ],
        "prompt_count": 1,
        "usage": None,
        "recalled_memories": [],
        "debug_top6": [],
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }


async def _emit_ambient_voice_debug(**kwargs):
    payload = _ambient_voice_debug_payload(**kwargs)
    await manager.broadcast({"type": "debug", "data": payload})
    return payload


def _ambient_listener_prune(now: float | None = None) -> bool:
    global _AMBIENT_ACTIVE_LISTENER
    if not _AMBIENT_ACTIVE_LISTENER:
        return False
    ts = float(_AMBIENT_ACTIVE_LISTENER.get("updated_at") or 0)
    now = now or time.time()
    if now - ts <= _AMBIENT_LISTENER_TTL:
        return False
    _AMBIENT_ACTIVE_LISTENER = {}
    return True


def _ambient_listener_state(now: float | None = None) -> dict:
    _ambient_listener_prune(now)
    if not _AMBIENT_ACTIVE_LISTENER:
        return {"active": False, "ttl_seconds": int(_AMBIENT_LISTENER_TTL)}
    state = dict(_AMBIENT_ACTIVE_LISTENER)
    expires_at = float(state.get("updated_at") or 0) + _AMBIENT_LISTENER_TTL
    state["active"] = True
    state["expires_at"] = expires_at
    state["ttl_seconds"] = int(_AMBIENT_LISTENER_TTL)
    return state


async def _ambient_listener_broadcast():
    await manager.broadcast({"type": "ambient_voice_listener", "data": _ambient_listener_state()})


def _extract_json_object(raw: str | None) -> dict:
    text = (raw or "").strip()
    if not text:
        return {}
    if "```" in text:
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            text = text[start:end]
    try:
        return json.loads(text)
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}") + 1
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end])
        except Exception:
            return {}
    return {}


def _ambient_excerpt(text: str, max_chars: int = 2400) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[-max_chars:]


async def _judge_ambient_voice(transcript: str, timeline: str = "") -> dict:
    from memory import _call_sentinel_text

    scfg = get_sentinel_config()
    if not scfg.get("ready"):
        return {
            "should_wake": False,
            "summary": "",
            "topic": "",
            "reason": "哨兵模型未就绪",
            "importance": 0.0,
        }

    user_name, ai_name, connor_name = get_chatroom_names()
    prompt = (
        "你是 AionsHome 的环境语音哨兵。输入是麦克风的声音分类时间线和 ASR 转写，可能包含误识别、歌词、叹气、宠物/客人背景声、"
        "用户自言自语、朋友聊天，或电脑外放的 AI/TTS 回声。\n"
        "你的任务是判断是否值得让群聊里的一位 AI 自然插一句。请非常克制，避免把无意义碎片交给大模型。\n\n"
        "判定规则：\n"
        "1. 明确话题、有情绪、有决策、有分享欲、在讨论计划/作品/宠物/家庭动态/关系/烦恼/灵感时，可以 should_wake=true。\n"
        "2. 纯噪声、重复歌词、无上下文感叹、很短的嗯啊、明显电视/电脑外放/AI 回复回声、无法判断主题时 should_wake=false。\n"
        "3. 如果适合唤醒，请只提炼去噪后的摘要，不要保留无关口癖，不要把 ASR 错字当成事实。\n"
        "4. 结合时间线判断活动与变化。普通哼歌、唱歌、鼾声通常保持安静；持续咳嗽等明显变化可简短关心。描述实际声音，不做情绪或健康诊断。\n"
        f"5. 当前群聊参与者是：{user_name}、{ai_name}、{connor_name}。摘要描述刚刚听到的活动和谈话。\n\n"
        "严格只输出 JSON，不要加解释。格式：\n"
        "{\"should_wake\": boolean, \"topic\": \"短话题\", \"summary\": \"给大模型看的去噪摘要\", "
        "\"reason\": \"短原因\", \"importance\": 0到1}\n\n"
        f"本轮新增谈话：\n{_ambient_excerpt(transcript) or '无'}\n\n"
        f"最近五分钟（时间顺序）：\n{timeline or '无声音分类记录'}"
    )
    try:
        raw = await _call_sentinel_text(scfg, prompt, timeout=25)
        data = _extract_json_object(raw)
    except Exception as e:
        print(f"[AMBIENT_VOICE] sentinel failed: {e}")
        return {"should_wake": False, "summary": "", "topic": "", "reason": str(e), "importance": 0.0}

    summary = str(data.get("summary") or "").strip()
    topic = str(data.get("topic") or "").strip()
    reason = str(data.get("reason") or "").strip()
    try:
        importance = float(data.get("importance") or 0.0)
    except (TypeError, ValueError):
        importance = 0.0
    return {
        "should_wake": bool(data.get("should_wake")),
        "summary": summary[:600],
        "topic": topic[:120],
        "reason": reason[:240],
        "importance": max(0.0, min(1.0, importance)),
    }


def _ambient_voice_notice(decision: dict, *, forced: bool) -> str:
    kind = "环境语音即时唤醒" if forced else "环境语音触发"
    summary = (decision.get("summary") or "").strip()
    topic = (decision.get("topic") or "").strip()
    lines = [f"{kind}：{summary or topic or '检测到用户刚刚有一段现场谈话'}"]
    if topic and topic not in lines[0]:
        lines.append(f"话题：{topic}")
    return "\n".join(lines)


def _ambient_voice_prompt(decision: dict, *, forced: bool) -> str:
    user_name, ai_name, connor_name = get_chatroom_names()
    summary = (decision.get("summary") or "").strip()
    topic = (decision.get("topic") or "").strip()
    source_label = (decision.get("source_label") or "当前设备麦克风").strip()
    source = "唤醒词触发的即时侦听" if forced else "环境语音哨兵筛选"
    timeline = str(decision.get("timeline") or "").strip()
    participants = [user_name, ai_name]
    if load_chatroom_config().get("connor_enabled", True):
        participants.append(connor_name)
    return (
        "[环境语音]\n"
        f"这是刚刚通过{source_label}听到的现场谈话摘要，来源：{source}。\n"
        f"群聊参与者：{'、'.join(participants)}。\n"
        f"话题：{topic or '未命名话题'}\n"
        f"摘要：{summary or topic}\n\n"
        + (f"最近五分钟（时间顺序）：\n{timeline}\n\n" if timeline else "")
        +
        "请把它当作刚刚发生的生活上下文，自然插一句。不要说明你收到了系统提示，不要复述“环境语音”这个来源。"
    )


async def _run_ambient_voice_reply(
    room_id: str,
    speaker: str,
    decision: dict,
    *,
    model_key: str,
    connor_model_key: str,
    aion_from_pool: bool = False,
    connor_from_pool: bool = False,
    tts_enabled: bool,
    tts_aion_voice: str,
    tts_connor_voice: str,
    forced: bool,
):
    if room_id in _AMBIENT_GENERATING_ROOMS:
        return
    _AMBIENT_GENERATING_ROOMS.add(room_id)
    try:
        room, _ = await _load_room_and_messages(room_id)
        if not room or room.get("type") != "group":
            return

        cam.reset_patrol_timer()

        notice = _ambient_voice_notice(decision, forced=forced)
        await _save_msg(room_id, "system", notice, msg_id=f"cm_{time.time_ns()}_av", auto_tts=False)
        _, msgs = await _load_room_and_messages(room_id)

        context_limit = room.get("context_minutes", 30)
        query_text = decision.get("summary") or decision.get("topic") or ""
        ambient_context = _ambient_voice_prompt(decision, forced=forced)
        _q: asyncio.Queue = GenerationQueue()

        if speaker != "aion" and not load_chatroom_config().get("connor_enabled", True):
            return
        if speaker == "aion":
            await _reply_aion(
                room_id, msgs, context_limit, query_text, model_key, _q,
                tts_enabled=tts_enabled,
                tts_voice=tts_aion_voice,
                ambient_context=ambient_context,
                random_pool=aion_from_pool,
            )
        else:
            await _reply_connor(
                room_id, msgs, context_limit, query_text, _q,
                connor_model_key=connor_model_key,
                tts_enabled=tts_enabled,
                tts_voice=tts_connor_voice,
                ambient_context=ambient_context,
                random_pool=connor_from_pool,
            )
    except Exception as e:
        print(f"[AMBIENT_VOICE] reply failed: {e}")
        import traceback
        traceback.print_exc()
    finally:
        _AMBIENT_GENERATING_ROOMS.discard(room_id)


async def claim_ambient_listener(body) -> dict:
    global _AMBIENT_ACTIVE_LISTENER
    cfg = load_chatroom_config()
    if not cfg.get("ambient_voice_enabled"):
        return {"ok": False, "claimed": False, "reason": "disabled", "listener": _ambient_listener_state()}

    client_id = (body.client_id or "").strip()[:120]
    if not client_id:
        raise ChatroomAIError(400, "client_id is required")

    now = time.time()
    _ambient_listener_prune(now)
    current = _AMBIENT_ACTIVE_LISTENER
    if current and current.get("client_id") != client_id and not body.takeover:
        return {"ok": True, "claimed": False, "reason": "occupied", "listener": _ambient_listener_state(now)}

    changed = (
        not current
        or current.get("client_id") != client_id
        or current.get("source") != (body.source or "browser").strip()[:40]
        or current.get("label") != (body.label or "").strip()[:80]
        or current.get("room_id") != (body.room_id or "").strip()[:120]
    )
    _AMBIENT_ACTIVE_LISTENER = {
        "client_id": client_id,
        "room_id": (body.room_id or "").strip()[:120],
        "source": (body.source or "browser").strip()[:40],
        "label": (body.label or "").strip()[:80],
        "updated_at": now,
    }
    if changed:
        await _ambient_listener_broadcast()
    return {"ok": True, "claimed": True, "listener": _ambient_listener_state(now)}


async def release_ambient_listener(client_id: str) -> dict:
    global _AMBIENT_ACTIVE_LISTENER
    client_id = (client_id or "").strip()
    released = False
    _ambient_listener_prune()
    if client_id and _AMBIENT_ACTIVE_LISTENER.get("client_id") == client_id:
        _AMBIENT_ACTIVE_LISTENER = {}
        released = True
        await _ambient_listener_broadcast()
    return {"ok": True, "released": released, "listener": _ambient_listener_state()}


async def clear_ambient_listener() -> None:
    """Drop the active listener (called when ambient voice is disabled)."""
    global _AMBIENT_ACTIVE_LISTENER
    if _AMBIENT_ACTIVE_LISTENER:
        _AMBIENT_ACTIVE_LISTENER = {}
        await _ambient_listener_broadcast()


async def evaluate_ambient_voice(room_id: str, body) -> dict:
    """当前前端环境侦听：ASR 文本先经哨兵筛选，必要时随机唤醒一位群聊 AI。"""
    cfg = load_chatroom_config()
    if not cfg.get("ambient_voice_enabled"):
        return {"ok": True, "triggered": False, "skipped": "disabled"}

    transcript = _ambient_excerpt(body.transcript, 3000)
    timeline = format_timeline(body.events, utc_offset_minutes=body.utc_offset_minutes)
    if len(transcript) < 4 and not timeline:
        return {"ok": True, "triggered": False, "skipped": "too_short"}

    listener = _ambient_listener_state()
    listener_client_id = (body.listener_client_id or "").strip()
    if listener.get("active") and listener_client_id and listener.get("client_id") != listener_client_id:
        return {
            "ok": True,
            "triggered": False,
            "skipped": "listener_lost",
            "listener": listener,
        }
    if listener.get("active") and not listener_client_id:
        return {
            "ok": True,
            "triggered": False,
            "skipped": "listener_required",
            "listener": listener,
        }
    if not listener.get("active") and listener_client_id:
        return {"ok": True, "triggered": False, "skipped": "listener_expired", "listener": listener}

    room, _ = await _load_room_and_messages(room_id, limit=5)
    if not room:
        return {"ok": False, "triggered": False, "error": "room_not_found"}
    if room.get("type") != "group":
        debug_payload = await _emit_ambient_voice_debug(room_id=room_id, transcript=transcript, skipped="not_group_room")
        return {"ok": True, "triggered": False, "skipped": "not_group_room", "debug": debug_payload}
    if room_id in _AMBIENT_GENERATING_ROOMS:
        debug_payload = await _emit_ambient_voice_debug(room_id=room_id, transcript=transcript, skipped="already_generating")
        return {"ok": True, "triggered": False, "skipped": "already_generating", "debug": debug_payload}

    forced = bool(body.forced)
    source_label = (body.listener_label or body.listener_source or "当前设备麦克风").strip()[:80]
    now = time.time()
    cooldown = _clamp_int(cfg.get("ambient_voice_cooldown_seconds"), 180, 30, 1800)
    last = _AMBIENT_LAST_TRIGGER_BY_ROOM.get(room_id, 0)
    if not forced and last and now - last < cooldown:
        remaining = max(0, int(cooldown - (now - last)))
        debug_payload = await _emit_ambient_voice_debug(
            room_id=room_id,
            transcript=transcript,
            skipped="cooldown",
            decision={
                "should_wake": False,
                "reason": f"冷却中，剩余 {remaining} 秒",
                "importance": 0.0,
                "source_label": source_label,
                "source": (body.listener_source or "").strip()[:40],
            },
        )
        return {
            "ok": True,
            "triggered": False,
            "skipped": "cooldown",
            "cooldown_remaining": remaining,
            "debug": debug_payload,
        }

    if forced:
        decision = {
            "should_wake": True,
            "topic": "即时语音唤醒",
            "summary": transcript[:600],
            "reason": "wake_word",
            "importance": 1.0,
        }
    else:
        decision = await _judge_ambient_voice(transcript, timeline)
    decision["timeline"] = timeline
    decision["source_label"] = source_label
    decision["source"] = (body.listener_source or "").strip()[:40]
    if not forced:
        if not decision.get("should_wake"):
            debug_payload = await _emit_ambient_voice_debug(
                room_id=room_id,
                transcript=transcript,
                decision=decision,
                skipped="sentinel_rejected",
            )
            return {"ok": True, "triggered": False, "decision": decision, "debug": debug_payload}

    speaker = random.choice(["aion", "connor"]) if cfg.get("connor_enabled", True) else "aion"
    debug_payload = await _emit_ambient_voice_debug(
        room_id=room_id,
        transcript=transcript,
        decision=decision,
        forced=forced,
        speaker=speaker,
    )
    _AMBIENT_LAST_TRIGGER_BY_ROOM[room_id] = now
    model_key, aion_from_pool = _resolve_aion_chat_model(body.model, allow_random=True)
    connor_model_key, connor_from_pool = _resolve_connor_chat_model(body.connor_model or cfg.get("connor_model"), allow_random=True)

    spawn_generation_task(_run_ambient_voice_reply(
        room_id,
        speaker,
        decision,
        model_key=model_key,
        connor_model_key=connor_model_key,
        aion_from_pool=aion_from_pool,
        connor_from_pool=connor_from_pool,
        tts_enabled=bool(body.tts_enabled),
        tts_aion_voice=body.tts_aion_voice or "",
        tts_connor_voice=body.tts_connor_voice or "",
        forced=forced,
    ))

    return {
        "ok": True,
        "triggered": True,
        "speaker": speaker,
        "decision": decision,
        "forced": forced,
        "debug": debug_payload,
    }
