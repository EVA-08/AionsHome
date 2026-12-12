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
from activity import get_activity_summary_for_prompt, get_user_dynamics_for_prompt
from ai_providers import CLI_STATUS_PREFIX, stream_ai
from band_commands import with_band_vibration_attachment
from camera import CAM_CHECK_CMD, build_monitor_alert_data, perform_cam_check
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
    WebCommandStreamFilter,
    clean_web_command_text,
    format_web_system_message,
    run_web_commands,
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


async def _web_search_sys_msg(
    conv_id: str,
    searches: list[str],
    extracts: list[str],
    *,
    after_msg_id: str | None = None,
):
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    text = format_web_system_message(ai_name, searches, extracts)
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_web"
    order_atts = [{"type": "system_notice_order", "after_msg_id": after_msg_id}] if after_msg_id else []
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
    msg = {"id": msg_id, "conv_id": conv_id, "role": "system", "content": text, "created_at": now, "attachments": order_atts}
    await manager.broadcast({"type": "msg_created", "data": msg})


async def perform_web_search_check(conv_id: str, model_key: str, searches: list[str], extracts: list[str]):
    if not searches and not extracts:
        return

    try:
        context_items = await run_web_commands(searches, extracts)
        web_context = "\n\n".join(item for item in context_items if item.strip()).strip()
    except Exception as e:
        web_context = f"【联网搜索结果】\n系统搜索失败：{e}"

    if not web_context:
        web_context = "【联网搜索结果】\n系统没有拿到可用结果。"

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")

    prefix = []
    if wb.get("ai_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
    if wb.get("user_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
    if wb.get("system_prompt") and wb.get("system_prompt_enabled", True):
        prefix.append({"role": "system", "content": f"[系统提示]\n{wb['system_prompt']}"})

    async with get_db() as db:
        rows = await repository.recent_messages_with_attachments(db, conv_id, 6)
    recent = []
    for r in reversed(rows):
        _c = r["content"]
        try:
            _atts = json.loads(r["attachments"] or "[]") if r["attachments"] else []
        except Exception:
            _atts = []
        for _a in _atts:
            if isinstance(_a, dict) and _a.get("type") == "voice" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[语音消息] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
            elif isinstance(_a, dict) and _a.get("type") == "video_clip" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[视频通话] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
        recent.append({"role": r["role"], "content": _c, "attachments": []})

    web_prompt = (
        f"你刚才为了回答{user_name}发起了联网搜索或网页读取，系统已经完成。以下是结果：\n\n"
        f"{web_context}\n\n"
        f"请根据这些结果自然回答{user_name}。如果信息不足，请说明不足；不要编造来源。"
        "请先自行归纳总结搜索结果，只提供与当前问题或分享主题直接相关的关键信息。"
        "请像平时聊天一样自然表达，不要写成搜索报告，不要逐条复述搜索结果，也不要长篇大论。"
        f"除非确实必须继续核实，否则不要再次输出 [WEB_SEARCH:...] 或 [WEB_EXTRACT:...]。"
    )
    messages = prefix + recent + [{"role": "user", "content": web_prompt}]

    msg_id = f"msg_{int(time.time()*1000)}_web_reply"
    web_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            web_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    web_reply_filter = WebCommandStreamFilter()
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            visible_chunk = web_reply_filter.feed(chunk)
            if web_tts and visible_chunk:
                web_tts.feed(visible_chunk)
        visible_tail = web_reply_filter.flush()
        if web_tts and visible_tail:
            web_tts.feed(visible_tail)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "联网搜索完成但回复生成失败")
        full_text = resolution.visible_text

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
    full_text = _visible_ai_text(clean_web_command_text(full_text))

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

    ai_msg = {"id": msg_id, "conv_id": conv_id, "role": "assistant", "content": full_text, "created_at": now, "attachments": reply_atts, "model_key": model_key or ""}
    await manager.broadcast({"type": "msg_created", "data": ai_msg})
    if web_tts:
        try:
            await web_tts.flush()
        except Exception:
            pass
    await export_conversation(conv_id)
    print(f"[WEB_SEARCH] 搜索完成，已自动追加回复: searches={len(searches)}, extracts={len(extracts)}")


# ── 服务端 POI 搜索 + 自动追加 Core 回复 ─────────
async def perform_poi_check(conv_id: str, model_key: str, categories: list[str]):
    """Core 主动搜索周边 POI：拿最新坐标 → 搜索 → 携带结果自动追加一轮 Core 回复"""
    from location import (
        load_location_config, load_location_status, save_location_status,
        amap_poi_search, amap_regeo, format_location_for_prompt, get_amap_key,
    )

    cfg = load_location_config()
    amap_key = get_amap_key()
    if not amap_key:
        return

    # 1. 取最新坐标（直接用缓存的最新 GPS 上报坐标，而不是上次 API 坐标）
    status = load_location_status()
    lng = status.get("lng", 0)
    lat = status.get("lat", 0)
    if not lng or not lat:
        return

    # 2. 用最新坐标重新做逆地理编码，更新地址
    geo_info = await amap_regeo(lng, lat, amap_key)
    if geo_info:
        status["address"] = geo_info["address"]
        status["adcode"] = geo_info["adcode"]

    # 3. 搜索用户指定的 POI 类别
    poi_types = cfg.get("poi_types", {})
    search_results = {}
    for cat in categories:
        cat = cat.strip()
        type_code = poi_types.get(cat)
        if type_code:
            pois = await amap_poi_search(lng, lat, type_code, amap_key, cfg.get("poi_radius", 2000))
            search_results[cat] = pois
            # 更新缓存
            if "nearby_pois" not in status:
                status["nearby_pois"] = {}
            status["nearby_pois"][cat] = pois

    # 更新 last_api 坐标
    status["last_api_lng"] = lng
    status["last_api_lat"] = lat
    save_location_status(status)

    if not search_results:
        return

    # 4. 格式化搜索结果
    result_lines = []
    for cat, pois in search_results.items():
        if not pois:
            result_lines.append(f"【{cat}】附近暂无相关结果")
            continue
        result_lines.append(f"【{cat}】")
        for p in pois[:10]:
            entry = f"  - {p['name']}"
            if p.get("distance"):
                entry += f"（{int(p['distance'])}m）"
            if p.get("rating") and p["rating"] != "[]":
                entry += f" ⭐{p['rating']}"
            if p.get("cost") and p["cost"] != "[]":
                entry += f" 人均¥{p['cost']}"
            if p.get("address") and p["address"] != "[]":
                entry += f" | {p['address']}"
            result_lines.append(entry)
    poi_text = "\n".join(result_lines)

    # 5. 构建消息上下文，携带 POI 搜索结果，让 Core 追加一轮回复
    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")

    prefix = []
    if wb.get("ai_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
    if wb.get("user_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
    if wb.get("system_prompt") and wb.get("system_prompt_enabled", True):
        prefix.append({"role": "system", "content": f"[系统提示]\n{wb['system_prompt']}"})

    # 获取最近对话上下文
    async with get_db() as db:
        rows = await repository.recent_messages_with_attachments(db, conv_id, 6)
    recent = []
    for r in reversed(rows):
        _c = r["content"]
        try:
            _atts = json.loads(r["attachments"] or "[]") if r["attachments"] else []
        except Exception:
            _atts = []
        for _a in _atts:
            if isinstance(_a, dict) and _a.get("type") == "voice" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[语音消息] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
            elif isinstance(_a, dict) and _a.get("type") == "video_clip" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[视频通话] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
        recent.append({"role": r["role"], "content": _c, "attachments": []})

    loc_prompt = format_location_for_prompt()
    poi_prompt = (
        f"你刚才想帮{user_name}搜索周边信息，以下是系统根据{user_name}最新实时坐标搜索到的结果：\n\n"
        f"{poi_text}\n\n"
        f"{loc_prompt}\n\n"
        f"请根据搜索结果，自然地向{user_name}推荐或回答。不需要再说\"让我帮你搜一下\"之类的话，直接根据结果回复即可。"
    )
    messages = prefix + recent + [
        {"role": "user", "content": poi_prompt}
    ]

    # 预生成 msg_id + TTS
    msg_id = f"msg_{int(time.time()*1000)}_poi"
    poi_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            poi_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            if poi_tts:
                poi_tts.feed(chunk)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "周边搜索完成但回复生成失败")
        full_text = resolution.visible_text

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

    # 6. 插入系统提示 + AI 回复
    sys_now = time.time()
    sys_msg_id = f"msg_{int(sys_now*1000)}_poi_sys"
    searched_cats = "、".join(c.strip() for c in categories)
    sys_content = f"{ai_name}搜索了{user_name}周边的{searched_cats}信息"
    async with get_db() as db:
        await repository.insert_message(
            db,
            msg_id=sys_msg_id,
            conv_id=conv_id,
            role="system",
            content=sys_content,
            created_at=sys_now,
            attachments_json="[]",
        )
        await db.commit()
    sys_msg = {"id": sys_msg_id, "conv_id": conv_id, "role": "system",
               "content": sys_content, "created_at": sys_now, "attachments": []}
    await manager.broadcast({"type": "msg_created", "data": sys_msg})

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

    ai_msg = {"id": msg_id, "conv_id": conv_id, "role": "assistant",
              "content": full_text, "created_at": now, "attachments": reply_atts, "model_key": model_key or ""}
    await manager.broadcast({"type": "msg_created", "data": ai_msg})
    if poi_tts:
        try:
            await poi_tts.flush()
        except Exception:
            pass
    await export_conversation(conv_id)
    print(f"[POI_CHECK] 搜索完成，已自动追加回复: {searched_cats}")


# ── [查看动态:n] 查看设备活动摘要 → 自动追加 Core 回复 ─────
async def perform_activity_check(conv_id: str, model_key: str, n: int = 6):
    """Core 在聊天中使用 [查看动态:n]：获取摘要 → 注入 prompt → Core 回应"""
    n = max(1, min(12, n)) if n > 0 else 6

    summary_text = get_activity_summary_for_prompt(n)
    if not summary_text:
        summary_text = "（当前没有设备活动记录）"
    user_dynamics_text = get_user_dynamics_for_prompt(hours=1)
    user_dynamics_block = (
        f"\n\n【用户关键动态】\n{user_dynamics_text}"
        if user_dynamics_text else ""
    )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    minutes = n * 10

    heart_rate_block = ""
    try:
        from health_context import build_heart_rate_prompt_block
        heart_rate_block = await build_heart_rate_prompt_block(user_name)
    except Exception:
        heart_rate_block = ""

    prefix = []
    if wb.get("ai_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
    if wb.get("user_persona"):
        prefix.append({"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
    if wb.get("system_prompt") and wb.get("system_prompt_enabled", True):
        prefix.append({"role": "system", "content": f"[系统提示]\n{wb['system_prompt']}"})

    async with get_db() as db:
        rows = await repository.recent_messages_with_attachments(db, conv_id, 6)
    recent = []
    for r in reversed(rows):
        _c = r["content"]
        try:
            _atts = json.loads(r["attachments"] or "[]") if r["attachments"] else []
        except Exception:
            _atts = []
        for _a in _atts:
            if isinstance(_a, dict) and _a.get("type") == "voice" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[语音消息] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
            elif isinstance(_a, dict) and _a.get("type") == "video_clip" and _a.get("transcript"):
                _orig = _c.strip() if _c else ""
                _c = f"[视频通话] {_a['transcript']}" + (f"\n{_orig}" if _orig else "")
        recent.append({"role": r["role"], "content": _c, "attachments": []})

    activity_prompt = (
        f"你刚才想了解{user_name}最近在干什么，以下是系统采集到的{user_name}过去{minutes}分钟的设备使用动态（每10分钟一条摘要）：\n\n"
        f"【设备活动动态】\n{summary_text}"
        f"{user_dynamics_block}\n\n"
        f"{heart_rate_block}\n\n"
        f"请根据这些动态信息、心率摘要和上下文，自然地和{user_name}聊聊。不需要再说\"让我看看\"之类的话，直接根据动态内容回应即可。"
    )
    messages = prefix + recent + [
        {"role": "user", "content": activity_prompt}
    ]

    # 预生成 msg_id + TTS
    msg_id = f"msg_{int(time.time()*1000)}_ac"
    ac_tts = None
    if manager.any_tts_enabled():
        tts_voice = manager.get_tts_voice()
        if tts_voice:
            ac_tts = TTSStreamer(msg_id, tts_voice, manager)

    full_text = ""
    try:
        _temp = SETTINGS.get("temperature")
        async for chunk in stream_ai(messages, model_key, temperature=_temp):
            if chunk.startswith(CLI_STATUS_PREFIX):
                continue
            full_text += chunk
            if ac_tts:
                ac_tts.feed(chunk)
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "查看动态失败")
        full_text = resolution.visible_text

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

    sys_now = time.time()
    sys_msg_id = f"msg_{int(sys_now*1000)}_ac_sys"
    sys_content = f"{ai_name}查看了{user_name}过去{minutes}分钟的动态"
    async with get_db() as db:
        await repository.insert_message(
            db,
            msg_id=sys_msg_id,
            conv_id=conv_id,
            role="system",
            content=sys_content,
            created_at=sys_now,
            attachments_json="[]",
        )
        await db.commit()
    sys_msg = {"id": sys_msg_id, "conv_id": conv_id, "role": "system",
               "content": sys_content, "created_at": sys_now, "attachments": []}
    await manager.broadcast({"type": "msg_created", "data": sys_msg})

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

    ai_msg = {"id": msg_id, "conv_id": conv_id, "role": "assistant",
              "content": full_text, "created_at": now, "attachments": reply_atts, "model_key": model_key or ""}
    await manager.broadcast({"type": "msg_created", "data": ai_msg})
    if ac_tts:
        try:
            await ac_tts.flush()
        except Exception:
            pass
    await export_conversation(conv_id)
    print(f"[ACTIVITY_CHECK] 查看动态完成，n={n}，已自动追加回复")
