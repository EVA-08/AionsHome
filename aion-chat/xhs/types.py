"""Pure types, errors and parsing helpers shared by the xhs package.

Everything here is IO-free: URL / note-id / share-text / card parsing and the
normalisation of worker payloads. Chat attachments and autonomy call these
directly.
"""

import re
import time
from typing import Any
from urllib.parse import quote, urlparse


_XHS_OBJECT_ID_RE = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)

_XHS_URL_RE = re.compile(r"https?://[^\s<>'\"`，。；：！？、]+", re.IGNORECASE)

_TRAILING_PUNCTUATION = ".,;:!?，。；：！？、"

_TRAILING_BRACKETS = ")]}）】》」』"

_XHS_IMAGE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)

class XhsApiError(RuntimeError):
    def __init__(self, message: str, error_code: str = ""):
        super().__init__(message)
        self.error_code = str(error_code or "")

def _extract_notes(data: Any) -> list[dict]:
    if not data:
        return []
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        raw = (
            data.get("feeds")
            or data.get("notes")
            or data.get("items")
            or data.get("list")
            or (data.get("data") or {}).get("feeds")
            or (data.get("data") or {}).get("notes")
            or (data.get("data") or {}).get("items")
            or []
        )
    else:
        raw = []
    notes = []
    for item in raw if isinstance(raw, list) else []:
        card = item.get("note_card") or item.get("noteCard") or item
        user = card.get("user") or item.get("user") or {}
        interact = card.get("interact_info") or card.get("interactInfo") or item.get("interact_info") or {}
        note_id = item.get("noteId") or item.get("note_id") or item.get("id") or card.get("note_id") or card.get("id") or ""
        if not note_id:
            continue
        cover_raw = item.get("cover")
        cover_url = (
            item.get("cover_url")
            or (cover_raw.get("url_default") or cover_raw.get("url_pre") or cover_raw.get("url") if isinstance(cover_raw, dict) else cover_raw)
            or ""
        )
        notes.append({
            "note_id": note_id,
            "title": item.get("title") or item.get("display_title") or card.get("display_title") or card.get("title") or "无标题",
            "desc": item.get("desc") or card.get("desc") or card.get("content") or "",
            "author": item.get("author") or item.get("nickname") or user.get("nickname") or "",
            "author_id": item.get("authorId") or item.get("author_id") or user.get("user_id") or user.get("userId") or "",
            "likes": item.get("likes") or item.get("liked_count") or interact.get("liked_count") or interact.get("likedCount") or 0,
            "xsec_token": item.get("xsecToken") or item.get("xsec_token") or card.get("xsec_token") or "",
            "cover": cover_url if isinstance(cover_url, str) else "",
            "is_pinned": bool(item.get("is_pinned")),
            "raw": item,
        })
    return notes

def _normalize_worker_comment(comment: dict[str, Any], parent_comment_id: str = "") -> dict[str, Any]:
    u = comment.get("user_info") or comment.get("user") or comment.get("userInfo") or {}
    target_comment = comment.get("target_comment") or comment.get("targetComment") or {}
    target_user = target_comment.get("user_info") or target_comment.get("user") or {}
    cid = str(comment.get("comment_id") or comment.get("commentId") or comment.get("id") or "").strip()
    author = str(
        comment.get("author")
        or comment.get("nickname")
        or comment.get("author_name")
        or u.get("nickname")
        or u.get("nick_name")
        or "匿名"
    ).strip()
    uid = str(comment.get("user_id") or u.get("user_id") or u.get("userid") or u.get("userId") or "").strip()
    likes = str(comment.get("likes") if comment.get("likes") is not None else (comment.get("like_count") or "0"))
    target_user_name = str(
        comment.get("target_user")
        or target_user.get("nickname")
        or target_user.get("nick_name")
        or ""
    ).strip()
    sub_raw = comment.get("sub_comments") or []
    subs = [
        _normalize_worker_comment(sub, parent_comment_id=cid)
        for sub in sub_raw
        if isinstance(sub, dict)
    ]
    return {
        "comment_id": cid,
        "author": author or "匿名",
        "user_id": uid,
        "content": str(comment.get("content") or ""),
        "likes": likes,
        "parent_comment_id": str(comment.get("parent_comment_id") or parent_comment_id or "").strip(),
        "target_user": target_user_name,
        "sub_comments": subs,
    }

