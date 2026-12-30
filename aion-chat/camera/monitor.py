"""
摄像头监控循环：采集线程、自动间隔、安静时段与启停生命周期。

``MonitorLoopMixin`` 承载监控循环本身；``CameraMonitor`` 组合采集、哨兵与
唤醒 mixin，包根仍导出同一个 ``cam`` 单例。
"""

import asyncio
import random
import threading
import time

from config import load_cam_config, save_cam_config
from ws import manager

from .availability import camera_unavailable_reason
from .capture import CaptureMixin, _is_readable_camera_frame, save_monitor_screenshot
from .sentinel import SentinelMixin
from .wake import WakeMixin


class MonitorLoopMixin:
    def _capture_loop(self):
        """采集循环：读帧失败或绿屏超时后触发重连（只重连用户配置的摄像头）"""
        import cv2

        fail_count = 0
        max_fails = 100  # ~10 秒
        reconnect_attempts = 0
        while self.running:
            if not self.cap or not self.cap.isOpened():
                idx = self.cfg["camera_index"]
                reconnect_attempts += 1
                wait_time = min(30, 2 * reconnect_attempts)
                print(f"[Camera] 设备断开，{wait_time}s 后尝试重连 index={idx}（第{reconnect_attempts}次）...")
                if self.cap:
                    try: self.cap.release()
                    except Exception: pass
                    self.cap = None
                for _ in range(wait_time * 2):
                    if not self.running:
                        return
                    time.sleep(0.5)
                if not self.running:
                    return
                self.cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
                self._cancel_verify = False
                if self._verify_camera(max_wait=10):
                    self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
                    self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
                    fail_count = 0
                    reconnect_attempts = 0
                    print(f"[Camera] 重连成功 index={idx}")
                else:
                    if self.cap:
                        try: self.cap.release()
                        except Exception: pass
                        self.cap = None
                    print(f"[Camera] 重连失败 index={idx}")
                continue
            ret, frame = False, None
            try:
                ret, frame = self.cap.read()
            except Exception:
                ret = False
            # Darkness is a valid camera state; only require that a frame exists.
            valid = False
            if ret and frame is not None:
                valid = _is_readable_camera_frame(frame)
            if valid:
                fail_count = 0
                with self._lock:
                    self._latest_frame = frame
            else:
                fail_count += 1
                if fail_count % 100 == 0:
                    print(f"[Camera] 已连续 {fail_count} 帧无效，持续尝试...")
                if fail_count >= max_fails:
                    print(f"[Camera] 连续 {max_fails} 帧无效，触发重连")
                    if self.cap:
                        try: self.cap.release()
                        except Exception: pass
                        self.cap = None
                    fail_count = 0
                time.sleep(0.1)
                continue
            # 监控活跃时 ~30fps，空闲时 ~10fps 减少 CPU
            time.sleep(0.033 if self.monitoring else 0.1)

    def _random_interval_seconds(self) -> int:
        """根据配置的分钟区间随机生成一个间隔（秒）"""
        lo = max(1, self.cfg.get("auto_interval_min", 10))
        hi = max(lo, self.cfg.get("auto_interval_max", 20))
        return random.randint(lo, hi) * 60

    def start_monitoring(self):
        if self.monitoring:
            return
        reason = camera_unavailable_reason()
        if reason:
            print(f"[Monitor] {reason}，监控循环未启动")
            return
        self.monitoring = True
        self.cfg["monitor_enabled"] = True
        save_cam_config(self.cfg)
        self._next_capture_at = time.time() + self._random_interval_seconds()
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor_thread.start()

    def reset_patrol_timer(self):
        """用户发送新消息时重置巡逻计时器，避免聊天中触发哨兵"""
        if self.monitoring:
            self._next_capture_at = time.time() + self._random_interval_seconds()

    def stop_monitoring(self):
        self.monitoring = False
        self._next_capture_at = 0
        self.cfg["monitor_enabled"] = False
        save_cam_config(self.cfg)

    @staticmethod
    def _is_time_in_window(
        start_str: str,
        end_str: str,
        now_struct: time.struct_time | None = None,
    ) -> bool:
        try:
            sh, sm = map(int, str(start_str).split(":"))
            eh, em = map(int, str(end_str).split(":"))
        except (ValueError, AttributeError):
            return False
        if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
            return False
        now = now_struct if now_struct is not None else time.localtime()
        cur = now.tm_hour * 60 + now.tm_min
        start = sh * 60 + sm
        end = eh * 60 + em
        if start <= end:
            return start <= cur < end
        return cur >= start or cur < end  # 跨午夜，例如 23:00 ~ 08:00

    def _is_quiet_hours(self) -> bool:
        """检查当前是否处于静默时段"""
        if not self.cfg.get("quiet_hours_enabled", False):
            return False
        return self._is_time_in_window(
            self.cfg.get("quiet_hours_start", "00:00"),
            self.cfg.get("quiet_hours_end", "09:00"),
        )

    def is_alert_sound_muted(self, now_struct: time.struct_time | None = None) -> bool:
        """当前是否处于提示音静音时段（功能照常运行，仅静音提示音）"""
        if not self.cfg.get("alert_sound_quiet_enabled", False):
            return False
        return self._is_time_in_window(
            self.cfg.get("alert_sound_quiet_start", "23:00"),
            self.cfg.get("alert_sound_quiet_end", "08:00"),
            now_struct=now_struct,
        )

    def _monitor_loop(self):
        from .sentinel import build_monitor_alert_data
        from .wake import acquire_monitor_image_sync

        print("[Monitor] 监控线程已启动")
        while self.monitoring:
            now = time.time()
            if now < self._next_capture_at:
                time.sleep(0.5)
                continue
            self._next_capture_at = time.time() + self._random_interval_seconds()
            if self._is_quiet_hours():
                print("[Monitor] 当前处于静默时段，跳过截图")
                continue
            phone_screen_requested_at = time.time()
            if self._loop:
                broadcast_future = asyncio.run_coroutine_threadsafe(
                    manager.broadcast({
                        "type": "monitor_alert",
                        "data": build_monitor_alert_data("哨兵即将查看监控"),
                    }),
                    self._loop
                )
                try:
                    broadcast_future.result(timeout=5)
                except Exception as error:
                    print(f"[Monitor] 手机截图请求广播失败: {error}")

            filename = None
            image_result = None
            camera_jpeg = None
            if self.cfg.get("active_source", "local") == "phone":
                image_result = acquire_monitor_image_sync(
                    "sentinel_patrol",
                    should_continue=lambda: self.monitoring,
                )
                camera_jpeg = image_result.camera_jpeg
                if image_result.jpeg:
                    ts = time.strftime("%Y%m%d_%H%M%S")
                    filename = f"monitor_{ts}_{time.time_ns()}.jpg"
                    save_monitor_screenshot(image_result.jpeg, filename)
            else:
                # 本地/ESP32 继续等待本轮新鲜的手机屏幕截图后再合成。
                if self._loop:
                    from phone_screen import wait_for_phone_screen_after_sync
                    wait_for_phone_screen_after_sync(
                        phone_screen_requested_at,
                        should_continue=lambda: self.monitoring,
                    )
                if not self.monitoring:
                    break
                composite_jpeg, camera_jpeg = self.get_capture_jpegs(
                    phone_screen_after=phone_screen_requested_at,
                )
                if composite_jpeg:
                    ts = time.strftime("%Y%m%d_%H%M%S")
                    filename = f"cam_{ts}.jpg"
                    save_monitor_screenshot(composite_jpeg, filename)
                else:
                    filename = self.save_screenshot(
                        phone_screen_after=phone_screen_requested_at,
                    )
            if filename and self._loop:
                print(f"[Monitor] 截图已保存: {filename}, 开始 Sentinel 分析")
                asyncio.run_coroutine_threadsafe(
                    self._analyze_and_log(filename, camera_jpeg), self._loop
                )
            elif not filename:
                print("[Monitor] 截图失败: 无可用画面")
                if (
                    self._loop
                    and self.cfg.get("active_source", "local") == "phone"
                    and image_result is not None
                ):
                    asyncio.run_coroutine_threadsafe(
                        self._handle_monitor_no_image(image_result),
                        self._loop,
                    )
        print(f"[Monitor] 监控线程退出 (monitoring={self.monitoring})")


