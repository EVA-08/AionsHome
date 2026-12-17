# Provider architecture

`aion-chat/providers/` is the **only external-call layer** for the six
capabilities: chat, TTS, ASR, image, embedding and search. Business modules keep
prompts, segmentation, cache/album policy, attachments and command parsing; they
do not open HTTP/WebSocket connections or start CLI processes themselves.

```
caller
  → chat_runtime (chat entry points: stream_ai, simple_ai_call, …)
    / other business modules (synthesize_text_to_mp3, generate_image, …)
  → ProviderRegistry (readiness, defaults, explicit fallback, UsageSink)
  → Adapter (providers/<capability>/…)
  → external service / local CLI
```

`providers` is import-safe: importing it never reads `config`, opens a socket,
starts a subprocess or writes a file. The business layer composes a registry
from a read-only config snapshot, a `get_secret(name)` callable and optional
probes/transports.

The provider boundary is precise: `providers/` must not import the deleted
legacy business module, `ai_runtime`, or `chat_runtime` (statically or inside a
function). The pre-existing P3 lazy-injection defaults are explicit, documented
exceptions outside P6's scope: `providers/cli.py`, `providers/image/codex.py`
and `providers/image/flowai_session.py` lazily import `codex_image_gen` /
`codex_app_server`. P6's spec only removed the Flow AI → legacy-module edge, so
do not treat these as a pattern for new code. The `chat_runtime` → `memory`
sentinel-vision seam is documented in
`docs/architecture/p6-chat-runtime.md`.

## Capabilities and adapters

| Capability | Adapters | External boundary |
| --- | --- | --- |
| chat | `gemini`, `vertex`, `custom_openai`, `codex_cli`, `antigravity_acp` (+ sentinel Codex profile) | `HttpJsonClient` / injected `CliTransport` |
| tts | `siliconflow`, `edge`, `minimax`, `elevenlabs` | `HttpJsonClient` / `edge_tts` |
| asr | `openai`, `dashscope` | `HttpJsonClient` / WebSocket factory |
| image | `gemini`, `openai_api`, `codex`, `flowai` | `HttpJsonClient` / `CliTransport` |
| embedding | `gemini`, `custom_openai` | `HttpJsonClient` |
| search | `tavily` | `HttpJsonClient` |

Shared root modules: `contracts`, `errors`, `http`, `cli`, `catalog`, `registry`,
`usage`. HTTP adapters share one `HttpJsonClient` (timeouts, retries, SSE, proxy,
URL normalization, secret redaction); CLI adapters share the `CliTransport`
event vocabulary.

### Explicit fallback (`models.fallbacks`)

Chat, ASR, image, embedding and TTS honor an explicit per-capability fallback
list; search has a single Tavily adapter, so its fallback list is deliberately a
no-op. The rule lives in one place (`providers.registry.stream_fallback` /
`call_with_fallback`): Cancelled and BadRequest are never replayed, other
provider failures advance through the configured order, and a streaming
fallback stops after visible output. Every attempt goes through its bound
adapter, so each one records its own `UsageRecord`. An empty list keeps the
pre-fallback call path byte-identical.

TTS keeps the voice prefix as the routing contract; the prefix selects the
primary adapter. Voice ids are provider-specific, so a configured TTS fallback
is only meaningful when the fallback provider accepts the same voice id.

## Model catalog

There is no mutable `config.MODELS` compatibility dict. The effective catalog is
composed **on demand** from the current configuration snapshot:

- `BUILTIN_MODELS` (Gemini/Vertex/Codex),
- the saved ACP catalog (`ANTIGRAVITY_MODELS`, updated by
  `replace_antigravity_models`),
- custom OpenAI-compatible routes (`models.custom_routes`, keys hydrated from
  the secret store by route id),
- `models.defaults` / `models.fallbacks` are consumed by the Registry for
  defaults and explicit fallback only.

Read-only accessors in `config.py`:

| API | Purpose |
| --- | --- |
| `model_config(key)` | Full effective entry for runtime dispatch, including the route API key. |
| `model_catalog_entries()` | Secret-free effective mapping for readiness, settings and display. |
| `visible_models()` | Iterates non-deprecated `(key, cfg)` pairs (secret-free). |
| `default_model_key()` | First visible key; `""` when none is registered. |
| `resolve_model_key(key)` | Legacy `AGY · …` migration, operator default, then first visible key. |
| `is_model_deprecated(key)` | Retired CLI providers/keys. |
| `model_supports_safe_live(key)` | Membership in the effective catalog. |
| `resolve_model_transport_mode(key)` | Always `safe_live`. |

`providers.ModelCatalog` is the same metadata in provider-neutral form
(`ModelInfo`, capabilities, `legacy_view()` for compatibility tests). The
registry resolves `chat(model_key)`, `tts(voice)`, `asr(provider_id)`,
`image(provider_id)`, `embedding()` and `search()`.