def _normalize_worker_comments(raw_comments: Any, *, max_comments: int | None = None) -> list[dict[str, Any]]:
    if not isinstance(raw_comments, list):
        return []
    out = [_normalize_worker_comment(c) for c in raw_comments if isinstance(c, dict)]
    if max_comments is not None and max_comments > 0:
        return out[:max_comments]
    return out

def _normalize_worker_note_detail(
    detail_res: dict[str, Any],
    *,
    fallback_note_id: str = "",
    fallback_title: str = "",
    fallback_author: str = "",
    fallback_author_id: str = "",
    fallback_xsec_token: str = "",
    final_url: str = "",
    max_comments: int = 25,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data_block = detail_res.get("data") if isinstance(detail_res.get("data"), dict) else {}
    raw_note = (
        data_block.get("note")
        or detail_res.get("note_detail")
        or detail_res.get("note")
        or {}
    )
    if not isinstance(raw_note, dict):
        raw_note = {}
    user = raw_note.get("user") if isinstance(raw_note.get("user"), dict) else {}
    interact = (
        raw_note.get("interact_info")
        if isinstance(raw_note.get("interact_info"), dict)
        else raw_note.get("interactInfo") if isinstance(raw_note.get("interactInfo"), dict) else {}
    )

    raw_images: list[Any] = []
    if isinstance(raw_note.get("images"), list):
        raw_images.extend(raw_note["images"])
    for img in raw_note.get("image_list") or raw_note.get("imageList") or []:
        if isinstance(img, str):
            raw_images.append(img)
        elif isinstance(img, dict):
            info_list = img.get("info_list") or img.get("infoList") or []
            first_info = info_list[0] if isinstance(info_list, list) and info_list and isinstance(info_list[0], dict) else {}
            raw_images.append(
                img.get("url_default")
                or img.get("urlDefault")
                or img.get("url_pre")
                or img.get("urlPre")
                or img.get("url")
                or first_info.get("url")
                or ""
            )

    images = _extract_image_urls(raw_images, limit=9)
    note_id = str(raw_note.get("note_id") or raw_note.get("noteId") or fallback_note_id or "").strip()
    title = str(raw_note.get("title") or raw_note.get("display_title") or fallback_title or "").strip()
    desc = str(raw_note.get("desc") or raw_note.get("content") or "").strip()
    author = str(raw_note.get("author") or user.get("nickname") or user.get("nick_name") or fallback_author or "").strip()
    author_id = str(raw_note.get("author_id") or user.get("user_id") or user.get("userId") or fallback_author_id or "").strip()
    likes = str(raw_note.get("likes") or interact.get("liked_count") or interact.get("likedCount") or "0")
    xsec_token = str(raw_note.get("xsec_token") or raw_note.get("xsecToken") or fallback_xsec_token or "").strip()
    note_type = str(raw_note.get("note_type") or raw_note.get("type") or "normal").strip()

    note_detail = {
        "note_id": note_id,
        "title": title,
        "desc": desc,
        "note_type": note_type,
        "author": author,
        "author_id": author_id,
        "likes": likes,
        "xsec_token": xsec_token,
        "images": images,
        "final_url": str(raw_note.get("final_url") or final_url or "").strip(),
    }

    comments_block = data_block.get("comments")
    if isinstance(comments_block, dict):
        raw_comments = comments_block.get("list") or []
    elif isinstance(comments_block, list):
        raw_comments = comments_block
    else:
        raw_comments = detail_res.get("comments") or []

    comments = _normalize_worker_comments(raw_comments, max_comments=max_comments)
    return note_detail, comments

def _extract_image_urls(urls: list[Any], *, limit: int) -> list[str]:
    if limit <= 0:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in urls or []:
        url = str(raw or "").strip()
        if not url:
            continue
        if url.startswith("//"):
            url = "https:" + url
        if not (url.startswith("http://") or url.startswith("https://")):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= limit:
            break
    return out

def _note_image_guidance(image_count: int, note_type: str) -> str:
    if image_count <= 0:
        return ""
    if str(note_type or "").strip().lower() == "video":
        return "这是视频帖，已附上视频封面图（无法播放视频画面），请结合封面、标题、正文与评论回复。\n"
    return f"已附上原帖前 {image_count} 张配图，请结合图片画面、文字与评论一起理解并回复。\n"

def _ensure_signature(text: str, actor_name: str, template: str) -> str:
    text = (text or "").strip()
    actor_name = (actor_name or "AI").strip()
    if not text:
        return ""
    tail = text[-40:]
    if actor_name in tail:
        return text
    suffix = (template or " ——{actor_name}").replace("{actor_name}", actor_name)
    return (text.rstrip("。.!！ ") + suffix).strip()

def _clip_prompt_text(text: str, max_chars: int) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)].rstrip() + "…"
    return cleaned

