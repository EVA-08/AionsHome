from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import config
from expressive_voice_markup import LEGACY_OPEN, OPEN, VOICE_SPAN
from providers import ProviderError, build_registry
WEB_SEARCH_CMD_PATTERN = re.compile(r"\[WEB_SEARCH\s*[：:]\s*([^\]]+)\]", re.IGNORECASE)
WEB_EXTRACT_CMD_PATTERN = re.compile(r"\[WEB_EXTRACT\s*[：:]\s*([^\]]+)\]", re.IGNORECASE)
_WEB_CMD_START_RE = re.compile(
    rf"(?P<voice>{OPEN}|{LEGACY_OPEN})|"
    r"(?:\[|［|【)\s*(?:(?:WEB_SEARCH|WEB_EXTRACT|MEMORY_SEARCH|SELFIE|DRAW)\s*[：:]|BAND_VIBRATE\s*:"
    r"|BAND_NOTE_(?:SINGLE|CALL)\s*[：:]|APP_(?:LOCK|TEMP_UNLOCK|UNLOCK)\s*:"
    r"|DEVICE_(?:LOCK|TEMP_UNLOCK)\s*:|DEVICE_UNLOCK"
    r"|(?:COME_HOME|LOOK_AT_ME)\s*:"
    r"|拍拍抱枕:|[：:]*\s*PAT\s*[：:]+|小游戏\s*[：:]|小家氛围\s*[：:]|桌面互动\s*[：:])",
    re.IGNORECASE,
)
_MAX_QUERIES = 3
_MAX_EXTRACT_URLS = 3


# Public compatibility exception.  Provider failures keep their precise
# category (Config/Auth/RateLimit/Timeout/Upstream/Cancelled) and every one is
# also an instance of this alias, so existing callers can keep catching it.
TavilyError = ProviderError


def tavily_api_key() -> str:
    """Resolve the Tavily key through the shared secret accessor.

    ``TAVILY_API_KEY`` is part of the store's environment allowlist, so this
    deliberately has no separate env fallback of its own.
    """
    return config.get_secret("tavily_api_key").strip()


def is_web_search_available() -> bool:
    return config.integration_enabled("tavily", default=True) and bool(tavily_api_key())


def clean_web_command_text(text: str) -> str:
    cleaned = WEB_SEARCH_CMD_PATTERN.sub("", text or "")
    cleaned = WEB_EXTRACT_CMD_PATTERN.sub("", cleaned)
    return cleaned.strip()


def format_tavily_context(payload: dict, *, kind: str = "search", max_chars_per_item: int = 700) -> str:
    if not isinstance(payload, dict):
        return "【联网搜索结果】\n系统没有收到有效结果。"

    title = "联网搜索结果" if kind == "search" else "网页读取结果"
    lines = [f"【{title}】"]
    query = _clean_text(payload.get("query"))
    if query:
        lines.append(f"查询：{query}")

    answer = _clean_text(payload.get("answer"))
    if answer:
        lines.append(f"简短答案：{_truncate(answer, max_chars_per_item)}")

    results = payload.get("results")
    if not isinstance(results, list):
        results = []

    for idx, item in enumerate(results[:5], start=1):
        if not isinstance(item, dict):
            continue
        item_title = _clean_text(item.get("title")) or _clean_text(item.get("url")) or f"结果 {idx}"
        url = _clean_text(item.get("url"))
        date = _clean_text(item.get("published_date"))
        if kind == "extract":
            snippet = _clean_text(item.get("raw_content") or item.get("content"))
        else:
            snippet = _clean_text(item.get("content") or item.get("snippet") or item.get("description"))
        lines.append("")
        lines.append(f"{idx}. {item_title}")
        if url:
            lines.append(f"URL：{url}")
        if date:
            lines.append(f"发布时间：{date}")
        if snippet:
            lines.append(f"内容：{_truncate(snippet, max_chars_per_item)}")

    failed = payload.get("failed_results")
    if isinstance(failed, list) and failed:
        lines.append("")
        lines.append(f"未成功读取：{len(failed)} 个来源")

    usage = payload.get("usage")
    if isinstance(usage, dict) and usage.get("credits") is not None:
        lines.append("")
        lines.append(f"本次 Tavily credits：{usage.get('credits')}")

    return "\n".join(lines).strip()


def format_web_system_message(actor_name: str, searches: list[str], extracts: list[str]) -> str:
    parts: list[str] = []
    for query in searches[:_MAX_QUERIES]:
        if query.strip():
            parts.append(f"搜索「{query.strip()}」")
    for url in extracts[:_MAX_EXTRACT_URLS]:
        if url.strip():
            parts.append(f"读取网页「{url.strip()}」")
    action = "、".join(parts) if parts else "联网查询"
    return f"{actor_name}发起了联网搜索：{action}"


_RUNTIME_REGISTRY = None
_RUNTIME_REGISTRY_GENERATION = None


