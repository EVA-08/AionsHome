"""Xiaohongshu @-mention state, filtering, detection and reply decisions.

Moved verbatim from ``xhs_lite`` in P4-T08. Runtime state still lives in
``xhs_lite_mentions_state.json`` and the reply path still delegates writing to
the worker through :mod:`xhs.client`.
"""

import json
import time
from typing import Any

from config import DATA_DIR

from .auth import _resolve_allowed_sender_ids, _sync_logged_in_user
from .client import _call_worker
from .config import (
    _atomic_write_json, _ensure_roam_allowed, _record_daily_count, actor_label,
    get_risk_status, has_xhs_auth, load_config,
)
from .logs import append_log
from .media import _download_xhs_images_as_attachments
from .types import (
    _clip_prompt_text, _ensure_signature, _format_browser_comments_for_prompt,
    _note_image_guidance, _normalize_worker_note_detail,
)


MENTIONS_STATE_PATH = DATA_DIR / "xhs_lite_mentions_state.json"


# ── Mention notifications flow ──

def load_mentions_state() -> dict[str, Any]:
    if not MENTIONS_STATE_PATH.exists():
        return {"processed": {}}
    try:
        raw = json.loads(MENTIONS_STATE_PATH.read_text(encoding="utf-8"))
        processed = raw.get("processed") if isinstance(raw, dict) else {}
        if not isinstance(processed, dict):
            processed = {}
        return {"processed": processed}
    except Exception:
        return {"processed": {}}


def save_mentions_state(state: dict[str, Any]) -> dict[str, Any]:
    processed = state.get("processed") if isinstance(state, dict) else {}
    if not isinstance(processed, dict):
        processed = {}
    if len(processed) > 500:
        ordered = sorted(
            processed.items(),
            key=lambda kv: float((kv[1] or {}).get("handled_at") or 0),
            reverse=True,
        )[:500]
        processed = dict(ordered)
    payload = {"processed": processed}
    _atomic_write_json(MENTIONS_STATE_PATH, payload)
    return payload


def mark_mention_handled(
    message_id: str,
    actor: str,
    *,
    comment_id: str = "",
    note_id: str = "",
    status: str = "",
) -> dict[str, Any]:
    mid = str(message_id or "").strip()
    state = load_mentions_state()
    if not mid:
        return state
    processed = state.setdefault("processed", {})
    entry = dict(processed.get(mid) or {})
    handled_by = [str(a) for a in (entry.get("handled_by") or []) if a]
    if actor and actor not in handled_by:
        handled_by.append(actor)
    entry["handled_by"] = handled_by
    if comment_id:
        entry["comment_id"] = str(comment_id)
    if note_id:
        entry["note_id"] = str(note_id)
    if status:
        entry["status"] = str(status)
    entry["handled_at"] = time.time()
    processed[mid] = entry
    return save_mentions_state(state)


def _exclude_ids_for_actor(state: dict[str, Any], actor: str, *, manual: bool) -> list[str]:
    processed = state.get("processed") if isinstance(state, dict) else {}
    if not isinstance(processed, dict):
        return []
    excluded: list[str] = []
    for mid, entry in processed.items():
        if not isinstance(entry, dict):
            continue
        handled_by = entry.get("handled_by") or []
        if manual:
            if actor in handled_by:
                excluded.append(str(mid))
        elif handled_by:
            excluded.append(str(mid))
    return excluded


