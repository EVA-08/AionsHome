"""Camera-group availability without importing ``cv2`` / ``numpy`` (#103).

The camera capability depends on the optional ``camera`` dependency group.  The
checks here read the single dependency-group table with ``find_spec`` only, so
core modules can ask "is the camera group installed?" and build a readable
``MonitorImageResult`` without pulling the heavy packages into the core process.

The monitor capture entry points use these helpers before their first ``cv2``
import; a missing group therefore degrades to a text result instead of raising
``ImportError`` in chat, schedules or autonomy.
"""

from __future__ import annotations

import dependency_groups

from .types import MonitorImageResult, MonitorPromptContext

CAMERA_GROUP_ID = "camera"

_NOT_INSTALLED_CONTEXT = (
    "[摄像头依赖组未安装]\n"
    "本次无法获取监控画面：{reason}。本轮没有图像附件，"
    "不得描述或推断摄像头画面。请先安装摄像头依赖组后再试。"
)


def camera_missing_modules() -> tuple[str, ...]:
    """The camera group's import names missing from this interpreter."""
    group = dependency_groups.GROUPS_BY_ID[CAMERA_GROUP_ID]
    missing = dependency_groups.missing_modules(group)
    return missing


def camera_unavailable_reason() -> str:
    """The shared Chinese reason, or ``""`` when the camera group is complete."""
    group = dependency_groups.GROUPS_BY_ID[CAMERA_GROUP_ID]
    missing = camera_missing_modules()
    return dependency_groups.group_reason(group, missing)


def camera_group_ready() -> bool:
    """Whether every camera module can be found (no optional import happens)."""
    return not camera_missing_modules()


def unavailable_monitor_result(*, source: str = "camera") -> MonitorImageResult:
    """A monitor capture result that explains the missing dependency group."""
    reason = camera_unavailable_reason()
    return MonitorImageResult(
        status="unavailable",
        source=source,
        error=reason,
        no_image_context=_NOT_INSTALLED_CONTEXT.format(reason=reason),
    )


def unavailable_prompt_context() -> MonitorPromptContext:
    """A prompt context carrying :func:`unavailable_monitor_result`."""
    return MonitorPromptContext(image_result=unavailable_monitor_result())
