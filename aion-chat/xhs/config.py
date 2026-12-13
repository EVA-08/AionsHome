"""Config, readiness and persisted runtime/risk state for Xiaohongshu.

Non-secret knobs come from ``integrations.xhs`` in the config store, secrets
from ``secrets.json`` and the logged-in account display state from the runtime
file. This module is the only place that reads or writes them.
"""

import copy
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from config import (
    DATA_DIR, XHS_LITE_RUNTIME_PATH, clear_secret, get_integration, get_secret,
    load_worldbook, set_secret, update_integration,
)
from settings_serialization import mask_secret as _mask_secret


RUNTIME_STATE_PATH = XHS_LITE_RUNTIME_PATH

ROAM_STATE_PATH = DATA_DIR / "xhs_lite_roam_state.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "auto_enabled": False,
    "free_roam_enabled": True,
    "share_interesting_to_chat": True,
    "parse_user_shared_links": True,
    "min_auto_roam_interval_minutes": 30,
    "max_auto_roams_per_day": 10,
    "max_writes_per_day": 10,
    "risk_cooldown_minutes": 120,
    "cookie": "",
    "target_user_id": "",
    "target_resolved_user_id": "",
    "target_xsec_token": "",
    "target_nickname": "",
    "target_profile_url": "",
    "task_instruction": "查看配置的目标账号最新帖子和评论区，合适时进行自然评论或回复。",
    "logged_in_user_id": "",
    "logged_in_nickname": "",
    "logged_in_red_id": "",
    "last_login_check_at": 0,
    "use_following_list": False,
    "max_following_pages": 3,
    "allow_write_comments": False,
    "read_delay_min_seconds": 2.5,
    "read_delay_max_seconds": 6.5,
    "write_delay_seconds": 8,
    "max_comments_for_prompt": 20,
    "max_images_for_prompt": 3,
    "comment_signature_template": " ——{actor_name}",
    "mention_include_comment_replies": True,
    "no_proxy": True,
    "mention_in_auto_roam": False,
    "actors": {
        "aion": {"enabled": True},
        "connor": {"enabled": True},
    },
}

_CONFIG_SECRET_NAMES = {
    "cookie": "integrations.xhs.cookie",
    "target_xsec_token": "integrations.xhs.target_xsec_token",
}

_RUNTIME_KEYS = (
    "logged_in_user_id",
    "logged_in_nickname",
    "logged_in_red_id",
    "last_login_check_at",
)

_CONFIG_PATHS: dict[str, tuple[str, ...]] = {
    "enabled": ("enabled",),
    "auto_enabled": ("auto_enabled",),
    "free_roam_enabled": ("free_roam_enabled",),
    "share_interesting_to_chat": ("share_interesting_to_chat",),
    "parse_user_shared_links": ("parse_user_shared_links",),
    "min_auto_roam_interval_minutes": ("min_auto_roam_interval_minutes",),
    "max_auto_roams_per_day": ("max_auto_roams_per_day",),
    "max_writes_per_day": ("max_writes_per_day",),
    "risk_cooldown_minutes": ("risk_cooldown_minutes",),
    "task_instruction": ("task_instruction",),
    "use_following_list": ("use_following_list",),
    "max_following_pages": ("max_following_pages",),
    "allow_write_comments": ("allow_write_comments",),
    "read_delay_min_seconds": ("read_delay_min_seconds",),
    "read_delay_max_seconds": ("read_delay_max_seconds",),
    "write_delay_seconds": ("write_delay_seconds",),
    "max_comments_for_prompt": ("max_comments_for_prompt",),
    "max_images_for_prompt": ("max_images_for_prompt",),
    "comment_signature_template": ("comment_signature_template",),
    "mention_include_comment_replies": ("mention_include_comment_replies",),
    "no_proxy": ("no_proxy",),
    "mention_in_auto_roam": ("mention_in_auto_roam",),
}

_TARGET_KEYS = {
    "target_user_id": "user_id",
    "target_resolved_user_id": "resolved_user_id",
    "target_nickname": "nickname",
    "target_profile_url": "profile_url",
}

