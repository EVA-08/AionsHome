# ADR 0002: Grok-only chat deployment, hidden provider catalog

- Status: accepted
- Date: 2026-12-14
- Related: ADR 0001

## Context

The operator wants to run the companion chat on a single foreign model
(xAI Grok) for cost and content reasons, without maintaining Gemini, Vertex,
Codex CLI or Antigravity ACP credentials. The provider layer already supports
OpenAI-compatible custom routes, so Grok and most Chinese vendors need no new
adapter. Two things were missing for a single-provider deployment:

1. `default_model_key()` ignored `models.defaults.chat` and always returned the
   first built-in model, which is normally Gemini.
2. Even when the configured catalog was empty or filtered, `ModelCatalog`
   merged a hard-coded five-model Gemini mirror, so Gemini keys reappeared in
   some views.

The operator also accepted an observational risk: explicit adult roleplay
(B-level) is a product requirement, xAI's acceptable-use policy does not ban
fictional adult content outright, but the API's real refusal rate is unknown
and there is deliberately **no** automatic fallback.

## Decision

1. Add `models.visible_providers`, an optional allowlist applied when the
   effective catalog is composed. Empty keeps historical behaviour; a
   non-empty list hides models whose provider is not named.
2. `default_model_key()` returns `resolve_model_key("")`, so
   `models.defaults.chat` wins over catalog order.
3. When the business layer supplies the complete catalog to `build_registry`,
   `ModelCatalog` does **not** merge the built-in Gemini mirror
   (`include_builtins=False`). The mirror remains only for standalone/tests.
4. Keep the Gemini/Vertex/Codex/ACP adapters in the tree. Hiding is a catalog
   decision, not a deletion; adapters simply report not ready when unconfigured.
5. Connor follows the same operator default instead of silently falling back to
   the first `codex_cli` entry or the `"Codex"` pseudo-model.
6. The repair room is retired from this build (router not registered, home tile
   removed). Its modules remain for a possible future generic executor.

## Consequences

- A new conversation, Connor, and background capabilities use the configured
  Grok route without per-conversation model selection.
- Removing the implicit Codex fallback can surface an "unknown model" error when
  no catalog entry is available; that is preferred over silently starting a
  local CLI the operator asked not to use.
- Sentinels and image generation are independent configured paths. A missing
  `sentinel_api_key` or image-preset key makes those capabilities not ready;
  hiding Gemini does not make them fall back to Gemini.
- Rollback is configuration-only: clear `models.visible_providers`, restore
  `models.defaults.chat`, and the dormant adapters become selectable again.

## Alternatives considered

- **Delete the foreign adapters and built-in models.** Rejected: large test and
  readiness surface, no functional gain, and expensive to reverse.
- **Keep the built-in Gemini mirror.** Rejected: it defeats the allowlist and
  makes hidden models reappear in some views.
- **Add a local/third-party adult-content fallback now.** Deferred: the operator
  chose to observe Grok's real refusal rate first. A fallback route can be added
  later without changing this decision.
