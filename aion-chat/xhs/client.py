"""Node worker subprocess client, serial lock and anti-risk pacing.

Moved verbatim from ``xhs_lite`` in P4-T06. The Node worker files
(``xhs_lite_worker.js`` / ``xhs_lite_worker_runner.mjs``) and their invocation
protocol are unchanged.
"""

import asyncio
import json
import os
import random
import time
import weakref
from typing import Any

from config import BASE_DIR

from .config import load_config, trip_circuit_breaker
from .types import XhsApiError


RUNNER_PATH = BASE_DIR / "xhs_lite_worker_runner.mjs"

_API_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
_LAST_XHS_REQUEST_AT: float = 0.0
_RISK_BREAKER_CODES = frozenset({"RISK_300012", "RISK_CAPTCHA_461", "LOGIN_EXPIRED"})


def _get_api_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _API_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _API_LOCKS[loop] = lock
    return lock


# ── Pure-JS API worker + serialized randomized anti-risk pacing ──

def _compute_read_delay(cfg: dict[str, Any]) -> float:
    lo = max(1.5, float(cfg.get("read_delay_min_seconds") or 2.5))
    hi = max(lo + 1.0, float(cfg.get("read_delay_max_seconds") or 6.5))
    delay = random.uniform(lo, hi)
    if random.random() < 0.15:
        delay += random.uniform(1.0, 2.5)
    return delay


def _compute_write_delay(cfg: dict[str, Any], text: str = "") -> float:
    base = max(8.0, float(cfg.get("write_delay_seconds") or 8.0))
    typing_extra = min(6.0, len(str(text or "")) * 0.03)
    return random.uniform(base, base * 1.8 + 4.0) + typing_extra


async def _pace_before_request(cfg: dict[str, Any], *, kind: str = "read", text: str = "") -> float:
    if kind == "write":
        wait_s = _compute_write_delay(cfg, text)
    else:
        target_gap = _compute_read_delay(cfg)
        if _LAST_XHS_REQUEST_AT > 0:
            elapsed = max(0.0, time.monotonic() - _LAST_XHS_REQUEST_AT)
            wait_s = max(0.0, target_gap - elapsed)
        else:
            wait_s = 0.0
        if _LAST_XHS_REQUEST_AT <= 0 or wait_s < 0.6:
            wait_s = max(wait_s, random.uniform(0.8, 2.2))
    if wait_s > 0:
        await asyncio.sleep(wait_s)
    return wait_s


def _worker_subprocess_env(no_proxy: bool) -> dict[str, str] | None:
    if not no_proxy:
        return None
    env = dict(os.environ)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    return env


def _classify_worker_failure(endpoint: str, data: Any) -> XhsApiError | None:
    if not isinstance(data, dict):
        return None
    if data.get("error"):
        msg = str(data["error"])
        lowered = msg.lower()
        if "461" in msg or any(tok in lowered for tok in ("安全验证", "请完成验证", "滑块", "验证码", "captcha")):
            return XhsApiError(f"触发小红书风控验证（461/验证码），已暂停自动巡游并进入冷却：{msg}", "RISK_CAPTCHA_461")
        if any(tok in msg for tok in ("300012", "当前网络存在风险", "安全限制", "访问频次异常", "操作过于频繁")):
            return XhsApiError(f"触发小红书安全限制（300012），已暂停自动巡游并进入冷却：{msg}", "RISK_300012")
        if any(tok in msg for tok in ("-100", "-101", "登录已过期", "尚未登录")):
            return XhsApiError("小红书登录已过期，请在基础配置中更新 Cookie 后重新测试登录", "LOGIN_EXPIRED")
        return XhsApiError(msg)

    if data.get("success") is False or data.get("logged_in") is False:
        failure = data.get("raw_error") or data.get("raw") or data
        if not isinstance(failure, dict):
            failure = data
        code = failure.get("code")
        http_status = failure.get("http_status")
        message = str(failure.get("msg") or failure.get("message") or data.get("msg") or "请求未成功")
        lowered = message.lower()

        if http_status == 461 or str(code) == "461" or any(
            tok in lowered for tok in ("安全验证", "请完成验证", "滑块", "验证码", "captcha")
        ):
            return XhsApiError(
                f"触发小红书风控验证（461/验证码），已暂停自动巡游并进入冷却：{message}",
                "RISK_CAPTCHA_461",
            )
        if str(code) == "300012" or http_status in (429, 471) or any(
            tok in message for tok in ("300012", "当前网络存在风险", "安全限制", "访问频次异常", "操作过于频繁")
        ):
            return XhsApiError(
                f"触发小红书安全限制（{code or http_status or '300012'}），已暂停自动巡游并进入冷却：{message}",
                "RISK_300012",
            )
        if str(code) in ("-100", "-101"):
            return XhsApiError("小红书登录已过期，请在基础配置中更新 Cookie 后重新测试登录", "LOGIN_EXPIRED")
        if data.get("logged_in") is False and failure.get("success") is not False:
            return XhsApiError("小红书尚未登录，请在基础配置中更新 Cookie 后重新测试登录", "LOGIN_EXPIRED")

        diagnostics = []
        if http_status:
            diagnostics.append(f"HTTP {http_status}")
        if code is not None:
            diagnostics.append(f"错误码 {code}")
        suffix = f"（{'，'.join(diagnostics)}）" if diagnostics else ""
        return XhsApiError(f"小红书 {endpoint} 失败{suffix}：{message}", str(code or ""))
    return None


