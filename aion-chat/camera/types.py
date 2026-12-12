"""
camera 包的共享类型与常量：监控图像结果、提示上下文、唤醒目标常量。
"""

from dataclasses import dataclass


def resolve_monitor_cam():
    """Resolve the single ``CameraMonitor`` singleton without an import cycle.

    The singleton lives in :mod:`camera.monitor`, which imports the capture /
    sentinel / wake helpers at module load.  Import it lazily inside the call
    instead of importing ``camera.monitor`` at module scope.
    """
    from .monitor import cam

    return cam


SENTINEL_WAKE_TARGETS = {"main_ai", "second_ai", "both"}
SENTINEL_LEGACY_WAKE_TARGETS = {
    "aion": "main_ai",
    "connor": "second_ai",
}


# ── Core 主动查看监控 [CAM_CHECK] ─────────────────
CAM_CHECK_CMD = "[CAM_CHECK]"

PHONE_CAMERA_NO_IMAGE_CONTEXT = (
    "[手机摄像头采集状态]\n"
    "本次手机摄像头请求没有成功取得有效画面。本轮没有图像附件，"
    "不得描述或推断摄像头画面。请结合本次任务目的自然回应。"
)


@dataclass(frozen=True)
class MonitorImageResult:
    status: str
    source: str
    jpeg: bytes | None = None
    camera_jpeg: bytes | None = None
    request_id: str = ""
    no_image_context: str = ""
    error: str = ""


@dataclass(frozen=True)
class MonitorPromptContext:
    image_result: MonitorImageResult
    prompt_attachment: str = ""
    snapshot_attachment: dict | None = None