def _format_browser_comments_for_prompt(
    comments: list[dict[str, Any]],
    limit: int,
    *,
    focus_comment_ids: list[str] | set[str] | None = None,
    max_comment_chars: int = 240,
    focus_comment_chars: int = 500,
    max_total_chars: int = 3600,
) -> str:
    if not comments or limit <= 0:
        return "（暂无评论）"

    focus_ids = {str(cid or "").strip() for cid in (focus_comment_ids or []) if str(cid or "").strip()}

    def _parent_has_focus(comment: dict[str, Any]) -> bool:
        if not focus_ids:
            return False
        pid = str(comment.get("comment_id") or "").strip()
        if pid and pid in focus_ids:
            return True
        return any(
            str(sub.get("comment_id") or "").strip() in focus_ids
            for sub in (comment.get("sub_comments") or [])
            if isinstance(sub, dict)
        )

    valid_comments = [c for c in comments if isinstance(c, dict)]
    if not valid_comments:
        return "（暂无评论）"

    if focus_ids:
        focused = [c for c in valid_comments if _parent_has_focus(c)]
        others = [c for c in valid_comments if not _parent_has_focus(c)]
        ordered_parents = focused + others
    else:
        ordered_parents = valid_comments

    lines: list[str] = []
    count = 0
    for c in ordered_parents:
        if count >= limit:
            break
        is_focused_thread = bool(focus_ids and _parent_has_focus(c))
        parent_cid = str(c.get("comment_id") or "").strip()
        parent_cap = focus_comment_chars if (is_focused_thread or (parent_cid and parent_cid in focus_ids)) else max_comment_chars
        count += 1
        lines.append(
            f"{count}. [commentId={parent_cid}] {c.get('author')}: "
            f"{_clip_prompt_text(c.get('content') or '', parent_cap)} ({c.get('likes') or 0}赞)"
        )

        raw_subs = [s for s in (c.get("sub_comments") or []) if isinstance(s, dict)]
        remaining = max(0, limit - count)
        sub_cap = 6 if is_focused_thread else 2
        allowed_subs = min(sub_cap, remaining)
        if allowed_subs <= 0 or not raw_subs:
            kept_subs = []
        elif not is_focused_thread or len(raw_subs) <= allowed_subs:
            kept_subs = raw_subs[:allowed_subs]
        else:
            selected_indices: set[int] = set()
            focus_indices: list[int] = []
            for idx, sub in enumerate(raw_subs):
                sid = str(sub.get("comment_id") or "").strip()
                if sid and sid in focus_ids:
                    focus_indices.append(idx)
                    if len(selected_indices) < allowed_subs:
                        selected_indices.add(idx)
            for idx in focus_indices:
                for neighbor in (idx - 1, idx + 1):
                    if 0 <= neighbor < len(raw_subs) and len(selected_indices) < allowed_subs:
                        selected_indices.add(neighbor)
            if len(selected_indices) < allowed_subs:
                selected_indices.add(0)
            for idx in range(len(raw_subs)):
                if len(selected_indices) >= allowed_subs:
                    break
                selected_indices.add(idx)
            kept_subs = [raw_subs[idx] for idx in sorted(selected_indices)]

        for sub in kept_subs:
            count += 1
            sub_cid = str(sub.get("comment_id") or "").strip()
            sub_cap_chars = focus_comment_chars if (is_focused_thread or (sub_cid and sub_cid in focus_ids)) else max_comment_chars
            target_part = f" 回复 {sub.get('target_user')}" if sub.get("target_user") else ""
            lines.append(
                f"   └ {count}. [commentId={sub_cid}] {sub.get('author')}{target_part}: "
                f"{_clip_prompt_text(sub.get('content') or '', sub_cap_chars)} ({sub.get('likes') or 0}赞)"
            )

    if not lines:
        return "（暂无评论）"

    if max_total_chars > 0:
        out_lines = [lines[0]]
        total_chars = len(lines[0])
        truncated = False
        for line in lines[1:]:
            projected = total_chars + 1 + len(line)
            if projected <= max_total_chars:
                out_lines.append(line)
                total_chars = projected
            else:
                truncated = True
                break
        if truncated:
            return "\n".join(out_lines) + "\n（其余评论已按长度上限截断）"
        return "\n".join(out_lines)

    return "\n".join(lines)

