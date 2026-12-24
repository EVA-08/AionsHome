## Agent skills

### Issue tracker

Issues live in GitHub Issues for `EVA-08/AionsHome`. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage roles, label strings unchanged. See `docs/agents/triage-labels.md`.

### Domain docs

Multi-context: root `GLOSSARY-MAP.md` points at the core and Visitor Lounge
glossaries; system-wide decisions live in `docs/adr/`, service decisions in the
service's own `docs/adr/`. See `docs/agents/domain.md`.

### Provider architecture

The six capabilities (chat / tts / asr / image / embedding / search) make
external HTTP/CLI/WebSocket calls only inside `aion-chat/providers/`. The chat
business entry is `aion-chat/chat_runtime/` (callers -> `chat_runtime` ->
`providers`); callers keep using the compatibility entry points. The Model
Catalog is composed on demand from the effective config snapshot
(`model_config` / `model_catalog_entries` / `visible_models` /
`default_model_key`). Usage is recorded through `UsageSink`
(`SystemLogUsageSink`). See `docs/providers.md`,
`docs/architecture/p6-chat-runtime.md` and
`docs/adr/0001-capability-provider-layer.md`.

### Testing

Iterate with the affected pytest files from `aion-chat/`; run the full gate
(`scripts/check.ps1` or `scripts/check.sh`, which includes Ruff + Pyright) before
a PR. Static checks alone: `scripts/lint.ps1` or `scripts/lint.sh`. See
`aion-chat/TESTING.md`.
