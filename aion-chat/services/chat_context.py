"""Private-chat model resolution and post-reply context workflow.

Owns the fixed-route / random-pool model resolution used by private chat and the
follow-up passes that run after a reply: active memory search, web search, POI,
device activity and monitoring checks.  No FastAPI import lives here; SQL goes
through ``repositories.chat_context_repository`` and shared helpers.
"""

from __future__ import annotations

import asyncio
import json
import re
import time

from active_memory_search import (
    MemorySearchRequest,
    continue_memory_search,
    extract_memory_search_requests,
    format_memory_search_context,
    search_actor_memories,
)
from ai_providers import CLI_STATUS_PREFIX, stream_ai
from band_commands import with_band_vibration_attachment
from camera import CAM_CHECK_CMD
from capabilities import is_capability_enabled
from chatroom import insert_private_assistant_message, pick_random_model_from_pool
from config import SETTINGS, load_worldbook, model_catalog_entries, resolve_model_key
from context_builder import build_ability_block, strip_tool_commands
from database import get_db
from generation_control import spawn_generation_task
from repositories import chat_context_repository as repository
from schedule import ALARM_CMD, MONITOR_CMD, REMINDER_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD
from stream_reply import resolve_stream_failure
from tts import TTSStreamer
from web_search import (
    WEB_EXTRACT_CMD_PATTERN,
    WEB_SEARCH_CMD_PATTERN,
    clean_web_command_text,
)
from services.chat_followup_checks import (
    _web_search_sys_msg,
    perform_activity_check,
    perform_poi_check,
    perform_web_search_check,
)
from ws import manager

META_TAG_PATTERN = re.compile(r'\s*<meta>.*?</meta>', re.DOTALL)
ORPHAN_HOME_ARGS_PATTERN = re.compile(
    r'(?im)^\s*[^\n\[]+\|(?:mode|hvac_mode|temperature|temp|fan_mode|fan|swing_mode|swing)\s*=[^\n\]]*\]?\s*$'
)
TRANSFER_CMD_PATTERN = re.compile(r'\[转账[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]')
ACTIVITY_CHECK_PATTERN = re.compile(r'\[查看动态:(\d+)\]')
POI_SEARCH_PATTERN = re.compile(r'\[POI_SEARCH:([^\]]+)\]')


async def export_conversation(conv_id: str) -> None:
    """Delegate to the chat exporter without importing a route module at load time."""
    from routes.files import export_conversation as _export

    await _export(conv_id)


def _resolve_private_chat_model(fixed_model: str | None, *, allow_random: bool = True) -> tuple[str, bool]:
    resolved_fixed = resolve_model_key(fixed_model)
    if allow_random:
        picked = pick_random_model_from_pool("aion", available_models=model_catalog_entries())
        if picked:
            return resolve_model_key(picked), True
    return resolved_fixed, False


def _private_memory_search_requests(text: str) -> list[MemorySearchRequest]:
    """Return memory requests even when the model adds a natural preface."""
    _cleaned, requests = extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )
    return requests


def _private_memory_search_parse(
    text: str,
) -> tuple[str, list[MemorySearchRequest]]:
    return extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )


def _visible_ai_text(text: str) -> str:
    """Clean local tool protocol tags from text that is shown/saved as a chat reply."""
    if not text:
        return ""

    transfers: list[str] = []

    def _hold_transfer(match: re.Match) -> str:
        transfers.append(match.group(0))
        return f"__AION_TRANSFER_{len(transfers) - 1}__"

    cleaned = TRANSFER_CMD_PATTERN.sub(_hold_transfer, text)
    cleaned = strip_tool_commands(cleaned)
    for pat in (ALARM_CMD, REMINDER_CMD, MONITOR_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD):
        cleaned = pat.sub("", cleaned)
    cleaned = ORPHAN_HOME_ARGS_PATTERN.sub("", cleaned)
    cleaned = META_TAG_PATTERN.sub("", cleaned).strip()

    for idx, transfer in enumerate(transfers):
        cleaned = cleaned.replace(f"__AION_TRANSFER_{idx}__", transfer)
    return cleaned.strip()


# ── 监控检查（服务端延迟触发，不依赖前端 API 调用） ─────
_cam_check_active: set[str] = set()          # 去重：同一时间只允许一个 cam check


