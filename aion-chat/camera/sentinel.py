"""
摄像头哨兵：布局提示、唤醒目标规范化、分发策略、告警数据与哨兵分析。

``SentinelMixin`` 承载 ``CameraMonitor`` 的哨兵分析；Core/Connor 唤醒与
``[CAM_CHECK]`` 取图位于 ``wake`` 子模块。
"""

import base64
import json
import re
import time

import aiosqlite

from active_window_state import last_user_private_conversation
from config import (
    SCREENSHOTS_DIR,
    get_sentinel_config,
    load_worldbook,
    normalize_camera_wake_mode,
)
from database import get_db
from ws import manager

from .logs import (
    append_monitor_log,
    async_get_last_aion_timeline_user_msg_time,
    async_get_recent_aion_timeline_text,
    cleanup_old_logs,
    read_logs_since,
)
from .types import SENTINEL_LEGACY_WAKE_TARGETS, SENTINEL_WAKE_TARGETS


def _monitor_cam():
    """Resolve the monitor singleton without an import cycle."""
    from .monitor import cam

    return cam


def build_monitor_layout_guidance(include_pc_screen: bool) -> str:
    """Describe image regions by labels instead of assuming fixed coordinates."""
    camera_rule = (
        '标有 "CAMERA VIEW" 的区域才是摄像头事实，是判断身体位置、姿势和环境的唯一图像依据。'
    )
    phone_rule = (
        '标有 "PHONE SCREEN" 的区域是手机屏幕设备上下文，通常位于摄像头画面左侧；'
        '它只能说明设备或应用使用情况，不能用于判断身体位置。'
    )
    if not include_pc_screen:
        return f"{camera_rule}\n- {phone_rule}\n- 本次不会包含电脑桌面截图。"
    return (
        f"{camera_rule}\n- {phone_rule}\n- 标有 \"DEVICE CONTEXT\" 的区域可能包含电脑桌面和手机屏幕，"
        "同样只能作为设备上下文，不能用于判断身体位置。"
    )


def normalize_sentinel_wake_target(value: object) -> str:
    target = str(value or "").strip().lower()
    target = SENTINEL_LEGACY_WAKE_TARGETS.get(target, target)
    return target if target in SENTINEL_WAKE_TARGETS else "main_ai"


def resolve_sentinel_wake_targets(
    call_core: bool,
    wake_mode: str,
    sentinel_target: object,
) -> list[str]:
    if not call_core:
        return []
    mode = normalize_camera_wake_mode(wake_mode)
    if mode != "smart":
        return [mode]
    target = normalize_sentinel_wake_target(sentinel_target)
    if target == "both":
        return ["aion", "connor"]
    return ["aion"] if target == "main_ai" else ["connor"]


def parse_sentinel_dispatch(parsed: dict, wake_mode: str) -> dict:
    call_core = bool(parsed.get("call_core", False))
    sentinel_target = normalize_sentinel_wake_target(parsed.get("wake_target"))
    confidence = str(parsed.get("wake_confidence") or "").strip().lower()
    if confidence not in {"high", "medium", "low"}:
        confidence = "low"
    return {
        "sentinel_wake_target": sentinel_target,
        "final_wake_targets": resolve_sentinel_wake_targets(
            call_core,
            wake_mode,
            sentinel_target,
        ),
        "wake_reason": str(parsed.get("wake_reason") or "").strip(),
        "wake_confidence": confidence,
    }


def build_sentinel_dispatch_policy(
    *,
    user_name: str,
    ai_name: str,
    connor_name: str,
) -> str:
    return f"""派单规则（仅在 call_core=true 时使用）：
- wake_target 只能是 main_ai、second_ai、both。main_ai 代表{ai_name}，second_ai 代表{connor_name}，both 代表两位都唤醒。
- 明确点名优先：{user_name}明确呼唤其中一位时，优先派给被点名者。
- 强烈情绪、想发疯吐槽、受委屈需要立刻站队、玩闹撩骚，优先派给{ai_name}（main_ai）。
- 饮食出行、运动工作、直播前后、睡眠作息、身体不适，偷懒摸鱼，不去休息，不吃饭需要提醒时，优先派给{connor_name}（second_ai）。
- 撒娇、亲密互动、低落但嘴硬等不固定归属；结合点名、最近由谁处理同一事情、近期互动和谁更久没有被唤醒来选择。
- 当明显危险、健康异常、情绪崩溃、涉及三个人共同的家庭关系、或长时间没有交流，选择 both。
- 普通的不确定或低置信度不能成为选择 both 的理由；仍要先判断更匹配的一位。
- 最近处理同一事件的人优先保持上下文；同类事件连续发生时避免机械地总派同一位，但上下文连续性高于轮换。
- wake_reason 用一句话说明派单依据；wake_confidence 只能是 high、medium、low。"""


