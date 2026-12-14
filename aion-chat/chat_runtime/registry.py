"""Runtime ProviderRegistry factory.

Composed on demand from the effective config snapshot, the secret accessor,
``SystemLogUsageSink`` and the CLI/HTTP transports.  The cache key is the config
generation hash, so a configuration change rebuilds the registry lazily.
"""

from __future__ import annotations

import hashlib
import json

from config import (
    config_snapshot,
    get_secret,
    model_catalog_entries,
    model_config,
)
from generation_control import own_stream
from providers import build_registry
from system_logs import SystemLogUsageSink

from .codex import (
    _acp_adapter_options,
    _codex_adapter_options,
    _codex_cli_event_stream,
    _codex_sentinel_adapter_options,
)

_RUNTIME_REGISTRY = None
_RUNTIME_REGISTRY_GENERATION = None


def _runtime_registry():
    """Build/cache the runtime registry from the current config generation.

    ``providers`` never imports config; the business layer passes a read-only
    snapshot plus the secret accessor at call time.
    """
    global _RUNTIME_REGISTRY, _RUNTIME_REGISTRY_GENERATION

    snapshot = config_snapshot()
    models = model_catalog_entries()
    secret = get_secret("gemini_key")
    generation = hashlib.sha256(
        json.dumps([snapshot, models, secret], sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    def _registry_secret(name: str) -> str:
        # Custom relay keys live on their model config entry, not in the
        # secret store; resolve them by model key.
        if name.startswith("custom_openai:"):
            key = name.split(":", 1)[1]
            entry = model_config(key) or {}
            return str(entry.get("api_key") or "")
        return get_secret(name)

    if _RUNTIME_REGISTRY is None or _RUNTIME_REGISTRY_GENERATION != generation:
        _RUNTIME_REGISTRY = build_registry(
            snapshot,
            _registry_secret,
            models=models,
            generation=generation,
            usage_sink=SystemLogUsageSink(),
            transports={
                # Cancellation closes an in-flight HTTP stream promptly.
                "on_stream": own_stream,
                # The compatibility factory keeps monkeypatched CLI streams
                # observable while still delegating the turn to the adapter.
                "cli": {
                    "codex_cli": _codex_cli_event_stream,
                    "codex_sentinel": _codex_cli_event_stream,
                },
                "codex": _codex_adapter_options(),
                "codex_sentinel": _codex_sentinel_adapter_options(),
                "acp": _acp_adapter_options(),
            },
        )
        _RUNTIME_REGISTRY_GENERATION = generation
    return _RUNTIME_REGISTRY