async def perform_cam_check(conv_id: str, model_key: str):
    """Defer the cv2-dependent camera import to the call site (#94).

    Keeping this thin wrapper on the module preserves the existing patch point
    while ``camera`` itself stays importable without the optional camera group.
    """
    from camera import perform_cam_check as _perform_cam_check

    return await _perform_cam_check(conv_id, model_key)


def start_cam_check(conv_id: str, model_key: str) -> bool:
    """Begin a cam check unless one is already running for this conversation."""
    if conv_id in _cam_check_active:
        return False
    _cam_check_active.add(conv_id)
    spawn_generation_task(_guarded_cam_check(conv_id, model_key))
    return True


async def _delayed_cam_check(conv_id: str, model_key: str, delay: float = 5.0):
    """服务端延迟后直接执行监控查看，避免多客户端重复触发"""
    await asyncio.sleep(delay)
    if conv_id in _cam_check_active:
        return  # 已有一个在进行中
    _cam_check_active.add(conv_id)
    try:
        await perform_cam_check(conv_id, model_key)
    finally:
        _cam_check_active.discard(conv_id)


async def _guarded_cam_check(conv_id: str, model_key: str):
    try:
        await perform_cam_check(conv_id, model_key)
    finally:
        _cam_check_active.discard(conv_id)


# ── 回复后条件触发的后续流程：触发条件与分发 ─────────
def extract_followup_triggers(full_text: str) -> tuple[str, dict]:
    """识别并剥离回复中的后续流程指令，返回清理后的文本与触发状态。

    检测顺序与剥离顺序必须与搬移前的内联实现一致，以保证可见回复与持久化
    状态不变。
    """
    cam_triggered = CAM_CHECK_CMD in full_text
    if cam_triggered:
        full_text = full_text.replace(CAM_CHECK_CMD, "").strip()

    activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
    activity_n = 0
    if activity_match:
        try:
            activity_n = int(activity_match.group(1))
        except (ValueError, IndexError):
            activity_n = 6
        activity_n = max(1, min(12, activity_n)) if activity_n > 0 else 6
        full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text).strip()

    web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
    web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
    if web_search_matches or web_extract_matches:
        full_text = clean_web_command_text(full_text)

    poi_matches = POI_SEARCH_PATTERN.findall(full_text)
    if poi_matches:
        full_text = POI_SEARCH_PATTERN.sub("", full_text).strip()

    return full_text, {
        "cam_triggered": cam_triggered,
        "activity_n": activity_n,
        "web_search_matches": web_search_matches,
        "web_extract_matches": web_extract_matches,
        "poi_matches": poi_matches,
    }


async def dispatch_followup_triggers(
    triggers: dict,
    *,
    conv_id: str,
    model_key: str,
    ai_msg_id: str,
    queue: asyncio.Queue,
) -> None:
    """按原顺序推送后续流程事件并启动后台追加回复。"""
    if triggers["cam_triggered"]:
        from camera import build_monitor_alert_data

        cam_data = build_monitor_alert_data('监控查看', type='cam_check', conv_id=conv_id, model_key=model_key, msg_id=ai_msg_id)
        await queue.put(cam_data)
        await manager.broadcast({"type": "cam_check", "data": cam_data})
        spawn_generation_task(_delayed_cam_check(conv_id, model_key), background=True)

    if triggers["poi_matches"]:
        poi_matches = triggers["poi_matches"]
        poi_data = {'type': 'poi_search', 'conv_id': conv_id, 'categories': poi_matches, 'msg_id': ai_msg_id}
        await queue.put(poi_data)
        await manager.broadcast({"type": "poi_search", "data": poi_data})
        spawn_generation_task(perform_poi_check(conv_id, model_key, poi_matches), background=True)

    if triggers["web_search_matches"] or triggers["web_extract_matches"]:
        web_search_matches = triggers["web_search_matches"]
        web_extract_matches = triggers["web_extract_matches"]
        web_data = {
            'type': 'web_search',
            'conv_id': conv_id,
            'searches': web_search_matches,
            'extracts': web_extract_matches,
            'msg_id': ai_msg_id,
        }
        await queue.put(web_data)
        await manager.broadcast({"type": "web_search", "data": web_data})
        await _web_search_sys_msg(conv_id, web_search_matches, web_extract_matches, after_msg_id=ai_msg_id)
        spawn_generation_task(perform_web_search_check(conv_id, model_key, web_search_matches, web_extract_matches), background=True)

    if triggers["activity_n"] > 0:
        activity_n = triggers["activity_n"]
        activity_data = {'type': 'activity_check', 'conv_id': conv_id, 'n': activity_n, 'msg_id': ai_msg_id}
        await queue.put(activity_data)
        await manager.broadcast({"type": "activity_check", "data": activity_data})
        spawn_generation_task(perform_activity_check(conv_id, model_key, activity_n), background=True)