def filter_mentions(
    mentions: list[dict[str, Any]],
    *,
    allowed_sender_ids: list[str] | None = None,
    allowed_sender_nicknames: list[str] | None = None,
    logged_in_user_id: str = "",
    include_comment_replies: bool = True,
) -> list[dict[str, Any]]:
    allowed_ids = {str(s or "").strip() for s in (allowed_sender_ids or []) if str(s or "").strip()}
    allowed_nicks = [str(s or "").strip().lower() for s in (allowed_sender_nicknames or []) if str(s or "").strip()]
    self_id = str(logged_in_user_id or "").strip()

    matched: list[dict[str, Any]] = []
    for item in mentions or []:
        if not isinstance(item, dict):
            continue
        note = item.get("note") or {}
        if not str(note.get("note_id") or "").strip():
            continue
        illegal_status = str(item.get("illegal_status") or "NORMAL")
        if illegal_status and illegal_status != "NORMAL":
            continue
        if not include_comment_replies and item.get("type") == "comment/comment":
            continue

        sender = item.get("sender") or {}
        sender_id = str(sender.get("user_id") or "").strip()
        if self_id and sender_id and sender_id == self_id:
            continue

        if allowed_ids:
            if sender_id and sender_id in allowed_ids:
                matched.append(item)
        elif allowed_nicks:
            nick = str(sender.get("nickname") or "").strip().lower()
            if nick and any(needle == nick or needle in nick or nick in needle for needle in allowed_nicks):
                matched.append(item)
    return matched


