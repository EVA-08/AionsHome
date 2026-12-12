"""Run-log persistence for Xiaohongshu.

Moved verbatim from ``xhs_lite`` in P4-T07 so roam / publish / mentions no
longer depend on the compatibility module for logging.
"""

import json
import tempfile
from pathlib import Path

from config import DATA_DIR


LOG_PATH = DATA_DIR / "xhs_lite_runs.jsonl"


def _safe_log_payload(payload: dict) -> dict:
    blocked = {"cookie", "target_xsec_token"}
    return {k: v for k, v in payload.items() if k not in blocked}


def append_log(entry: dict, *, max_entries: int = 300) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    safe = _safe_log_payload(entry)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(safe, ensure_ascii=False) + "\n")
    limit = max(1, int(max_entries or 300))
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").splitlines()
        if len(lines) > limit:
            trimmed = "\n".join(lines[-limit:]) + "\n"
            with tempfile.NamedTemporaryFile(dir=LOG_PATH.parent, suffix=".tmp", delete=False) as tmp:
                pending_file = Path(tmp.name)
                tmp.write(trimmed.encode("utf-8"))
            try:
                pending_file.replace(LOG_PATH)
            finally:
                pending_file.unlink(missing_ok=True)
    except Exception:
        pass


def read_logs(limit: int = 50) -> list[dict]:
    if not LOG_PATH.exists():
        return []
    lines = LOG_PATH.read_text(encoding="utf-8").splitlines()[-max(1, min(300, limit)):]
    result = []
    for line in lines:
        try:
            result.append(json.loads(line))
        except Exception:
            continue
    return list(reversed(result))
