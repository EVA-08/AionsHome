"""Business operations for private-chat tool commands.

Command parsing, validation and effects for home automation, wishes, WeChat
relaying, toys, video calls, music, hug pillows and lounge visits live here.
Route modules keep HTTP parsing/validation and SSE queue writes; this layer
never imports FastAPI.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import re
import time
from typing import Any

import hug_pillow_commands
import lounge_visit_commands
import wechat_bridge
from config import SETTINGS, load_worldbook
from context_builder import WISH_CMD_PATTERN
from database import get_db
from desktop_presence import maybe_play_desktop_music
from generation_control import spawn_generation_task
from mcp_client import mcp_manager
from music_station import record_music_request
from repositories import chat_context_repository
from toy_profiles import allow_legacy as allow_legacy_toy, state as toy_selection_state
from ws import manager


class _MusicGateway:
    """Explicit gateway to the optional ``music`` module (#102).

    ``music`` (and therefore ``pyncm``) must not be imported with this core
    service.  Only the two symbols this service uses are exposed, and each one
    imports ``music`` when called, so the module-level seam stays patchable
    (``patch.object(chat.music, "search_songs", ...)``) without a shim.
    """

    @staticmethod
    def search_songs(*args: Any, **kwargs: Any) -> Any:
        module = importlib.import_module("music")
        return module.search_songs(*args, **kwargs)

    @staticmethod
    def get_audio_url(*args: Any, **kwargs: Any) -> Any:
        module = importlib.import_module("music")
        return module.get_audio_url(*args, **kwargs)


music = _MusicGateway()

# ``music_commands`` owns the public pattern; chat command parsing keeps the
# same expression so stripping behavior is unchanged and this layer stays free
# of optional route imports.
from music_commands import MUSIC_CMD_PATTERN, music_event_data
TOY_CMD_PATTERN = re.compile(r'\[TOY:(\d|STOP)\]')
PET_CMD_PATTERN = re.compile(r'\[PET:([a-z_\-]+)\]', re.IGNORECASE)
HOME_CMD_PATTERN = re.compile(r'\[HOME:([^\]]+)\]', re.IGNORECASE)
ORPHAN_HOME_ARGS_PATTERN = re.compile(
    r'(?im)^\s*[^\n\[]+\|(?:mode|hvac_mode|temperature|temp|fan_mode|fan|swing_mode|swing)\s*=[^\n\]]*\]?\s*$'
)

TOY_PRESET_NAMES = {1:'微风轻拂',2:'春水初生',3:'暗流涌动',4:'如梦似幻',5:'情潮渐涨',6:'烈焰焚身',7:'极乐之巅',8:'魂飞魄散',9:'失控'}

HOME_ASSISTANT_SERVER_NAME = "Home Assistant"
VIDEO_CALL_CMD = '[视频电话]'


def parse_home_args(parts: list[str]) -> dict[str, str]:
    args: dict[str, str] = {}
    for part in parts:
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip().lower()
        value = value.strip()
        if key:
            args[key] = value
    return args


def decode_mcp_text(contents: Any) -> dict[str, Any]:
    if not isinstance(contents, list):
        return {"ok": False, "message": f"Unexpected MCP response: {contents!r}"}
    for item in contents:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        text = item.get("text", "")
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except Exception:
            return {"ok": True, "message": text}
    return {"ok": False, "message": "MCP response did not contain text JSON."}


async def call_home_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if not mcp_manager.is_connected(HOME_ASSISTANT_SERVER_NAME):
        await mcp_manager.connect(HOME_ASSISTANT_SERVER_NAME)
    contents = await mcp_manager.call_tool(HOME_ASSISTANT_SERVER_NAME, tool_name, arguments)
    return decode_mcp_text(contents)


def state_brief(entity: dict[str, Any]) -> str:
    state = entity.get("state", "unknown")
    attrs = entity.get("attributes") or {}
    bits = [f"状态 {state}"]
    temp = attrs.get("temperature")
    current_temp = attrs.get("current_temperature")
    unit = attrs.get("unit_of_measurement") or attrs.get("temperature_unit") or ""
    if current_temp is not None:
        bits.append(f"当前 {current_temp}{unit}")
    if temp is not None:
        bits.append(f"目标 {temp}{unit}")
    return "，".join(bits)


def home_summary(action: str, alias: str, data: dict[str, Any]) -> str:
    if not data.get("ok"):
        return f"（智能家居：{alias} 操作失败：{data.get('message', '未知错误')}）"

    group_aliases = data.get("group_aliases") if isinstance(data.get("group_aliases"), list) else None
    entity = data.get("entity") if isinstance(data.get("entity"), dict) else None
    if action in {"state", "status", "read", "查看", "查询"} and group_aliases:
        return f"（智能家居：已读取 {alias}，共 {len(group_aliases)} 项。）"
    if action in {"state", "status", "read", "查看", "查询"} and entity:
        return f"（智能家居：{alias} 当前{state_brief(entity)}。）"
    if action in {"on", "turn_on", "open", "打开", "开启"}:
        return f"（智能家居：已打开 {alias}。）"
    if action in {"off", "turn_off", "close", "关闭", "关掉"}:
        return f"（智能家居：已关闭 {alias}。）"
    if action in {"climate", "temperature", "temp", "set", "空调", "温度"}:
        if entity:
            return f"（智能家居：已调整 {alias}，现在{state_brief(entity)}。）"
        return f"（智能家居：已调整 {alias}。）"
    return f"（智能家居：已处理 {alias}。）"


async def process_home_commands(text: str) -> str:
    matches = HOME_CMD_PATTERN.findall(text)
    if not matches:
        return text

    cleaned = HOME_CMD_PATTERN.sub("", text).strip()
    summaries: list[str] = []

    for raw in matches:
        parts = [part.strip() for part in raw.split("|") if part.strip()]
        if len(parts) < 2:
            summaries.append("（智能家居：指令格式不完整，需要像 [HOME:on|客厅灯] 这样写。）")
            continue

        action = parts[0].lower()
        alias = parts[1]
        args = parse_home_args(parts[2:])

        try:
            if action in {"state", "status", "read", "查看", "查询"}:
                data = await call_home_tool("get_alias_state", {"alias": alias})
            elif action in {"on", "turn_on", "open", "打开", "开启"}:
                data = await call_home_tool("turn_on_alias", {"alias": alias})
            elif action in {"off", "turn_off", "close", "关闭", "关掉"}:
                data = await call_home_tool("turn_off_alias", {"alias": alias})
            elif action in {"climate", "temperature", "temp", "set", "空调", "温度"}:
                data = await call_home_tool(
                    "set_climate_alias",
                    {
                        "alias": alias,
                        "hvac_mode": args.get("mode", args.get("hvac_mode", "")),
                        "temperature": args.get("temperature", args.get("temp", "")),
                        "fan_mode": args.get("fan_mode", args.get("fan", "")),
                        "swing_mode": args.get("swing_mode", args.get("swing", "")),
                    },
                )
            else:
                data = {
                    "ok": False,
                    "message": f"不支持的智能家居动作：{parts[0]}",
                }
        except Exception as exc:
            data = {"ok": False, "message": str(exc)}

        summaries.append(home_summary(action, alias, data))

    if summaries:
        cleaned = (cleaned + "\n\n" if cleaned else "") + "\n".join(summaries)
    return cleaned.strip()


async def process_wish_commands(text: str, *, author: str, source_type: str, source_ref: str = "") -> str:
    matches = WISH_CMD_PATTERN.findall(text)
    if not matches:
        return text
    cleaned = WISH_CMD_PATTERN.sub("", text).strip()
    try:
        from wish_pool import create_wish
    except Exception as exc:
        print(f"[WISH_CMD] load failed: {exc}")
        return cleaned
    for raw_content in matches:
        content = raw_content.strip()
        if not content:
            continue
        try:
            await create_wish(
                author=author,
                content=content,
                visibility="shared",
                origin="chat_command",
                source_type=source_type,
                source_ref=source_ref,
            )
            print(f"[WISH_CMD] {author} wished: {content[:80]}")
        except Exception as exc:
            print(f"[WISH_CMD] create failed: {exc}")
    return cleaned


def is_pet_available() -> bool:
    return bool(SETTINGS.get("pet_enabled", False) and manager.has_active_pet())


async def search_music_commands(text: str) -> tuple[str, list[str], list[dict]]:
    """Extract ``[MUSIC:...]`` tags, resolve their first results and hide them."""
    matches = MUSIC_CMD_PATTERN.findall(text)
    cards: list[dict] = []
    if matches:
        for keyword in matches:
            keyword = keyword.strip()
            try:
                # Call-site resolution: the music group may be missing (#102).
                results = await asyncio.to_thread(music.search_songs, keyword, limit=5)
                if results:
                    song = results[0]
                    song["audio_url"] = await asyncio.to_thread(music.get_audio_url, song["id"])
                    song["candidates"] = results[1:4]
                    cards.append(song)
            except Exception:
                pass
        text = MUSIC_CMD_PATTERN.sub("", text).strip()
    return text, matches, cards


async def process_pillow_commands(text: str, *, conv_id: str, ai_msg_id: str) -> str:
    return await hug_pillow_commands.process_hug_pillow_commands(
        text,
        source_type="private",
        source_id=conv_id,
        source_msg_id=ai_msg_id,
        sender="aion",
        save_system_message=lambda text: hug_pillow_sys_msg(
            conv_id, text, after_msg_id=ai_msg_id
        ),
    )


def strip_toy_commands(text: str) -> tuple[str, list[str]]:
    matches = TOY_CMD_PATTERN.findall(text) if allow_legacy_toy() else []
    text = TOY_CMD_PATTERN.sub("", text)
    if matches and allow_legacy_toy():
        text = TOY_CMD_PATTERN.sub("", text).strip()
    return text, matches


def strip_pet_commands(text: str) -> tuple[str, list[str]]:
    matches = PET_CMD_PATTERN.findall(text)
    if matches:
        text = PET_CMD_PATTERN.sub("", text).strip()
    return text, matches


def strip_video_call_command(text: str) -> tuple[str, bool]:
    triggered = VIDEO_CALL_CMD in text
    if triggered:
        text = text.replace(VIDEO_CALL_CMD, "").strip()
    return text, triggered


async def toy_sys_msg(conv_id: str, commands: list):
    """为玩具指令插入系统消息"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    for cmd in commands:
        if cmd == 'STOP':
            text = f"❤️ {ai_name} 停止了玩具"
        else:
            n = int(cmd)
            name = TOY_PRESET_NAMES.get(n, f'档位{n}')
            text = f"❤️ {ai_name} · 心动{n} · {name}"
        now = time.time()
        msg_id = f"msg_{int(now*1000)}_toy"
        async with get_db() as db:
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
                (msg_id, conv_id, "system", text, now, "[]"),
            )
            await db.commit()
        msg = {"id": msg_id, "conv_id": conv_id, "role": "system",
               "content": text, "created_at": now, "attachments": []}
        await manager.broadcast({"type": "msg_created", "data": msg})


