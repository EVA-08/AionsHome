"""Background follow-up work triggered by chatroom AI replies.

Moved verbatim from ``routes.chatroom.legacy`` (ticket #87).  No FastAPI
imports; the route layer starts these through ``spawn_generation_task``.
"""

from __future__ import annotations

import asyncio
import time

from active_memory_search import (
    continue_memory_search,
    extract_memory_search_requests,
    format_memory_search_context,
    search_actor_memories,
)
from chat_runtime import CLI_STATUS_PREFIX, stream_ai
from chat_image_delivery import deliver_chat_image
from chatroom import connor_1v1_on_message
from config import SETTINGS, load_worldbook
from context_builder import build_ability_block
from generation_control import spawn_generation_task
from services.chatroom_connor import _rewrite_connor_paths
from services.chatroom_messages import (
    load_room_and_messages as _load_room_and_messages,
    save_message as _save_msg,
)
from services.chatroom_turn_commands import (
    _append_system_message_attachment,
    _complete_chatroom_memory_search_status,
    _get_room_type,
    _memory_actor_for_speaker,
    _name_for_identity,
    _render_recent_room_messages_for_ai,
)
from services.chatroom_turn_stream import _visible_chatroom_text
from services.connor import _resolve_connor_model, _stream_connor_model
from stream_reply import resolve_stream_failure
from web_search import clean_web_command_text, run_web_commands
from ws import manager

def _fire_chatroom_followups(triggered: dict, room_id: str, sender: str, model_key: str, trigger_msg_id: str | None = None, *, user_references=None):
    """根据 _process_chatroom_commands 返回的 triggered dict，启动异步后续任务"""
    if triggered.get("cam_check"):
        spawn_generation_task(
            _chatroom_cam_check(
                room_id,
                sender,
                model_key,
                system_msg_id=str(triggered["cam_check"]),
            ),
            background=True,
        )
    if triggered.get("activity"):
        spawn_generation_task(_chatroom_activity_check(room_id, sender, model_key, triggered["activity"]), background=True)
    if triggered.get("poi"):
        spawn_generation_task(_chatroom_poi_check(room_id, sender, model_key, triggered["poi"]), background=True)
    if triggered.get("web_search"):
        spawn_generation_task(_chatroom_web_search(room_id, sender, model_key, triggered["web_search"]), background=True)
    if triggered.get("memory_search"):
        spawn_generation_task(
            _chatroom_memory_search(
                room_id, sender, model_key, triggered["memory_search"]
            ),
            background=True,
        )
    if triggered.get("image_gen"):
        ig = triggered["image_gen"]
        spawn_generation_task(_chatroom_image_gen(room_id, sender, ig["prompt"], ig["is_selfie"], user_references=user_references), background=True)
    if triggered.get("song_gen"):
        sg = triggered["song_gen"]
        spawn_generation_task(_chatroom_song_gen(room_id, sender, sg["prompt"], trigger_msg_id), background=True)


async def _broadcast_chatroom_ai_status(room_id: str, sender: str, text: str):
    await manager.broadcast({
        "type": "chatroom_ai_status",
        "data": {"room_id": room_id, "sender": sender, "text": text},
    })


