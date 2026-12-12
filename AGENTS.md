## Agent skills

### Issue tracker

Issues live in GitHub Issues for `EVA-08/AionsHome`. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage roles, label strings unchanged. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: root `GLOSSARY.md` and `docs/adr/`. See `docs/agents/domain.md`.

### Provider architecture

The six capabilities (chat / tts / asr / image / embedding / search) make
external HTTP/CLI/WebSocket calls only inside `aion-chat/providers/`. Callers
keep using the compatibility entry points; the Model Catalog is composed on
demand from the effective config snapshot (`model_config` /
`model_catalog_entries` / `visible_models` / `default_model_key`). Usage is
recorded through `UsageSink` (`SystemLogUsageSink`). See `docs/providers.md`
and `docs/adr/0001-capability-provider-layer.md`.