async def video_call_incoming_sys_msg(conv_id: str):
    """AI 发起视频通话时插入系统消息"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    text = f"📹 {ai_name}打来了视频电话"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_vc_in"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "system", text, now, "[]"),
        )
        await db.commit()
    msg = {"id": msg_id, "conv_id": conv_id, "role": "system",
           "content": text, "created_at": now, "attachments": []}
    await manager.broadcast({"type": "msg_created", "data": msg})


async def video_call_outgoing_sys_msg(conv_id: str):
    """用户主动发起视频通话时插入系统消息"""
    text = "📹 你拨打了视频电话"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_vc_out"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "system", text, now, "[]"),
        )
        await db.commit()
    msg = {"id": msg_id, "conv_id": conv_id, "role": "system",
           "content": text, "created_at": now, "attachments": []}
    await manager.broadcast({"type": "msg_created", "data": msg})


async def video_call_sys_msg(conv_id: str, duration: int):
    """为视频通话插入系统消息，显示通话时长"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    mins = duration // 60
    secs = duration % 60
    dur_str = f"{mins:02d}:{secs:02d}"
    text = f"📹【{ai_name}视频通话 {dur_str}】"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_vc"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "system", text, now, "[]"),
        )
        await db.commit()
    msg = {"id": msg_id, "conv_id": conv_id, "role": "system",
           "content": text, "created_at": now, "attachments": []}
    await manager.broadcast({"type": "msg_created", "data": msg})