def _select_target_mention(
    matched: list[dict[str, Any]],
    *,
    target_message_id: str = "",
    exclude_message_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    items = [m for m in (matched or []) if isinstance(m, dict)]
    if not items:
        return None
    target_mid = str(target_message_id or "").strip()
    if target_mid:
        for item in items:
            if str(item.get("message_id") or "").strip() == target_mid:
                return item
    excluded = {str(mid or "").strip() for mid in (exclude_message_ids or []) if str(mid or "").strip()}
    ordered = sorted(items, key=lambda item: int(item.get("time") or 0), reverse=True)
    for item in ordered:
        mid = str(item.get("message_id") or "").strip()
        if mid and mid not in excluded:
            return item
    return None


async def check_mentions(limit: int = 10) -> dict[str, Any]:
    cfg = load_config()
    if not has_xhs_auth(cfg):
        raise RuntimeError("未配置小红书 cookie，请在基础配置中粘贴后保存")
    cookie = (cfg.get("cookie") or "").strip()

    display_limit = max(1, int(limit or 10))
    allowed_ids, allowed_nicknames = await _resolve_allowed_sender_ids(cfg, cookie)
    cfg = load_config()
    res = await _call_worker("list-mentions", {"num": 20}, cookie=cookie, cfg=cfg, timeout=60, kind="read")
    logged_in_user = res.get("logged_in_user")
    if isinstance(logged_in_user, dict):
        _sync_logged_in_user(logged_in_user, cfg)
    else:
        logged_in_user = {
            "user_id": str(cfg.get("logged_in_user_id") or "").strip(),
            "nickname": str(cfg.get("logged_in_nickname") or "").strip(),
            "red_id": str(cfg.get("logged_in_red_id") or "").strip(),
        }

    logged_in_uid = str((logged_in_user or {}).get("user_id") or cfg.get("logged_in_user_id") or "").strip()
    raw_mentions = res.get("mentions") or []
    matched = filter_mentions(
        raw_mentions,
        allowed_sender_ids=allowed_ids,
        allowed_sender_nicknames=allowed_nicknames,
        logged_in_user_id=logged_in_uid,
        include_comment_replies=bool(cfg.get("mention_include_comment_replies", True)),
    )
    matched.sort(key=lambda item: int(item.get("time") or 0), reverse=True)
    total_matched = len(matched)

    state = load_mentions_state()
    processed = state.get("processed") or {}
    enriched = []
    for item in matched[:display_limit]:
        mid = str(item.get("message_id") or "").strip()
        entry = processed.get(mid) or {}
        enriched.append({
            **item,
            "handled_by": list(entry.get("handled_by") or []),
            "handled_status": str(entry.get("status") or ""),
        })

    return {
        "account": logged_in_user,
        "unread_count": res.get("unread_count"),
        "total_fetched": len(raw_mentions),
        "total_matched": total_matched,
        "display_limit": display_limit,
        "matched": enriched,
        "resolved_target_user_id": allowed_ids[0] if allowed_ids else "",
    }


async def _ask_actor_mention_decision(
    actor: str,
    mention: dict[str, Any],
    note_detail: dict[str, Any],
    comments: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    image_attachments: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    from autonomy import _ask_actor_json

    actor_name = actor_label(actor)
    sender = mention.get("sender") or {}
    note_info = mention.get("note") or {}
    comment_info = mention.get("comment") or {}

    sender_name = str(sender.get("nickname") or cfg.get("target_nickname") or "目标账号").strip()
    note_title = str(note_detail.get("title") or note_info.get("title") or "无标题").strip()
    note_author = str(note_detail.get("author") or note_info.get("author") or "未知作者").strip()
    note_desc = str(note_detail.get("desc") or "").strip()
    max_comments = max(5, min(50, int(cfg.get("max_comments_for_prompt") or 20)))
    focus_ids = [
        str(cid).strip()
        for cid in (comment_info.get("comment_id"), comment_info.get("target_comment_id"))
        if str(cid or "").strip()
    ]
    comment_block = _format_browser_comments_for_prompt(
        comments,
        max_comments,
        focus_comment_ids=focus_ids,
    )
    image_guidance = _note_image_guidance(len(image_attachments or []), str(note_detail.get("note_type") or ""))

    trigger_type = "回复了你的旧评论" if mention.get("type") == "comment/comment" else "在帖子评论区提到了我们"
    extra_target = ""
    if comment_info.get("target_comment_content"):
        extra_target = f"被回复的原评论：{_clip_prompt_text(comment_info['target_comment_content'], 600)}\n"

    instruction = (
        "[小红书 @ 通知回复]\n"
        f"你现在以“{actor_name}”的身份，使用共享的小红书账号处理这条来自“{sender_name}”的通知。\n"
        f"触发场景：{sender_name}{trigger_type}（通知标题：{mention.get('title') or trigger_type}）。\n"
        f"{image_guidance}"
        f"原帖作者：{note_author}\n"
        f"原帖标题：{note_title}\n"
        f"原帖正文：{note_desc[:1600] or '（正文为空或为纯图笔记）'}\n"
        f"{extra_target}"
        f"对方此次留言 [commentId={comment_info.get('comment_id') or ''}]：{_clip_prompt_text(comment_info.get('content') or '', 600)}\n\n"
        f"完整评论区：\n{comment_block}\n\n"
        f"行动目标：{str(cfg.get('task_instruction') or '').strip() or '保持人设自然回复对方的 @ 或留言。'}\n"
        "多角色共用同一个小红书账号，评论末尾需带你的署名（系统会自动补全），单条回复含署名控制在260字以内。\n"
        "优先选择 action=reply 回复对方那条评论（填写对方 commentId）；若更适合对帖子直接留言选 comment；不适合打扰选 observe。\n"
        "只返回一个 JSON 对象：\n"
        '{"action":"reply/comment/observe","comment_id":"reply 时填写 commentId，否则留空",'
        '"comment":"评论或回复内容，observe 时留空","reason":"一句话原因"}'
    )
    return await _ask_actor_json(actor, instruction, limit=40, attachments=image_attachments or None)


async def run_actor_mention_reply(actor: str, *, message_id: str = "", manual: bool = True) -> dict[str, Any]:
    if actor not in ("aion", "connor"):
        raise RuntimeError("未知小红书巡游角色")
    cfg = load_config()
    if not cfg.get("enabled"):
        raise RuntimeError("小红书 Lite 尚未启用")
    if not cfg.get("actors", {}).get(actor, {}).get("enabled", True):
        raise RuntimeError(f"{actor_label(actor)} 的小红书巡游未启用")
    if not has_xhs_auth(cfg):
        raise RuntimeError("未配置小红书 cookie，请在基础配置中粘贴后保存")

    started = time.time()
    _ensure_roam_allowed(cfg, manual=manual)

    cookie = (cfg.get("cookie") or "").strip()
    actor_name = actor_label(actor)
    allowed_ids, allowed_nicknames = await _resolve_allowed_sender_ids(cfg, cookie)
    cfg = load_config()

    target_message_id = str(message_id or "").strip()
    state = load_mentions_state()
    exclude_ids = [] if target_message_id else _exclude_ids_for_actor(state, actor, manual=manual)

    mentions_res = await _call_worker(
        "list-mentions",
        {"num": 20},
        cookie=cookie,
        cfg=cfg,
        timeout=60,
        kind="read",
    )
    logged_in_user = mentions_res.get("logged_in_user")
    if isinstance(logged_in_user, dict):
        _sync_logged_in_user(logged_in_user, cfg)

    raw_mentions = mentions_res.get("mentions") or []
    logged_in_uid = str((logged_in_user or {}).get("user_id") if isinstance(logged_in_user, dict) else cfg.get("logged_in_user_id") or "").strip()
    matched_mentions = filter_mentions(
        raw_mentions,
        allowed_sender_ids=allowed_ids,
        allowed_sender_nicknames=allowed_nicknames,
        logged_in_user_id=logged_in_uid,
        include_comment_replies=bool(cfg.get("mention_include_comment_replies", True)),
    )
    selected = _select_target_mention(
        matched_mentions,
        target_message_id=target_message_id,
        exclude_message_ids=exclude_ids,
    )
    mentions_total = len(raw_mentions)

    if not selected:
        result: dict[str, Any] = {
            "mode": "mention",
            "actor": actor,
            "actor_name": actor_name,
            "status": "no_mentions",
            "wrote": False,
            "manual": manual,
            "mentions_total": mentions_total,
            "matched_count": len(matched_mentions),
            "elapsed_seconds": round(time.time() - started, 2),
        }
        append_log({"created_at": time.time(), **result})
        return result

    if not manual:
        _record_daily_count("auto_roams", auto_roam_ts=started, now=started)

    sender = selected.get("sender") or {}
    note_info = selected.get("note") or {}
    comment_info = selected.get("comment") or {}
    mention_note_id = str(note_info.get("note_id") or "").strip()
    mention_xsec_token = str(note_info.get("xsec_token") or "").strip()
    max_comments = max(5, min(50, int(cfg.get("max_comments_for_prompt") or 20)))

    detail_res = await _call_worker(
        "get-feed-detail",
        {
            "feed_id": mention_note_id,
            "xsec_token": mention_xsec_token,
            "xsec_source": "pc_notice",
            "load_all_comments": True,
            "top_comment_id": str(comment_info.get("comment_id") or "").strip(),
        },
        cookie=cookie,
        cfg=cfg,
        timeout=90,
        kind="read",
    )
    note_detail, comments = _normalize_worker_note_detail(
        detail_res,
        fallback_note_id=mention_note_id,
        fallback_title=str(note_info.get("title") or ""),
        fallback_author=str(note_info.get("author") or ""),
        fallback_author_id=str(note_info.get("author_id") or ""),
        fallback_xsec_token=mention_xsec_token,
        max_comments=max_comments,
    )

    candidate_images = note_detail.get("images") or ([note_info.get("image")] if note_info.get("image") else [])
    max_images = max(0, min(6, int(cfg.get("max_images_for_prompt", 3))))
    image_attachments = await _download_xhs_images_as_attachments(
        candidate_images,
        max_images=max_images,
        no_proxy=bool(cfg.get("no_proxy", True)),
        permanent=False,
    )

    decision = await _ask_actor_mention_decision(
        actor,
        selected,
        note_detail,
        comments,
        cfg,
        image_attachments=image_attachments,
    )
    action = str(decision.get("action") or "").strip().lower()
    if action not in {"reply", "comment", "observe"}:
        action = "observe"

    resolved_comment_id = str(decision.get("comment_id") or "").strip()
    if action == "reply" and not resolved_comment_id:
        resolved_comment_id = str(comment_info.get("comment_id") or "").strip()

    comment_text = _ensure_signature(
        str(decision.get("comment") or ""),
        actor_name,
        str(cfg.get("comment_signature_template") or " ——{actor_name}"),
    )
    write_enabled = bool(cfg.get("allow_write_comments"))
    note_id = str(note_detail.get("note_id") or mention_note_id).strip()
    xsec_token = str(note_detail.get("xsec_token") or mention_xsec_token).strip()
    selected_mid = str(selected.get("message_id") or "").strip()

    result = {
        "mode": "mention",
        "actor": actor,
        "actor_name": actor_name,
        "target": {
            "user_id": sender.get("user_id") or (allowed_ids[0] if allowed_ids else ""),
            "nickname": sender.get("nickname") or cfg.get("target_nickname") or "",
            "source": "api_mentions",
        },
        "note": {
            "note_id": note_id,
            "title": note_detail.get("title") or note_info.get("title") or "无标题",
            "author": note_detail.get("author") or note_info.get("author") or "",
            "xsec_token": xsec_token,
        },
        "mention": {
            "message_id": selected_mid,
            "type": selected.get("type") or "",
            "title": selected.get("title") or "",
            "comment_id": comment_info.get("comment_id") or "",
            "comment_content": comment_info.get("content") or "",
            "time": selected.get("time") or 0,
        },
        "comments_seen": len(comments),
        "images_seen": len(image_attachments),
        "decision": {
            "action": action,
            "comment_id": resolved_comment_id,
            "reason": decision.get("reason"),
        },
        "comment_text": comment_text,
        "write_enabled": write_enabled,
        "wrote": False,
        "manual": manual,
    }

    risk = get_risk_status(cfg)
    if action == "observe" or not comment_text:
        result["status"] = "observed"
        mark_mention_handled(
            selected_mid,
            actor,
            comment_id=str(comment_info.get("comment_id") or ""),
            note_id=note_id,
            status="observed",
        )
    elif not write_enabled:
        result["status"] = "drafted"
        result["error"] = "写评论开关未开启，已生成草稿但未发送"
    elif risk["writes_today"] >= risk["max_writes_per_day"]:
        result["status"] = "observed"
        result["error"] = f"已达到今日小红书写入上限（{risk['max_writes_per_day']} 次），本次仅观察"
    else:
        try:
            if action == "reply" and resolved_comment_id:
                posted = await _call_worker(
                    "reply-comment",
                    {
                        "feed_id": note_id,
                        "comment_id": resolved_comment_id,
                        "content": comment_text,
                        "xsec_token": xsec_token,
                    },
                    cookie=cookie,
                    cfg=cfg,
                    timeout=90,
                    kind="write",
                    text=comment_text,
                )
                result["status"] = "replied"
                result["reply_result"] = posted
                result["wrote"] = bool(posted.get("success", True))
            else:
                posted = await _call_worker(
                    "post-comment",
                    {
                        "feed_id": note_id,
                        "content": comment_text,
                        "xsec_token": xsec_token,
                    },
                    cookie=cookie,
                    cfg=cfg,
                    timeout=90,
                    kind="write",
                    text=comment_text,
                )
                result["status"] = "commented"
                result["comment_result"] = posted
                result["wrote"] = bool(posted.get("success", True))
        except Exception as exc:
            result["status"] = "failed"
            result["wrote"] = False
            result["error"] = str(exc)
            result["elapsed_seconds"] = round(time.time() - started, 2)
            append_log({"created_at": time.time(), **result})
            raise

        if result["wrote"]:
            _record_daily_count("writes")
            mark_mention_handled(
                selected_mid,
                actor,
                comment_id=str(comment_info.get("comment_id") or ""),
                note_id=note_id,
                status=result["status"],
            )

    result["elapsed_seconds"] = round(time.time() - started, 2)
    append_log({"created_at": time.time(), **result})
    return result
