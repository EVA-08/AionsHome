"""Comment and write paths for Xiaohongshu.

Moved verbatim from ``xhs_lite`` in P4-T07. Only the worker calls and the
daily-write bookkeeping live here; callers keep their decision / status logic.
"""

from typing import Any

from .client import _call_worker
from .config import _record_commented_note, _record_daily_count


async def post_comment(
    note_id: str,
    content: str,
    *,
    xsec_token: str,
    cookie: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    return await _call_worker(
        "post-comment",
        {
            "feed_id": note_id,
            "content": content,
            "xsec_token": xsec_token,
        },
        cookie=cookie,
        cfg=cfg,
        timeout=90,
        kind="write",
        text=content,
    )


async def reply_comment(
    note_id: str,
    comment_id: str,
    content: str,
    *,
    xsec_token: str,
    cookie: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    return await _call_worker(
        "reply-comment",
        {
            "feed_id": note_id,
            "comment_id": comment_id,
            "content": content,
            "xsec_token": xsec_token,
        },
        cookie=cookie,
        cfg=cfg,
        timeout=90,
        kind="write",
        text=content,
    )


def record_comment_write(note_id: str, actor: str, title: str = "") -> None:
    _record_daily_count("writes")
    _record_commented_note(note_id, actor, title)
