"""Action candidate planning, weighted sampling and menu descriptions.

Owns the subset of idle-autonomy behaviour that decides *which* actions to
offer: enabled-action filtering, recent-action exclusion, weighted sampling
and the human-readable descriptions injected into the model prompt.
"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime

import aiosqlite

import autonomy
from album import get_album_store
import autonomy.state as autonomy_state
from autonomy.reports import _actor_label, _home_dynamics_snapshot
from autonomy.state import ACTION_DEFS
from autonomy.niches import recent_niche_index
from database import get_db
from lounge_friends import LoungeFriend
from web_search import is_web_search_available


QUIET_ACTIONS = (
    "web_roam",
    "album_browse",
    "book_read",
    "billiards_play",
    "memory_browse",
    "home_dynamics",
    "xhs_roam",
    "taobao_roam",
    "peer_dm",
    "friend_visit",
    "board_check",
    "board_visit",
    "doodle_board",
    "seeky_interaction",
)
INTERACTIVE_ACTIONS = ("private_chat", "role_chat", "wish_pool")


def _lounge_friend_store():
    from routes.lounge_friends import friend_store

    return friend_store


def eligible_lounge_friends(actor: str) -> list[LoungeFriend]:
    """Return the shared store's currently eligible friends for one actor."""
    return _lounge_friend_store().eligible_for_autonomy(actor)


def _idle_duration_text(minutes: int) -> str:
    minutes = max(0, int(minutes or 0))
    hours, remaining = divmod(minutes, 60)
    if hours and remaining:
        return f"{hours} 小时 {remaining} 分钟"
    if hours:
        return f"{hours} 小时"
    return f"{remaining} 分钟"


async def _has_active_user_wishes() -> bool:
    from wish_pool import ensure_wish_schema

    await ensure_wish_schema()
    async with get_db() as db:
        cur = await db.execute(
            "SELECT 1 FROM wishes WHERE author='user' AND status='active' LIMIT 1"
        )
        return await cur.fetchone() is not None


def _is_idle_web_roam_available() -> bool:
    try:
        from capabilities import is_capability_enabled
        return is_capability_enabled("web_search") and is_web_search_available()
    except Exception:
        return False


async def _recent_actor_actions(actor: str, limit: int = 20) -> list[dict]:
    items: list[dict] = []
    try:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            try:
                cur = await db.execute(
                    "SELECT title, metadata, created_at FROM idle_events "
                    "WHERE actor=? AND action='wake_summary' ORDER BY created_at DESC LIMIT ?",
                    (actor, max(10, limit * 2)),
                )
                for row in await cur.fetchall():
                    try:
                        meta = json.loads(row["metadata"] or "{}")
                    except Exception:
                        meta = {}
                    act = str(meta.get("selected_action") or "").strip()
                    if not act or act == "error":
                        continue
                    items.append({
                        "action": act,
                        "title": str(row["title"] or ACTION_DEFS.get(act, act)).strip(),
                        "created_at": float(row["created_at"] or 0.0),
                    })
            except Exception:
                pass
            try:
                cur = await db.execute(
                    "SELECT created_at FROM chatroom_messages "
                    "WHERE room_id='cr_peer_dm' AND sender=? AND id LIKE 'peer_%_01' "
                    "ORDER BY created_at DESC LIMIT 5",
                    (actor,),
                )
                for row in await cur.fetchall():
                    items.append({
                        "action": "peer_dm",
                        "title": f"{_actor_label(actor)}和另一位 AI 私聊了一次",
                        "created_at": float(row["created_at"] or 0.0),
                    })
            except Exception:
                pass
    except Exception:
        return []
    items.sort(key=lambda item: item["created_at"], reverse=True)
    return items[:limit]


def _weighted_sample_without_replacement(items: list[str], weights: list[float], k: int) -> list[str]:
    remaining_items = list(items)
    remaining_weights = [max(0.01, float(weight)) for weight in weights]
    chosen: list[str] = []
    for _ in range(min(k, len(remaining_items))):
        picked = random.choices(remaining_items, weights=remaining_weights, k=1)[0]
        idx = remaining_items.index(picked)
        chosen.append(picked)
        remaining_items.pop(idx)
        remaining_weights.pop(idx)
    return chosen


