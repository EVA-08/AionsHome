"""摄像头监控包。

包根仅做兼容 re-export；实现按职责分布在 types / capture / logs / monitor / sentinel / wake。
测试与内部代码的 patch 点应指向真正定义名字的子模块，而非本包根。

未安装 ``cv2`` / ``numpy`` 时包根仍可 import：纯常量、类型与哨兵决策位于
``types`` / ``decisions``，其余实现把可选依赖延迟到真正使用它们的函数内部。
"""

from .availability import (
    camera_group_ready,
    camera_missing_modules,
    camera_unavailable_reason,
    unavailable_monitor_result,
    unavailable_prompt_context,
)
from .capture import (
    _is_readable_camera_frame,
    cleanup_monitor_screenshots,
    detect_cameras,
    save_monitor_camera_snapshot,
    save_monitor_screenshot,
)
from .monitor import CameraMonitor, cam
from .sentinel import (
    build_monitor_alert_data,
    build_monitor_layout_guidance,
    build_sentinel_dispatch_policy,
    normalize_sentinel_wake_target,
    parse_sentinel_dispatch,
    resolve_sentinel_wake_targets,
)
from .wake import (
    _phone_result_to_monitor,
    acquire_monitor_image,
    acquire_monitor_image_sync,
    acquire_prompt_monitor_context,
    perform_cam_check,
)
from .wake_core import _load_connor_model_resolver
from .logs import (
    _strip_leading_cli_role_header,
    append_monitor_log,
    async_get_last_aion_timeline_user_msg_time,
    async_get_last_user_msg_time,
    async_get_recent_aion_timeline_text,
    cleanup_old_logs,
    get_last_user_msg_time,
    read_logs_since,
    read_monitor_logs,
)
from .types import (
    CAM_CHECK_CMD,
    MonitorImageResult,
    MonitorPromptContext,
    PHONE_CAMERA_NO_IMAGE_CONTEXT,
    SENTINEL_LEGACY_WAKE_TARGETS,
    SENTINEL_WAKE_TARGETS,
)


__all__ = [
    "CAM_CHECK_CMD",
    "CameraMonitor",
    "MonitorImageResult",
    "MonitorPromptContext",
    "PHONE_CAMERA_NO_IMAGE_CONTEXT",
    "SENTINEL_LEGACY_WAKE_TARGETS",
    "SENTINEL_WAKE_TARGETS",
    "acquire_monitor_image",
    "acquire_monitor_image_sync",
    "acquire_prompt_monitor_context",
    "append_monitor_log",
    "async_get_last_aion_timeline_user_msg_time",
    "async_get_last_user_msg_time",
    "async_get_recent_aion_timeline_text",
    "build_monitor_alert_data",
    "build_monitor_layout_guidance",
    "build_sentinel_dispatch_policy",
    "cam",
    "camera_group_ready",
    "camera_missing_modules",
    "camera_unavailable_reason",
    "cleanup_monitor_screenshots",
    "cleanup_old_logs",
    "detect_cameras",
    "get_last_user_msg_time",
    "normalize_sentinel_wake_target",
    "parse_sentinel_dispatch",
    "perform_cam_check",
    "read_logs_since",
    "read_monitor_logs",
    "resolve_sentinel_wake_targets",
    "save_monitor_camera_snapshot",
    "save_monitor_screenshot",
    "unavailable_monitor_result",
    "unavailable_prompt_context",
]