async def music_sys_msg(conv_id: str, music_cards: list):
    """为点歌操作插入系统消息，使后续上下文能看到点歌信息"""
    wb = load_worldbook()
    ai_name = wb.get("ai_name", "AI")
    parts = [f"《{s['name']}》- {s['artist']}" for s in music_cards]
    text = f"🎵 {ai_name}点了一首{' / '.join(parts)}"
    now = time.time()
    msg_id = f"msg_{int(now*1000)}_music"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "system", text, now, "[]"),
        )
        await db.commit()
    for song in music_cards:
        try:
            await record_music_request(
                song,
                requester_identity="aion",
                requester_name=ai_name,
                source_type="private",
                source_id=conv_id,
                source_message_id=msg_id,
            )
        except Exception as exc:
            print(f"[music_station] 私聊点歌记录失败: {exc}")
    msg = {"id": msg_id, "conv_id": conv_id, "role": "system",
           "content": text, "created_at": now, "attachments": []}
    await manager.broadcast({"type": "msg_created", "data": msg})


async def wechat_sys_msg(conv_id: str, text: str, after_msg_id: str = None):
    """插入微信跨通道系统消息，保留给后续上下文。"""
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_wechat"
    order_atts = [{"type": "system_notice_order", "after_msg_id": after_msg_id}] if after_msg_id else []
    att_json = json.dumps(order_atts, ensure_ascii=False) if order_atts else "[]"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "system", text, now, att_json),
        )
        await db.commit()
    msg = {"id": msg_id, "conv_id": conv_id, "role": "system",
           "content": text, "created_at": now, "attachments": order_atts}
    await manager.broadcast({"type": "msg_created", "data": msg})