async def _run_worker(
    endpoint: str,
    body: dict | None = None,
    *,
    cookie: str | None = None,
    timeout: int = 90,
    no_proxy: bool = True,
) -> dict:
    payload = {
        "endpoint": endpoint,
        "body": body or {},
        "cookie": cookie or "",
    }
    exec_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": str(BASE_DIR),
    }
    env = _worker_subprocess_env(no_proxy)
    if env is not None:
        exec_kwargs["env"] = env
    proc = await asyncio.create_subprocess_exec(
        "node",
        str(RUNNER_PATH),
        **exec_kwargs,
    )
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(raw), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise XhsApiError(f"小红书 worker 调用超时：{endpoint}")
    if stderr:
        err = stderr.decode("utf-8", errors="replace").strip()
        if err:
            print(f"[xhs_lite] worker stderr: {err[:500]}")
    text = stdout.decode("utf-8", errors="replace").strip()
    try:
        result = json.loads(text)
    except Exception:
        raise XhsApiError(f"小红书 worker 返回无法解析：{text[:300]}")
    data = result.get("data")
    if not result.get("ok"):
        if isinstance(data, dict) and data.get("error"):
            err = _classify_worker_failure(endpoint, data)
            raise err or XhsApiError(str(data["error"]))
        raise XhsApiError(f"小红书 worker HTTP {result.get('status')}")
    failure_err = _classify_worker_failure(endpoint, data)
    if failure_err is not None:
        raise failure_err
    return data if isinstance(data, dict) else {"raw": data}


async def _call_worker(
    endpoint: str,
    body: dict[str, Any] | None = None,
    *,
    cookie: str = "",
    cfg: dict[str, Any] | None = None,
    timeout: int = 90,
    kind: str = "read",
    text: str = "",
) -> dict[str, Any]:
    global _LAST_XHS_REQUEST_AT
    cfg = cfg or load_config()
    cookie_str = str(cookie or cfg.get("cookie") or "").strip()
    if not cookie_str:
        raise RuntimeError("未配置小红书 cookie，请在基础配置中粘贴后保存")
    no_proxy = bool(cfg.get("no_proxy", True))
    async with _get_api_lock():
        await _pace_before_request(cfg, kind=kind, text=text)
        try:
            return await _run_worker(endpoint, body, cookie=cookie_str, timeout=timeout, no_proxy=no_proxy)
        except XhsApiError as exc:
            if exc.error_code in _RISK_BREAKER_CODES:
                trip_circuit_breaker(exc.error_code, str(exc), cfg)
            raise
        finally:
            _LAST_XHS_REQUEST_AT = time.monotonic()