async def _chatroom_cam_check(
    room_id: str,
    sender: str,
    model_key: str,
    delay: float = 5.0,
    system_msg_id: str = "",
):
    """聊天室版监控查看：播放提示音 → 延迟截图 → AI 追加回复到聊天室"""
    from config import load_worldbook, SETTINGS
    from camera import cam, build_monitor_alert_data

    # 播放摄像头调起提示音，给用户反应时间
    await manager.broadcast({
        "type": "monitor_alert",
        "data": build_monitor_alert_data("监控查看"),
    })
    if cam.cfg.get("active_source", "local") != "phone":
        await asyncio.sleep(delay)

    await _broadcast_chatroom_ai_status(room_id, sender, "正在获取监控画面...")

    from camera import acquire_monitor_image, save_monitor_camera_snapshot, save_monitor_screenshot
    image_result = await acquire_monitor_image(
        "ai_cam_check",
        force_pc_screen=True,
    )
    snapshot_attachment = save_monitor_camera_snapshot(
        image_result.camera_jpeg,
        "chatroom_cam_check",
    )
    if system_msg_id:
        if snapshot_attachment:
            await _append_system_message_attachment(
                room_id,
                system_msg_id,
                snapshot_attachment,
            )
    else:
        system_atts = [{"type": "system_model_context"}]
        if snapshot_attachment:
            system_atts.append(snapshot_attachment)
        notice = await _save_msg(
            room_id,
            "system",
            f"📷 {_name_for_identity(sender)}查看了监控",
            attachments=system_atts,
            auto_tts=False,
        )
        system_msg_id = notice["id"]
    jpg_bytes = image_result.jpeg
    frame_source = image_result.source
    fname = None
    if jpg_bytes:
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"cam_check_{ts}_{time.time_ns()}.jpg"
        save_monitor_screenshot(jpg_bytes, fname)

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")

    # 获取聊天室最近消息作为上下文
    _, msgs = await _load_room_and_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    cam_prompt = (
        f"你刚才想看看{user_name}在干什么，这是系统抓取的实时监控画面。"
        f"画面可能包含摄像头、电脑屏幕和手机屏幕；如果没有摄像头画面，就只根据电脑/手机屏幕内容说明设备使用情况，不要推断身体位置。"
        f"请根据画面内容，自然地描述你看到的情况并和{user_name}互动。"
        f"不需要再说\"让我看看\"之类的话，直接说你看到了什么。"
    )
    if frame_source == "device":
        cam_prompt += "本次没有可用摄像头画面，系统改用电脑屏幕和/或手机屏幕截图。"
    if image_result.no_image_context:
        cam_prompt += image_result.no_image_context

    prefix_msgs = []
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
    if wb.get("user_persona"):
        prefix_msgs.append({"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})

    cam_message = {"role": "user", "content": cam_prompt}
    if fname:
        cam_message["attachments"] = [f"/screenshots/{fname}"]
    messages = prefix_msgs + recent + [cam_message]

    full_text = ""
    tts_from_model = True
    try:
        if sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in stream_ai(messages, model_key, temperature=_temp):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _broadcast_chatroom_ai_status(room_id, sender, chunk[len(CLI_STATUS_PREFIX):])
                    continue
                full_text += chunk
        else:
            async for chunk in _stream_connor_model(messages, model_key):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _broadcast_chatroom_ai_status(room_id, sender, chunk[len(CLI_STATUS_PREFIX):])
                    continue
                full_text += chunk
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "监控查看失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        await _save_msg(room_id, "system", "监控画面已获取，但模型没有返回分析结果。", auto_tts=False)
        return

    from schedule import _process_background_reply_commands
    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=sender,
        ai_msg_id=reply_msg_id,
    )
    full_text = _visible_chatroom_text(full_text)
    saved_model_key = _resolve_connor_model(model_key) if sender == "connor" else model_key
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model, model_key=saved_model_key)
    print(f"[CHATROOM_CAM_CHECK] {sender} 查看监控完成, room={room_id}")


