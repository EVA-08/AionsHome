"""Share-card cache for Xiaohongshu links.

Moved verbatim from ``xhs_lite`` in P4-T07 so free-search roam can store the
card it browsed without importing the compatibility module. The share-card
resolution itself stays in ``xhs_lite`` until P4-T08.
"""

import json
import time
from typing import Any

from config import DATA_DIR

from .config import _atomic_write_json
from .types import extract_note_id_from_url


NOTE_CACHE_PATH = DATA_DIR / "xhs_lite_note_cache.json"


def _load_note_cache() -> dict[str, Any]:
    if not NOTE_CACHE_PATH.exists():
        return {"items": {}}
    try:
        raw = json.loads(NOTE_CACHE_PATH.read_text(encoding="utf-8"))
        items = raw.get("items") if isinstance(raw, dict) else {}
        return {"items": items if isinstance(items, dict) else {}}
    except Exception:
        return {"items": {}}


def _save_note_cache(cache: dict[str, Any]) -> None:
    items = cache.get("items") if isinstance(cache, dict) else {}
    if not isinstance(items, dict):
        items = {}
    if len(items) > 200:
        ordered = sorted(
            items.items(),
            key=lambda kv: float((kv[1] or {}).get("cached_at") or 0.0),
            reverse=True,
        )[:200]
        items = dict(ordered)
    _atomic_write_json(NOTE_CACHE_PATH, {"items": items})


def _get_cached_card(url: str, *, ttl_seconds: int = 6 * 3600) -> dict[str, Any] | None:
    cache = _load_note_cache()
    items = cache.get("items") or {}
    now = time.time()
    keys = [f"url:{url}"]
    nid = extract_note_id_from_url(url)
    if nid:
        keys.insert(0, f"note:{nid}")
    for key in keys:
        entry = items.get(key)
        if not isinstance(entry, dict):
            continue
        if now - float(entry.get("cached_at") or 0.0) > ttl_seconds:
            continue
        card = entry.get("card")
        if isinstance(card, dict) and card.get("fetched"):
            return dict(card)
    return None


def _store_cached_card(card: dict[str, Any], source_url: str = "") -> None:
    if not isinstance(card, dict) or not card.get("fetched"):
        return
    cache = _load_note_cache()
    items = cache.setdefault("items", {})
    now = time.time()
    record = {"cached_at": now, "card": card}
    if card.get("note_id"):
        items[f"note:{card['note_id']}"] = record
    if card.get("url"):
        items[f"url:{card['url']}"] = record
    if source_url and source_url != card.get("url"):
        items[f"url:{source_url}"] = record
    _save_note_cache(cache)
