"""One usage record per Registry-boundary provider call."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = ["UsageRecord", "UsageSink", "NullUsageSink", "CollectingUsageSink"]


@dataclass(frozen=True)
class UsageRecord:
    capability: str
    provider: str
    model: str
    started_at: float
    finished_at: float
    latency_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    outcome: str = "success"  # "success" | "error" | "cancelled"
    error_category: str | None = None
    error_message: str | None = None
    trace_label: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class UsageSink(Protocol):
    def record(self, record: UsageRecord) -> None: ...


class NullUsageSink:
    """Default sink; the P3 migration keeps system-log diagnostics unchanged."""

    def record(self, record: UsageRecord) -> None:  # pragma: no cover - trivial
        return None


class CollectingUsageSink:
    """In-memory sink for contract tests."""

    def __init__(self) -> None:
        self.records: list[UsageRecord] = []

    def record(self, record: UsageRecord) -> None:
        self.records.append(record)