def _find_comment_meta(comments: list[dict[str, Any]], comment_id: str) -> tuple[str, str]:
    target = str(comment_id or "").strip()
    if not target:
        return "", ""
    for c in comments or []:
        if str(c.get("comment_id") or "").strip() == target:
            return str(c.get("author") or ""), str(c.get("content") or "")
        for sub in c.get("sub_comments") or []:
            if str(sub.get("comment_id") or "").strip() == target:
                return str(sub.get("author") or ""), str(sub.get("content") or "")
    return "", ""

def _find_comment_parent_id(comments: list[dict[str, Any]], comment_id: str) -> str:
    target = str(comment_id or "").strip()
    if not target:
        return ""
    for c in comments or []:
        parent_id = str(c.get("comment_id") or "").strip()
        if parent_id == target:
            return ""
        for sub in c.get("sub_comments") or []:
            if str(sub.get("comment_id") or "").strip() == target:
                return str(sub.get("parent_comment_id") or parent_id).strip()
    return ""

def _is_xhs_object_id(value: str) -> bool:
    return bool(_XHS_OBJECT_ID_RE.match(str(value or "").strip()))

def _clean_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    url = url.rstrip(_TRAILING_PUNCTUATION)
    while url and url[-1] in _TRAILING_BRACKETS:
        opener = {"）": "（", ")": "(", "]": "[", "}": "{", "】": "【", "》": "《", "」": "「", "』": "『"}.get(url[-1])
        if opener and url.count(opener) >= url.count(url[-1]):
            break
        url = url[:-1]
    return url

def extract_note_id_from_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    m = re.search(r"/(?:explore|discovery/item)/([0-9a-f]{24})(?:[/?#]|$)", raw, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"[?&]note_id=([0-9a-f]{24})(?:[&#]|$)", raw, re.IGNORECASE)
    if m:
        return m.group(1)
    return ""

def is_xhs_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if host in ("xhslink.com", "xhslink.cn") or host.endswith((".xhslink.com", ".xhslink.cn")):
        return bool(parsed.path and parsed.path != "/")
    if host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com"):
        path = parsed.path or ""
        return (
            path.startswith("/explore/")
            or path.startswith("/discovery/item/")
            or bool(extract_note_id_from_url(url))
        )
    return False

def extract_xhs_urls(text: str, limit: int = 1) -> list[str]:
    if limit <= 0:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for match in _XHS_URL_RE.finditer(text or ""):
        url = _clean_url(match.group(0))
        if not url or url in seen or not is_xhs_url(url):
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= limit:
            break
    return out