def _nested_get(source: Any, path: tuple[str, ...]) -> tuple[bool, Any]:
    cursor = source
    for key in path:
        if not isinstance(cursor, dict) or key not in cursor:
            return False, None
        cursor = cursor[key]
    return True, cursor

def _nested_set(target: dict, path: tuple[str, ...], value: Any) -> None:
    cursor = target
    for key in path[:-1]:
        child = cursor.get(key)
        if not isinstance(child, dict):
            child = {}
            cursor[key] = child
        cursor = child
    cursor[path[-1]] = value

def _read_runtime_state() -> dict[str, Any]:
    """Read only the runtime account display fields from the dedicated file."""
    if not RUNTIME_STATE_PATH.exists():
        return {}
    try:
        raw = json.loads(RUNTIME_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {key: raw[key] for key in _RUNTIME_KEYS if key in raw}

def _write_runtime_state(updates: dict[str, Any]) -> None:
    state = _read_runtime_state()
    state.update({key: updates[key] for key in _RUNTIME_KEYS if key in updates})
    _atomic_write_json(RUNTIME_STATE_PATH, state)

def _target_from_config(cfg: dict[str, Any]) -> dict[str, Any]:
    return {target_key: cfg.get(flat_key, "") for flat_key, target_key in _TARGET_KEYS.items()}

def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as tmp:
        pending = Path(tmp.name)
        tmp.write(text.encode("utf-8"))
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)

