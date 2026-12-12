"""
摄像头采集边界：设备探测、帧可读性判断与截图保存 / 清理。
"""

import re
import time
from pathlib import Path

import cv2

from config import SCREENSHOTS_DIR


def _monitor_cam():
    """Resolve the single monitor singleton without an import cycle.

    The singleton lives in ``camera.legacy``, which imports these capture
    helpers at module load; import lazily inside the call instead.
    """
    from .legacy import cam

    return cam


def _is_readable_camera_frame(frame) -> bool:
    if frame is None or not hasattr(frame, "shape") or frame.size == 0:
        return False
    h, w = frame.shape[:2]
    if h <= 0 or w <= 0:
        return False
    return True


def detect_cameras(max_test: int = 10, skip_index: int = -1) -> list:
    """扫描可用摄像头（DirectShow 后端 + 实际读帧验证）
    skip_index: 跳过正在使用的摄像头，避免抢占设备导致采集线程中断
    """
    available = []
    for i in range(max_test):
        if i == skip_index:
            available.append(i)  # 正在用的摄像头直接视为可用
            continue
        try:
            cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
            if cap.isOpened():
                available.append(i)
                cap.release()
                time.sleep(0.3)
            else:
                cap.release()
        except Exception:
            pass
    return available


def cleanup_monitor_screenshots() -> None:
    """Keep every monitoring capture in one bounded screenshots pool."""
    max_keep = int(_monitor_cam().cfg.get("max_screenshots", 200) or 0)
    if max_keep <= 0:
        return
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(
        (
            path for pattern in ("cam_*.jpg", "monitor_*.jpg", "phone_camera_*.jpg")
            for path in SCREENSHOTS_DIR.glob(pattern)
        ),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
    )
    for path in files[:-max_keep]:
        path.unlink(missing_ok=True)


def save_monitor_screenshot(payload: bytes, filename: str) -> Path:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    target = SCREENSHOTS_DIR / filename
    temp = target.with_suffix(".tmp")
    temp.write_bytes(bytes(payload))
    temp.replace(target)
    cleanup_monitor_screenshots()
    return target


def save_monitor_camera_snapshot(
    camera_jpeg: bytes | None,
    prefix: str,
    *,
    upload_dir: Path | None = None,
) -> dict | None:
    payload = bytes(camera_jpeg or b"")
    if not payload:
        return None
    safe_prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", str(prefix or "capture"))[:40]
    filename = f"monitor_camera_{safe_prefix}_{time.time_ns()}.jpg"
    if upload_dir is None:
        save_monitor_screenshot(payload, filename)
    else:
        target_dir = Path(upload_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / filename
        temp = target.with_suffix(".tmp")
        temp.write_bytes(payload)
        temp.replace(target)
    return {
        "type": "monitor_camera_snapshot",
        "url": f"/screenshots/{filename}",
    }