def _private_memory_status_text(worldbook: dict) -> str:
    return f"{worldbook.get('ai_name') or 'AI'}正在翻找记忆……"


def _private_memory_completed_text(worldbook: dict) -> str:
    return f"{worldbook.get('ai_name') or 'AI'}翻找了记忆"


async def _complete_private_memory_search_status(
    conv_id: str, msg_id: str, worldbook: dict
) -> None:
    if not conv_id or not msg_id:
        return
    content = _private_memory_completed_text(worldbook)
    async with get_db() as db:
        await repository.update_system_message_content(
            db, msg_id=msg_id, conv_id=conv_id, content=content
        )
        row = await repository.get_system_message(db, msg_id=msg_id, conv_id=conv_id)
        await db.commit()
    if not row:
        return
    try:
        attachments = json.loads(row[1] or "[]")
    except (TypeError, json.JSONDecodeError):
        attachments = []
    await manager.broadcast({
        "type": "msg_updated",
        "data": {
            "id": msg_id,
            "conv_id": conv_id,
            "role": "system",
            "content": content,
            "created_at": row[0],
            "attachments": attachments,
        },
    })


async def _save_private_memory_preface(
    conv_id: str, msg_id: str, content: str
) -> None:
    now = time.time()
    async with get_db() as db:
        await repository.insert_message(
            db,
            msg_id=msg_id,
            conv_id=conv_id,
            role="assistant",
            content=content,
            created_at=now,
            attachments_json="[]",
        )
        await repository.touch_conversation(db, conv_id, now)
        await db.commit()
    await manager.broadcast({
        "type": "msg_created",
        "data": {
            "id": msg_id, "conv_id": conv_id, "role": "assistant",
            "content": content, "created_at": now, "attachments": [],
        },
    })


async def _private_memory_search_sys_msg(
    conv_id: str, *, after_msg_id: str | None = None
) -> str:
    wb = load_worldbook()
    text = _private_memory_status_text(wb)
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_memory_search"
    order_atts = (
        [{"type": "system_notice_order", "after_msg_id": after_msg_id}]
        if after_msg_id else []
    )
    att_json = json.dumps(order_atts, ensure_ascii=False) if order_atts else "[]"
    async with get_db() as db:
        await repository.insert_message(
            db,
            msg_id=msg_id,
            conv_id=conv_id,
            role="system",
            content=text,
            created_at=now,
            attachments_json=att_json,
        )
        await db.commit()
    msg = {
        "id": msg_id, "conv_id": conv_id, "role": "system",
        "content": text, "created_at": now, "attachments": order_atts,
    }
    await manager.broadcast({"type": "msg_created", "data": msg})
    return msg_id


async def _start_private_memory_search_if_requested(
    full_text: str,
    *,
    conv_id: str,
    model_key: str,
    original_question: str,
    queue: asyncio.Queue,
    ai_msg_id: str,
) -> bool:
    clean_text, requests = _private_memory_search_parse(full_text)
    if not requests:
        return False
    preface = _visible_ai_text(clean_text)
    after_msg_id = None
    if preface:
        await _save_private_memory_preface(conv_id, ai_msg_id, preface)
        after_msg_id = ai_msg_id
    status_id = await _private_memory_search_sys_msg(
        conv_id, after_msg_id=after_msg_id
    )
    await queue.put({
        "type": "memory_search",
        "conv_id": conv_id,
        "queries": [request.query for request in requests],
        "msg_id": status_id,
    })
    spawn_generation_task(
        perform_private_memory_search(
            conv_id,
            model_key,
            requests,
            original_question=original_question,
            status_msg_id=status_id,
        )
    )
    return True