def extract_fallback_title_from_share_text(raw_text: str, url: str = "") -> str:
    text = str(raw_text or "")
    if url:
        text = text.replace(url, " ")
    text = _XHS_URL_RE.sub(" ", text)
    for phrase in (
        "先复制文字，再进【小红书】看看这篇宝贝笔记~",
        "先复制文字，再进【小红书】看看这篇宝贝笔记",
        "看看这篇宝贝笔记~",
        "看看这篇宝贝笔记",
        "再进【小红书】",
        "先复制文字",
        "打开【小红书】，这篇笔记值得一看~",
        "打开【小红书】，这篇笔记值得一看",
        "这篇笔记值得一看~",
        "这篇笔记值得一看",
        "复制后打开【小红书】查看笔记！",
        "复制后打开【小红书】查看笔记",
        "复制后打开小红书查看笔记",
        "打开小红书App查看",
        "打开小红书App",
        "小红书App",
        "【小红书】",
        "查看笔记",
        "长按复制此条消息",
    ):
        text = text.replace(phrase, " ")
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n-—:：!！。.,")
    if len(text) > 80:
        return text[:79].rstrip() + "…"
    return text

_XHS_SHARE_BOILERPLATE_MARKERS = (
    "先复制文字，再进【小红书】看看这篇宝贝笔记~",
    "先复制文字，再进【小红书】看看这篇宝贝笔记",
    "看看这篇宝贝笔记~",
    "看看这篇宝贝笔记",
    "再进【小红书】",
    "先复制文字",
    "打开【小红书】",
    "打开小红书",
    "复制后打开",
    "复制本条信息",
    "这篇笔记值得一看",
    "发布了一篇小红书笔记",
    "小红书App",
    "【小红书】",
    "长按复制此条消息",
    "宝贝笔记",
    "这篇笔记",
    "查看精彩内容",
    "查看笔记",
)

def _has_xhs_share_boilerplate(line: str) -> bool:
    return any(marker in line for marker in _XHS_SHARE_BOILERPLATE_MARKERS)

def _strip_xhs_boilerplate_only(line: str) -> str:
    cleaned = _XHS_URL_RE.sub(" ", line or "")
    for phrase in _XHS_SHARE_BOILERPLATE_MARKERS + ("，", ",", "~", "！", "!", "。", ".", "：", ":", "-", "—"):
        cleaned = cleaned.replace(phrase, " ")
    return re.sub(r"\s+", "", cleaned)

def strip_xhs_share_text(text: str, attachments: list | None = None) -> str:
    if not text:
        return text or ""
    xhs_cards = [
        a for a in (attachments or [])
        if isinstance(a, dict) and a.get("type") == "xhs_note_card"
    ]
    if not xhs_cards:
        return text

    titles = [str(c.get("title") or "").strip() for c in xhs_cards if str(c.get("title") or "").strip()]
    card_urls = [
        u for c in xhs_cards
        for u in (str(c.get("source_url") or "").strip(), str(c.get("url") or "").strip())
        if u
    ]
    raw_lines = str(text).splitlines()
    url_line_indices = {
        i for i, line in enumerate(raw_lines)
        if extract_xhs_urls(line, limit=5) or any(u in line for u in card_urls)
    }

    def _next_non_empty_idx(idx: int) -> int | None:
        for j in range(idx + 1, len(raw_lines)):
            if raw_lines[j].strip():
                return j
        return None

    kept: list[str] = []
    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped:
            continue
        if idx in url_line_indices:
            if _has_xhs_share_boilerplate(stripped):
                continue
            rem = stripped
            for u in extract_xhs_urls(stripped, limit=5) + card_urls:
                rem = rem.replace(u, " ")
            rem = re.sub(r"\s+", " ", rem).strip(" \t-—:：!！。.,~")
            if not rem:
                continue
            if any(
                rem == t or (len(t) >= 4 and (rem.startswith(t) or (len(rem) >= 4 and t.startswith(rem))))
                for t in titles
            ):
                continue
            kept.append(rem)
            continue

        if _has_xhs_share_boilerplate(stripped) and _strip_xhs_boilerplate_only(stripped) == "":
            continue

        next_idx = _next_non_empty_idx(idx)
        if next_idx in url_line_indices and any(
            stripped == t or (len(t) >= 6 and (stripped.startswith(t) or (len(stripped) >= 4 and t.startswith(stripped))))
            for t in titles
        ):
            continue

        kept.append(stripped)

    return "\n".join(kept).strip()

