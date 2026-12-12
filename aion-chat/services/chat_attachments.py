"""Attachment behavior shared by private-chat send and regenerate.

Decoding stored attachment JSON, voice/video transcript handling, local image
path and URL resolution, attachment de-duplication and link previews live here
so both generation links reuse one implementation.  No FastAPI types are
imported: request validation stays in the private-chat route modules and the
service receives already-parsed request data.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from config import (
    ALBUM_IMAGES_DIR,
    CODEX_UPLOADS_DIR,
    PUBLIC_DIR,
    UPLOADS_DIR,
)
from link_preview import build_link_preview_attachments

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
_MD_IMAGE_PATTERN = re.compile(r'!\[[^\]]*\]\(([^)]+)\)')
_MD_LINK_PATTERN = re.compile(r'(?<!!)\[[^\]]+\]\(([^)]+)\)')
_BARE_HTTP_IMAGE_PATTERN = re.compile(r'(?<!["\'(])https?://[^\s<>"\']+\.(?:png|jpe?g|gif|webp)(?:\?[^\s<>"\']*)?', re.I)
_BARE_LOCAL_IMAGE_PATTERN = re.compile(r'(?<![\w/])(?:[A-Za-z]:[\\/][^\s<>"\']+\.(?:png|jpe?g|gif|webp))', re.I)


def parse_request_attachments(value: Any) -> list:
    """Return the request's ``attachments`` field as a plain list.

    Entries are deliberately left untouched: the external contract accepts
    both URL strings and attachment objects, and de-duplication is owned by
    this module.
    """
    return list(value) if isinstance(value, list) else []


def process_voice_attachments_in_history(history: list, keep_idx: int = -1):
    """处理历史消息中的语音/视频附件：
    - 所有语音/视频消息的转写文本注入 content
    - keep_idx 位置的消息保留媒体 URL（-1 表示最新一条用户消息）
    - 其他消息移除所有附件
    """
    if keep_idx < 0:
        for i in range(len(history) - 1, -1, -1):
            if history[i].get("role") == "user":
                keep_idx = i
                break
    for i, msg in enumerate(history):
        atts = msg.get("attachments", [])
        if not atts:
            if i != keep_idx:
                msg["attachments"] = []
            continue
        is_kept = (i == keep_idx)
        media_transcripts = []
        non_media_atts = []
        for att in atts:
            if isinstance(att, dict) and att.get("type") == "voice":
                transcript = att.get("transcript", "")
                if transcript:
                    media_transcripts.append(f"[语音消息] {transcript}")
                if is_kept:
                    non_media_atts.append(att)  # Preserve voice type for WebM/MP4 audio containers.
            elif isinstance(att, dict) and att.get("type") == "video_clip":
                transcript = att.get("transcript", "")
                if transcript:
                    media_transcripts.append(f"[视频通话] {transcript}")
                if is_kept:
                    non_media_atts.append(att.get("url", ""))
            else:
                non_media_atts.append(att)
        if media_transcripts:
            vt = "\n".join(media_transcripts)
            orig = msg["content"].strip() if msg["content"] else ""
            msg["content"] = vt + (f"\n{orig}" if orig else "")
        msg["attachments"] = non_media_atts


def decode_message_attachments(raw: Any) -> list:
    try:
        return json.loads(raw or "[]") if raw else []
    except Exception:
        return []


def dedupe_attachments(items: list) -> list:
    seen = set()
    out = []
    for item in items:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True) if isinstance(item, dict) else str(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def with_link_previews(content: str, attachments: list | None, *, resolve_xhs: bool = False) -> list:
    att_list = dedupe_attachments(list(attachments or []))
    if resolve_xhs:
        try:
            from xhs.share import build_xhs_share_attachments
            xhs_cards = await build_xhs_share_attachments(content, att_list, shared_by="user")
            if xhs_cards:
                att_list = dedupe_attachments(att_list + xhs_cards)
        except Exception as exc:
            print(f"[xhs_lite] private share resolve failed: {exc}")
    previews = await build_link_preview_attachments(content, att_list)
    return dedupe_attachments(att_list + previews)


def clean_image_ref(ref: str) -> str:
    ref = (ref or "").strip().strip("<>").strip()
    if (ref.startswith('"') and ref.endswith('"')) or (ref.startswith("'") and ref.endswith("'")):
        ref = ref[1:-1].strip()
    if " " in ref and not ref.lower().startswith(("http://", "https://", "file://")):
        first, rest = ref.split(" ", 1)
        if rest.lstrip().startswith(('"', "'")):
            ref = first
    return ref


def path_url_for_local_image(ref: str) -> str | None:
    raw = clean_image_ref(ref).replace("\\", "/")
    lower = raw.lower()
    if lower.startswith(("http://", "https://")):
        path = urlparse(raw).path
        return raw if Path(path).suffix.lower() in _IMAGE_EXTS else None
    if raw.startswith("/uploads/") or raw.startswith("/cr-uploads/") or raw.startswith("/public/"):
        return raw
    if lower.startswith("file://"):
        parsed = urlparse(raw)
        local = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", local):
            local = local[1:]
        src = Path(local)
    else:
        src = Path(raw)
    if not src.exists() or src.suffix.lower() not in _IMAGE_EXTS:
        return None
    try:
        resolved = src.resolve()
    except Exception:
        resolved = src
    try:
        rel = resolved.relative_to(ALBUM_IMAGES_DIR.resolve())
        return "/uploads/album/" + rel.as_posix()
    except Exception:
        pass
    try:
        rel = resolved.relative_to(UPLOADS_DIR.resolve())
        return "/uploads/" + rel.as_posix()
    except Exception:
        pass
    try:
        rel = resolved.relative_to(CODEX_UPLOADS_DIR.resolve())
        return "/cr-uploads/" + rel.as_posix()
    except Exception:
        pass
    try:
        rel = resolved.relative_to(PUBLIC_DIR.resolve())
        return "/public/" + rel.as_posix()
    except Exception:
        pass
    dest_name = f"inline_{int(time.time()*1000)}_{src.name}"
    dest = UPLOADS_DIR / dest_name
    counter = 1
    while dest.exists():
        dest = UPLOADS_DIR / f"inline_{int(time.time()*1000)}_{counter}_{src.name}"
        counter += 1
    shutil.copy2(resolved, dest)
    return f"/uploads/{dest.name}"


def extract_reply_image_attachments(text: str) -> tuple[str, list]:
    """Turn image refs in AI text into message attachments so mobile clients render them."""
    attachments = []
    ref_cache = {}

    def collect(ref: str):
        key = clean_image_ref(ref).replace("\\", "/")
        if key in ref_cache:
            url = ref_cache[key]
        else:
            url = path_url_for_local_image(ref)
            ref_cache[key] = url
        if url:
            attachments.append(url)

    def strip_md_image(match):
        collect(match.group(1))
        return ""

    def strip_md_link(match):
        ref = match.group(1)
        before = len(attachments)
        collect(ref)
        return "" if len(attachments) > before else match.group(0)

    cleaned = _MD_IMAGE_PATTERN.sub(strip_md_image, text or "")
    cleaned = _MD_LINK_PATTERN.sub(strip_md_link, cleaned)
    for match in _BARE_HTTP_IMAGE_PATTERN.finditer(cleaned):
        collect(match.group(0))
    for match in _BARE_LOCAL_IMAGE_PATTERN.finditer(cleaned):
        collect(match.group(0))
    cleaned = _BARE_HTTP_IMAGE_PATTERN.sub("", cleaned)
    cleaned = _BARE_LOCAL_IMAGE_PATTERN.sub("", cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
    return cleaned, dedupe_attachments(attachments)
