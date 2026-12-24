"""
摄像头采集边界：设备探测、帧可读性判断与截图保存 / 清理。

``cv2`` / ``numpy`` 是可选摄像头依赖组的成员；它们只在真正采集画面的函数
内部 import，因此本模块在核心安装下仍可安全加载。
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from config import SCREENSHOTS_DIR, save_cam_config
from ws import manager

from .types import resolve_monitor_cam as _monitor_cam

if TYPE_CHECKING:
    import numpy as np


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
    import cv2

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


class CaptureMixin:
    def open_camera(self, index: int = None):
        import cv2

        if not self._cam_op_lock.acquire(blocking=False):
            print("[Camera] 操作进行中，忽略重复请求")
            return False
        try:
            if index is not None:
                self.cfg["camera_index"] = index
                save_cam_config(self.cfg)
            self._close_camera_internal()

            idx = self.cfg["camera_index"]
            self._cancel_verify = False
            self.cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
            if not self._verify_camera(max_wait=10):
                if self.cap:
                    try: self.cap.release()
                    except Exception: pass
                    self.cap = None
                print(f"[Camera] 摄像头 index={idx} 打开失败")
                return False

            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            self.running = True
            self._thread = threading.Thread(target=self._capture_loop, daemon=True)
            self._thread.start()
            print(f"[Camera] 摄像头已启动 index={idx}")
            return True
        finally:
            self._cam_op_lock.release()


    def _verify_camera(self, max_wait: int = 4) -> bool:
        """验证摄像头：最多等 max_wait 秒，读到非垃圾帧才算成功，可被 _cancel_verify 中断"""
        if not self.cap or not self.cap.isOpened():
            return False
        deadline = time.time() + max_wait
        while time.time() < deadline:
            if self._cancel_verify:
                print("[Camera] 验证被取消")
                return False
            ret, frame = False, None
            try:
                ret, frame = self.cap.read()
            except Exception:
                ret = False
            if ret and frame is not None:
                avg = frame.mean()
                if _is_readable_camera_frame(frame):
                    print(f"[Camera] 验证通过 (avg_pixel={avg:.1f})")
                    with self._lock:
                        self._latest_frame = frame
                    return True
            time.sleep(0.15)
        print(f"[Camera] 验证失败：{max_wait}s 内未获取到有效帧")
        return False


    def close_camera(self):
        if not self._cam_op_lock.acquire(blocking=False):
            print("[Camera] 操作进行中，忽略重复请求")
            return
        try:
            self._close_camera_internal()
        finally:
            self._cam_op_lock.release()


    def release_preview_camera(self, wait_timeout: float = 15.0) -> bool:
        """Release a camera opened only for the camera page preview.

        Patrol monitoring owns the camera, and the phone source is armed on
        the device, so neither is released when the page goes away.
        """
        if self.monitoring:
            return False
        source = self.cfg.get("active_source", "local")
        if source == "phone":
            return False
        if source == "esp32":
            if not self._esp32_running:
                return False
            self.close_esp32()
            return True
        # Wait for an in-flight open (verification can take several seconds)
        # so closing the page right after clicking "开启摄像头" still releases it.
        if not self._cam_op_lock.acquire(timeout=wait_timeout):
            return False
        try:
            if self.monitoring:
                return False
            if not self.running and not self.cap:
                return False
            self._close_camera_internal()
            return True
        finally:
            self._cam_op_lock.release()


    def _close_camera_internal(self):
        """内部关闭方法（调用者需持有 _cam_op_lock）"""
        self._cancel_verify = True  # 中断正在进行的验证
        self.running = False
        # 等待采集线程退出（它内部会检查 self.running）
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)
            if self._thread.is_alive():
                print("[Camera] 警告: 采集线程未在 10s 内退出")
        self._thread = None
        if self.cap:
            try:
                self.cap.release()
            except Exception as e:
                print(f"[Camera] 释放摄像头异常: {e}")
            self.cap = None
        with self._lock:
            self._latest_frame = None


    def open_esp32(self) -> bool:
        """启动 ESP32-CAM 抓帧（直连 + App 桥接自动切换）"""
        url = self.cfg.get("esp32_cam_url", "").strip()
        if not url:
            print("[ESP32-CAM] URL 未配置")
            return False
        self._stop_current_source()

        # 快速探测直连
        snapshot_url = url.rstrip("/") + "/capture"
        direct_ok = self._try_direct_fetch(snapshot_url) is not None
        if direct_ok:
            print(f"[ESP32-CAM] 直连成功: {url}")
        else:
            print("[ESP32-CAM] 直连失败，将依赖 App 桥接")

        self._esp32_running = True
        self._esp32_bridge_active = not direct_ok
        self.running = True
        self._esp32_thread = threading.Thread(target=self._esp32_capture_loop, daemon=True)
        self._esp32_thread.start()

        # 直连失败时，通知 App 启动桥接
        if not direct_ok and self._loop:
            asyncio.run_coroutine_threadsafe(
                manager.broadcast({"type": "esp32_bridge", "data": {"active": True, "url": snapshot_url}}),
                self._loop
            )
        print(f"[ESP32-CAM] 已启动, URL={url}, bridge={self._esp32_bridge_active}")
        return True


    def close_esp32(self):
        """停止 ESP32-CAM 抓帧线程"""
        self._esp32_running = False
        self.running = False
        self.monitoring = False
        # 通知 App 停止桥接
        if self._esp32_bridge_active and self._loop:
            asyncio.run_coroutine_threadsafe(
                manager.broadcast({"type": "esp32_bridge", "data": {"active": False}}),
                self._loop
            )
        self._esp32_bridge_active = False
        if self._esp32_thread and self._esp32_thread.is_alive():
            self._esp32_thread.join(timeout=5)
        self._esp32_thread = None
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=3)
        self._monitor_thread = None
        with self._lock:
            self._latest_frame = None
        self._frame_ts = 0
        print("[ESP32-CAM] 已关闭")


    def _try_direct_fetch(self, url: str):
        """尝试直连 ESP32 拉取一帧，成功返回 frame，失败返回 None"""
        import cv2
        import numpy as np

        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                jpg_data = resp.read()
            if len(jpg_data) < 100:
                return None
            arr = np.frombuffer(jpg_data, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            return frame if frame is not None and frame.size > 0 else None
        except Exception:
            return None


    def receive_esp32_frame(self, jpg_bytes: bytes) -> bool:
        """接收 App 桥接推来的 JPEG 帧"""
        import cv2
        import numpy as np

        try:
            arr = np.frombuffer(jpg_bytes, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if frame is not None and frame.size > 0:
                with self._lock:
                    self._latest_frame = frame
                self._frame_ts = time.time()
                return True
        except Exception as e:
            print(f"[ESP32-CAM] 接收桥接帧失败: {e}")
        return False


    def _esp32_capture_loop(self):
        """ESP32 抓帧循环：优先直连，失败时通过 App 桥接"""
        url = self.cfg.get("esp32_cam_url", "").rstrip("/") + "/capture"
        fail_count = 0
        bridge_notified = self._esp32_bridge_active
        while self._esp32_running:
            # 尝试直连
            frame = self._try_direct_fetch(url)
            if frame is not None:
                with self._lock:
                    self._latest_frame = frame
                self._frame_ts = time.time()
                fail_count = 0
                # 直连恢复时关闭桥接
                if bridge_notified:
                    bridge_notified = False
                    self._esp32_bridge_active = False
                    if self._loop:
                        asyncio.run_coroutine_threadsafe(
                            manager.broadcast({"type": "esp32_bridge", "data": {"active": False}}),
                            self._loop
                        )
                    print("[ESP32-CAM] 直连恢复，关闭桥接")
                time.sleep(0.5)
                continue

            # 直连失败
            fail_count += 1
            if fail_count >= 3 and not bridge_notified and self._loop:
                # 连续失败 3 次，激活 App 桥接
                bridge_notified = True
                self._esp32_bridge_active = True
                asyncio.run_coroutine_threadsafe(
                    manager.broadcast({"type": "esp32_bridge", "data": {"active": True, "url": url}}),
                    self._loop
                )
                print(f"[ESP32-CAM] 直连失败 {fail_count} 次，激活 App 桥接")
            elif fail_count % 20 == 0:
                print(f"[ESP32-CAM] 连续 {fail_count} 次拉取失败")

            # 桥接模式下不频繁重试直连（App 会推帧过来）
            if bridge_notified:
                time.sleep(5)
            else:
                time.sleep(min(5, 0.5 + fail_count * 0.3))
        # 退出时关闭桥接
        if bridge_notified and self._loop:
            asyncio.run_coroutine_threadsafe(
                manager.broadcast({"type": "esp32_bridge", "data": {"active": False}}),
                self._loop
            )
        print("[ESP32-CAM] 抓帧线程退出")


    def _stop_current_source(self):
        """关闭当前正在运行的画面源（本地或 ESP32），不改 cfg"""
        if self._esp32_running:
            self._esp32_running = False
            self.running = False
            if self._esp32_thread and self._esp32_thread.is_alive():
                self._esp32_thread.join(timeout=5)
            self._esp32_thread = None
        if self.cap or (self._thread and self._thread.is_alive()):
            # 需要持有锁来关闭本地摄像头
            if self._cam_op_lock.acquire(blocking=False):
                try:
                    self._close_camera_internal()
                finally:
                    self._cam_op_lock.release()
            else:
                self._cancel_verify = True
                self.running = False
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=3)
        self._monitor_thread = None
        with self._lock:
            self._latest_frame = None


    def switch_source(self, source: str, esp32_url: str = None) -> bool:
        """切换画面源: 'local' 或 'esp32'"""
        was_monitoring = self.monitoring
        self._stop_current_source()
        self.monitoring = False

        if esp32_url is not None:
            self.cfg["esp32_cam_url"] = esp32_url
        self.cfg["active_source"] = source
        save_cam_config(self.cfg)

        if source == "esp32":
            ok = self.open_esp32()
        elif source == "phone":
            # Phone capture is event-driven. Source selection does not arm it.
            self.running = False
            ok = True
        else:
            ok = self.open_camera(self.cfg["camera_index"])

        if ok and was_monitoring:
            self.start_monitoring()
        return ok


    def _capture_screen(self, *, force: bool = False) -> np.ndarray | None:
        """截取主屏幕画面，缩放到与摄像头同宽，返回 BGR numpy 数组。"""
        import cv2
        import numpy as np

        try:
            if not self.cfg.get("include_pc_screen", False):
                return None
            if not force and not self._should_capture_pc_screen():
                return None
            from PIL import ImageGrab
            img = ImageGrab.grab()  # 仅主屏幕
            screen_np = np.array(img)
            # PIL 返回 RGB，转 BGR 供 OpenCV 使用
            screen_bgr = cv2.cvtColor(screen_np, cv2.COLOR_RGB2BGR)
            return screen_bgr
        except Exception as e:
            print(f"[Camera] 屏幕截图失败: {e}")
            return None

    @staticmethod
    def _add_layer_label(frame: np.ndarray, text: str) -> np.ndarray:
        """给拼接图层加英文标签，帮助视觉模型区分摄像头事实和设备上下文。"""
        import cv2

        if frame is None:
            return frame
        out = frame.copy()
        h, w = out.shape[:2]
        if h <= 0 or w <= 0:
            return out
        label_w = min(w, max(220, len(text) * 10 + 18))
        label_h = min(h, 30)
        overlay = out.copy()
        cv2.rectangle(overlay, (0, 0), (label_w, label_h), (0, 0, 0), -1)
        cv2.addWeighted(overlay, 0.55, out, 0.45, 0, out)
        cv2.putText(
            out,
            text,
            (8, min(22, label_h - 7)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (245, 245, 245),
            1,
            cv2.LINE_AA,
        )
        return out


    def _combine_with_screen(
        self,
        cam_frame: np.ndarray,
        *,
        force_pc_screen: bool = False,
        phone_screen_after: float | None = None,
    ) -> np.ndarray:
        """将摄像头画面（上）和主屏幕截图（下）上下拼接"""
        import cv2
        import numpy as np

        if not self.cfg.get("include_pc_screen", False):
            return self._combine_phone_screen_beside_camera(
                cam_frame,
                phone_screen_after=phone_screen_after,
            )

        cam_layer = self._add_layer_label(cam_frame, "CAMERA VIEW - body/location source")
        screen = self._capture_screen(force=force_pc_screen)
        if screen is None:
            return self._combine_phone_screen_beside_camera(
                cam_frame,
                phone_screen_after=phone_screen_after,
            )
        cam_h, cam_w = cam_layer.shape[:2]
        # 将屏幕截图缩放到与摄像头同宽
        scr_h, scr_w = screen.shape[:2]
        new_scr_h = int(cam_w / scr_w * scr_h)
        screen_resized = cv2.resize(screen, (cam_w, new_scr_h), interpolation=cv2.INTER_AREA)
        screen_resized = self._overlay_phone_screen(
            screen_resized,
            phone_screen_after=phone_screen_after,
        )
        screen_resized = self._add_layer_label(screen_resized, "DEVICE CONTEXT - phone/PC only")
        # 上下拼接
        combined = np.vstack([cam_layer, screen_resized])
        return combined


    def _combine_phone_screen_beside_camera(
        self,
        cam_frame: np.ndarray,
        *,
        phone_screen_after: float | None = None,
    ) -> np.ndarray:
        """Place a fresh phone screen to the left of the camera without cropping."""
        import cv2
        import numpy as np

        cam_layer = self._add_layer_label(
            cam_frame,
            "CAMERA VIEW - body/location source",
        )
        try:
            from phone_screen import get_recent_phone_screen_path

            phone_path = get_recent_phone_screen_path(
                max_age_seconds=150,
                received_after=phone_screen_after,
            )
            if not phone_path:
                return cam_layer
            phone = cv2.imread(str(phone_path))
            if phone is None:
                return cam_layer

            cam_h = cam_layer.shape[0]
            ph_h, ph_w = phone.shape[:2]
            if cam_h <= 0 or ph_h <= 0 or ph_w <= 0:
                return cam_layer
            phone_w = max(1, round(cam_h * ph_w / ph_h))
            phone_layer = cv2.resize(
                phone,
                (phone_w, cam_h),
                interpolation=cv2.INTER_AREA,
            )
            phone_layer = self._add_layer_label(
                phone_layer,
                "PHONE SCREEN - device context only",
            )
            return np.hstack([phone_layer, cam_layer])
        except Exception as e:
            print(f"[Camera] 手机屏幕横向拼接失败: {e}")
            return cam_layer


    def _should_capture_pc_screen(self) -> bool:
        """根据 Windows 显示器电源状态/空闲时间判断是否截取 PC 屏幕。"""
        try:
            from activity import pc_display_tracker
            if pc_display_tracker.should_capture_screen():
                return True
            status = pc_display_tracker.get_status()
            idle = status.get("idle_seconds")
            idle_text = f"{idle:.0f}s" if isinstance(idle, (int, float)) else "unknown"
            print(
                "[Camera] PC 屏幕截图跳过: "
                f"display={status.get('state')} "
                f"physical={status.get('physical_state')} "
                f"idle={idle_text}"
            )
            return False
        except Exception as e:
            print(f"[Camera] PC 显示状态检查失败，继续截图: {e}")
            return True


    def _overlay_phone_screen(
        self,
        screen_frame: np.ndarray,
        *,
        phone_screen_after: float | None = None,
    ) -> np.ndarray:
        """把最近的手机屏幕截图缩到与电脑屏幕层同高，贴在左侧窄条。"""
        import cv2

        try:
            from phone_screen import get_recent_phone_screen_path
            phone_path = get_recent_phone_screen_path(
                max_age_seconds=150,
                received_after=phone_screen_after,
            )
            if not phone_path:
                return screen_frame
            phone = cv2.imread(str(phone_path))
            if phone is None:
                return screen_frame

            scr_h, scr_w = screen_frame.shape[:2]
            ph_h, ph_w = phone.shape[:2]
            if ph_h <= 0 or ph_w <= 0:
                return screen_frame

            new_w = max(1, int(scr_h / ph_h * ph_w))
            max_w = max(1, int(scr_w * 0.38))
            if new_w > max_w:
                new_w = max_w
            phone_resized = cv2.resize(phone, (new_w, scr_h), interpolation=cv2.INTER_AREA)

            combined = screen_frame.copy()
            combined[:, :new_w] = phone_resized
            return combined
        except Exception as e:
            print(f"[Camera] 手机屏幕拼接失败: {e}")
            return screen_frame


    def _build_phone_only_layer(
        self,
        cam_w: int,
        *,
        phone_screen_after: float | None = None,
    ) -> np.ndarray | None:
        """PC 屏幕跳过时，仍保留手机截图所在的下方窄层。"""
        import cv2
        import numpy as np

        try:
            from phone_screen import get_recent_phone_screen_path
            phone_path = get_recent_phone_screen_path(
                max_age_seconds=150,
                received_after=phone_screen_after,
            )
            if not phone_path:
                return None
            phone = cv2.imread(str(phone_path))
            if phone is None:
                return None

            ph_h, ph_w = phone.shape[:2]
            if ph_h <= 0 or ph_w <= 0:
                return None

            layer_h = max(120, int(cam_w * 9 / 16))
            layer = np.zeros((layer_h, cam_w, 3), dtype=np.uint8)
            layer[:] = (18, 18, 18)

            new_w = max(1, int(layer_h / ph_h * ph_w))
            max_w = max(1, int(cam_w * 0.38))
            if new_w > max_w:
                new_w = max_w
            phone_resized = cv2.resize(phone, (new_w, layer_h), interpolation=cv2.INTER_AREA)
            layer[:, :new_w] = phone_resized
            cv2.putText(
                layer,
                "DEVICE CONTEXT - phone/PC only",
                (new_w + 24, min(layer_h - 24, 54)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.9,
                (180, 180, 180),
                2,
                cv2.LINE_AA,
            )
            cv2.putText(
                layer,
                "PC display off / idle",
                (new_w + 24, min(layer_h - 24, 92)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.65,
                (150, 150, 150),
                2,
                cv2.LINE_AA,
            )
            return layer
        except Exception as e:
            print(f"[Camera] 手机单独图层构建失败: {e}")
            return None


    def get_capture_jpegs(
        self,
        *,
        force_pc_screen: bool = False,
        phone_screen_after: float | None = None,
    ) -> tuple[bytes | None, bytes | None]:
        import cv2

        with self._lock:
            if self._latest_frame is None:
                return None, None
            frame = self._apply_crop(self._latest_frame).copy()
        pure_ok, pure_buf = cv2.imencode(".jpg", frame)
        if not pure_ok:
            return None, None
        combined = self._combine_with_screen(
            frame,
            force_pc_screen=force_pc_screen,
            phone_screen_after=phone_screen_after,
        )
        combined_ok, combined_buf = cv2.imencode(".jpg", combined)
        if not combined_ok:
            return None, None
        return combined_buf.tobytes(), pure_buf.tobytes()


    def get_frame_jpeg(
        self,
        *,
        force_pc_screen: bool = False,
        phone_screen_after: float | None = None,
    ) -> bytes | None:
        import cv2

        with self._lock:
            if self._latest_frame is None:
                return None
            frame = self._apply_crop(self._latest_frame).copy()
        combined = self._combine_with_screen(
            frame,
            force_pc_screen=force_pc_screen,
            phone_screen_after=phone_screen_after,
        )
        ok, encoded = cv2.imencode(".jpg", combined)
        return encoded.tobytes() if ok else None


    def get_screen_only_jpeg(
        self,
        *,
        force_pc_screen: bool = False,
        phone_screen_after: float | None = None,
    ) -> bytes | None:
        """摄像头未开启时，仅截取 PC 屏幕 + 手机截屏，返回 JPEG bytes。"""
        import cv2

        screen = None
        if self.cfg.get("include_pc_screen", False):
            screen = self._capture_screen(force=force_pc_screen)
        if screen is not None:
            screen = self._overlay_phone_screen(
                screen,
                phone_screen_after=phone_screen_after,
            )
            _, buf = cv2.imencode(".jpg", screen)
            return buf.tobytes()
        # PC 屏幕不可用时尝试仅手机截屏
        try:
            from phone_screen import get_recent_phone_screen_path
            phone_path = get_recent_phone_screen_path(
                max_age_seconds=150,
                received_after=phone_screen_after,
            )
            if phone_path:
                phone = cv2.imread(str(phone_path))
                if phone is not None:
                    phone = self._add_layer_label(
                        phone,
                        "PHONE SCREEN - device context only",
                    )
                    _, buf = cv2.imencode(".jpg", phone)
                    return buf.tobytes()
        except Exception:
            pass
        return None


    def save_screenshot(self, *, phone_screen_after: float | None = None) -> str | None:
        import cv2

        frame = None
        with self._lock:
            if self._latest_frame is not None:
                frame = self._apply_crop(self._latest_frame).copy()
        if frame is not None:
            combined = self._combine_with_screen(
                frame,
                phone_screen_after=phone_screen_after,
            )
        else:
            # 摄像头未开启，尝试仅截屏
            screen = None
            if self.cfg.get("include_pc_screen", False):
                screen = self._capture_screen()
            if screen is not None:
                combined = self._overlay_phone_screen(
                    screen,
                    phone_screen_after=phone_screen_after,
                )
            else:
                try:
                    from phone_screen import get_recent_phone_screen_path
                    phone_path = get_recent_phone_screen_path(
                        max_age_seconds=150,
                        received_after=phone_screen_after,
                    )
                    if phone_path:
                        phone = cv2.imread(str(phone_path))
                        if phone is not None:
                            combined = self._add_layer_label(
                                phone,
                                "PHONE SCREEN - device context only",
                            )
                        else:
                            return None
                    else:
                        return None
                except Exception:
                    return None
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        filename = f"cam_{ts}.jpg"
        filepath = SCREENSHOTS_DIR / filename
        cv2.imwrite(str(filepath), combined)
        self._cleanup()
        return filename


    def _cleanup(self):
        cleanup_monitor_screenshots()

