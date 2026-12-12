"""
摄像头监控循环：采集线程、自动间隔、安静时段与启停生命周期。

``MonitorLoopMixin`` 只承载监控循环本身；哨兵分析、Core/Connor 唤醒与
``[CAM_CHECK]`` 取图仍留在 ``legacy`` 的 ``CameraMonitor`` 中（#66）。
"""

import asyncio
import random
import threading
import time

import cv2

from config import save_cam_config
from ws import manager

from .capture import (
    _is_readable_camera_frame,
    save_monitor_screenshot,
)


class MonitorLoopMixin:
    def _capture_loop(self):
        """采集循环：读帧失败或绿屏超时后触发重连（只重连用户配置的摄像头）"""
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
                    except: pass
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
                        except: pass
                        self.cap = None
                    print(f"[Camera] 重连失败 index={idx}")
                continue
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
                        except: pass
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

    def _is_quiet_hours(self) -> bool:
        """检查当前是否处于静默时段"""
        if not self.cfg.get("quiet_hours_enabled", False):
            return False
        start_str = self.cfg.get("quiet_hours_start", "00:00")
        end_str = self.cfg.get("quiet_hours_end", "09:00")
        try:
            sh, sm = map(int, start_str.split(":"))
            eh, em = map(int, end_str.split(":"))
        except (ValueError, AttributeError):
            return False
        now = time.localtime()
        cur = now.tm_hour * 60 + now.tm_min
        start = sh * 60 + sm
        end = eh * 60 + em
        if start <= end:
            return start <= cur < end
        else:  # 跨午夜，例如 23:00 ~ 07:00
            return cur >= start or cur < end

    def _monitor_loop(self):
        from .legacy import acquire_monitor_image_sync, build_monitor_alert_data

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
