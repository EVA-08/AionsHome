"""Xiaohongshu (小红书) integration package.

The P4 refactor is moving ``xhs_lite`` into focused submodules. This package
root re-exports the public names from ``xhs.config`` / ``xhs.auth`` /
``xhs.types``, the worker client (``xhs.client``), and the roam / publish /
logging / media helpers. Names that have not moved yet are served lazily from
the ``xhs_lite`` compatibility module until the later P4 tickets finish
splitting mentions and share resolution.
"""

from . import auth, cache, client, config, logs, media, publish, roam, types
from .auth import (
    _infer_target_user_id_from_logs,
    _resolve_allowed_sender_ids,
    _resolve_target_user_id,
    _sync_logged_in_user,
    check_login,
    has_xhs_auth,
)
from .config import (
    DEFAULT_CONFIG,
    ROAM_STATE_PATH,
    RUNTIME_STATE_PATH,
    _atomic_write_json,
    _default_roam_state,
    _ensure_roam_allowed,
    _names,
    _record_commented_note,
    _record_daily_count,
    _record_recent_topic,
    _today_str,
    actor_label,
    clear_circuit_breaker,
    get_risk_status,
    is_ready_for_auto,
    load_config,
    load_roam_state,
    mask_cookie,
    public_config,
    save_config,
    save_roam_state,
    trip_circuit_breaker,
)
from .types import (
    XhsApiError,
    _XHS_IMAGE_UA,
    _XHS_URL_RE,
    _canonical_note_url,
    _clean_url,
    _clip_prompt_text,
    _ensure_signature,
    _extract_image_urls,
    _extract_notes,
    _find_comment_meta,
    _find_comment_parent_id,
    _format_browser_comments_for_prompt,
    _has_xhs_share_boilerplate,
    _is_xhs_object_id,
    _note_image_guidance,
    _normalize_worker_comment,
    _normalize_worker_comments,
    _normalize_worker_note_detail,
    _strip_xhs_boilerplate_only,
    build_xhs_note_card,
    extract_fallback_title_from_share_text,
    extract_note_id_from_url,
    extract_xhs_urls,
    format_xhs_card_context_text,
    is_xhs_url,
    strip_xhs_share_text,
)
from .cache import (
    NOTE_CACHE_PATH,
    _get_cached_card,
    _load_note_cache,
    _save_note_cache,
    _store_cached_card,
)
from .logs import LOG_PATH, _safe_log_payload, append_log, read_logs
from .media import (
    XHS_CARD_IMAGES_DIR,
    XHS_IMAGES_DIR,
    _compress_image_bytes_to_jpeg,
    _download_xhs_images_as_attachments,
    _fetch_single_image_bytes,
    _prune_xhs_image_cache,
)
from .publish import post_comment, record_comment_write, reply_comment
from .roam import (
    _ask_actor_browse_reflection,
    _ask_actor_decision,
    _ask_actor_pick_search_note,
    _ask_actor_roam_plan,
    _roam_error_payload,
    _run_free_search_roam,
    _run_target_profile_roam,
    run_actor_roam,
)

# Names owned by the package root today. Everything else (share resolution and
# mentions) falls through to the ``xhs_lite`` compatibility module.
__all__ = [
    "DEFAULT_CONFIG",
    "LOG_PATH",
    "NOTE_CACHE_PATH",
    "ROAM_STATE_PATH",
    "RUNTIME_STATE_PATH",
    "XHS_CARD_IMAGES_DIR",
    "XHS_IMAGES_DIR",
    "XhsApiError",
    "actor_label",
    "append_log",
    "build_xhs_note_card",
    "check_login",
    "clear_circuit_breaker",
    "extract_fallback_title_from_share_text",
    "extract_note_id_from_url",
    "extract_xhs_urls",
    "format_xhs_card_context_text",
    "get_risk_status",
    "has_xhs_auth",
    "is_ready_for_auto",
    "is_xhs_url",
    "load_config",
    "load_roam_state",
    "mask_cookie",
    "post_comment",
    "public_config",
    "read_logs",
    "record_comment_write",
    "reply_comment",
    "run_actor_roam",
    "save_config",
    "save_roam_state",
    "strip_xhs_share_text",
    "trip_circuit_breaker",
]


def __getattr__(name: str):
    """Serve not-yet-moved names from the ``xhs_lite`` compatibility module."""

    if name.startswith("__"):
        raise AttributeError(name)
    import xhs_lite

    try:
        return getattr(xhs_lite, name)
    except AttributeError:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
        ) from None