async def _chatroom_activity_check(room_id: str, sender: str, model_key: str, n: int):
    """聊天室版查看动态：获取摘要 → AI 追加回复到聊天室"""
    from activity import get_activity_summary_for_prompt
    from config import load_worldbook, SETTINGS

    n = max(1, min(12, n))
    summary_text = get_activity_summary_for_prompt(n)
    if not summary_text:
        summary_text = "（当前没有设备活动记录）"

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    minutes = n * 10

    # 获取聊天室最近消息作为上下文
    _, msgs = await _load_room_and_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    activity_prompt = (
        f"你刚才想了解{user_name}最近在干什么，以下是系统采集到的{user_name}过去{minutes}分钟的设备使用动态（每10分钟一条摘要）：\n\n"
        f"【设备活动动态】\n{summary_text}\n\n"
        f"请根据这些动态信息，自然地和{user_name}聊聊。不需要再说\"让我看看\"之类的话，直接根据动态内容回应即可。"
    )

    # 构建 prompt
    prefix_msgs = []
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
    if wb.get("user_persona"):
        prefix_msgs.append({"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})

    messages = prefix_msgs + recent + [{"role": "user", "content": activity_prompt}]

    full_text = ""
    tts_from_model = True
    try:
        if sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in stream_ai(messages, model_key, temperature=_temp):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        else:
            async for chunk in _stream_connor_model(messages, model_key):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "查看动态失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        return

    from schedule import _process_background_reply_commands
    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=sender,
        ai_msg_id=reply_msg_id,
    )
    full_text = _visible_chatroom_text(full_text)
    saved_model_key = _resolve_connor_model(model_key) if sender == "connor" else model_key
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model, model_key=saved_model_key)
    print(f"[CHATROOM_ACTIVITY] {sender} 查看动态完成, room={room_id}, n={n}")


async def _chatroom_poi_check(room_id: str, sender: str, model_key: str, categories: list[str]):
    """聊天室版 POI 搜索：搜索周边 → AI 追加回复到聊天室"""
    from location import (
        load_location_config, load_location_status, save_location_status,
        amap_poi_search, amap_regeo, format_location_for_prompt, get_amap_key,
    )
    from config import load_worldbook, SETTINGS

    cfg = load_location_config()
    amap_key = get_amap_key()
    if not amap_key:
        return

    status = load_location_status()
    lng = status.get("lng", 0)
    lat = status.get("lat", 0)
    if not lng or not lat:
        return

    geo_info = await amap_regeo(lng, lat, amap_key)
    if geo_info:
        status["address"] = geo_info["address"]
        status["adcode"] = geo_info["adcode"]

    search_results = {}
    poi_types = cfg.get("poi_types", {})
    for cat in categories:
        cat = cat.strip()
        type_code = poi_types.get(cat)
        if type_code:
            pois = await amap_poi_search(lng, lat, type_code, amap_key, cfg.get("poi_radius", 2000))
            search_results[cat] = pois
            if "nearby_pois" not in status:
                status["nearby_pois"] = {}
            status["nearby_pois"][cat] = pois

    status["last_api_lng"] = lng
    status["last_api_lat"] = lat
    save_location_status(status)

    if not search_results:
        return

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

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    loc_prompt = format_location_for_prompt()
    poi_prompt = (
        f"你刚才想帮{user_name}搜索周边信息，以下是系统根据{user_name}最新实时坐标搜索到的结果：\n\n"
        f"{poi_text}\n\n"
        f"{loc_prompt}\n\n"
        f"请根据搜索结果，自然地向{user_name}推荐或回答。不需要再说\"让我帮你搜一下\"之类的话，直接根据结果回复即可。"
    )

    _, msgs = await _load_room_and_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    prefix_msgs = []
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})

    messages = prefix_msgs + recent + [{"role": "user", "content": poi_prompt}]

    full_text = ""
    tts_from_model = True
    try:
        if sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in stream_ai(messages, model_key, temperature=_temp):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        else:
            async for chunk in _stream_connor_model(messages, model_key):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "周边搜索完成但回复生成失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        return

    from schedule import _process_background_reply_commands
    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=sender,
        ai_msg_id=reply_msg_id,
    )
    full_text = _visible_chatroom_text(full_text)
    saved_model_key = _resolve_connor_model(model_key) if sender == "connor" else model_key
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model, model_key=saved_model_key)
    searched_cats = "、".join(c.strip() for c in categories)
    print(f"[CHATROOM_POI] {sender} 搜索完成, room={room_id}, categories={searched_cats}")