def load_config() -> dict[str, Any]:
    """Load the flat compatibility view from the config store + secrets.

    ``integrations.xhs`` supplies every non-secret knob, secrets.json supplies
    ``cookie`` / ``target_xsec_token``, and the legacy-named runtime file
    supplies only the logged-in account display fields.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    integration = get_integration("xhs")
    for flat_key, path in _CONFIG_PATHS.items():
        found, value = _nested_get(integration, path)
        if found:
            cfg[flat_key] = value

    targets = integration.get("targets") or []
    if targets and isinstance(targets[0], dict):
        for flat_key, target_key in _TARGET_KEYS.items():
            if target_key in targets[0]:
                cfg[flat_key] = targets[0][target_key]

    for flat_key, secret_name in _CONFIG_SECRET_NAMES.items():
        cfg[flat_key] = get_secret(secret_name)

    cfg.update(_read_runtime_state())
    cfg.setdefault("actors", {})
    for actor in ("aion", "connor"):
        cfg["actors"].setdefault(actor, {"enabled": True})
    return cfg

def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    """Persist updates across config, secrets and runtime state.

    Non-secret knobs go to ``integrations.xhs``, ``cookie`` /
    ``target_xsec_token`` go to ``secrets.json``, and the logged-in account
    fields stay in the runtime file. Returns the merged flat view.
    """
    cfg = load_config()
    prev_target_user_id = str(cfg.get("target_user_id") or "").strip()
    prev_cookie = str(cfg.get("cookie") or "").strip()

    nested: dict[str, Any] = {}
    runtime_updates: dict[str, Any] = {}
    target_updates: dict[str, Any] = {}

    for key, value in updates.items():
        if key in _RUNTIME_KEYS:
            runtime_updates[key] = value
        elif key in _TARGET_KEYS:
            target_updates[key] = value
        elif key in _CONFIG_SECRET_NAMES:
            continue  # handled below (empty means clear)
        elif key == "actors" and isinstance(value, dict):
            actors = copy.deepcopy(cfg.get("actors") or {})
            for actor, actor_update in value.items():
                if actor not in ("aion", "connor") or not isinstance(actor_update, dict):
                    continue
                actors.setdefault(actor, {})
                actors[actor].update(actor_update)
            nested["actors"] = actors
        elif key in _CONFIG_PATHS:
            nested[key] = value

    if target_updates:
        target = _target_from_config(cfg)
        target.update({_TARGET_KEYS[key]: value for key, value in target_updates.items()})
        new_target_user_id = str(target.get("user_id") or "").strip()
        if (
            "target_user_id" in target_updates
            and new_target_user_id != prev_target_user_id
            and "target_resolved_user_id" not in target_updates
        ):
            target["resolved_user_id"] = ""
        nested["targets"] = [target]

    if nested:
        update_integration("xhs", nested)

    new_cookie = str(cfg.get("cookie") or "").strip()
    if "cookie" in updates:
        new_cookie = str(updates.get("cookie") or "").strip()
        if new_cookie:
            set_secret(_CONFIG_SECRET_NAMES["cookie"], new_cookie)
        else:
            clear_secret(_CONFIG_SECRET_NAMES["cookie"])
    if "target_xsec_token" in updates:
        token = str(updates.get("target_xsec_token") or "").strip()
        if token:
            set_secret(_CONFIG_SECRET_NAMES["target_xsec_token"], token)
        else:
            clear_secret(_CONFIG_SECRET_NAMES["target_xsec_token"])

    if runtime_updates:
        _write_runtime_state(runtime_updates)

    if "cookie" in updates and new_cookie and new_cookie != prev_cookie:
        state = load_roam_state()
        if (state.get("circuit_breaker") or {}).get("code") == "LOGIN_EXPIRED":
            clear_circuit_breaker()
    return load_config()

def _names() -> tuple[str, str, str]:
    try:
        from chatroom import get_chatroom_names
        return get_chatroom_names()
    except Exception:
        wb = load_worldbook()
        return wb.get("user_name") or "用户", wb.get("ai_name") or "AI", "第二位AI"

def actor_label(actor: str) -> str:
    user_name, ai_name, connor_name = _names()
    if actor in ("aion", "assistant"):
        return ai_name
    if actor == "connor":
        return connor_name
    if actor == "user":
        return user_name
    return actor or "AI"

def has_xhs_auth(cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg or load_config()
    return bool(str(cfg.get("cookie") or "").strip())

def public_config() -> dict[str, Any]:
    cfg = load_config()
    cookie = cfg.get("cookie") or ""
    xsec_token = cfg.get("target_xsec_token") or ""
    public = {
        k: v
        for k, v in cfg.items()
        if k not in ("cookie", "target_xsec_token")
    }
    public["backend"] = "api_worker"
    public["cookie_configured"] = bool(cookie.strip())
    public["cookie_masked"] = mask_cookie(cookie)
    public["target_xsec_token_configured"] = bool(xsec_token.strip())
    public["target_xsec_token_masked"] = _mask_secret(xsec_token)
    public["risk_status"] = get_risk_status(cfg)
    public["actor_labels"] = {
        "aion": actor_label("aion"),
        "connor": actor_label("connor"),
    }
    return public

def mask_cookie(cookie: str) -> str:
    cookie = (cookie or "").strip()
    if not cookie:
        return ""
    parts = cookie.split(";")
    visible = []
    for part in parts[:3]:
        key = part.split("=", 1)[0].strip()
        if key:
            visible.append(f"{key}=***")
    suffix = " ..." if len(parts) > 3 else ""
    return "; ".join(visible) + suffix

def _today_str(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now if now is not None else time.time()))

def _default_roam_state() -> dict[str, Any]:
    return {
        "circuit_breaker": {"code": "", "reason": "", "until": 0.0, "tripped_at": 0.0},
        "last_auto_roam_at": 0.0,
        "last_roam_at": 0.0,
        "daily_counts": {},
        "commented_notes": {},
        "recent_topics": [],
    }

def load_roam_state() -> dict[str, Any]:
    base = _default_roam_state()
    if not ROAM_STATE_PATH.exists():
        return base
    try:
        raw = json.loads(ROAM_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return base
    if not isinstance(raw, dict):
        return base
    cb = raw.get("circuit_breaker")
    if isinstance(cb, dict):
        base["circuit_breaker"] = {
            "code": str(cb.get("code") or ""),
            "reason": str(cb.get("reason") or ""),
            "until": float(cb.get("until") or 0.0),
            "tripped_at": float(cb.get("tripped_at") or 0.0),
        }
    base["last_auto_roam_at"] = float(raw.get("last_auto_roam_at") or 0.0)
    base["last_roam_at"] = float(raw.get("last_roam_at") or 0.0)
    if isinstance(raw.get("daily_counts"), dict):
        base["daily_counts"] = dict(raw["daily_counts"])
    if isinstance(raw.get("commented_notes"), dict):
        base["commented_notes"] = dict(raw["commented_notes"])
    if isinstance(raw.get("recent_topics"), list):
        base["recent_topics"] = list(raw["recent_topics"])
    return base

def save_roam_state(state: dict[str, Any]) -> dict[str, Any]:
    payload = _default_roam_state()
    if isinstance(state, dict):
        cb = state.get("circuit_breaker") or {}
        if isinstance(cb, dict):
            payload["circuit_breaker"] = {
                "code": str(cb.get("code") or ""),
                "reason": str(cb.get("reason") or ""),
                "until": float(cb.get("until") or 0.0),
                "tripped_at": float(cb.get("tripped_at") or 0.0),
            }
        payload["last_auto_roam_at"] = float(state.get("last_auto_roam_at") or 0.0)
        payload["last_roam_at"] = float(state.get("last_roam_at") or 0.0)
        counts = state.get("daily_counts")
        if isinstance(counts, dict):
            keep_days = sorted(counts.keys(), reverse=True)[:7]
            payload["daily_counts"] = {d: counts[d] for d in keep_days if isinstance(counts[d], dict)}
        commented = state.get("commented_notes")
        if isinstance(commented, dict):
            ordered = sorted(
                commented.items(),
                key=lambda kv: float((kv[1] or {}).get("last_at") or 0.0),
                reverse=True,
            )[:200]
            payload["commented_notes"] = dict(ordered)
        topics = state.get("recent_topics")
        if isinstance(topics, list):
            payload["recent_topics"] = [t for t in topics if isinstance(t, dict)][-20:]
    _atomic_write_json(ROAM_STATE_PATH, payload)
    return payload

def get_risk_status(
    cfg: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    state = state or load_roam_state()
    ts = float(now if now is not None else time.time())
    today = _today_str(ts)
    today_counts = dict((state.get("daily_counts") or {}).get(today) or {})
    cb = state.get("circuit_breaker") or {}
    cb_until = float(cb.get("until") or 0.0)
    cb_code = str(cb.get("code") or "")
    cb_active = bool(cb_code and cb_until > ts)
    cooldown_remaining = max(0, int(round(cb_until - ts))) if cb_active else 0

    min_interval_sec = max(5, int(cfg.get("min_auto_roam_interval_minutes") or 30)) * 60
    last_auto_at = float(state.get("last_auto_roam_at") or 0.0)
    next_auto_after = (last_auto_at + min_interval_sec) if last_auto_at > 0 else 0.0
    interval_remaining = max(0, int(round(next_auto_after - ts))) if next_auto_after > ts else 0

    return {
        "circuit_breaker_active": cb_active,
        "circuit_breaker_until": cb_until if cb_active else 0.0,
        "circuit_breaker_code": cb_code if cb_active else "",
        "circuit_breaker_reason": str(cb.get("reason") or "") if cb_active else "",
        "cooldown_remaining_seconds": cooldown_remaining,
        "today": today,
        "auto_roams_today": int(today_counts.get("auto_roams") or 0),
        "max_auto_roams_per_day": max(1, int(cfg.get("max_auto_roams_per_day") or 10)),
        "writes_today": int(today_counts.get("writes") or 0),
        "max_writes_per_day": max(1, int(cfg.get("max_writes_per_day") or 10)),
        "link_fetches_today": int(today_counts.get("link_fetches") or 0),
        "next_auto_roam_after": next_auto_after,
        "auto_roam_interval_remaining_seconds": interval_remaining,
        "cookie_configured": bool(str(cfg.get("cookie") or "").strip()),
    }

def trip_circuit_breaker(
    code: str,
    reason: str,
    cfg: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    ts = float(now if now is not None else time.time())
    state = load_roam_state()
    if code == "LOGIN_EXPIRED":
        cooldown_sec = 24 * 3600
    else:
        cooldown_sec = max(10, int(cfg.get("risk_cooldown_minutes") or 120)) * 60
    state["circuit_breaker"] = {
        "code": str(code or "RISK_GUARD"),
        "reason": str(reason or "触发小红书风控或登录过期"),
        "until": ts + cooldown_sec,
        "tripped_at": ts,
    }
    return save_roam_state(state)

def clear_circuit_breaker() -> dict[str, Any]:
    state = load_roam_state()
    state["circuit_breaker"] = {"code": "", "reason": "", "until": 0.0, "tripped_at": 0.0}
    save_roam_state(state)
    return get_risk_status()

def _record_daily_count(field: str, *, auto_roam_ts: float | None = None, now: float | None = None) -> None:
    ts = float(now if now is not None else time.time())
    today = _today_str(ts)
    state = load_roam_state()
    counts = state.setdefault("daily_counts", {})
    day = dict(counts.get(today) or {})
    day[field] = int(day.get(field) or 0) + 1
    counts[today] = day
    if auto_roam_ts is not None:
        state["last_auto_roam_at"] = float(auto_roam_ts)
    state["last_roam_at"] = ts
    save_roam_state(state)

def _record_commented_note(note_id: str, actor: str, title: str = "", now: float | None = None) -> None:
    nid = str(note_id or "").strip()
    if not nid:
        return
    ts = float(now if now is not None else time.time())
    state = load_roam_state()
    commented = state.setdefault("commented_notes", {})
    entry = dict(commented.get(nid) or {})
    actors = [str(a) for a in (entry.get("actors") or []) if a]
    if actor and actor not in actors:
        actors.append(actor)
    entry["actors"] = actors
    entry["last_at"] = ts
    if title:
        entry["title"] = str(title)[:120]
    commented[nid] = entry
    save_roam_state(state)

def _record_recent_topic(entry: dict[str, Any], now: float | None = None) -> None:
    ts = float(now if now is not None else time.time())
    state = load_roam_state()
    topics = list(state.get("recent_topics") or [])
    topics.append({"ts": ts, **entry})
    state["recent_topics"] = topics[-20:]
    save_roam_state(state)

def is_ready_for_auto(actor: str | None = None) -> bool:
    cfg = load_config()
    if not (cfg.get("enabled") and cfg.get("auto_enabled") and has_xhs_auth(cfg)):
        return False
    has_target = bool((cfg.get("target_user_id") or "").strip() or (cfg.get("target_nickname") or "").strip())
    if not has_target and not cfg.get("free_roam_enabled", True):
        return False
    if actor in ("aion", "connor") and not cfg.get("actors", {}).get(actor, {}).get("enabled", True):
        return False
    risk = get_risk_status(cfg)
    if risk["circuit_breaker_active"]:
        return False
    if risk["auto_roam_interval_remaining_seconds"] > 0:
        return False
    if risk["auto_roams_today"] >= risk["max_auto_roams_per_day"]:
        return False
    return True

def _ensure_roam_allowed(cfg: dict[str, Any], *, manual: bool) -> dict[str, Any]:
    risk = get_risk_status(cfg)
    if risk["circuit_breaker_active"]:
        if risk["circuit_breaker_code"] == "LOGIN_EXPIRED":
            raise RuntimeError("小红书登录已失效，请在基础配置中更新 Cookie 后再试")
        mins = max(1, (risk["cooldown_remaining_seconds"] + 59) // 60)
        raise RuntimeError(
            f"小红书风控保护生效中（{risk['circuit_breaker_code']}），约 {mins} 分钟后恢复；"
            f"原因：{risk['circuit_breaker_reason']}"
        )
    if not manual:
        if risk["auto_roam_interval_remaining_seconds"] > 0:
            mins = max(1, (risk["auto_roam_interval_remaining_seconds"] + 59) // 60)
            raise RuntimeError(f"距离上次自动巡游间隔过短，还需等待约 {mins} 分钟")
        if risk["auto_roams_today"] >= risk["max_auto_roams_per_day"]:
            raise RuntimeError(f"今日自动巡游次数已达上限（{risk['max_auto_roams_per_day']} 次）")
    return risk