def _sample_action_candidates(enabled: list[str], recent_actions: list[dict], *, manual: bool) -> list[str]:
    has_rest = "rest" in enabled
    pool = [key for key in enabled if key != "rest"]
    if manual or len(pool) <= 4:
        quiet = [key for key in pool if key in QUIET_ACTIONS]
        interactive = [key for key in pool if key not in QUIET_ACTIONS]
        return quiet + interactive + (["rest"] if has_rest else [])

    recent_rank: dict[str, int] = {}
    for idx, item in enumerate(recent_actions):
        act = str(item.get("action") or "").strip()
        if act and act != "rest" and act not in recent_rank:
            recent_rank[act] = idx

    def weight_for(key: str) -> float:
        if key not in recent_rank:
            return 10.0
        rank = recent_rank[key]
        if rank == 0:
            return 0.15
        if rank == 1:
            return 0.6
        return min(8.0, 1.5 + rank * 0.8)

    quiet_pool = [key for key in pool if key in QUIET_ACTIONS]
    interactive_pool = [key for key in pool if key not in QUIET_ACTIONS]

    has_role_chat = "role_chat" in interactive_pool
    sampled_interactive_pool = (
        [key for key in interactive_pool if key != "role_chat"]
        if has_role_chat
        else list(interactive_pool)
    )
    target_interactive = 1 if sampled_interactive_pool else 0
    chosen_interactive = _weighted_sample_without_replacement(
        sampled_interactive_pool,
        [weight_for(key) for key in sampled_interactive_pool],
        target_interactive,
    )
    if has_role_chat:
        chosen_interactive.append("role_chat")

    base_interactive_slots = 1 if interactive_pool else 0
    target_quiet = min(len(quiet_pool), 4 - base_interactive_slots)
    last_action = str(recent_actions[0].get("action") or "").strip() if recent_actions else ""
    quiet_candidates = (
        [key for key in quiet_pool if key != last_action]
        if last_action in quiet_pool and len(quiet_pool) > target_quiet
        else list(quiet_pool)
    )
    chosen_quiet = _weighted_sample_without_replacement(
        quiet_candidates,
        [weight_for(key) for key in quiet_candidates],
        target_quiet,
    )

    chosen = chosen_quiet + chosen_interactive
    if len(chosen) < min(4, len(pool)):
        leftover_interactive = [key for key in interactive_pool if key not in chosen]
        chosen.extend(
            _weighted_sample_without_replacement(
                leftover_interactive,
                [weight_for(key) for key in leftover_interactive],
                min(4, len(pool)) - len(chosen),
            )
        )
    return chosen + (["rest"] if has_rest else [])


async def _build_action_descriptions(
    actor: str,
    offered: list[str],
    *,
    reading_choices: list[dict],
    unseen_photos: int | None,
) -> dict[str, str]:
    descriptions = {key: ACTION_DEFS[key] for key in offered}
    if "book_read" in descriptions and reading_choices:
        descriptions["book_read"] = f"自主阅读（书架上有 {len(reading_choices)} 本可读，选后再挑书）"
    if "album_browse" in descriptions and unseen_photos:
        descriptions["album_browse"] = f"翻看家庭相册（还有 {unseen_photos} 张未看照片，随机抽 2 张）"
    if "home_dynamics" in descriptions:
        try:
            _text, items = await _home_dynamics_snapshot(6)
            if items:
                descriptions["home_dynamics"] = f"查看近期家庭动态（近 6 小时有 {len(items)} 条动态）"
        except Exception:
            pass
    if "billiards_play" in descriptions:
        other_name = _actor_label("connor" if actor == "aion" else "aion")
        descriptions["billiards_play"] = f"约{other_name}去台球室打一局休闲台球（算法击球，可边打边聊）"
    if "xhs_roam" in descriptions:
        try:
            from xhs.config import load_config
            nick = str(load_config().get("target_nickname") or "").strip()
            if nick:
                descriptions["xhs_roam"] = f"去小红书查看「{nick}」最新帖子并按人设互动"
        except Exception:
            pass
    if "web_roam" in descriptions:
        descriptions["web_roam"] = "上网冲浪，按当下兴趣搜点新鲜内容（记入私人壁龛）"
    return descriptions


