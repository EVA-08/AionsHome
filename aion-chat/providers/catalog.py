"""Model catalog: the single source of model-key metadata.

The catalog accepts a read-only mapping (the runtime passes the secret-free
``config.model_catalog_entries()`` view) and merges it over the built-in Gemini
entries. ``legacy_view()`` preserves the historical dict shape for compatibility
tests; there is no mutable ``config.MODELS`` view any more.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

from .errors import ConfigError

__all__ = ["ModelInfo", "ModelCatalog", "BUILTIN_GEMINI_MODELS", "SECRET_FIELDS"]

# Mirrors config.BUILTIN_MODELS for provider == "gemini".  Kept here so the
# providers package never imports the root config module.
BUILTIN_GEMINI_MODELS: dict[str, dict[str, Any]] = {
    "官3.8h": {"provider": "gemini", "model": "gemini-3.8-flash", "vision": True, "audio": True, "thinking_level": "high"},
    "官hydrogen": {"provider": "gemini", "model": "gemini-4-hydrogen", "vision": True, "audio": True, "thinking_level": "medium"},
    "官neon": {"provider": "gemini", "model": "gemini-4-neon", "vision": True, "audio": True, "thinking_level": "low"},
    "官Argon": {"provider": "gemini", "model": "gemini-4-argon", "vision": True, "audio": True, "thinking_level": "low"},
    "官Carbon": {"provider": "gemini", "model": "gemini-4-carbon", "vision": True, "audio": True, "thinking_level": "low"},
}

SECRET_FIELDS = frozenset({"api_key", "token", "access_token", "secret"})


@dataclass(frozen=True)
class ModelInfo:
    key: str
    provider: str
    model: str
    vision: bool = False
    audio: bool = False
    video: bool = False
    thinking_level: str | None = None
    reasoning_effort: str | None = None
    route_id: str | None = None
    route_name: str | None = None
    disabled: bool = False
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def capabilities(self) -> tuple[str, ...]:
        caps = ["chat"]
        if self.vision:
            caps.append("vision")
        if self.audio:
            caps.append("audio")
        if self.video:
            caps.append("video")
        return tuple(caps)


def _safe_raw(value: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: item
        for key, item in value.items()
        if key not in SECRET_FIELDS and not str(key).endswith("_api_key")
    }


class ModelCatalog:
    def __init__(
        self,
        models: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        include_builtins: bool = True,
    ) -> None:
        # Runtime callers pass the complete effective mapping, so built-ins are
        # already present; ``include_builtins=False`` avoids duplicating them
        # when rendering an already-composed (and possibly filtered) view.
        # Runtime entries always win: the business layer composes the effective
        # catalog (including operator overrides) and passes it in.  The built-in
        # mirror above only fills keys the runtime snapshot does not provide.
        merged: dict[str, Mapping[str, Any]] = (
            dict(BUILTIN_GEMINI_MODELS) if include_builtins else {}
        )
        if models:
            merged.update(models)
        entries: "OrderedDict[str, ModelInfo]" = OrderedDict()
        for key, cfg in merged.items():
            if not isinstance(cfg, Mapping):
                continue
            provider = str(cfg.get("provider") or "").strip()
            model = str(cfg.get("model") or "").strip()
            if not provider or not model:
                continue
            entries[str(key)] = ModelInfo(
                key=str(key),
                provider=provider,
                model=model,
                vision=bool(cfg.get("vision", False)),
                audio=bool(cfg.get("audio", False)),
                video=bool(cfg.get("video", False)),
                thinking_level=(str(cfg["thinking_level"]).strip() if cfg.get("thinking_level") else None),
                reasoning_effort=(str(cfg["reasoning_effort"]).strip() if cfg.get("reasoning_effort") else None),
                route_id=(str(cfg["route_id"]) if cfg.get("route_id") else None),
                route_name=(str(cfg["route_name"]) if cfg.get("route_name") else None),
                disabled=bool(cfg.get("disabled", False)),
                raw=_safe_raw(cfg),
            )
        self._entries = entries

    def __contains__(self, key: object) -> bool:
        return str(key) in self._entries

    def __iter__(self) -> Iterator[str]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: str) -> ModelInfo | None:
        return self._entries.get(str(key))

    def resolve(self, key: str) -> ModelInfo:
        info = self.get(key)
        if info is None:
            raise ConfigError(
                f"未知模型: {key}", provider="", capability="chat", model=str(key)
            )
        return info

    def model_keys(self, *, visible_only: bool = True) -> tuple[str, ...]:
        return tuple(
            key
            for key, info in self._entries.items()
            if not (visible_only and info.disabled)
        )

    def iter_entries(self) -> Iterator[ModelInfo]:
        return iter(self._entries.values())

    def legacy_view(self) -> dict[str, dict[str, Any]]:
        """Return the historical model-dict shape used by compatibility tests.

        Fields and ordering follow the old mapping: provider/model/vision/
        audio/video plus any provider-specific keys (thinking_level,
        reasoning_effort, route metadata).  Secrets are never included.
        """
        view: dict[str, dict[str, Any]] = {}
        for key, info in self._entries.items():
            item = dict(info.raw)
            item.update(
                {
                    "provider": info.provider,
                    "model": info.model,
                    "vision": info.vision,
                    "audio": info.audio,
                    "video": info.video,
                }
            )
            if info.thinking_level is not None:
                item["thinking_level"] = info.thinking_level
            if info.reasoning_effort is not None:
                item["reasoning_effort"] = info.reasoning_effort
            view[key] = item
        return view