async def _private_memory_recent_messages(conv_id: str, limit: int = 8) -> list[dict]:
    async with get_db() as db:
        rows = await repository.recent_dialogue(db, conv_id, limit)
    return [
        {"role": row["role"], "content": row["content"], "attachments": []}
        for row in reversed(rows)
    ]


async def perform_private_memory_search(
    conv_id: str,
    model_key: str,
    requests: list[MemorySearchRequest],
    *,
    original_question: str,
    status_msg_id: str = "",
):
    try:
        results = await asyncio.wait_for(
            search_actor_memories("aion", requests), timeout=30.0
        )
        memory_context = format_memory_search_context(results, original_question)
    except Exception as exc:
        memory_context = (
            "[主动记忆搜索回执]\n"
            f"原始问题：{original_question[:500]}\n"
            f"系统搜索失败：{type(exc).__name__}。请明确说明暂时无法核实，不要猜测。"
        )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    messages: list[dict] = []
    if wb.get("ai_persona"):
        messages.extend([
            {"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"},
        ])
    if wb.get("user_persona"):
        messages.extend([
            {"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"},
        ])
    if wb.get("system_prompt") and wb.get("system_prompt_enabled", True):
        messages.extend([
            {"role": "system", "content": f"[系统提示]\n{wb['system_prompt']}"},
        ])
    ability_block = await build_ability_block(
        user_name, model_key=model_key, excluded_capabilities={"memory_search"}, profile_query=original_question
    )
    if ability_block:
        messages.extend([
            {"role": "user", "content": ability_block},
            {"role": "assistant", "content": "好的，需要时我会使用这些指令。"},
        ])
    messages.extend(await _private_memory_recent_messages(conv_id))
    messages.append({
        "role": "user",
        "content": (
            f"你刚才为了回答{user_name}的这个原始问题而翻找了自己的记忆：\n"
            f"{original_question[:1000]}\n\n{memory_context}\n\n"
            f"现在请直接、自然地回答{user_name}。不要写成检索报告；如果证据不足或冲突就坦白说明。"
            "需要继续核实时，按后续检索指引查找。"
        ),
    })

    msg_id = f"msg_{int(time.time()*1000)}_memory_reply"
    tts_streamer = None
    if manager.any_tts_enabled():
        voice = manager.get_tts_voice()
        if voice:
            tts_streamer = TTSStreamer(msg_id, voice, manager)
    full_text = ""
    async def generate_search_reply(search_messages):
        nonlocal full_text
        full_text = ''
        async for chunk in stream_ai(search_messages, model_key, temperature=SETTINGS.get("temperature")):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
        return full_text

    try:
        full_text = await continue_memory_search('aion', messages, generate_search_reply, original_question)
    except Exception as exc:
        resolution = resolve_stream_failure(full_text, exc, "记忆搜索完成但回复生成失败")
        full_text = resolution.visible_text

    if status_msg_id:
        await _complete_private_memory_search_status(conv_id, status_msg_id, wb)

    full_text, _ignored = extract_memory_search_requests(full_text, enabled=True)
    if not full_text.strip():
        return
    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "private"},
        conv_id=conv_id,
        sender="aion",
        ai_msg_id=msg_id,
    )
    full_text = _visible_ai_text(full_text)
    if tts_streamer:
        tts_streamer.feed(full_text)
    now = time.time()
    reply_atts = await with_band_vibration_attachment(msg_id, [])
    att_json = json.dumps(reply_atts, ensure_ascii=False) if reply_atts else "[]"
    async with get_db() as db:
        await insert_private_assistant_message(
            db,
            msg_id=msg_id,
            conv_id=conv_id,
            content=full_text,
            created_at=now,
            attachments_json=att_json,
            reasoning_content="",
            model_key=model_key,
        )
        await repository.touch_conversation(db, conv_id, now)
        await db.commit()
    await manager.broadcast({
        "type": "msg_created",
        "data": {
            "id": msg_id, "conv_id": conv_id, "role": "assistant",
            "content": full_text, "created_at": now, "attachments": reply_atts,
            "model_key": model_key or "",
        },
    })
    if tts_streamer:
        try:
            await tts_streamer.flush()
        except Exception:
            pass
    await export_conversation(conv_id)