async def _chatroom_web_search(room_id: str, sender: str, model_key: str, payload: dict):
    """聊天室版联网搜索：Tavily 搜索/读取网页 → 触发者追加回复到聊天室"""
    from config import load_worldbook, SETTINGS

    searches = payload.get("searches") or []
    extracts = payload.get("extracts") or []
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
    sender_label = _name_for_identity(sender)

    _, msgs = await _load_room_and_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    prefix_msgs = []
    if sender == "connor":
        from chatroom import _read_connor_persona

        connor_persona = _read_connor_persona()
        if connor_persona:
            prefix_msgs.append({
                "role": "system",
                "content": connor_persona,
            })
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
    if wb.get("user_persona"):
        prefix_msgs.append({"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})

    web_prompt = (
        f"{sender_label}刚才为了回答{user_name}发起了联网搜索或网页读取，系统已经完成。以下是结果：\n\n"
        f"{web_context}\n\n"
        f"请以{sender_label}自己的口吻，根据这些结果自然回答{user_name}。如果信息不足，请说明不足；不要编造来源。"
        "请先自行归纳总结搜索结果，只提供与当前问题或分享主题直接相关的关键信息。"
        "请像平时聊天一样自然表达，不要写成搜索报告，不要逐条复述搜索结果，也不要长篇大论。"
        f"除非确实必须继续核实，否则不要再次输出 [WEB_SEARCH:...] 或 [WEB_EXTRACT:...]。"
    )
    messages = prefix_msgs + recent + [{"role": "user", "content": web_prompt}]

    full_text = ""
    tts_from_model = True
    try:
        if sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in stream_ai(messages, model_key, temperature=_temp):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        else:
            async for chunk in _stream_connor_model(messages, model_key):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "联网搜索完成但回复生成失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        return

    from schedule import _process_background_reply_commands
    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=sender,
        ai_msg_id=reply_msg_id,
    )
    full_text = _visible_chatroom_text(clean_web_command_text(full_text))
    if not full_text.strip():
        return
    saved_model_key = _resolve_connor_model(model_key) if sender == "connor" else model_key
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model, model_key=saved_model_key)
    print(f"[CHATROOM_WEB_SEARCH] {sender} 搜索完成, room={room_id}, searches={len(searches)}, extracts={len(extracts)}")


