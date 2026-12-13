"""Share-card link resolution for Xiaohongshu.

Moved verbatim from ``xhs_lite`` in P4-T08, together with the share-card cache
in :mod:`xhs.cache` and the pure parse helpers in :mod:`xhs.types`. The link
resolver performs HTTP + worker IO, so it lives here rather than in the
IO-free ``types`` module.
"""

import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from . import client as xhs_client
from .cache import _get_cached_card, _store_cached_card
from .client import _call_worker
from .config import _record_daily_count, get_risk_status, has_xhs_auth, load_config
from .media import _download_xhs_images_as_attachments
from .types import (
    _XHS_IMAGE_UA, _canonical_note_url, _clean_url, _normalize_worker_note_detail,
    build_xhs_note_card, extract_fallback_title_from_share_text,
    extract_note_id_from_url, extract_xhs_urls,
)


# ── XHS Share Card link resolution ──


def _extract_meta_tag(html_text: str, prop: str) -> str:
    if not html_text:
        return ""
    pattern = re.compile(
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    )
    m = pattern.search(html_text)
    if m:
        return m.group(1).strip()
    pattern_rev = re.compile(
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']',
        re.IGNORECASE,
    )
    m2 = pattern_rev.search(html_text)
    return m2.group(1).strip() if m2 else ""