class CameraMonitor(MonitorLoopMixin, CaptureMixin, SentinelMixin, WakeMixin):
    def __init__(self):
        self.cfg = load_cam_config()
        self.cap = None
        self.running = False
        self.monitoring = False
        self._thread = None
        self._monitor_thread = None
        self._latest_frame = None
        self._lock = threading.Lock()
        self._cam_op_lock = threading.Lock()   # 防止 open/close 并发
        self._cancel_verify = False            # 允许取消验证
        self._loop = None
        self._next_capture_at = 0
        # 画面裁剪状态：zoom=放大倍数, cx/cy=裁剪中心(0~1)
        self.crop_zoom = 1.0
        self.crop_cx = 0.5
        self.crop_cy = 0.5
        # ESP32-CAM 状态
        self._esp32_thread = None
        self._esp32_running = False
        self._esp32_bridge_active = False  # App 桥接模式
        self._frame_ts = 0                 # 最新帧的时间戳

    def set_event_loop(self, loop):
        self._loop = loop

    def set_crop(self, zoom: float, cx: float, cy: float):
        self.crop_zoom = max(1.0, min(10.0, zoom))
        self.crop_cx = max(0.0, min(1.0, cx))
        self.crop_cy = max(0.0, min(1.0, cy))

    def get_crop(self) -> dict:
        return {"zoom": self.crop_zoom, "cx": self.crop_cx, "cy": self.crop_cy}

    def _apply_crop(self, frame):
        """根据 zoom/cx/cy 裁剪帧，zoom=1 时返回原图"""
        if self.crop_zoom <= 1.0:
            return frame
        h, w = frame.shape[:2]
        crop_w = int(w / self.crop_zoom)
        crop_h = int(h / self.crop_zoom)
        # 根据 cx/cy 计算裁剪区域中心，并 clamp 到合法范围
        center_x = int(self.crop_cx * w)
        center_y = int(self.crop_cy * h)
        x1 = max(0, min(center_x - crop_w // 2, w - crop_w))
        y1 = max(0, min(center_y - crop_h // 2, h - crop_h))
        return frame[y1:y1 + crop_h, x1:x1 + crop_w]


cam = CameraMonitor()