async def _chatroom_memory_search(room_id: str, sender: str, model_key: str, payload: dict):
    """Search only the speaking actor's store and append one formal reply."""
    from config import load_worldbook

    requests = payload.get("requests") or []
    original_question = str(payload.get("original_question") or "").strip()
    if not requests:
        return
    actor = _memory_actor_for_speaker(sender)
    try:
        results = await asyncio.wait_for(
            search_actor_memories(actor, requests), timeout=30.0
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
    sender_label = _name_for_identity(actor)
    prefix_msgs: list[dict] = []
    if actor == "connor":
        from chatroom import _read_connor_persona
        connor_persona = _read_connor_persona()
        if connor_persona:
            prefix_msgs.append({"role": "system", "content": connor_persona})
    elif wb.get("ai_persona"):
        prefix_msgs.extend([
            {"role": "system", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"},
        ])
    if wb.get("user_persona"):
        prefix_msgs.extend([
            {"role": "system", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"},
        ])
    ability_block = await build_ability_block(
        user_name,
        who=actor,
        model_key=model_key,
        include_video_call=False,
        excluded_capabilities={"memory_search"},
        profile_query=original_question,
    )
    if ability_block:
        prefix_msgs.extend([
            {"role": "user", "content": ability_block},
            {"role": "assistant", "content": "好的，需要时我会使用这些指令。"},
        ])
    _, msgs = await _load_room_and_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)
    memory_prompt = (
        f"{sender_label}刚才为了回答{user_name}的这个原始问题而翻找了自己的记忆：\n"
        f"{original_question[:1000]}\n\n{memory_context}\n\n"
        f"请以{sender_label}自己的口吻直接、自然地回答{user_name}。不要写成检索报告；"
        "如果证据不足或冲突就坦白说明，需要继续核实时按后续检索指引查找。"
    )
    messages = prefix_msgs + recent + [{"role": "user", "content": memory_prompt}]

    full_text = ""
    tts_from_model = True
    async def generate_search_reply(search_messages):
        nonlocal full_text
        full_text = ''
        if actor == "aion":
            async for chunk in stream_ai(search_messages, model_key, temperature=SETTINGS.get("temperature")):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        else:
            async for chunk in _stream_connor_model(search_messages, model_key):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        return full_text

    try:
        full_text = await continue_memory_search(actor, messages, generate_search_reply, original_question)
    except Exception as exc:
        resolution = resolve_stream_failure(full_text, exc, "记忆搜索完成但回复生成失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    await _complete_chatroom_memory_search_status(room_id, str(payload.get("system_msg_id") or ""), actor)

    full_text, _ignored = extract_memory_search_requests(full_text, enabled=True)
    if not full_text.strip():
        return
    from schedule import _process_background_reply_commands
    reply_msg_id = f"cm_{time.time_ns()}_{actor[:1]}"
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=actor,
        ai_msg_id=reply_msg_id,
    )
    full_text = _visible_chatroom_text(full_text)
    if actor == "connor":
        full_text = _rewrite_connor_paths(full_text)
    if not full_text.strip():
        return
    saved_model_key = _resolve_connor_model(model_key) if actor == "connor" else model_key
    await _save_msg(
        room_id, actor, full_text, msg_id=reply_msg_id, auto_tts=tts_from_model, model_key=saved_model_key
    )
    print(
        f"[CHATROOM_MEMORY_SEARCH] {actor} 搜索完成, room={room_id}, "
        f"queries={len(requests)}, results={len(results) if 'results' in locals() else 0}"
    )


async def _chatroom_image_gen(room_id: str, sender: str, prompt: str, is_selfie: bool, user_references=None):
    if await deliver_chat_image(room_id, prompt, is_selfie, sender=sender, user_references=user_references):
        if await _get_room_type(room_id) in ('connor_1v1', 'group'):
            connor_1v1_on_message()


async def _chatroom_song_gen(room_id: str, sender: str, prompt: str, trigger_msg_id: str | None = None):
    """Generate a song for chatroom messages."""
    from song_gen import generate_song

    event_data = {"room_id": room_id, "sender": sender, "msg_id": trigger_msg_id}
    await manager.broadcast({"type": "chatroom_song_gen_start", "data": event_data})
    try:
        result = await generate_song(prompt)
        if result:
            title = result.get("title") or "AI 生成歌曲"
            attachment = {
                "type": "generated_song",
                "url": result.get("url"),
                "title": title,
                "mime_type": result.get("mime_type", "audio/mpeg"),
                "model": result.get("model", "lyria-3-pro-preview"),
            }
            if result.get("lyrics"):
                attachment["lyrics"] = result["lyrics"]
            if result.get("prompt"):
                attachment["prompt"] = result["prompt"]
            if result.get("text"):
                attachment["description"] = result["text"]
            song_msg = await _save_msg(
                room_id,
                sender,
                f"为你写的歌《{title}》",
                attachments=[attachment],
                auto_tts=False,
            )
            await manager.broadcast({"type": "chatroom_song_gen_done", "data": {**event_data, "song_msg_id": song_msg.get("id")}})
            print(f"[CHATROOM_SONG_GEN] {sender} song generated, room={room_id}")
        else:
            await manager.broadcast({"type": "chatroom_song_gen_failed", "data": event_data})
            print(f"[CHATROOM_SONG_GEN] {sender} song generation failed, room={room_id}")
    except Exception as e:
        await manager.broadcast({"type": "chatroom_song_gen_failed", "data": event_data})
        print(f"[CHATROOM_SONG_GEN] {sender} song generation error: {e}")