### Visible provider allowlist

`models.visible_providers` is an optional operator allowlist for the composed
catalog. An empty list keeps the historical behaviour (every model is
visible). A non-empty list hides every model whose `provider` is not named,
including the built-in Gemini/Vertex/Codex entries and the ACP catalog. The
runtime passes the already-filtered mapping to `ModelCatalog`, so the built-in
Gemini mirror in `providers/catalog.py` is not re-added
(`include_builtins=False`).

`default_model_key()` follows `models.defaults.chat` first, then the first
visible model. Hiding a provider does not delete its adapter: an unconfigured
adapter simply reports not ready. Use this switch for a single-provider
deployment without deleting the provider layer.

## Compatibility entry points

Callers keep importing the old names; these are thin delegates only. Chat
compatibility names live in the `aion-chat/chat_runtime/` business package; the
other capabilities keep their names in their own business modules:

- chat (`chat_runtime`): `stream_ai`, `simple_ai_call`, `call_gemini`,
  `call_vertex`, `call_custom_openai`, `call_custom_openai_completion`,
  `call_codex_cli`, `call_antigravity_acp`, `call_codex_sentinel`,
  `build_multimodal_messages`, `build_gemini_contents`, `CLI_STATUS_PREFIX`,
  `StreamActivity`, think-tag filtering.
- tts: `synthesize_text_to_mp3`, `_request_tts_audio`, `TTSStreamer`.
- asr: `transcribe_audio`.
- image: `generate_image`, `generate_chat_image`, `describe_image_routes`.
- embedding: `get_embedding`.
- search: `tavily_search`, `tavily_extract`, `run_web_commands`.

`chat_runtime` contains no provider branch that selects a transport, no `httpx`
calls, no subprocess calls and no per-adapter `@logged_ai_call` decorators. Its
helpers are split by responsibility (`entrypoints`, `attachments`, `streaming`,
`codex`, `device_context`, `sentinel`, `raw_responses`, `registry`; see
`docs/architecture/p6-chat-runtime.md`). Process/environment helpers that
belong to the business side (Codex environment construction, CLI event
bridging) live in `ai_runtime.py`; the compatibility wrappers call into that
module so the business runtime stays free of those I/O primitives. Codex CLI
discovery is shared through
`providers/codex_paths.py`, so the Flow AI adapter can resolve the script and
`CODEX_HOME` without importing the business layer;
`ai_runtime.find_codex_script` delegates to it. Both entry points use the same
project-local root (`<repo>/Connor-Codex`); see
`docs/architecture/p6-chat-runtime.md` for the deliberate correction. FFmpeg
audio conversion is split by purpose:
ASR PCM normalization belongs to the ASR adapter
(`providers/asr/base.py::to_pcm`), while `ai_runtime.openai_input_audio` is the
chat-attachment conversion and stays in the business layer. There is no
duplicate conversion path.

## Usage logging

Each Registry-boundary attempt records exactly one `UsageRecord` into the
injected `UsageSink`. The business side provides `system_logs.SystemLogUsageSink`
plus a `provider_call(...)` scope per attempt; `record_sent_messages` /
`record_cli_prompt` attach the dispatched prompt to that entry, and explicit
fallback attempts each get their own log entry. System-log/settings views keep
their existing shape (`system_log_id`, usage keys, status, reasoning).

## External-call audit

Production external calls for the six capabilities appear only under
`providers/`:

- `providers/http.py` — `httpx` request/SSE calls (including the shared
  `iter_sse_or_json` used by the official OpenAI image stream).
- `providers/cli.py` and CLI adapters — process transports.
- `providers/codex_paths.py` — Codex CLI discovery (`npm root -g`); no model
  call is issued here.
- `providers/image/flowai_session.py` — Flow AI app-server subprocess,
  upload/download HTTP and polling.
- `providers/asr/dashscope.py` — WebSocket connection.
- `providers/tts/edge.py` — `edge_tts`.

The business modules retain only non-call references: `tts.py` no longer imports
`httpx`; `asr.py` keeps `websockets`/`httpx` names as an injectable factory and
URL validation; `memory.py` owns the shared embedding `httpx.AsyncClient` and
injects it into the registry; `image_gen.py` uses `httpx.URL` for preset
validation; `flowai_image_gen.py` is a compatibility/album shim;
`elevenlabs_tts.py` and `routes/settings.py` list voices through the TTS
adapters. Out-of-scope integrations (location, xhs, Home Assistant, MCP, QQ,
WeChat, Luckin, fund, netease, taobao, ipwho.is, …) are unchanged.

See `docs/adr/0001-capability-provider-layer.md` for the decision record.
