"""Normalized search/extract results.

Providers return structured items while keeping the raw upstream payload so
the existing search business layer (``format_tavily_context``) can render the
exact same context it did before the migration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = ["SearchItem", "SearchResult", "ExtractResult"]


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _score(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class SearchItem:
    title: str = ""
    url: str = ""
    content: str = ""
    raw_content: str = ""
    published_date: str = ""
    score: float | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "SearchItem":
        return cls(
            title=_text(value.get("title")),
            url=_text(value.get("url")),
            content=_text(value.get("content") or value.get("snippet") or value.get("description")),
            raw_content=_text(value.get("raw_content")),
            published_date=_text(value.get("published_date")),
            score=_score(value.get("score")),
            raw=dict(value),
        )


def _items(payload: Mapping[str, Any]) -> tuple[SearchItem, ...]:
    results = payload.get("results")
    if not isinstance(results, list):
        return ()
    return tuple(
        SearchItem.from_mapping(item)
        for item in results
        if isinstance(item, Mapping)
    )


def _failed(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    failed = payload.get("failed_results")
    if not isinstance(failed, list):
        return ()
    return tuple(item for item in failed if isinstance(item, Mapping))


def _usage(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    usage = payload.get("usage")
    return dict(usage) if isinstance(usage, Mapping) else {}


@dataclass(frozen=True)
class SearchResult:
    query: str = ""
    answer: str = ""
    items: tuple[SearchItem, ...] = ()
    failed_results: tuple[Mapping[str, Any], ...] = ()
    usage: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "SearchResult":
        return cls(
            query=_text(payload.get("query")),
            answer=_text(payload.get("answer")),
            items=_items(payload),
            failed_results=_failed(payload),
            usage=_usage(payload),
            raw=dict(payload),
        )


@dataclass(frozen=True)
class ExtractResult:
    items: tuple[SearchItem, ...] = ()
    failed_results: tuple[Mapping[str, Any], ...] = ()
    usage: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ExtractResult":
        return cls(
            items=_items(payload),
            failed_results=_failed(payload),
            usage=_usage(payload),
            raw=dict(payload),
        )
