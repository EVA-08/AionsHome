"""Command processing for chatroom AI turns.

Moved verbatim from ``routes.chatroom.legacy`` (ticket #87).  System-message
and attachment helpers live in ``services.chatroom_turn_helpers`` and are
re-exported here for the command processor's existing import sites.  SQL used
here now lives in ``repositories.chatroom_repository``.  No FastAPI imports.
"""

from __future__ import annotations

import asyncio
import time

from active_memory_search import (
    MemorySearchRequest,
    extract_memory_search_requests,
)
from app_supervision_ai import (
    broadcast_app_supervision_command,
    queue_app_supervision_reply_command,
)
from band_commands import process_band_vibration
from camera import CAM_CHECK_CMD
from capabilities import is_capability_enabled, process_pat_commands
from chat_ambience import process_ambience_commands
from chatroom import save_chatroom_memory
from compositions import process_compositions
from config import SETTINGS
from context_builder import (
    ACTIVITY_CHECK_PATTERN,
    MEMORY_CMD_PATTERN,
    META_TAG_PATTERN,
    MOMENT_CMD_PATTERN,
    MUSIC_CMD_PATTERN,
    PET_CMD_PATTERN,
    POI_SEARCH_PATTERN,
    PRIVATE_WHISPER_CMD_PATTERN,
    SONG_CMD_PATTERN,
    TOY_CMD_PATTERN,
    VIDEO_CALL_CMD,
    WISH_CMD_PATTERN,
    extract_image_command,
)
from database import get_db
from desktop_presence import maybe_play_desktop_music, process_desktop_commands
from game_invites import process_game_invites
from generation_control import spawn_generation_task
from hug_pillow_commands import process_hug_pillow_commands
from luckin import handle_luckin_commands, luckin_payment_attachments
from lounge_visit_commands import (
    handle_lounge_visit_commands,
    is_chat_visit_friend_allowed,
)
from music_commands import music_event_data
from music_station import record_music_request
from repositories import chatroom_repository as repository
from rps import process_rps_commands
from schedule import process_schedule_commands
from services import chatroom_connor
from services.chat_commands import process_home_commands as _process_home_commands
from services.chatroom_messages import save_message
from services.chatroom_turn_helpers import (
    _append_system_message_attachment,  # noqa: F401 - re-exported facade
    _chatroom_sys_msg,
    _complete_chatroom_memory_search_status,  # noqa: F401 - re-exported facade
    _luckin_attachments_from_triggered,  # noqa: F401 - re-exported facade
    _music_attachments_from_triggered,  # noqa: F401 - re-exported facade
    _render_recent_room_messages_for_ai,  # noqa: F401 - re-exported facade
    _save_main_memory_from_chatroom,
    _toy_attachments_from_triggered,  # noqa: F401 - re-exported facade
)
from services.chatroom_turn_stream import (
    TRANSFER_CMD_PATTERN,
    _name_for_identity,
    _visible_chatroom_text,
)
from song_gen import clean_song_visible_reply
from sync_events import broadcast_synced
from toy_profiles import allow_legacy as allow_legacy_toy, state as toy_selection_state
from wechat_bridge import (
    dispatch_wechat_message,
    process_wechat_outbound_commands,
    record_wechat_route,
)
from web_search import (
    WEB_EXTRACT_CMD_PATTERN,
    WEB_SEARCH_CMD_PATTERN,
    clean_web_command_text,
    format_web_system_message,
)
from widget_control import process_widget_control_commands
from ws import manager


async def _send_private_whisper(who_identity: str, content: str):
    if who_identity == "connor":
        return await chatroom_connor._send_connor_private_whisper(
            content, save_message=save_message
        )
    return await chatroom_connor._send_aion_private_whisper(content)

def _chatroom_memory_search_requests(text: str) -> list[MemorySearchRequest]:
    _cleaned, requests = extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )
    return requests


def _chatroom_memory_search_parse(
    text: str,
) -> tuple[str, list[MemorySearchRequest]]:
    return extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )


def _memory_actor_for_speaker(speaker: str) -> str:
    return "connor" if str(speaker).strip().lower() == "connor" else "aion"


def _chatroom_memory_status_text(speaker: str) -> str:
    return f"{_name_for_identity(_memory_actor_for_speaker(speaker))}正在翻找记忆……"


def _chatroom_memory_completed_text(speaker: str) -> str:
    return f"{_name_for_identity(_memory_actor_for_speaker(speaker))}翻找了记忆"








def _prefix_for_sender(sender: str) -> str:
    if sender in ("aion", "connor"):
        return f"[{_name_for_identity(sender)}] "
    return ""






async def _get_room_type(room_id: str) -> str:
    async with get_db() as db:
        row = await repository.get_room_type(db, room_id)
    return row["type"] if row else ""


async def _deliver_group_peer_reply(reply, room_id, actor, msg_id, result, usage_meta):
    if is_capability_enabled("private_whisper") and await _get_room_type(room_id) == "group":
        await reply.dispatch(actor, msg_id, result, usage_meta)
    else:
        usage_meta.pop("reasoning_content", None)


async def _process_chatroom_commands(
    full_text: str,
    room_id: str,
    who: str,
    msg_id: str,
    _q: asyncio.Queue,
    *,
    user_text: str = "",
) -> tuple[str, dict]:
    """处理 AI 回复中的工具指令，执行副作用，返回 (清理后的文本, 触发的后续动作信息)。
    who: 内部身份 aion 或 connor"""
    from ws import manager as ws_manager
    triggered = {}  # 收集需要后续处理的动作
    who_identity = "connor" if who.lower() == "connor" else "aion"
    who_label = _name_for_identity(who_identity)

    memory_clean_text, memory_requests = _chatroom_memory_search_parse(full_text)
    if memory_requests:
        notice = await _chatroom_sys_msg(
            room_id, _chatroom_memory_status_text(who_identity), _q,
            after_msg_id=msg_id if memory_clean_text.strip() else None,
        )
        triggered["memory_search"] = {
            "requests": memory_requests,
            "original_question": user_text,
            "system_msg_id": notice["id"],
        }
        return memory_clean_text.strip(), triggered

    full_text, supervision_command = await queue_app_supervision_reply_command(
        full_text,
        source_message_id=msg_id,
        role_id=who_identity,
        source_kind="chatroom",
        source_ref=room_id,
    )
    if supervision_command:
        triggered["app_supervision_command"] = supervision_command
        await broadcast_app_supervision_command(supervision_command)

    full_text, _lounge_visits = await handle_lounge_visit_commands(
        full_text,
        actor_id=who_identity,
        user_text=user_text,
        start_visit=lambda actor_id, friend_id, topic: _start_chatroom_lounge_visit(
            actor_id,
            friend_id,
            topic,
            room_id=room_id,
            msg_id=msg_id,
            queue=_q,
        ),
    )

    # ── 群聊悄悄话：只在 group 房间生效，内容投递到各自私聊窗口 ──
    private_whispers = PRIVATE_WHISPER_CMD_PATTERN.findall(full_text)
    if private_whispers:
        full_text = PRIVATE_WHISPER_CMD_PATTERN.sub("", full_text)
        if await _get_room_type(room_id) == "group":
            for whisper_text in private_whispers:
                if not whisper_text.strip():
                    continue
                try:
                    target = await _send_private_whisper(who_identity, whisper_text)
                    triggered["private_whisper_count"] = triggered.get("private_whisper_count", 0) + 1
                    triggered["private_whisper_target"] = target
                    print(f"[CHATROOM_WHISPER] {who_label} -> private: {whisper_text[:80]}")
                except Exception as e:
                    print(f"[CHATROOM_WHISPER] 发送失败: {e}")

    # ── 微信消息：隐藏本地指令，插入系统记录，并交给微信发送出口 ──
    async def _save_wechat_system(system_text: str):
        await _chatroom_sys_msg(room_id, system_text, _q, after_msg_id=msg_id)

    full_text, wechat_messages = await process_wechat_outbound_commands(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        sender=who_identity,
        source_msg_id=msg_id,
        save_system_message=_save_wechat_system,
        send_wechat_message=dispatch_wechat_message,
        record_route=record_wechat_route,
    )
    if wechat_messages:
        triggered["wechat_messages"] = wechat_messages

    async def _save_pat_event(message):
        await _q.put({"type": "system_msg", "message": message})

    full_text = await process_pat_commands(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_rps_commands(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_game_invites(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_ambience_commands(full_text, sender=who_identity)
    full_text = await process_desktop_commands(
        full_text,
        sender=who_identity,
        save_system_message=lambda text: _chatroom_sys_msg(
            room_id, text, _q, after_msg_id=msg_id
        ),
    )
    full_text = await process_compositions(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_band_vibration(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        source_msg_id=msg_id,
        sender=who_identity,
    )
    full_text = await process_hug_pillow_commands(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        source_msg_id=msg_id,
        sender=who_identity,
        sender_name=who_label,
        save_system_message=lambda text: _chatroom_sys_msg(
            room_id, text, _q, after_msg_id=msg_id
        ),
    )

    # ── 点歌 ──
    music_matches = MUSIC_CMD_PATTERN.findall(full_text)
    music_cards = []
    if music_matches:
        for keyword in music_matches:
            keyword = keyword.strip()
            try:
                # Call-site import: the music group may be missing (#102).
                from music import get_audio_url, search_songs

                results = await asyncio.to_thread(search_songs, keyword, limit=5)
                if results:
                    song = results[0]
                    song["audio_url"] = await asyncio.to_thread(get_audio_url, song["id"])
                    song["candidates"] = results[1:4]
                    music_cards.append(song)
            except Exception:
                pass
        full_text = MUSIC_CMD_PATTERN.sub("", full_text)

    if music_cards:
        parts = [f"《{s['name']}》- {s['artist']}" for s in music_cards]
        await _chatroom_sys_msg(room_id, f"🎵 {who_label}点了一首{' / '.join(parts)}", _q, after_msg_id=msg_id)
        desktop_handled = await maybe_play_desktop_music(
            music_cards[0], actor=who_identity, source="music_cmd"
        )
        music_data = music_event_data(
            msg_id=msg_id,
            cards=music_cards,
            desktop_handled=desktop_handled,
            source="chatroom",
        )
        triggered["music_cards"] = music_cards
        await _q.put(music_data)
        await ws_manager.broadcast({"type": "music", "data": {**music_data, "source": "chatroom"}})
        for song in music_cards:
            try:
                await record_music_request(
                    song,
                    requester_identity=who_identity,
                    requester_name=who_label,
                    source_type="chatroom",
                    source_id=room_id,
                    source_message_id=msg_id,
                )
            except Exception as exc:
                print(f"[music_station] 聊天室点歌记录失败: {exc}")

    # 日程通知在持久化/查重之后生成，避免群聊把重复请求说成新建成功。
    _origin = "connor" if who.lower() == "connor" else "aion"
    full_text = await process_schedule_commands(full_text, None, origin=_origin, origin_room_id=room_id,
        notify=lambda content: _chatroom_sys_msg(room_id, content, _q, after_msg_id=msg_id))

    # ── 智能家居 ──
    full_text = await _process_home_commands(full_text)

    full_text, luckin_results = await handle_luckin_commands(full_text)
    if luckin_results:
        luckin_atts = luckin_payment_attachments(luckin_results)
        if luckin_atts:
            triggered["luckin_payment"] = luckin_atts
        if any(item.get("ok") for item in luckin_results):
            await _chatroom_sys_msg(room_id, f"{who_label}创建了瑞幸咖啡订单，等待支付确认", _q, after_msg_id=msg_id)
        else:
            await _chatroom_sys_msg(room_id, f"{who_label}的瑞幸咖啡下单未完成", _q, after_msg_id=msg_id)

    # ── 查岗 ──
    cam_triggered = CAM_CHECK_CMD in full_text
    if cam_triggered:
        full_text = full_text.replace(CAM_CHECK_CMD, "")
        cam_notice = await _chatroom_sys_msg(
            room_id,
            f"📷 {who_label}查看了监控",
            _q,
            after_msg_id=msg_id,
        )
        triggered["cam_check"] = cam_notice["id"]

    # ── 查看动态 ──
    activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
    if activity_match:
        try:
            activity_n = int(activity_match.group(1))
        except (ValueError, IndexError):
            activity_n = 6
        activity_n = max(1, min(12, activity_n)) if activity_n > 0 else 6
        full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text)
        await _chatroom_sys_msg(room_id, f"📊 {who_label}查看了用户动态", _q, after_msg_id=msg_id)
        triggered["activity"] = activity_n

    # ── 联网搜索 / 网页读取 ──
    web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
    web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
    if web_search_matches or web_extract_matches:
        full_text = clean_web_command_text(full_text)
        await _chatroom_sys_msg(
            room_id,
            format_web_system_message(who_label, web_search_matches, web_extract_matches),
            _q,
            after_msg_id=msg_id,
        )
        triggered["web_search"] = {"searches": web_search_matches, "extracts": web_extract_matches}

    # ── MOMENT (朋友圈) ──
    moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
    if moment_matches:
        full_text = MOMENT_CMD_PATTERN.sub("", full_text)
        for mt_content, mt_reply in moment_matches:
            mt_content = mt_content.strip()
            if mt_content:
                try:
                    mt_now = time.time()
                    mt_id = f"mt_{int(mt_now*1000)}"
                    # who 是显示名，需要转为内部标识
                    author = "connor" if who.lower() == "connor" else "aion"
                    expect = 1 if mt_reply == "true" else 0
                    async with get_db() as mt_db:
                        await repository.insert_moment(
                            mt_db,
                            moment_id=mt_id,
                            author=author,
                            content=mt_content,
                            source_conv=f"chatroom:{room_id}",
                            source_msg_id=msg_id,
                            expect_reply=expect,
                            now=mt_now,
                        )
                        await mt_db.commit()
                    mt_data = {"type": "moment_new", "data": {
                        "id": mt_id, "author": author, "content": mt_content,
                        "expect_reply": expect, "created_at": mt_now,
                        "comments": [], "reactions": [],
                    }}
                    await _q.put(mt_data)
                    await broadcast_synced(ws_manager, mt_data)
                    if expect:
                        from routes.moments import _trigger_ai_replies
                        spawn_generation_task(_trigger_ai_replies(mt_id, exclude_author=author), background=True)
                except Exception as e:
                    print(f"[CHATROOM_MOMENT] 发布失败: {e}")

    # ── MEMORY ──
    memory_matches = MEMORY_CMD_PATTERN.findall(full_text)
    if memory_matches:
        full_text = MEMORY_CMD_PATTERN.sub("", full_text)
        for mem_content in memory_matches:
            mem_content = mem_content.strip()
            if mem_content:
                try:
                    if who_identity == "aion":
                        mem_data = await _save_main_memory_from_chatroom(room_id, msg_id, mem_content)
                        await broadcast_synced(ws_manager, {"type": "memory_added", "data": mem_data})
                        mem_id = mem_data["id"]
                        target_label = f"{who_label}记忆库"
                    else:
                        # Connor 的显式记忆始终进入聊天室/Connor 记忆库；群聊中也按 Connor 作用域保存。
                        mem_id = await save_chatroom_memory(
                            room_id=room_id, scope="connor", content=mem_content,
                            keywords="", importance=0.5,
                        )
                        target_label = f"{who_label}记忆库"
                    await _chatroom_sys_msg(room_id, f"💾 {who_label}记住了：{mem_content[:50]}", _q, after_msg_id=msg_id)
                    mr_data = {
                        "type": "memory_record",
                        "msg_id": msg_id,
                        "content": mem_content,
                        "mem_id": mem_id,
                        "store": "main" if who_identity == "aion" else "chatroom",
                    }
                    await _q.put(mr_data)
                    await ws_manager.broadcast({"type": "memory_record", "data": mr_data})
                    print(f"[CHATROOM_MEMORY] {who_label} -> {target_label}: {mem_content[:80]}")
                except Exception as e:
                    print(f"[CHATROOM_MEMORY] 录入失败: {e}")

    # ── 许愿池 ──
    wish_matches = WISH_CMD_PATTERN.findall(full_text)
    if wish_matches:
        full_text = WISH_CMD_PATTERN.sub("", full_text)
        try:
            from wish_pool import create_wish
            for wish_content in wish_matches:
                wish_content = wish_content.strip()
                if not wish_content:
                    continue
                await create_wish(
                    author=who_identity,
                    content=wish_content,
                    visibility="shared",
                    origin="chat_command",
                    source_type="chatroom_command",
                    source_ref=f"{room_id}:{msg_id}",
                )
                print(f"[CHATROOM_WISH] {who_label}: {wish_content[:80]}")
        except Exception as e:
            print(f"[CHATROOM_WISH] 许愿失败: {e}")

    # ── POI 搜索 ──
    poi_matches = POI_SEARCH_PATTERN.findall(full_text)
    if poi_matches:
        full_text = POI_SEARCH_PATTERN.sub("", full_text)
        triggered["poi"] = poi_matches

    # ── 玩具 ──
    from svakom_ai import process_commands as process_svakom_commands
    full_text = await process_svakom_commands(full_text, msg_id, room_id=room_id)
    from ankni_ai import process_commands as process_ankni_commands
    full_text = await process_ankni_commands(full_text, msg_id, room_id=room_id)
    toy_matches = TOY_CMD_PATTERN.findall(full_text) if allow_legacy_toy() else []
    full_text = TOY_CMD_PATTERN.sub("", full_text)
    if toy_matches and allow_legacy_toy():
        full_text = TOY_CMD_PATTERN.sub("", full_text)
        triggered["toy_commands"] = toy_matches
        toy_data = {"type": "toy_command", "commands": toy_matches, "msg_id": msg_id, "epoch": toy_selection_state()["epoch"]}
        await _q.put(toy_data)
        await ws_manager.broadcast({"type": "toy_command", "data": toy_data})

    # ── 桌宠 ──
    pet_matches = PET_CMD_PATTERN.findall(full_text)
    if pet_matches:
        full_text = PET_CMD_PATTERN.sub("", full_text)
        await ws_manager.broadcast({"type": "pet_command", "data": {"action": pet_matches[-1].lower()}})

    # ── 钱包转账（AI 侧） ──
    transfer_matches = TRANSFER_CMD_PATTERN.findall(full_text)
    for _t_recipient, t_amount_str in transfer_matches:
        try:
            t_val = float(t_amount_str)
            if t_val > 0:
                if who.lower() == "connor":
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"cwt_{int(t_now*1000)}"
                        await repository.insert_bookkeeping(
                            t_db,
                            entry_id=t_id,
                            record_type='connor_wallet_ai',
                            amount=-t_val,
                            description=f'{who_label}转账给用户 {t_val}元',
                            now=t_now,
                        )
                        await t_db.commit()
                    await ws_manager.broadcast({"type": "connor_wallet_update"})
                    print(f"[CONNOR_WALLET] {who_label} 转账: -{t_val}元")
                elif who.lower() == "aion":
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"wt_{int(t_now*1000)}"
                        await repository.insert_bookkeeping(
                            t_db,
                            entry_id=t_id,
                            record_type='wallet_ai',
                            amount=-t_val,
                            description=f'{who_label}转账给用户 {t_val}元',
                            now=t_now,
                        )
                        await t_db.commit()
                    await ws_manager.broadcast({"type": "wallet_update"})
                    print(f"[WALLET] {who_label} 转账: -{t_val}元")
        except (ValueError, Exception):
            pass

    # ── 图片生成 ──
    full_text, image_prompt, is_selfie = extract_image_command(full_text)
    if image_prompt:
        triggered["image_gen"] = {"prompt": image_prompt, "is_selfie": is_selfie}

    # ── 视频通话 ──
    song_match = SONG_CMD_PATTERN.search(full_text)
    if song_match:
        song_prompt = None
        if SETTINGS.get("song_gen_enabled", False):
            prompt = song_match.group(1).strip()
            if prompt:
                triggered["song_gen"] = {"prompt": prompt}
                song_prompt = prompt
        full_text = SONG_CMD_PATTERN.sub("", full_text)
        if song_prompt:
            full_text = clean_song_visible_reply(full_text)

    if VIDEO_CALL_CMD in full_text:
        full_text = full_text.replace(VIDEO_CALL_CMD, "")

    # 清理 META 标签
    full_text = META_TAG_PATTERN.sub("", full_text)

    full_text = await process_widget_control_commands(full_text, who_identity)
    return _visible_chatroom_text(full_text), triggered


async def _start_chatroom_lounge_visit(
    actor_id: str,
    friend_id: str,
    topic: str,
    *,
    room_id: str,
    msg_id: str,
    queue: asyncio.Queue,
) -> str:
    """Start only an enabled friend owned by the chatroom reply's real actor."""
    from lounge_visit import LoungeVisitCoordinator
    from lounge_visit_reporting import publish_outbound_report
    from lounge_visit_status import (
        create_chatroom_status,
        downgrade_status,
        remove_status,
    )
    from mcp_client import mcp_manager
    from routes.lounge_friends import (
        compose_lounge_message,
        configured_actors,
        friend_store,
        lounge_repository_provider,
    )

    try:
        friend = friend_store.get_owned(actor_id, friend_id)
    except KeyError:
        return ""
    if not is_chat_visit_friend_allowed(friend) or not topic:
        return ""

    def actor_name(known_actor_id: str) -> str:
        return next(
            (
                actor["display_name"]
                for actor in configured_actors()
                if actor["id"] == known_actor_id
            ),
            "",
        )

    status_handle = None
    try:
        async with get_db() as db:
            status_handle, status_message = await create_chatroom_status(
                db,
                room_id,
                actor_name(actor_id),
                friend.display_name,
                msg_id,
            )
        await queue.put({"type": "system_msg", "message": status_message})
        await broadcast_synced(
            manager, {"type": "chatroom_msg_created", "data": status_message}
        )
    except Exception:
        status_handle = None

    async def run() -> None:
        report_message = None
        try:
            async with lounge_repository_provider() as repository:
                result = await LoungeVisitCoordinator(
                    friend_store,
                    repository,
                    mcp_manager,
                    actor_name_resolver=actor_name,
                ).run_visit(actor_id, friend_id, "chat", topic, compose_lounge_message)
                report_message = await publish_outbound_report(
                    actor_id,
                    friend.display_name,
                    result,
                    repository,
                    status_id=status_handle.status_id if status_handle else "",
                )
        except Exception:
            report_message = None
        if status_handle is None:
            return
        try:
            async with get_db() as db:
                if report_message:
                    removed = await remove_status(db, status_handle)
                    if removed:
                        await broadcast_synced(
                            manager,
                            {
                                "type": "chatroom_msg_deleted",
                                "data": {
                                    "id": status_handle.message_id,
                                    "room_id": status_handle.scope_id,
                                },
                            },
                        )
                else:
                    updated = await downgrade_status(db, status_handle)
                    if updated:
                        await broadcast_synced(
                            manager,
                            {"type": "chatroom_msg_updated", "data": updated},
                        )
        except Exception:
            pass

    spawn_generation_task(run())
    return friend.id
