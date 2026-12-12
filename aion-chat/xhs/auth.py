"""Cookie/login checks and target-user resolution for Xiaohongshu."""

import json
import time
from typing import Any

from .config import (
    clear_circuit_breaker, has_xhs_auth, load_config, load_roam_state,
    save_config,
)
from .types import _extract_notes, _is_xhs_object_id


def _sync_logged_in_user(logged_in_user: dict[str, Any] | None, cfg: dict[str, Any]) -> None:
    if not isinstance(logged_in_user, dict):
        return
    uid = str(logged_in_user.get("user_id") or "").strip()
    if not uid:
        return
    nick = str(logged_in_user.get("nickname") or "").strip()
    red_id = str(logged_in_user.get("red_id") or "").strip()
    updates: dict[str, Any] = {}
    if uid != str(cfg.get("logged_in_user_id") or "").strip():
        updates["logged_in_user_id"] = uid
    if nick and nick != str(cfg.get("logged_in_nickname") or "").strip():
        updates["logged_in_nickname"] = nick
    if red_id and red_id != str(cfg.get("logged_in_red_id") or "").strip():
        updates["logged_in_red_id"] = red_id
    if updates:
        updates["last_login_check_at"] = time.time()
        save_config(updates)

async def check_login() -> dict:
    # Late import keeps the client patchable on its defining submodule.
    from xhs.client import _call_worker

    cfg = load_config()
    if not has_xhs_auth(cfg):
        raise RuntimeError("未配置小红书 cookie，请在基础配置中粘贴后保存")
    result = await _call_worker(
        "check-login",
        {},
        cookie=str(cfg.get("cookie") or ""),
        cfg=cfg,
        timeout=60,
        kind="read",
    )
    _sync_logged_in_user(result, cfg)
    state = load_roam_state()
    if (state.get("circuit_breaker") or {}).get("code") == "LOGIN_EXPIRED":
        clear_circuit_breaker()
    return result


async def list_followings() -> list[dict]:
    cfg = load_config()
    cookie = (cfg.get("cookie") or "").strip()
    if not cookie:
        raise RuntimeError("未配置小红书 cookie")
    login = await check_login()
    login_user_id = str(login.get("user_id") or "").strip()
    return await _list_followings_all(cookie, cfg, login_user_id)


async def _list_followings_all(cookie: str, cfg: dict, login_user_id: str = "") -> list[dict]:
    # Late import keeps the client patchable on its defining submodule.
    from xhs.client import _call_worker

    users: list[dict] = []
    cursor = ""
    max_pages = max(1, min(10, int(cfg.get("max_following_pages") or 3)))
    for _ in range(max_pages):
        data = await _call_worker(
            "list-followings",
            {"user_id": login_user_id, "cursor": cursor, "num": 50},
            cookie=cookie,
            cfg=cfg,
            timeout=90,
            kind="read",
        )
        page_users = data.get("users") if isinstance(data, dict) else []
        if isinstance(page_users, list):
            users.extend(page_users)
        cursor = str((data or {}).get("cursor") or "")
        if not cursor or not (data or {}).get("has_more"):
            break
    return users

def _infer_target_user_id_from_logs(target_nickname: str = "") -> str:
    # Late import keeps the log path patchable on its defining submodule.
    from xhs.logs import LOG_PATH

    if not LOG_PATH.exists():
        return ""
    needle = str(target_nickname or "").strip().lower()
    fallback = ""
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").splitlines()[-100:]
    except Exception:
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except Exception:
            continue
        target = entry.get("target") or {}
        uid = str(target.get("user_id") or "").strip()
        if not _is_xhs_object_id(uid):
            continue
        nick = str(target.get("nickname") or "").strip().lower()
        if needle and nick and (needle == nick or needle in nick or nick in needle):
            return uid
        if not fallback:
            fallback = uid
    return fallback

async def _resolve_target_user_id(
    cfg: dict[str, Any],
    cookie: str = "",
    *,
    allow_empty: bool = False,
) -> tuple[str, str]:
    # Late import keeps the client patchable on its defining submodule.
    from xhs.client import _call_worker

    target_user_id = str(cfg.get("target_user_id") or "").strip()
    target_resolved = str(cfg.get("target_resolved_user_id") or "").strip()
    target_nickname = str(cfg.get("target_nickname") or "").strip()

    resolved_id = ""
    resolved_nick = ""

    if _is_xhs_object_id(target_user_id):
        resolved_id = target_user_id
    elif _is_xhs_object_id(target_resolved):
        resolved_id = target_resolved
    else:
        inferred = _infer_target_user_id_from_logs(target_nickname)
        if _is_xhs_object_id(inferred):
            resolved_id = inferred
        else:
            search_kw = target_user_id or target_nickname
            if search_kw:
                try:
                    search_res = await _call_worker(
                        "search",
                        {"keyword": search_kw, "page": 1, "sort_by": "general"},
                        cookie=cookie,
                        cfg=cfg,
                        timeout=60,
                        kind="read",
                    )
                    for note in _extract_notes(search_res):
                        author_id = str(note.get("author_id") or "").strip()
                        if _is_xhs_object_id(author_id):
                            resolved_id = author_id
                            resolved_nick = str(note.get("author") or "").strip()
                            break
                except Exception:
                    if not target_nickname and not allow_empty:
                        raise

    if resolved_id:
        updates: dict[str, Any] = {}
        if resolved_id != target_resolved:
            updates["target_resolved_user_id"] = resolved_id
        if resolved_nick and not target_nickname:
            updates["target_nickname"] = resolved_nick
        if updates:
            save_config(updates)

    nick_candidate = target_nickname or resolved_nick
    if not resolved_id and not nick_candidate and not allow_empty:
        raise RuntimeError("请先填写目标账号 user_id 或昵称（你的账号）")
    return resolved_id, nick_candidate

async def _resolve_allowed_sender_ids(cfg: dict[str, Any], cookie: str = "") -> tuple[list[str], list[str]]:
    resolved_id, nick_candidate = await _resolve_target_user_id(cfg, cookie, allow_empty=False)
    allowed_ids = [resolved_id] if resolved_id else []
    allowed_nicknames = [nick_candidate] if nick_candidate else []
    return allowed_ids, allowed_nicknames
