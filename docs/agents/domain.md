# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`GLOSSARY.md`** at the repo root, or
- **`GLOSSARY-MAP.md`** at the repo root if it exists: it points at one `GLOSSARY.md` per context. Read each one relevant to the topic.
  This repo is multi-context: core (`GLOSSARY.md`, `docs/adr/`) and Visitor
  Lounge (`AionsHome-Visitor-Lounge/GLOSSARY.md`,
  `AionsHome-Visitor-Lounge/docs/adr/`).
- **`docs/adr/`**: read ADRs that touch the area you're about to work in. In multi-context repos, also check each context's own ADR directory: system-wide and core decisions live in the root `docs/adr/`, while the Visitor Lounge keeps its decisions in `AionsHome-Visitor-Lounge/docs/adr/`.
- **`docs/providers.md`**: read before adding or auditing any external capability (chat / tts / asr / image / embedding / search). The accepted decision record is `docs/adr/0001-capability-provider-layer.md`.

If any of these files don't exist, **proceed silently**. Don't flag their absence; don't suggest creating them upfront. The `/domain-modeling` skill (reached via `/grill-with-docs` and `/improve-codebase-architecture`) creates them lazily when terms or decisions actually get resolved.

## File structure

Single-context repo (most repos):

```
/
├── GLOSSARY.md
├── docs/adr/
│   ├── 0001-event-sourced-orders.md
│   └── 0002-postgres-for-write-model.md
└── src/
```

Multi-context repo (presence of `GLOSSARY-MAP.md` at the root):

```
/
├── GLOSSARY-MAP.md
├── GLOSSARY.md                        ← core context
├── docs/adr/                          ← system-wide and core decisions
├── aion-chat/
└── AionsHome-Visitor-Lounge/
    ├── GLOSSARY.md                    ← Visitor Lounge context
    └── docs/adr/                      ← Visitor Lounge decisions
```

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `GLOSSARY.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-0007 (event-sourced orders), but worth reopening because…_