async def hug_pillow_sys_msg(conv_id: str, text: str, after_msg_id: str = None):
    """Insert a hug-pillow action notice that remains visible to later models."""
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_hug"
    order_atts = [{"type": "system_model_context"}]
    if after_msg_id:
        order_atts.append({"type": "system_notice_order", "after_msg_id": after_msg_id})
    att_json = json.dumps(order_atts, ensure_ascii=False)
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "system", text, now, att_json),
        )
        await db.commit()
    msg = {
        "id": msg_id,
        "conv_id": conv_id,
        "role": "system",
        "content": text,
        "created_at": now,
        "attachments": order_atts,
    }
    await manager.broadcast({"type": "msg_created", "data": msg})


async def desktop_presence_sys_msg(conv_id: str, text: str, after_msg_id: str = None):
    """Insert a desktop interaction notice that remains visible to later models."""
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_dp"
    order_atts = [{"type": "system_model_context"}]
    if after_msg_id:
        order_atts.append({"type": "system_notice_order", "after_msg_id": after_msg_id})
    att_json = json.dumps(order_atts, ensure_ascii=False)
    async with get_db() as db:
        await chat_context_repository.insert_message(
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
        "id": msg_id,
        "conv_id": conv_id,
        "role": "system",
        "content": text,
        "created_at": now,
        "attachments": order_atts,
    }
    await manager.broadcast({"type": "msg_created", "data": msg})


async def process_private_wechat_commands(full_text: str, conv_id: str, ai_msg_id: str) -> str:
    async def _save_system(system_text: str):
        await wechat_sys_msg(conv_id, system_text, after_msg_id=ai_msg_id)

    cleaned, _ = await wechat_bridge.process_wechat_outbound_commands(
        full_text,
        source_type="aion_private",
        source_id=conv_id,
        sender="aion",
        source_msg_id=ai_msg_id,
        save_system_message=_save_system,
        send_wechat_message=wechat_bridge.dispatch_wechat_message,
        record_route=wechat_bridge.record_wechat_route,
    )
    return cleaned


