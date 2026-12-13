"""Pure camera sentinel decisions.

These functions only depend on configuration values and the sentinel target
constants.  They intentionally avoid ``cv2`` / ``numpy`` so core modules can
import the camera decision surface even when the optional camera group is not
installed.
"""

from config import normalize_camera_wake_mode

from .types import SENTINEL_LEGACY_WAKE_TARGETS, SENTINEL_WAKE_TARGETS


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