async def _select_action(actor: str, *, manual: bool = False, idle_minutes: int = 0) -> dict:
    cfg = await autonomy_state.get_actor_config(actor)
    enabled = [
        key for key in ACTION_DEFS
        if bool(cfg.get("actions", {}).get(key, key == "rest"))
    ]
    unseen_photos: int | None = None
    if "album_browse" in enabled:
        store = get_album_store()
        if hasattr(store, "count_unseen_photos"):
            unseen_photos = await asyncio.to_thread(store.count_unseen_photos, actor)
            if unseen_photos <= 0:
                enabled.remove("album_browse")
        elif not await asyncio.to_thread(store.has_unseen_photos, actor):
            enabled.remove("album_browse")
    reading_choices = []
    if "book_read" in enabled:
        from autonomy.reading import shelf
        reading_choices = await shelf(actor)
        if not reading_choices:
            enabled.remove("book_read")
    if "billiards_play" in enabled:
        try:
            from billiards.companionship import available_for_autonomy
            if not await available_for_autonomy(actor):
                enabled.remove("billiards_play")
        except Exception:
            enabled.remove("billiards_play")
    if "wish_pool" in enabled and not await _has_active_user_wishes():
        enabled.remove("wish_pool")
    if "web_roam" in enabled and not manual and not _is_idle_web_roam_available():
        enabled.remove("web_roam")
    if "friend_visit" in enabled:
        try:
            from visitor_lounge.home_board import live_chat_enabled
            if not live_chat_enabled() or not eligible_lounge_friends(actor):
                enabled.remove("friend_visit")
        except Exception:
            enabled.remove("friend_visit")
    if "board_check" in enabled:
        try:
            from visitor_lounge.home_board import BOARD, _enabled
            if not _enabled() or not BOARD.unread_threads(actor, limit=1):
                enabled.remove("board_check")
        except Exception:
            enabled.remove("board_check")
    if "board_visit" in enabled:
        try:
            from visitor_lounge.home_board import FRIENDS, _enabled
            if not _enabled() or not any(item["allow_autonomous"] for item in FRIENDS.public()):
                enabled.remove("board_visit")
        except Exception:
            enabled.remove("board_visit")
    if "xhs_roam" in enabled:
        try:
            from xhs.config import is_ready_for_auto
            if not is_ready_for_auto(actor):
                enabled.remove("xhs_roam")
        except Exception:
            enabled.remove("xhs_roam")
    if "taobao_roam" in enabled:
        from taobao_shopping import SHOPPING_LOCK, get_store
        if SHOPPING_LOCK.locked() or not (await (await get_store()).settings())["autonomy_enabled"]:
            enabled.remove("taobao_roam")
    if not enabled:
        return {"action": "rest", "reason": "当前没有可执行的已启用事件，本次休息。", "message": ""}

    recent_actions = await _recent_actor_actions(actor, limit=20)
    offered = _sample_action_candidates(enabled, recent_actions, manual=manual)
    descriptions = await _build_action_descriptions(
        actor,
        offered,
        reading_choices=reading_choices,
        unseen_photos=unseen_photos,
    )
    quiet_lines = [f"- {key}: {descriptions[key]}" for key in offered if key in QUIET_ACTIONS]
    interactive_lines = [f"- {key}: {descriptions[key]}" for key in offered if key in INTERACTIVE_ACTIONS]
    option_blocks: list[str] = []
    if quiet_lines:
        option_blocks.append("安静做自己的事（不会发消息打扰用户）：\n" + "\n".join(quiet_lines))
    if interactive_lines:
        option_blocks.append("会发消息互动：\n" + "\n".join(interactive_lines))
    if "rest" in offered:
        option_blocks.append(f"- rest: {descriptions['rest']}")
    options = "\n\n".join(option_blocks)

    from capabilities import is_capability_enabled
    from chat_web_cards import PROMPT as WEB_CARD_PROMPT
    if "private_chat" in offered and is_capability_enabled("web_cards"):
        options += "\nprivate_chat 的 message " + WEB_CARD_PROMPT
    if "private_chat" in offered or "role_chat" in offered:
        from desktop_presence import build_desktop_presence_wakeup_block
        from autonomy.reports import _names

        user_name, _, _ = _names()
        desktop_block = build_desktop_presence_wakeup_block(user_name)
        if desktop_block:
            options += "\nprivate_chat / role_chat 的 message 可附带：\n" + desktop_block
        from capabilities import build_music_ability_text
        music_text = build_music_ability_text()
        if music_text:
            options += "\nprivate_chat / role_chat 的 message 也可用：" + music_text
    try:
        niche_index = await recent_niche_index(actor, limit=6)
    except Exception:
        niche_index = []
    recent_hint = (
        "\n\n你最近几次自主行动（尽量换点不同事情做）：\n"
        + "\n".join(
            f"- [{datetime.fromtimestamp(item['created_at']).strftime('%m-%d %H:%M')}] {item['title']}"
            for item in recent_actions[:5]
        )
        if recent_actions else ""
    )
    niche_hint = (
        "\n\n你最近留在私人壁龛里的旅行索引（仅用于避免重复，也可以沿着兴趣继续探索）：\n"
        + json.dumps(niche_index, ensure_ascii=False)
        if niche_index else ""
    )
    rest_hint = (
        "有想做的事就去做，确实不想动时可选 rest。"
        if "rest" in offered else
        "本次没有休息选项，请从下面选项中选一项执行，不要返回 rest。"
    )
    mood_status_hint = ""
    try:
        from user_mood_status import build_mood_status_prompt_block
        mood_status_block = await build_mood_status_prompt_block(for_autonomy=True)
        if mood_status_block:
            mood_status_hint = f"\n\n{mood_status_block}"
    except Exception:
        pass
    peer_hint = "，peer_dm 私下找另一位 AI（夜里用户睡着时也可聊）" if "peer_dm" in offered else ""
    instruction = (
        "[空闲自主行动]\n"
        f"用户已经 {_idle_duration_text(idle_minutes)}没有发送新消息。"
        "你现在自主醒来，结合人设、最近30条聊天记录和当下心情，从下面可用动作中选一项执行。只返回 JSON，不要解释。\n"
        "如果最近用户明确要求测试或选择某个动作，请在下面的可用选项范围内优先遵守。"
        f"{rest_hint}{mood_status_hint}\n\n"
        f"{options}{recent_hint}{niche_hint}\n\n"
        "reason 填写你选择它的真实动机。"
        f"聊天动作（private_chat 找用户，role_chat 群聊找另一位 AI{peer_hint}）的 message 是实际发送的正式聊天正文，"
        "请以你自身人格自然表达，不要写成行动说明，也不要刻意压短；选 billiards_play 邀请打台球时，也可顺手在 message 里填一句自然的群聊邀约；其他动作的 message 留空。\n"
        '格式：{"action":"上面的key之一","reason":"选择理由","message":"聊天或约球的正文，其他动作为空"}'
    )
    try:
        data = await autonomy._ask_actor_json(actor, instruction)
    except Exception:
        return {"action": "rest", "reason": "本次行动选择调用失败，休息兜底。", "message": ""}
    fallback = {"action": "rest", "reason": "模型未返回有效的行动数据，本次休息兜底。", "message": ""}
    if not isinstance(data, dict):
        return fallback
    raw_action = str(data.get("action") or "").strip()
    action = raw_action
    if action not in enabled:
        return fallback
    if action == "book_read":
        return {"action": action, "reason": str(data.get("reason") or "").strip(), "message": ""}
    message = data.get("message")
    message = message.strip() if isinstance(message, str) else ""
    chat_action = action in {"private_chat", "role_chat", "peer_dm"}
    if chat_action and not message:
        return fallback
    return {
        "action": action,
        "reason": "" if action == "peer_dm" else str(data.get("reason") or "").strip(),
        "message": message if (chat_action or action == "billiards_play") else "",
    }


__all__ = [
    "INTERACTIVE_ACTIONS",
    "QUIET_ACTIONS",
    "eligible_lounge_friends",
    "_build_action_descriptions",
    "_has_active_user_wishes",
    "_idle_duration_text",
    "_is_idle_web_roam_available",
    "_lounge_friend_store",
    "_recent_actor_actions",
    "_sample_action_candidates",
    "_select_action",
    "_weighted_sample_without_replacement",
]