async def start_private_lounge_visit(
    actor_id: str,
    friend_id: str,
    topic: str,
    *,
    conv_id: str,
    ai_msg_id: str,
) -> str:
    """Validate an explicit command, then publish its background homecoming report."""
    from lounge_visit import LoungeVisitCoordinator
    from lounge_visit_reporting import publish_outbound_report
    from lounge_visit_status import (
        create_private_status,
        downgrade_status,
        remove_status,
    )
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
    if not lounge_visit_commands.is_chat_visit_friend_allowed(friend) or not topic:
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
            status_handle, status_message = await create_private_status(
                db,
                conv_id,
                actor_name(actor_id),
                friend.display_name,
                ai_msg_id,
            )
        await manager.broadcast({"type": "msg_created", "data": status_message})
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
                        await manager.broadcast(
                            {
                                "type": "msg_deleted",
                                "data": {
                                    "id": status_handle.message_id,
                                    "conv_id": status_handle.scope_id,
                                },
                            }
                        )
                else:
                    updated = await downgrade_status(db, status_handle)
                    if updated:
                        await manager.broadcast(
                            {"type": "msg_updated", "data": updated}
                        )
        except Exception:
            pass

    spawn_generation_task(run())
    return friend.id


async def process_lounge_visit_commands(
    text: str,
    *,
    actor_id: str,
    user_text: str,
    conv_id: str,
    ai_msg_id: str,
) -> str:
    text, _visits = await lounge_visit_commands.handle_lounge_visit_commands(
        text,
        actor_id=actor_id,
        user_text=user_text,
        start_visit=lambda actor_id, friend_id, topic: start_private_lounge_visit(
            actor_id, friend_id, topic, conv_id=conv_id, ai_msg_id=ai_msg_id
        ),
    )
    return text


async def delayed_video_call(vc_data: dict, delay: float = 3.0):
    """等待用户阅读完回复后，定向推送视频来电到最后发消息的客户端"""
    await asyncio.sleep(delay)
    # 优先定向推送，如果没有记录到最后发送者则广播到所有客户端
    if manager._last_sender_client_id:
        await manager.send_to_last_sender({"type": "video_call_ring", "data": vc_data})
    else:
        await manager.broadcast({"type": "video_call_ring", "data": vc_data})


async def publish_toy_command(queue, conv_id: str, ai_msg_id: str, matches: list) -> None:
    toy_data = {'type': 'toy_command', 'commands': matches, 'msg_id': ai_msg_id, 'epoch': toy_selection_state()['epoch']}
    await queue.put(toy_data)
    await manager.broadcast({"type": "toy_command", "data": toy_data})
    await toy_sys_msg(conv_id, matches)


async def publish_pet_command(matches: list) -> None:
    if matches and is_pet_available():
        await manager.broadcast({"type": "pet_command", "data": {"action": matches[-1].lower()}})


async def publish_video_call(queue, conv_id: str, ai_msg_id: str) -> None:
    vc_data = {'type': 'video_call_incoming', 'conv_id': conv_id, 'msg_id': ai_msg_id}
    await queue.put(vc_data)
    await video_call_incoming_sys_msg(conv_id)
    spawn_generation_task(delayed_video_call(vc_data), background=True)


async def publish_music_cards(queue, conv_id: str, ai_msg_id: str, cards: list) -> None:
    desktop_handled = (
        await maybe_play_desktop_music(cards[0], actor="aion", source="music_cmd")
        if cards
        else False
    )
    music_data = music_event_data(
        msg_id=ai_msg_id,
        cards=cards,
        desktop_handled=desktop_handled,
    )
    await queue.put(music_data)
    await manager.broadcast({"type": "music", "data": music_data})
    await music_sys_msg(conv_id, cards)
