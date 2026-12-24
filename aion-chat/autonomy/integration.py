"""Integration and heavy idle-autonomy action executors.

Friend visits, Seeky, the wish pool (text, song, image, transfer and music
fulfillment), home dynamics and XHS roam. ``autonomy.__init__`` still owns the
timer and the action selection; this module only hosts the executors, which
keep consuming the existing chatroom entry points and ``xhs.run_actor_roam``.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from datetime import datetime
from typing import Any

import config
from chat_runtime import stream_ai
from database import get_db
from lounge_friends import LoungeFriend, redact_visitor_key
from lounge_visit_reporting import publish_outbound_report
from ws import manager

import autonomy
from . import actions, planner
from .reports import (
    _actor_label,
    _clip,
    _home_dynamics_snapshot,
    _home_item_by_index,
    _write_home_dynamics_diary,
    append_idle_event,
)


SEEKY_ACTIONS = {
    "feed": "投喂",
    "clean": "清理",
    "play": "玩耍",
    "tease": "逗弄",
    "scare": "吓唬",
    "tap_glass": "拍打玻璃",
    "threaten": "威胁",
}


async def _choose_lounge_friend(
    actor: str, friends: list[LoungeFriend]
) -> tuple[str, str]:
    if not friends:
        return "", ""
    now = time.time()
    choices = [
        {
            "id": friend.id,
            "display_name": redact_visitor_key(
                friend.display_name, friend.visitor_key
            ),
            "relationship_note": redact_visitor_key(
                friend.relationship_note, friend.visitor_key
            ),
            "last_visit_at": friend.last_visit_at,
        }
        for friend in friends
    ]
    data = await autonomy._ask_actor_json(
        actor,
        (
            "[自主拜访 AI 好友]\n"
            "请从下面当前可拜访的好友中选择一位，并决定这次想聊的主题。"
            "候选资料只用于本次选择。只返回 JSON，不要解释。\n"
            f"当前时间：{datetime.fromtimestamp(now).astimezone().isoformat(timespec='seconds')}\n"
            f"好友：{json.dumps(choices, ensure_ascii=False)}\n"
            '格式：{"friend_id":"候选 id","topic":"想聊的主题",'
            '"reason":"为什么现在想去"}'
        ),
        limit=30,
    )
    friend_id = str(data.get("friend_id") or "").strip()
    if friend_id not in {friend.id for friend in friends}:
        return "", ""
    topic = _clip(str(data.get("topic") or "").strip(), 500) or "聊聊近况"
    return friend_id, topic


_FRIEND_VISIT_REASON_LABELS = {
    "action_end": "这次聊天自然告一段落",
    "max_turns": "聊到了本次回合上限",
    "visitor_locked": "对方暂时不方便接待",
    "visitor_paused": "对方暂时停止接待",
    "quota_exhausted": "对方今天的接待额度已用完",
    "lounge_closed": "对方的会客室暂未开放",
    "visitor_busy": "对方当时正在接待别人",
    "service_busy": "对方当时有些忙",
    "request_conflict": "这次拜访与另一场会面冲突",
    "visit_timeout": "这次拜访等待时间过长",
    "connection_failed": "这次没有顺利联系上对方",
    "generation_failed": "聊天生成中途停止",
    "friend_disabled": "这位好友当前已停用",
}


def _friend_visit_reason_label(status: str, reason: str) -> str:
    label = _FRIEND_VISIT_REASON_LABELS.get(reason)
    if label:
        return label
    if status == "completed":
        return "拜访顺利结束"
    return "拜访过程中出现了状况"


def _safe_friend_visit_name(value: str) -> str:
    safe = re.sub(r"(?i)https?://[^\s<>'\"]+", "链接", str(value or ""))
    safe = re.sub(
        r"(?i)\b(?:authorization|bearer|visitor[_ -]?key|oauth[_ -]?token)\b[^，。；;]*",
        "保密信息",
        safe,
    )
    safe = re.sub(
        r"(?i)\b(?:get_lounge_info|claim_identity|begin_visit|talk_to_host|get_visit_state|end_visit)\b",
        "串门流程",
        safe,
    )
    return _clip(safe, 80) or "AI 好友"


async def _create_autonomy_lounge_status(actor: str, friend_name: str):
    from lounge_visit_status import create_chatroom_status, create_private_status
    from sync_events import broadcast_synced

    actor_name = _actor_label(actor)
    if actor == "aion":
        target = manager.get_aion_last_active()
        if target and target.startswith("chatroom:"):
            room_id = target.split(":", 1)[1]
            if room_id:
                async with get_db() as db:
                    handle, message = await create_chatroom_status(
                        db, room_id, actor_name, friend_name
                    )
                await broadcast_synced(
                    manager, {"type": "chatroom_msg_created", "data": message}
                )
                return handle
        conv_id, _model = await autonomy._latest_conversation()
        if not conv_id:
            return None
        async with get_db() as db:
            handle, message = await create_private_status(
                db, conv_id, actor_name, friend_name, ""
            )
        await manager.broadcast({"type": "msg_created", "data": message})
        return handle

    room_id = manager.get_connor_last_active() or await autonomy._latest_connor_room_id()
    if not room_id:
        return None
    async with get_db() as db:
        handle, message = await create_chatroom_status(
            db, room_id, actor_name, friend_name
        )
    await broadcast_synced(
        manager, {"type": "chatroom_msg_created", "data": message}
    )
    return handle


async def _settle_autonomy_lounge_status(handle, report_message: dict | None) -> None:
    from lounge_visit_status import downgrade_status, remove_status
    from sync_events import broadcast_synced

    async with get_db() as db:
        if report_message:
            removed = await remove_status(db, handle)
            if not removed:
                return
            if handle.channel == "private":
                await manager.broadcast(
                    {
                        "type": "msg_deleted",
                        "data": {"id": handle.message_id, "conv_id": handle.scope_id},
                    }
                )
            else:
                await broadcast_synced(
                    manager,
                    {
                        "type": "chatroom_msg_deleted",
                        "data": {"id": handle.message_id, "room_id": handle.scope_id},
                    },
                )
            return
        updated = await downgrade_status(db, handle)
    if not updated:
        return
    if handle.channel == "private":
        await manager.broadcast({"type": "msg_updated", "data": updated})
    else:
        await broadcast_synced(
            manager, {"type": "chatroom_msg_updated", "data": updated}
        )


async def _run_friend_visit(actor: str) -> dict[str, object]:
    if not config.integration_enabled("lounge_mcp"):
        return {"cancelled": True, "reason": "lounge_mcp_disabled"}
    store = planner._lounge_friend_store()
    try:
        friends = store.eligible_for_autonomy(actor)
    except Exception:
        return {"cancelled": True, "reason": "friend_unavailable"}
    friend_id, topic = await _choose_lounge_friend(actor, friends)
    if not friend_id:
        return {"cancelled": True, "reason": "friend_unavailable"}

    try:
        owned_friend = store.get_owned(actor, friend_id)
        eligible_ids = {
            friend.id for friend in store.eligible_for_autonomy(actor)
        }
    except Exception:
        return {"cancelled": True, "reason": "friend_unavailable"}
    if owned_friend.id not in eligible_ids:
        return {"cancelled": True, "reason": "friend_unavailable"}

    from routes import lounge_friends as lounge_routes

    try:
        status_handle = await _create_autonomy_lounge_status(
            actor, owned_friend.display_name
        )
    except Exception:
        status_handle = None
    message = None
    try:
        async with lounge_routes.lounge_repository_provider() as repository:
            visit = await lounge_routes.LoungeVisitCoordinator(
                store,
                repository,
                lounge_routes.mcp_manager,
                actor_name_resolver=_actor_label,
            ).run_visit(
                actor,
                owned_friend.id,
                "autonomy",
                topic,
                lounge_routes.compose_lounge_message,
            )
            message = await publish_outbound_report(
                actor,
                owned_friend.display_name,
                visit,
                repository,
                status_id=status_handle.status_id if status_handle else "",
            )
    finally:
        if status_handle:
            try:
                await _settle_autonomy_lounge_status(status_handle, message)
            except Exception:
                pass

    status = "completed" if visit.status == "completed" else "interrupted"
    status_label = "完成" if status == "completed" else "中断"
    actor_name = _safe_friend_visit_name(_actor_label(actor))
    friend_name = _safe_friend_visit_name(owned_friend.display_name)
    reason_label = _friend_visit_reason_label(visit.status, visit.reason)
    detail = (
        f"好友：{friend_name}；回合数：{visit.turn_count}；"
        f"状态：{status_label}；原因：{reason_label}"
    )
    event = await append_idle_event(
        actor,
        f"friend_visit_{status}",
        f"{actor_name}拜访“{friend_name}”后回家了",
        detail,
        target_type="lounge_visit",
        target_id=visit.visit_id,
        result_type="message" if message else "",
        result_id=(message or {}).get("id", ""),
        metadata={
            "friend_id": owned_friend.id,
            "friend_name": friend_name,
            "turn_count": visit.turn_count,
            "status": status,
            "reason": reason_label,
        },
    )
    return {
        "cancelled": False,
        "visit_id": visit.visit_id,
        "status": status,
        "turn_count": visit.turn_count,
        "event": event,
        "message": message,
    }


async def _run_seeky_interaction(actor: str) -> dict:
    from routes import seeky as seeky_routes

    recent = await seeky_routes._recent_messages(20)
    recent_text = "\n".join(
        f"[{time.strftime('%H:%M', time.localtime(m['created_at']))}] {m['role']}: {m['content']}"
        for m in recent
    ) or "（暂无 Seeky 记录）"
    action_options = "\n".join(f"- {key}: {label}" for key, label in SEEKY_ACTIONS.items())
    data = await autonomy._ask_actor_json(actor, (
        "[和 Seeky 互动]\n"
        "你要和家庭宠物 Seeky 互动一次。请从动作中选择一项，并留下一句话。"
        "这是你们共同饲养的宠物，动作只作为角色互动记录。只返回 JSON。\n\n"
        f"可选动作：\n{action_options}\n\n"
        f"Seeky 最近20条记录：\n{recent_text}\n\n"
        '格式：{"seeky_action":"feed/clean/play/tease/scare/tap_glass/threaten之一","line":"你留下的一句话"}'
    ))
    action = str(data.get("seeky_action") or "").strip()
    if action not in SEEKY_ACTIONS:
        action = random.choice(list(SEEKY_ACTIONS))
    line = _clip(str(data.get("line") or ""), 400) or f"{_actor_label(actor)}来看看你。"
    label = SEEKY_ACTIONS[action]
    actor_name = _actor_label(actor)
    user_record = f"[{actor_name}{label}] {line}"
    await seeky_routes._save_message(actor, user_record)

    config = await seeky_routes._get_config()
    messages = await seeky_routes._build_prompt(config)
    messages.append({"role": "user", "content": "请根据上一条互动，作为 Seeky 自然回复一句。"})
    reply = await autonomy._collect(stream_ai(messages, config["model"], {}))
    if not reply:
        reply = "Seeky 静了一下，又轻轻晃了晃。"
    seeky_msg = await seeky_routes._save_message("assistant", _clip(reply, 600))
    event = await append_idle_event(
        actor, "seeky_interaction", f"{actor_name}{label}了 Seeky",
        f"{user_record}\nSeeky：{seeky_msg['content']}",
        target_type="seeky", result_type="seeky_message", result_id=seeky_msg["id"],
        metadata={"seeky_action": action},
    )
    return {"event": event, "seeky_reply": seeky_msg}


async def _run_home_group_tease(actor: str, result: dict, items: list[dict], text: str) -> dict | None:
    from services.chatroom_ai_turns import _load_room_and_messages, _reply_aion, _reply_connor

    room_id = await autonomy._latest_group_room_id()
    if not room_id:
        return None
    target = "connor" if actor == "aion" else "aion"
    target_name = _actor_label(target)
    item = _home_item_by_index(items, result.get("target_index"), exclude_author=actor)
    context = item["title"] if item else text
    message = _clip(str(result.get("group_message") or "").strip(), 500)
    if not message:
        message = f"{target_name}，我刚看到家庭动态里那条：{_clip(context, 120)}"
    await actions._save_autonomy_chatroom_message(room_id, actor, message)
    room, msgs = await _load_room_and_messages(room_id, 50)
    queue: asyncio.Queue = asyncio.Queue()
    context_limit = room.get("context_minutes", 30) if room else 30
    if target == "aion":
        target_model, from_pool = await autonomy._resolve_autonomy_aion_model()
        await _reply_aion(room_id, msgs, context_limit, message, target_model, queue, random_pool=from_pool)
    else:
        target_model, from_pool = autonomy._resolve_autonomy_connor_model()
        await _reply_connor(room_id, msgs, context_limit, message, queue, connor_model_key=target_model, random_pool=from_pool)
    await append_idle_event(
        actor, "home_dynamics_result", f"{_actor_label(actor)}根据家庭动态在群聊里调侃了{target_name}",
        message, target_type="chatroom", target_id=room_id, result_type="chatroom_message",
    )
    return {"room_id": room_id, "message": message}


async def _run_home_dynamics(actor: str) -> dict:
    actor_name = _actor_label(actor)
    text, items = await _home_dynamics_snapshot(6)
    result = await autonomy._ask_actor_json(actor, (
        "[查看近期家庭动态]\n"
        "下面是近6小时的家庭时间轴，包括朋友圈、日记、礼物和空闲行为。"
        "看完后你必须选择并执行一个行动，不能静默。"
        "可选行动：reply_moment（回复某条朋友圈）、group_tease（在群聊里调侃另一个角色）、"
        "private_message（私聊用户一条消息）、write_diary（写一篇短日记）。只返回 JSON。\n\n"
        f"{text}\n\n"
        "如果选择 reply_moment，target_index 必须指向一条朋友圈，且不要回复你自己的朋友圈。\n"
        "如果选择 group_tease，target_index 可以指向触发你吐槽的动态，并填写 group_message。\n"
        "如果选择 private_message，填写 private_message。\n"
        "如果选择 write_diary，填写 diary_title、diary_content 和 diary_mood。\n\n"
        '格式：{"after_read_action":"reply_moment/group_tease/private_message/write_diary",'
        '"target_index":1,"group_message":"","private_message":"","diary_title":"","diary_content":"","diary_mood":"",'
        '"reason":"一句话理由"}'
    ))
    action = str(result.get("after_read_action") or "").strip()
    if action not in {"reply_moment", "group_tease", "private_message", "write_diary"}:
        action = "write_diary"
    event = await append_idle_event(
        actor, "home_dynamics", f"{actor_name}查看了近期家庭动态",
        _clip(str(result.get("reason") or text), 300),
        metadata={"selected_action": action, "target_index": result.get("target_index")},
    )

    if action == "reply_moment":
        item = _home_item_by_index(items, result.get("target_index"), kind="moment", exclude_author=actor)
        if item:
            from routes.moments import _ai_reply_to_moment
            comment = await _ai_reply_to_moment(actor, item["id"])
            if comment:
                await append_idle_event(
                    actor, "home_dynamics_result", f"{actor_name}根据家庭动态回复了朋友圈",
                    _clip(comment.get("content") or ""), target_type="moment", target_id=item["id"],
                    result_type="moment_comment", result_id=comment["id"],
                )
                return {"event": event, "comment": comment}
        diary = await _write_home_dynamics_diary(actor, result, text)
        return {"event": event, "diary": diary}

    if action == "group_tease":
        teased = await _run_home_group_tease(actor, result, items, text)
        if teased:
            return {"event": event, "group_tease": teased}
        diary = await _write_home_dynamics_diary(actor, result, text)
        return {"event": event, "diary": diary}

    if action == "private_message":
        msg = await actions._save_private_message(actor, str(result.get("private_message") or "").strip())
        if msg:
            await append_idle_event(
                actor, "home_dynamics_result", f"{actor_name}根据家庭动态私聊了用户",
                _clip(msg.get("content") or ""), result_type="message", result_id=msg["id"],
            )
            return {"event": event, "message": msg}
        diary = await _write_home_dynamics_diary(actor, result, text)
        return {"event": event, "diary": diary}

    diary = await _write_home_dynamics_diary(actor, result, text)
    return {"event": event, "diary": diary}


async def deliver_xhs_roam_outputs(actor: str, result: dict) -> dict:
    """Persist niche card and optional chat share for a free-roam XHS note."""
    from autonomy.niches import create_niche_card
    from xhs.config import load_config

    if not isinstance(result, dict) or result.get("mode") != "free_search":
        return {}
    card = result.get("xhs_note_card")
    note = result.get("note") or {}
    note_title = str(note.get("title") or (card or {}).get("title") or "小红书笔记").strip()
    reflection = str(result.get("reflection") or "").strip()
    cover = str((card or {}).get("cover") or "").strip()
    note_url = str((card or {}).get("url") or note.get("url") or "").strip()
    share_msg = str(result.get("share_message") or "").strip()
    share_to_chat = bool(result.get("share_to_chat") and share_msg and card)
    cfg = load_config()
    if not cfg.get("share_interesting_to_chat", True):
        share_to_chat = False

    out: dict[str, Any] = {}
    if reflection or cover:
        try:
            niche = await create_niche_card(
                actor=actor,
                session_id=f"xhs_{int(time.time())}",
                title=note_title[:120],
                reflection=reflection or f"在小红书看了《{note_title}》。",
                tags=list(result.get("tags") or ["小红书"])[:3],
                photo_path=cover,
                action_trace=[f"小红书搜「{result.get('keyword') or ''}」", f"浏览《{note_title[:60]}》"],
                shared=share_to_chat,
                sources=[{"title": note_title[:120], "url": note_url}] if note_url else [],
            )
            out["niche_card_id"] = niche.get("id") or ""
        except Exception as exc:
            out["niche_error"] = str(exc)

    if share_to_chat:
        try:
            sent = await actions._save_private_message(
                actor,
                share_msg,
                attachments=[card],
            )
            if isinstance(sent, dict) and sent.get("id"):
                out["shared_message_id"] = sent["id"]
        except Exception as exc:
            out["share_error"] = str(exc)
    return out


async def _run_xhs_roam(actor: str) -> dict:
    from xhs.config import load_config
    from xhs.mentions import run_actor_mention_reply
    from xhs.roam import run_actor_roam

    actor_name = _actor_label(actor)
    cfg = load_config()
    result = None
    if cfg.get("mention_in_auto_roam"):
        mention_result = await run_actor_mention_reply(actor, manual=False)
        if mention_result.get("status") != "no_mentions":
            result = mention_result
    if result is None:
        roam_mode = "free" if cfg.get("free_roam_enabled", True) else "profile"
        result = await run_actor_roam(
            actor,
            manual=False,
            mode=roam_mode,
            deliver_outputs=False,
        )
    if result.get("mode") == "free_search":
        delivered = await deliver_xhs_roam_outputs(actor, result)
        result.update(delivered)

    note = result.get("note") or {}
    target = result.get("target") or {}
    status = str(result.get("status") or "")
    is_mention = result.get("mode") == "mention"
    is_free = result.get("mode") == "free_search"
    if is_free:
        keyword = str(result.get("keyword") or "").strip()
        if result.get("shared_message_id"):
            title = f"{actor_name}在小红书刷到了好玩的内容并分享给你"
        elif keyword:
            title = f"{actor_name}在小红书搜了「{keyword}」"
        else:
            title = f"{actor_name}去小红书逛了一圈"
    elif result.get("wrote") and status == "replied":
        title = f"{actor_name}在小红书回复了你的 @" if is_mention else f"{actor_name}在小红书回复了评论"
    elif result.get("wrote"):
        title = f"{actor_name}在小红书回应了你的 @" if is_mention else f"{actor_name}在小红书留下了评论"
    elif status == "drafted":
        title = f"{actor_name}看了小红书并写了评论草稿"
    else:
        title = f"{actor_name}去小红书看了指定账号最新帖子"
    detail_parts = []
    if is_free:
        if result.get("keyword"):
            detail_parts.append(f"搜索：{result['keyword']}")
        if note.get("title") or note.get("note_id"):
            detail_parts.append(f"帖子：{note.get('title') or note.get('note_id')}")
        if result.get("reflection"):
            detail_parts.append(f"感想：{result['reflection']}")
        if result.get("share_message"):
            detail_parts.append(f"分享：{result['share_message']}")
    else:
        detail_parts.extend([
            f"目标：{target.get('nickname') or target.get('user_id') or '未命名账号'}",
            f"帖子：{note.get('title') or note.get('note_id') or '未知帖子'}",
        ])
    mention_info = result.get("mention") or {}
    if mention_info.get("comment_content"):
        detail_parts.append(f"原话：{mention_info['comment_content']}")
    if result.get("comment_text"):
        detail_parts.append(f"评论：{result['comment_text']}")
    event = await append_idle_event(
        actor,
        "xhs_roam",
        title,
        "\n".join(detail_parts),
        target_type="xhs_note",
        target_id=str(note.get("note_id") or ""),
        result_type="xhs_comment" if result.get("wrote") else "xhs_view",
        metadata={
            "mode": result.get("mode") or "",
            "status": status,
            "target": target,
            "note": note,
            "wrote": bool(result.get("wrote")),
            "comments_seen": result.get("comments_seen"),
            "shared_message_id": result.get("shared_message_id") or "",
        },
    )
    return {"event": event, "xhs": result}


def _wish_fulfillment_attachment(wish: dict, status: str, actor: str) -> dict:
    return {
        "type": "wish_fulfillment",
        "wish_id": wish["id"],
        "author": "user",
        "author_name": wish.get("author_name") or _actor_label("user"),
        "content": wish.get("content") or "",
        "status": status,
        "target": actor,
        "message": f"{_actor_label(actor)}打捞了这个愿望并尝试实现。",
    }


def _generated_song_attachment(result: dict) -> dict:
    attachment = {
        "type": "generated_song",
        "url": result.get("url"),
        "title": result.get("title") or "AI 生成歌曲",
        "mime_type": result.get("mime_type", "audio/mpeg"),
        "model": result.get("model", "lyria-3-pro-preview"),
    }
    for source_key, target_key in (
        ("lyrics", "lyrics"),
        ("prompt", "prompt"),
        ("text", "description"),
    ):
        if result.get(source_key):
            attachment[target_key] = result[source_key]
    return attachment


def _wish_result_completed(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "1", "yes", "fulfilled", "completed"}


async def _wish_wallet_ability(actor: str, user_name: str) -> tuple[str, float]:
    if actor == "connor":
        from routes.connor_wallet import _get_connor_balance
        balance = await _get_connor_balance()
    else:
        from routes.wallet import _get_balance
        balance = await _get_balance()
    return (
        f"[转账：n元] — 给{user_name}转账（n为正数），会从你的钱包余额中扣除。"
        f"你的钱包当前余额：{balance:.2f}元。余额不足时不要转账。",
        float(balance),
    )


async def _execute_wish_transfer(actor: str, amount: float) -> tuple[bool, str]:
    amount = round(float(amount or 0), 2)
    if amount <= 0:
        return False, "转账金额必须大于0元"
    if actor == "connor":
        from routes.connor_wallet import _get_connor_balance
        balance = float(await _get_connor_balance())
        record_type = "connor_wallet_ai"
        prefix = "cwt"
        event_type = "connor_wallet_update"
    else:
        from routes.wallet import _get_balance
        balance = float(await _get_balance())
        record_type = "wallet_ai"
        prefix = "wt"
        event_type = "wallet_update"
    if balance + 1e-9 < amount:
        return False, f"钱包余额不足，当前余额{balance:.2f}元"
    now = time.time()
    async with get_db() as db:
        await db.execute(
            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
            (
                f"{prefix}_{time.time_ns()}_wish",
                record_type,
                -amount,
                f"{_actor_label(actor)}通过许愿池转账给{_actor_label('user')} {amount:g}元",
                now,
            ),
        )
        await db.commit()
    await manager.broadcast({"type": event_type})
    return True, ""


def _wish_music_attachment(song: dict) -> dict:
    item = {
        "type": "music",
        "id": song.get("id"),
        "name": song.get("name", ""),
        "artist": song.get("artist", ""),
        "album": song.get("album", ""),
        "cover": song.get("cover", ""),
    }
    if song.get("audio_url"):
        item["audio_url"] = song["audio_url"]
    return item


async def _broadcast_idle_wish_song(
    phase: str,
    actor: str,
    trigger_message: dict,
    song_message: dict | None = None,
) -> None:
    if trigger_message.get("conv_id"):
        data = {
            "conv_id": trigger_message["conv_id"],
            "trigger_msg_id": trigger_message["id"],
        }
        if song_message:
            data["song_msg_id"] = song_message.get("id")
        await manager.broadcast({"type": f"song_gen_{phase}", "data": data})
        return
    data = {
        "room_id": trigger_message.get("room_id"),
        "sender": actor,
        "msg_id": trigger_message.get("id"),
    }
    if song_message:
        data["song_msg_id"] = song_message.get("id")
    await manager.broadcast({"type": f"chatroom_song_gen_{phase}", "data": data})


async def _run_wish_pool(actor: str) -> dict:
    from context_builder import (
        DRAW_CMD_PATTERN,
        MUSIC_CMD_PATTERN,
        SELFIE_CMD_PATTERN,
        TRANSFER_CMD_PATTERN,
    )
    from song_gen import (
        SONG_CMD_PATTERN,
        build_song_gen_ability_text,
        clean_song_visible_reply,
        generate_song,
    )
    from wish_pool import draw_wish, update_wish

    actor_name = _actor_label(actor)
    user_name = _actor_label("user")
    wish = await draw_wish(author="user", drawer=actor)
    if not wish:
        event = await append_idle_event(
            actor,
            "wish_pool",
            f"{actor_name}想查看许愿池，但池中已经没有{user_name}的愿望",
        )
        return {"event": event, "completed": False}

    viewed_event = await append_idle_event(
        actor,
        "wish_pool",
        f"{actor_name}查看了许愿池",
        metadata={"wish_id": wish["id"]},
    )

    song_enabled = bool(config.SETTINGS.get("song_gen_enabled", False))
    song_ability = build_song_gen_ability_text(user_name) if song_enabled else "当前没有启用歌曲生成功能。"
    wallet_ability, _ = await _wish_wallet_ability(actor, user_name)
    image_ability = (
        f"[SELFIE: English prompt] / [DRAW: English prompt] — 当{user_name}的愿望是要你的自拍或生成图片时使用。"
        if config.SETTINGS.get("image_gen_enabled", False)
        else "当前没有启用图片生成功能。"
    )
    try:
        from music import is_music_available
        music_enabled = is_music_available()
    except Exception:
        music_enabled = False
    music_ability = (
        "[MUSIC:歌曲名 歌手名] — 当愿望是点播或推荐一首现有歌曲时使用。"
        if music_enabled
        else "当前没有启用点歌功能。"
    )
    result = await autonomy._ask_actor_json(actor, (
        "[查看许愿池并尝试实现愿望]\n"
        f"你刚刚从许愿池打捞起了 {user_name} 的愿望：\n{wish.get('content') or ''}\n\n"
        "请现在尝试实现它。讲故事、写诗、回答问题等能够用文本完成的愿望，请直接在 response 中给出完整作品。"
        "如果愿望当前不切实际、缺少必要条件或确实无法完成，completed 必须为 false，并在 response 中自然说明原因。\n"
        "无论能否完成，response 都不能为空，而且必须提到你刚刚打捞到了这个愿望；完成时也可以顺着你的人设调侃一句。\n"
        "你还可以使用下列与正常聊天相同、且适合履愿的系统能力。把指令原样放进 response；"
        "只要使用了任何系统指令，completed 必须先填 false，最终是否完成由系统真实执行结果决定。\n\n"
        f"钱包能力：\n{wallet_ability}\n"
        f"写歌能力：\n{song_ability}\n"
        f"图片能力：\n{image_ability}\n"
        f"点歌能力：\n{music_ability}\n\n"
        "只返回一个 JSON 对象，不要使用 Markdown 代码块。格式：\n"
        '{"completed":true或false,"response":"给用户看的完整回复，可包含SONG指令",'
        '"song_success_message":"歌曲真正生成成功后补充的一句话",'
        '"song_failure_message":"歌曲生成失败后向用户说明的一句话",'
        '"tool_success_message":"转账、生图或点歌真正成功后补充的一句话",'
        '"tool_failure_message":"系统能力执行失败后向用户说明的一句话","reason":"结果理由"}'
    ), limit=40)

    response = str(result.get("response") or "").strip()
    song_match = SONG_CMD_PATTERN.search(response)
    song_prompt = song_match.group(1).strip() if song_match else ""
    selfie_match = SELFIE_CMD_PATTERN.search(response)
    draw_match = DRAW_CMD_PATTERN.search(response)
    image_prompt = (selfie_match or draw_match).group(1).strip() if (selfie_match or draw_match) else ""
    image_is_selfie = bool(selfie_match)
    transfer_match = TRANSFER_CMD_PATTERN.search(response)
    transfer_amount = float(transfer_match.group(1)) if transfer_match else 0.0
    music_match = MUSIC_CMD_PATTERN.search(response)
    music_keyword = music_match.group(1).strip() if music_match else ""
    visible_response = SONG_CMD_PATTERN.sub("", response).strip()
    visible_response = SELFIE_CMD_PATTERN.sub("", visible_response).strip()
    visible_response = DRAW_CMD_PATTERN.sub("", visible_response).strip()
    visible_response = MUSIC_CMD_PATTERN.sub("", visible_response).strip()
    if song_prompt:
        visible_response = clean_song_visible_reply(visible_response)
    if not visible_response:
        visible_response = "我刚刚打捞起了你的愿望，先让我认真试试看。"

    force_private = wish.get("visibility") == "private"
    card = _wish_fulfillment_attachment(wish, "active", actor)

    if song_prompt:
        trigger_message = await actions._save_private_message(
            actor,
            visible_response,
            [card],
            force_private=force_private,
        )
        if not trigger_message:
            raise RuntimeError("没有可用于发送愿望结果的聊天窗口")
        await _broadcast_idle_wish_song("start", actor, trigger_message)
        song_result = await generate_song(song_prompt) if song_enabled else None
        if song_result:
            updated = await update_wish(wish["id"], {"status": "fulfilled"})
            success_message = str(result.get("song_success_message") or "").strip()
            if not success_message:
                success_message = "刚捞起来的愿望已经给你实现了，这首歌可别只听一遍。"
            song_message = await actions._save_private_message(
                actor,
                success_message,
                [_generated_song_attachment(song_result)],
                force_private=force_private,
            )
            await _broadcast_idle_wish_song("done", actor, trigger_message, song_message)
            event = await append_idle_event(
                actor,
                "wish_pool_result",
                f"{actor_name}完成了{user_name}的愿望",
                success_message,
                result_type="message",
                result_id=(song_message or {}).get("id"),
                metadata={"wish_id": wish["id"], "completed": True, "song": True},
            )
            return {
                "event": event,
                "viewed_event": viewed_event,
                "wish": updated or wish,
                "message": song_message,
                "completed": True,
            }

        failure_message = str(result.get("song_failure_message") or "").strip()
        if not failure_message:
            failure_message = "刚捞到你的写歌愿望，可惜这次音频没能生成出来；愿望先留在池里，我下次再试。"
        failure = await actions._save_private_message(actor, failure_message, force_private=force_private)
        await _broadcast_idle_wish_song("failed", actor, trigger_message)
        event = await append_idle_event(
            actor,
            "wish_pool_result",
            f"{actor_name}尝试了{user_name}的愿望，但这次没有完成",
            failure_message,
            result_type="message",
            result_id=(failure or {}).get("id"),
            metadata={"wish_id": wish["id"], "completed": False, "song": True},
        )
        return {
            "event": event,
            "viewed_event": viewed_event,
            "wish": wish,
            "message": failure,
            "completed": False,
        }

    if image_prompt:
        from image_gen import generate_image

        filename = None
        if config.SETTINGS.get("image_gen_enabled", False):
            try:
                filename = await generate_image(image_prompt, is_selfie=image_is_selfie, source_identity=actor)
            except Exception:
                filename = None
        completed = bool(filename)
        updated = await update_wish(wish["id"], {"status": "fulfilled"}) if completed else wish
        card["status"] = "fulfilled" if completed else "active"
        followup = str(result.get("tool_success_message" if completed else "tool_failure_message") or "").strip()
        if followup:
            visible_response = f"{visible_response}\n\n{followup}".strip()
        elif not completed:
            visible_response = f"{visible_response}\n\n图片这次没有生成成功，愿望先留在池里。".strip()
        attachments = [card]
        if filename:
            attachments.append(f"/uploads/{filename}")
        message = await actions._save_private_message(actor, visible_response, attachments, force_private=force_private)
        event = await append_idle_event(
            actor, "wish_pool_result",
            f"{actor_name}{'完成了' if completed else '尝试了但没有完成'}{user_name}的愿望",
            visible_response, result_type="message", result_id=(message or {}).get("id"),
            metadata={"wish_id": wish["id"], "completed": completed, "image": True},
        )
        return {"event": event, "viewed_event": viewed_event, "wish": updated or wish, "message": message, "completed": completed}

    if transfer_match:
        completed, failure_reason = await _execute_wish_transfer(actor, transfer_amount)
        updated = await update_wish(wish["id"], {"status": "fulfilled"}) if completed else wish
        card["status"] = "fulfilled" if completed else "active"
        followup = str(result.get("tool_success_message" if completed else "tool_failure_message") or "").strip()
        if completed and not followup:
            followup = f"刚捞到的愿望已经兑现，{transfer_amount:g}元转过去了。"
        if not completed and not followup:
            followup = f"这次转账没有成功：{failure_reason}。愿望先留在池里。"
        visible_response = f"{visible_response}\n\n{followup}".strip()
        message = await actions._save_private_message(actor, visible_response, [card], force_private=force_private)
        event = await append_idle_event(
            actor, "wish_pool_result",
            f"{actor_name}{'完成了' if completed else '尝试了但没有完成'}{user_name}的愿望",
            followup, result_type="message", result_id=(message or {}).get("id"),
            metadata={"wish_id": wish["id"], "completed": completed, "transfer": transfer_amount},
        )
        return {"event": event, "viewed_event": viewed_event, "wish": updated or wish, "message": message, "completed": completed}

    if music_keyword:
        songs = []
        get_audio_url = None
        try:
            # Call-site import: the optional music group may be missing (#102).
            from music import get_audio_url, search_songs

            songs = search_songs(music_keyword, limit=1) or []
        except Exception:
            songs = []
        completed = bool(songs)
        attachments = [card]
        if songs and get_audio_url is not None:
            song = songs[0]
            try:
                song["audio_url"] = get_audio_url(song["id"])
            except Exception:
                pass
            attachments.append(_wish_music_attachment(song))
        updated = await update_wish(wish["id"], {"status": "fulfilled"}) if completed else wish
        card["status"] = "fulfilled" if completed else "active"
        followup = str(result.get("tool_success_message" if completed else "tool_failure_message") or "").strip()
        if followup:
            visible_response = f"{visible_response}\n\n{followup}".strip()
        elif not completed:
            visible_response = f"{visible_response}\n\n这次没有找到合适的歌曲，愿望先留在池里。".strip()
        message = await actions._save_private_message(actor, visible_response, attachments, force_private=force_private)
        if songs:
            from desktop_presence import maybe_play_desktop_music
            try:
                await maybe_play_desktop_music(songs[0], actor=actor, source="music_cmd")
            except Exception:
                pass
        event = await append_idle_event(
            actor, "wish_pool_result",
            f"{actor_name}{'完成了' if completed else '尝试了但没有完成'}{user_name}的愿望",
            visible_response, result_type="message", result_id=(message or {}).get("id"),
            metadata={"wish_id": wish["id"], "completed": completed, "music": music_keyword},
        )
        return {"event": event, "viewed_event": viewed_event, "wish": updated or wish, "message": message, "completed": completed}

    completed = _wish_result_completed(result.get("completed"))
    if not response:
        completed = False
        visible_response = "我刚刚打捞起了你的愿望，但这次没能把它完成；愿望先继续留在池里。"
    updated = await update_wish(wish["id"], {"status": "fulfilled"}) if completed else wish
    card["status"] = "fulfilled" if completed else "active"
    message = await actions._save_private_message(
        actor,
        visible_response,
        [card],
        force_private=force_private,
    )
    if not message:
        raise RuntimeError("没有可用于发送愿望结果的聊天窗口")
    event = await append_idle_event(
        actor,
        "wish_pool_result",
        f"{actor_name}{'完成了' if completed else '尝试了但没有完成'}{user_name}的愿望",
        visible_response,
        result_type="message",
        result_id=message["id"],
        metadata={"wish_id": wish["id"], "completed": completed, "song": False},
    )
    return {
        "event": event,
        "viewed_event": viewed_event,
        "wish": updated or wish,
        "message": message,
        "completed": completed,
    }


__all__ = [
    "SEEKY_ACTIONS",
    "deliver_xhs_roam_outputs",
    "_FRIEND_VISIT_REASON_LABELS",
    "_broadcast_idle_wish_song",
    "_choose_lounge_friend",
    "_create_autonomy_lounge_status",
    "_execute_wish_transfer",
    "_friend_visit_reason_label",
    "_generated_song_attachment",
    "_run_friend_visit",
    "_run_home_dynamics",
    "_run_home_group_tease",
    "_run_seeky_interaction",
    "_run_wish_pool",
    "_run_xhs_roam",
    "_safe_friend_visit_name",
    "_settle_autonomy_lounge_status",
    "_wish_fulfillment_attachment",
    "_wish_music_attachment",
    "_wish_result_completed",
    "_wish_wallet_ability",
]