def _canonical_note_url(note_id: str, xsec_token: str = "", final_url: str = "", source_url: str = "") -> str:
    nid = str(note_id or "").strip()
    tok = str(xsec_token or "").strip()
    if nid and tok:
        return f"https://www.xiaohongshu.com/explore/{quote(nid, safe='')}?xsec_token={quote(tok, safe='')}&xsec_source=pc_feed"
    if final_url and is_xhs_url(final_url):
        return final_url
    if nid:
        return f"https://www.xiaohongshu.com/explore/{quote(nid, safe='')}"
    return str(source_url or "").strip()

def build_xhs_note_card(
    *,
    note_id: str = "",
    url: str = "",
    source_url: str = "",
    title: str = "",
    author: str = "",
    author_id: str = "",
    note_type: str = "normal",
    desc: str = "",
    images: list[str] | None = None,
    likes: Any = "0",
    comments: list[dict[str, Any]] | None = None,
    shared_by: str = "user",
    fetched: bool = True,
    fetch_note: str = "",
) -> dict[str, Any]:
    clean_desc = str(desc or "").strip()
    excerpt = re.sub(r"\s+", " ", clean_desc).strip()
    if len(excerpt) > 140:
        excerpt = excerpt[:139].rstrip() + "…"
    local_images = [str(u).strip() for u in (images or []) if str(u or "").strip()][:6]
    norm_comments = []
    for c in (comments or [])[:8]:
        if not isinstance(c, dict):
            continue
        content = str(c.get("content") or "").strip()
        if not content:
            continue
        norm_comments.append({
            "author": str(c.get("author") or "匿名")[:40],
            "content": content[:220],
            "likes": str(c.get("likes") or "0"),
        })
    card_url = str(url or "").strip() or _canonical_note_url(note_id, source_url=source_url)
    return {
        "type": "xhs_note_card",
        "note_id": str(note_id or "").strip(),
        "url": card_url,
        "source_url": str(source_url or card_url).strip(),
        "title": (str(title or "").strip() or "小红书笔记")[:120],
        "author": str(author or "").strip()[:60],
        "author_id": str(author_id or "").strip(),
        "note_type": str(note_type or "normal").strip() or "normal",
        "likes": str(likes if likes is not None else "0"),
        "cover": local_images[0] if local_images else "",
        "images": local_images,
        "excerpt": excerpt,
        "desc": clean_desc[:1200],
        "comments": norm_comments,
        "shared_by": str(shared_by or "user"),
        "fetched": bool(fetched),
        "fetch_note": str(fetch_note or "")[:200],
        "fetched_at": time.time(),
    }

def format_xhs_card_context_text(card: dict[str, Any]) -> str:
    if not isinstance(card, dict):
        return ""
    title = str(card.get("title") or "小红书笔记").strip()
    author = str(card.get("author") or "").strip()
    likes = str(card.get("likes") or "").strip()
    note_type = str(card.get("note_type") or "").strip().lower()
    desc = str(card.get("desc") or card.get("excerpt") or "").strip()
    comments = card.get("comments") or []
    images = card.get("images") or []
    fetched = bool(card.get("fetched", True))

    header = (
        "[小红书笔记卡片 · 已自动抓取完整内容，无需再联网读取链接]"
        if fetched
        else "[小红书链接（未能抓取完整正文，仅保留标题/链接）]"
    )
    lines = [header, f"标题：{title}"]
    meta_parts = []
    if author:
        meta_parts.append(f"作者：{author}")
    if likes and likes != "0":
        meta_parts.append(f"赞：{likes}")
    if note_type == "video":
        meta_parts.append("类型：视频帖（附图为封面）")
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    if desc:
        lines.append(f"正文：{desc[:900]}")
    if comments:
        lines.append("热门评论：")
        for idx, c in enumerate(comments[:6], 1):
            lines.append(f"{idx}. {c.get('author') or '路人'}：{c.get('content') or ''}")
    if images:
        lines.append(f"（已附带 {min(3, len(images))} 张原帖配图）")
    if not fetched and card.get("fetch_note"):
        lines.append(f"说明：{card['fetch_note']}")
    return "\n".join(lines)
