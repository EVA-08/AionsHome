# ADR 0001: Capability-first provider layer

- Status: accepted
- Date: 2026-12-12
- Related: #8, #10, #49 (P3), #61

## Context

Before P3, chat/TTS/ASR/image/embedding/search each created their own HTTP
clients and retry/error text, chat dispatch was an `if provider == …` chain
inside `ai_providers.py`, CLI providers started subprocesses from the caller
module, and the model catalog existed only as a mutable `config.MODELS` dict
that adapters and settings had to refresh by hand. There was no single place to
audit external calls, normalize failures or record usage.

## Decision

1. `aion-chat/providers/` is the only external-call layer. It is split by the
   six capabilities; each supplier is an adapter. `providers` never imports
   `config`, opens I/O at import, or starts subprocesses at import.
2. `ProviderRegistry` is the single runtime composition seam
   (`build_registry`), taking a config snapshot, a secret getter, probes and
   injectable transports. It owns readiness (`enabled/ready/reason`), capability
   defaults and **explicit** fallback.
3. The Model Catalog is composed on demand from the effective config snapshot
   (`BUILTIN_MODELS` + ACP catalog + custom routes + `models.defaults`).
   `config.MODELS`, `refresh_custom_models` and the import-time `DEFAULT_MODEL`
   constant are removed. Consumers use `model_config`,
   `model_catalog_entries`, `visible_models`, `default_model_key` and
   `resolve_model_key`.
4. All HTTP adapters share `HttpJsonClient`; CLI adapters share `CliTransport`.
   Failures normalize to `ProviderError` categories with secret-redacted
   messages.
5. `UsageSink` records one entry per Registry-boundary attempt. The business
   side implements `SystemLogUsageSink` and opens one `provider_call` scope per
   attempt, so explicit fallback attempts each produce a system-log entry.
6. Old entry points remain as thin compatibility delegates; their signatures,
   visible output, error strings, cache/album behavior and usage `meta` keys do
   not change. Process/environment helpers that must remain (FFmpeg, Codex
   discovery/environment, CLI event bridging) live in `ai_runtime.py`, not in
   the old AI provider module.

## Consequences

- Auditing external calls means reading `providers/` only.
- New providers are added as adapters in a capability subpackage plus registry
  wiring; callers and the model catalog do not need transport branches.
- Business modules still own prompts, attachments, caching and compatibility
  surfaces, so the migration stays zero-behavior-change for callers.
- The catalog is recomputed from the snapshot; there is no separate refresh
  step to forget.