def _runtime_registry():
    """Build/cache the search registry from the current config generation.

    ``providers`` never imports config; this business module passes a
    read-only snapshot plus the shared secret accessor at call time.
    """
    global _RUNTIME_REGISTRY, _RUNTIME_REGISTRY_GENERATION

    snapshot = config.config_snapshot()
    secret = config.get_secret("tavily_api_key")
    generation = hashlib.sha256(
        json.dumps([snapshot, secret], sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    if _RUNTIME_REGISTRY is None or _RUNTIME_REGISTRY_GENERATION != generation:
        _RUNTIME_REGISTRY = build_registry(
            snapshot,
            config.get_secret,
            generation=generation,
        )
        _RUNTIME_REGISTRY_GENERATION = generation
    return _RUNTIME_REGISTRY


async def tavily_search(query: str, *, max_results: int = 5, timeout: float = 30.0) -> dict[str, Any]:
    result = await _runtime_registry().search().search(
        query, max_results=max_results, timeout=timeout
    )
    return dict(result.raw)


async def tavily_extract(url: str, *, query: str = "", timeout: float = 30.0) -> dict[str, Any]:
    result = await _runtime_registry().search().extract(
        url, query=query, timeout=timeout
    )
    return dict(result.raw)


async def run_web_commands(searches: list[str], extracts: list[str]) -> list[str]:
    contexts: list[str] = []
    for query in [item.strip() for item in searches if item.strip()][:_MAX_QUERIES]:
        payload = await tavily_search(query)
        contexts.append(format_tavily_context(payload, kind="search"))
    for url in [item.strip() for item in extracts if item.strip()][:_MAX_EXTRACT_URLS]:
        payload = await tavily_extract(url)
        contexts.append(format_tavily_context(payload, kind="extract", max_chars_per_item=1200))
    return contexts


class WebCommandStreamFilter:
    """Suppress hidden tool tags from streamed UI and TTS chunks."""

    def __init__(self):
        self._pending = ""
        self._in_command = False

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        buf = self._pending + chunk
        self._pending = ""
        out: list[str] = []

        while buf:
            if self._in_command:
                ends = [pos for pos in (buf.find("]"), buf.find("］"), buf.find("】")) if pos >= 0]
                end = min(ends) if ends else -1
                if end < 0:
                    return "".join(out)
                buf = buf[end + 1:]
                self._in_command = False
                continue

            match = _WEB_CMD_START_RE.search(buf)
            if match:
                out.append(buf[:match.start()])
                if match['voice']:
                    voice = VOICE_SPAN.match(buf, match.start())
                    if not (voice['close'] or voice['legacy_close']):
                        self._pending = buf[match.start():]
                        return "".join(out)
                    buf = buf[voice.end():]
                    continue
                buf = buf[match.end():]
                self._in_command = True
                continue

            keep = _possible_command_prefix_len(buf)
            if keep:
                out.append(buf[:-keep])
                self._pending = buf[-keep:]
            else:
                out.append(buf)
            break

        return "".join(out)

    def flush(self) -> str:
        pending = self._pending
        self._pending = ""
        if VOICE_SPAN.match(pending):
            return ""
        if self._in_command:
            self._in_command = False
            return ""
        return pending


def _clean_text(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _truncate(text: str, max_chars: int) -> str:
    max_chars = max(80, int(max_chars or 700))
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "..."


def _possible_command_prefix_len(text: str) -> int:
    voice_prefix = re.search(r'[\[【［]语(?:音\s*)?$', text)
    if voice_prefix:
        return len(voice_prefix[0])
    # Keep an incomplete memory tag even when whitespace arrives in its own chunk.
    memory_prefix = re.search(r"[\[［【]\s*([A-Za-z_]*)\s*$", text)
    if memory_prefix and "MEMORY_SEARCH".startswith(memory_prefix.group(1).upper()):
        return len(text) - memory_prefix.start()
    pat_prefix = re.search(r"[\[［【]\s*[：:]*\s*([A-Za-z]*)\s*$", text)
    if pat_prefix and "PAT".startswith(pat_prefix.group(1).upper()):
        return len(text) - pat_prefix.start()
    memory_probes = tuple(
        f"{opening}{spacing}MEMORY_SEARCH{colon}"
        for opening in ("[", "［", "【")
        for spacing in ("", " ")
        for colon in (":", "：")
    )
    probes = (
        "[WEB_SEARCH:", "[WEB_SEARCH：", "[WEB_EXTRACT:", "[WEB_EXTRACT：",
        "[BAND_VIBRATE:", "[SELFIE:", "[DRAW:",
        "[BAND_NOTE_SINGLE:", "[BAND_NOTE_SINGLE：",
        "[BAND_NOTE_CALL:", "[BAND_NOTE_CALL：",
        "[APP_LOCK:", "[APP_TEMP_UNLOCK:", "[APP_UNLOCK:",
        "[DEVICE_LOCK:", "[DEVICE_TEMP_UNLOCK:", "[DEVICE_UNLOCK]",
        "[COME_HOME:", "[LOOK_AT_ME:",
        "[拍拍抱枕:", "[PAT:", "[PAT：", "[小游戏:", "[小游戏：",
        "[小家氛围:", "[小家氛围：",
        "[桌面互动:", "[桌面互动：",
    ) + memory_probes
    max_len = min(len(text), max(len(item) for item in probes) - 1)
    upper = text.upper()
    for size in range(max_len, 0, -1):
        suffix = upper[-size:]
        if any(probe.upper().startswith(suffix) for probe in probes):
            return size
    return 0