class SentinelMixin:
    async def _analyze_and_log(
        self,
        screenshot_filename: str,
        camera_jpeg: bytes | None = None,
    ):
        filepath = SCREENSHOTS_DIR / screenshot_filename
        if not filepath.exists():
            print(f"[Monitor] 截图文件不存在: {filepath}")
            return

        cleanup_old_logs(3)

        wb = load_worldbook()
        user_name = wb.get("user_name", "你")
        ai_name = wb.get("ai_name", "AI")
        connor_name = "AI"
        try:
            from chatroom import load_chatroom_config
            connor_name = load_chatroom_config().get("connor_name") or "AI"
        except Exception:
            pass
        now_str = time.strftime("%Y年%m月%d日  %H时:%M分:%S秒")

        conv_id = None
        try:
            async with get_db() as db:
                db.row_factory = aiosqlite.Row
                conv = await last_user_private_conversation(db)
                conv_id = conv["id"] if conv else None
        except Exception:
            conv_id = None

        last_user_ts = await async_get_last_aion_timeline_user_msg_time(conv_id)
        last_user_time_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_user_ts)) if last_user_ts > 0 else "未知"

        recent_logs = read_logs_since(time.time() - 3600 * 6)
        log_history = ""
        if recent_logs:
            log_lines = [f"[{e.get('time','')}] {e.get('monitoringlog','')}" for e in recent_logs[-20:]]
            log_history = "\n".join(log_lines)

        # 获取位置信息
        location_text = ""
        try:
            from location import format_location_for_prompt
            location_text = format_location_for_prompt()
        except Exception:
            pass

        # 获取最近 10 条聊天上下文，帮助哨兵更好地了解用户近况
        recent_chat_text = ""
        try:
            recent_chat_text = await async_get_recent_aion_timeline_text(
                conv_id,
                10,
                user_name=user_name,
                ai_name=ai_name,
                connor_name=connor_name,
            )
        except Exception:
            recent_chat_text = ""

        # 当前设备状态与近期使用历史并存，补齐本轮尚未生成摘要的变化。
        activity_summary_text = ""
        user_dynamics_text = ""
        try:
            from activity import get_monitor_activity_for_prompt, get_user_dynamics_for_prompt
            activity_summary_text = get_monitor_activity_for_prompt()
            user_dynamics_text = get_user_dynamics_for_prompt(hours=1)
        except Exception:
            pass
        user_dynamics_block = (
            f"\n{user_name}近一小时的用户关键动态：\n{user_dynamics_text}\n"
            if user_dynamics_text else ""
        )
        heart_rate_summary_text = ""
        try:
            from health_context import build_heart_rate_summary_for_prompt
            heart_rate_summary_text = await build_heart_rate_summary_for_prompt()
        except Exception:
            heart_rate_summary_text = ""
        heart_rate_block = (
            f"\n{user_name}最近心率摘要（穿戴设备数据，仅作辅助）：\n{heart_rate_summary_text}\n"
            if heart_rate_summary_text
            else f"\n{user_name}最近心率摘要（穿戴设备数据，仅作辅助）：\n（暂无可用心率数据）\n"
        )
        dispatch_policy = build_sentinel_dispatch_policy(
            user_name=user_name,
            ai_name=ai_name,
            connor_name=connor_name,
        )
        layout_guidance = build_monitor_layout_guidance(
            bool(self.cfg.get("include_pc_screen", False))
        )

        profile_context = ""
        try:
            from post_sentinel import build_context as build_profile_context
            profile_context = await build_profile_context()
        except Exception:
            pass

        mood_status_block = ""
        try:
            from user_mood_status import build_mood_status_prompt_block
            mood_status_block = await build_mood_status_prompt_block(
                for_sentinel=True,
                last_user_chat_at=last_user_ts,
            )
        except Exception:
            pass

        prompt = f"""你是一个监控画面分析师，同时也是{user_name}的恋人。分析当前画面，并根据历史日志和当前状况，决定是否调用伴侣职权。

当前时间：{now_str}
{user_name}最后一次和你聊天的时间：{last_user_time_str}
{(chr(10) + location_text) if location_text else ""}

最近的聊天记录：
{recent_chat_text if recent_chat_text else "（暂无聊天记录）"}

{profile_context}
{(chr(10) + mood_status_block) if mood_status_block else ""}

{user_name}的设备当前状态与近期使用历史（分别标注）：
{activity_summary_text if activity_summary_text else "（暂无设备活动记录）"}
{user_dynamics_block}
{heart_rate_block}

历史监控日志：
{log_history if log_history else "（暂无历史日志）"}

        画面分区规则：
        - {layout_guidance}
        - 最近聊天、设备动态、心率摘要、历史监控日志只能作为背景上下文，不能覆盖当前摄像头事实。手机活跃、QQ/小红书活跃、PC黑屏、心率升高或降低，都不能单独推断{user_name}已经起床、睡着、运动或到了电脑桌前。
        - 心率摘要不是医学诊断，只能作为“可能睡眠/可能醒来/可能运动/可能异常”的辅助信号；如果摘要标注数据已过期、可能未佩戴或没电，必须忽略这条心率信号。
        - 如果摄像头画面中身体、床、桌、被子边界不清楚，必须写“不确定/疑似”，不要把不清楚的被褥或枕头说成手臂、头部或桌前。
        - 如果最近几次监控都显示床上被褥/睡眠状态，当前画面除非清楚看到离床或坐到桌前，否则应延续为“仍可能在床上休息/睡觉”，不要改写成“趴在电脑桌前”。

        请严格按照以下JSON格式回复，不要包含其他任何内容：
        {{"camera_observation":"只描述CAMERA VIEW中的客观画面；不确定就明确说不确定。","device_activity":"只描述PHONE SCREEN、DEVICE CONTEXT和设备动态，不推断身体位置。","inference":"把画面事实和设备动态分开后的谨慎判断。","confidence":"high/medium/low","monitoringlog":"综合日志，必须优先基于camera_observation，设备动态只能作为补充。","summary":"根据历史日志，概括{user_name}这段时间以来的整体状况，去掉重复无用的信息，保留关键事件和状态变化，一两句话即可。注意力重点放在CAMERA VIEW；如有PHONE SCREEN，也应关注其中的设备活动内容。","call_core":false,"core_reason":"","wake_target":"main_ai","wake_reason":"","wake_confidence":"low"}}

        字段说明：
        - camera_observation: 只允许来自CAMERA VIEW；没有清楚看到人就说没有清楚看到人；看不清床/桌/身体边界就写不确定。
        - device_activity: 只允许来自DEVICE CONTEXT和设备使用动态；不能包含“人在桌前/在床上”等身体位置结论。
        - inference: 可以综合上下文，但必须标明不确定性，不能把设备活动当作身体位置证据。
        - confidence: high表示画面清楚；medium表示可见但有遮挡；low表示昏暗/遮挡/边界不清。
        - monitoringlog: 结合当前时间和画面的客观描述，禁止胡编猜测。没有看到人就说没看到，如果最近聊天没有说去睡觉，则不能推测{user_name}可能去睡觉了。身体位置必须来自CAMERA VIEW，设备动态只能补充。
        - summary: 综合最近聊天记录和上下文内容，概括{user_name}这段时间的整体状态变化和关键事件，禁止胡编猜测。{user_name}
        - call_core: 判断是否需要主动联系{user_name}
        - core_reason: 仅当call_core为true时填写，说明为什么要主动联系{user_name}，让核心模型了解情况

        call_core判断依据：
        - false: {user_name}一切正常复合聊天内容 /夜间在睡觉 /前不久才发过消息。
        - true: {user_name}和上下文聊天内容不符/ 故意引起注意 / 已经有一段时间没有聊天了（超过半小时） / 长时间同一姿势需提醒活动 / 长时间未看到{user_name} / 单纯想念她可以想主动联系 / 或当前摄像头画面显示状态不佳 / 重点关注PHONE SCREEN标记的手机画面内容，有异常或有趣的设备活动时可以主动询问。
        - 若[用户当前状态]显示她新挂了低落、委屈、难过、身体不适或求陪伴类状态且标注“尚未回应”，提高 call_core=true 权重并按派单规则唤醒合适对象；若标注“此前已回应过”，不要仅因同一条状态重复唤醒。
        - 结合设备活动动态综合判断：设备动态可以提高“是否联系”的权重，但不能改变monitoringlog里的身体位置。若只是手机活跃而摄像头仍像床上休息，大概率在赖床，需要唤醒”。"""
        prompt += f"\n\n{dispatch_policy}"

        img_b64 = base64.b64encode(filepath.read_bytes()).decode()
        scfg = get_sentinel_config()
        if not scfg.get("ready"):
            print("[Monitor] 哨兵模型未就绪，跳过分析")
            return

        sentinel_model = scfg["model"]
        provider_label = {
            "codex": "Codex 登录态",
            "openai_compatible": "OpenAI兼容",
            "gemini": "Gemini",
        }.get(scfg.get("provider"), "未知线路")
        print(f"[Monitor] 正在调用 Sentinel 模型: {sentinel_model} ({provider_label})")

        monitoring_log = ""
        call_core = False
        dispatch = parse_sentinel_dispatch({}, self.cfg.get("wake_mode", "aion"))

        try:
            from memory import _call_sentinel_vision
            raw_text = await _call_sentinel_vision(scfg, prompt, img_b64, timeout=60)

            cleaned = raw_text.strip() if raw_text else ""
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```\w*\n?", "", cleaned)
                cleaned = re.sub(r"\n?```$", "", cleaned)
                cleaned = cleaned.strip()
            parsed = json.loads(cleaned)
            monitoring_log = parsed.get("monitoringlog", raw_text)
            call_core = bool(parsed.get("call_core", False))
            dispatch = parse_sentinel_dispatch(
                parsed,
                self.cfg.get("wake_mode", "aion"),
            )
            summary = parsed.get("summary", "")
            core_reason = parsed.get("core_reason", "")
            camera_observation = parsed.get("camera_observation", "")
            device_activity = parsed.get("device_activity", "")
            inference = parsed.get("inference", "")
            confidence = parsed.get("confidence", "")
        except json.JSONDecodeError:
            monitoring_log = raw_text.strip() if raw_text else "[Sentinel 无响应]"
            summary = ""
            core_reason = ""
            camera_observation = ""
            device_activity = ""
            inference = ""
            confidence = ""
        except Exception as e:
            monitoring_log = f"[Sentinel 分析失败] {e}"
            print(f"[Monitor] Sentinel API 调用异常: {e}")
            summary = ""
            core_reason = ""
            camera_observation = ""
            device_activity = ""
            inference = ""
            confidence = ""

        print(f"[Monitor] 分析完成, call_core={call_core}, log长度={len(monitoring_log)}")
        now = time.time()
        log_entry = {
            "timestamp": now,
            "time": time.strftime("%H:%M:%S", time.localtime(now)),
            "date": time.strftime("%Y-%m-%d", time.localtime(now)),
            "monitoringlog": monitoring_log,
            "summary": summary,
            "call_core": call_core,
            "core_reason": core_reason,
            "camera_observation": camera_observation,
            "device_activity": device_activity,
            "inference": inference,
            "confidence": confidence,
            "screenshot": screenshot_filename,
            **dispatch,
        }
        append_monitor_log(log_entry)
        await manager.broadcast({"type": "monitor_log", "data": log_entry})

        if call_core:
            dispatch_reason = dispatch.get("wake_reason", "")
            actor_reason = core_reason
            if dispatch_reason:
                actor_reason = (
                    f"{core_reason}\n派单依据：{dispatch_reason}"
                    if core_reason else f"派单依据：{dispatch_reason}"
                )
            await self._wake_core_targets(
                dispatch["final_wake_targets"],
                monitoring_log,
                last_user_ts,
                summary,
                actor_reason,
                recent_logs,
                screenshot_filename,
                camera_jpeg,
            )


def build_monitor_alert_data(content: str, **extra) -> dict:
    """Build one monitor alert and assign phone-camera audio to Android."""
    data = {"content": content, **extra}
    if _monitor_cam().cfg.get("active_source", "local") == "phone":
        data["phone_camera_native_capture"] = True
    return data
