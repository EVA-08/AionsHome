"""Raw model-response retention (three-day troubleshooting window).

Importing this module must not delete anything; cleanup runs from the explicit
startup hook (:func:`cleanup_model_raw_responses`) and before every save.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

from config import DATA_DIR, model_config

MODEL_RAW_RESPONSE_DIR = DATA_DIR / "model_raw_responses"
MODEL_RAW_RESPONSE_RETENTION_SECONDS = 3 * 24 * 60 * 60


def _cleanup_model_raw_responses(log_dir: Path = MODEL_RAW_RESPONSE_DIR, now: float | None = None) -> int:
    """删除超过三天的非流式模型原始响应日志。"""
    cutoff = float(now if now is not None else time.time()) - MODEL_RAW_RESPONSE_RETENTION_SECONDS
    if not log_dir.exists():
        return 0
    removed = 0
    for path in log_dir.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def cleanup_model_raw_responses(now: float | None = None) -> int:
    """Explicit startup hook: prune stale raw responses once per boot."""
    return _cleanup_model_raw_responses(MODEL_RAW_RESPONSE_DIR, now)


def _save_model_raw_response(
    *,
    messages: list,
    model_key: str,
    trace_label: str,
    raw_response: str,
    filtered_response: str,
    error: str = "",
    started_at: float,
    finished_at: float,
    usage: dict | None = None,
    log_dir: Path = MODEL_RAW_RESPONSE_DIR,
) -> Path | None:
    """保存模型调用的原始返回和请求上下文，供近三天故障追踪。"""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_model_raw_responses(log_dir, finished_at)
        safe_label = re.sub(r"[^0-9A-Za-z_.-]+", "_", trace_label or "simple_ai_call").strip("_")[:60]
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(started_at))
        path = log_dir / f"{stamp}_{safe_label or 'simple_ai_call'}_{uuid.uuid4().hex[:8]}.json"
        payload = {
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": round(max(0.0, finished_at - started_at), 3),
            "trace_label": trace_label or "simple_ai_call",
            "model_key": model_key,
            "provider": (model_config(model_key) or {}).get("provider", "unknown"),
            "request_messages": messages,
            "raw_response": raw_response,
            "filtered_response": filtered_response,
            "error": error,
            "usage": usage or {},
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return path
    except Exception as exc:
        print(f"[model_raw_response] 保存失败: {exc}")
        return None