async def _resolve_xhs_link_target(url: str, cfg: dict[str, Any]) -> dict[str, str]:
    clean = _clean_url(url)
    parsed = urlparse(clean)
    qs = parse_qs(parsed.query)
    direct_nid = extract_note_id_from_url(clean)
    direct_tok = str((qs.get("xsec_token") or [""])[0] or "").strip()
    direct_src = str((qs.get("xsec_source") or ["pc_feed"])[0] or "pc_feed").strip()
    if direct_nid and direct_tok:
        return {
            "final_url": clean,
            "note_id": direct_nid,
            "xsec_token": direct_tok,
            "xsec_source": direct_src,
            "og_title": "",
            "og_desc": "",
            "og_image": "",
        }

    no_proxy = bool(cfg.get("no_proxy", True))
    cookie_str = str(cfg.get("cookie") or "").strip()
    headers = {
        "User-Agent": _XHS_IMAGE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if cookie_str:
        headers["Cookie"] = cookie_str

    async with xhs_client._get_api_lock():
        await xhs_client._pace_before_request(cfg, kind="read")
        try:
            async with httpx.AsyncClient(trust_env=not no_proxy, follow_redirects=True, timeout=15.0) as client:
                resp = await client.get(clean, headers=headers)
        finally:
            xhs_client._LAST_XHS_REQUEST_AT = time.monotonic()

    final_url = str(resp.url or clean)
    final_parsed = urlparse(final_url)
    final_qs = parse_qs(final_parsed.query)
    html_text = resp.text if "html" in (resp.headers.get("content-type") or "").lower() else ""

    nid = extract_note_id_from_url(final_url) or direct_nid
    if not nid and html_text:
        m = re.search(r"/(?:explore|discovery/item)/([0-9a-f]{24})", html_text, re.IGNORECASE)
        if m:
            nid = m.group(1)
    tok = str((final_qs.get("xsec_token") or [""])[0] or direct_tok).strip()
    if not tok and html_text:
        m_tok = re.search(r'xsec_token=([A-Za-z0-9_%=+-]+)', html_text)
        if m_tok:
            tok = m_tok.group(1)
    src = str((final_qs.get("xsec_source") or [direct_src])[0] or "pc_feed").strip()
    return {
        "final_url": final_url,
        "note_id": nid,
        "xsec_token": tok,
        "xsec_source": src,
        "og_title": _extract_meta_tag(html_text, "og:title"),
        "og_desc": _extract_meta_tag(html_text, "og:description"),
        "og_image": _extract_meta_tag(html_text, "og:image"),
    }


async def resolve_xhs_share_card(
    url: str,
    *,
    raw_text: str = "",
    shared_by: str = "user",
) -> dict[str, Any]:
    clean = _clean_url(url)
    fallback_title = extract_fallback_title_from_share_text(raw_text, clean) or "小红书笔记"

    cached = _get_cached_card(clean)
    if cached:
        cached["shared_by"] = shared_by
        cached["source_url"] = clean
        return cached

    cfg = load_config()
    if not cfg.get("enabled") or not cfg.get("parse_user_shared_links", True):
        return build_xhs_note_card(
            note_id=extract_note_id_from_url(clean),
            url=clean,
            source_url=clean,
            title=fallback_title,
            shared_by=shared_by,
            fetched=False,
            fetch_note="未开启小红书链接自动解析",
        )
    if not has_xhs_auth(cfg):
        return build_xhs_note_card(
            note_id=extract_note_id_from_url(clean),
            url=clean,
            source_url=clean,
            title=fallback_title,
            shared_by=shared_by,
            fetched=False,
            fetch_note="尚未登录小红书账号",
        )
    risk = get_risk_status(cfg)
    if risk["circuit_breaker_active"]:
        return build_xhs_note_card(
            note_id=extract_note_id_from_url(clean),
            url=clean,
            source_url=clean,
            title=fallback_title,
            shared_by=shared_by,
            fetched=False,
            fetch_note=f"小红书风控冷却中（{risk['circuit_breaker_code']}）",
        )

    try:
        resolved = await _resolve_xhs_link_target(clean, cfg)
        nid = str(resolved.get("note_id") or "").strip()
        if not nid:
            raise RuntimeError("未能从分享链接中解析出笔记 ID")
        tok = str(resolved.get("xsec_token") or "").strip()
        src = str(resolved.get("xsec_source") or "pc_feed").strip()
        detail = await _call_worker(
            "get-feed-detail",
            {
                "feed_id": nid,
                "xsec_token": tok,
                "xsec_source": src,
                "load_all_comments": True,
            },
            cookie=str(cfg.get("cookie") or ""),
            cfg=cfg,
            timeout=60,
            kind="read",
        )
        note_detail, comments = _normalize_worker_note_detail(
            detail,
            fallback_note_id=nid,
            fallback_title=resolved.get("og_title") or fallback_title,
            fallback_xsec_token=tok,
            final_url=resolved.get("final_url") or clean,
            max_comments=15,
        )
        if not note_detail.get("desc") and resolved.get("og_desc"):
            note_detail["desc"] = resolved["og_desc"]
        candidate_images = note_detail.get("images") or ([resolved["og_image"]] if resolved.get("og_image") else [])
        max_images = max(0, min(6, int(cfg.get("max_images_for_prompt", 3))))
        image_atts = await _download_xhs_images_as_attachments(
            candidate_images,
            max_images=max(1, max_images) if max_images > 0 else 1,
            no_proxy=bool(cfg.get("no_proxy", True)),
            permanent=True,
        )
        local_urls = [att["url"] for att in image_atts if att.get("url")]
        _record_daily_count("link_fetches")

        resolved_nid = str(note_detail.get("note_id") or nid).strip()
        resolved_tok = str(note_detail.get("xsec_token") or tok).strip()
        canonical_url = _canonical_note_url(
            resolved_nid,
            xsec_token=resolved_tok,
            final_url=str(note_detail.get("final_url") or resolved.get("final_url") or ""),
            source_url=clean,
        )
        card = build_xhs_note_card(
            note_id=resolved_nid,
            url=canonical_url,
            source_url=clean,
            title=str(note_detail.get("title") or "").strip() or fallback_title,
            author=str(note_detail.get("author") or "").strip(),
            author_id=str(note_detail.get("author_id") or "").strip(),
            note_type=str(note_detail.get("note_type") or "normal"),
            desc=str(note_detail.get("desc") or "").strip(),
            images=local_urls,
            likes=note_detail.get("likes") or "0",
            comments=comments,
            shared_by=shared_by,
            fetched=True,
        )
        _store_cached_card(card, source_url=clean)
        return card
    except Exception as exc:
        print(f"[xhs_lite] resolve share card failed for {clean}: {exc}")
        return build_xhs_note_card(
            note_id=extract_note_id_from_url(clean),
            url=clean,
            source_url=clean,
            title=fallback_title,
            shared_by=shared_by,
            fetched=False,
            fetch_note=str(exc)[:160],
        )


async def build_xhs_share_attachments(
    text: str,
    existing_attachments: list | None = None,
    *,
    shared_by: str = "user",
) -> list[dict[str, Any]]:
    urls = extract_xhs_urls(text, limit=1)
    if not urls:
        return []
    target_url = urls[0]
    target_nid = extract_note_id_from_url(target_url)
    for item in existing_attachments or []:
        if not isinstance(item, dict) or item.get("type") != "xhs_note_card":
            continue
        if item.get("url") == target_url or item.get("source_url") == target_url:
            return []
        if target_nid and item.get("note_id") == target_nid:
            return []
    card = await resolve_xhs_share_card(target_url, raw_text=text, shared_by=shared_by)
    return [card] if card else []
