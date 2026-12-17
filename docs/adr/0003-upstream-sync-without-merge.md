# ADR 0003: Upstream sync without merging upstream history

- Status: accepted
- Date: 2026-12-17
- Related: #137, ADR-0001, ADR-0002

## Context

EVA-08/AionsHome is a fork of `death34018-hue/AionsHome`. The fork point is
`bdbe101325dd159d86d245ff20a4a3305007bdaf` (2026-12-07). Since then our fork
completed the capability provider refactor (ADR-0001), the Grok-only visibility
policy (ADR-0002), package splits for chat routes, chatroom routes, autonomy
and camera, and a strict configuration schema. Upstream added four commits on
its own history, last reviewed at
`93edb5cd3fec5b1ca24da923a98e58fc451d319b` (2026-12-14), mixing feature work
with a cleanup-only sync commit.

Merging or cherry-picking upstream directly would collide across the 58
overlapping files, import cleanup deletions that conflict with our structure,
and add a root `pytest.ini` that conflicts with `aion-chat/pytest.ini`. The
operator wants to track upstream features while keeping our architecture and
Grok-only deployment.

## Decision

1. Sync upstream features by manual ports from a pinned upstream revision
   (ledger in `docs/upstream-sync.md`), one feature per sub-issue and
   branch/PR against `main` after `task/grok-only-migration` lands. Do not
   merge upstream history.
2. Port user-visible behavior as upstream intended, including accepted behavior
   changes: user profile budget/cleanup rules, explicit kitchen trigger words,
   Visitor Lounge chat/Aion reception defaults, and desktop companion
   auto-start with the `desktop_presence` capability enabled by default.
3. Keep dormant provider adapters in the tree while continuing to hide them
   through `models.visible_providers` (ADR-0002) when porting Codex/ACP work.
4. Bring or adapt upstream tests with every feature and run the full check
   gate. GUI-only desktop behavior gets unit tests plus a Windows manual
   checklist.
5. Exclude the cleanup-only `93edb5c` deletions and root `pytest.ini`; keep
   `aion-chat/pytest.ini`. Android sync covers source, resources and unit
   tests only; no APK artifacts are committed.

## Consequences

- Each upstream port stays reviewable and revertable in isolation; the ledger
  in `docs/upstream-sync.md` must be updated with the merged PR/commit.
- Future upstream updates require re-evaluating conflicts against our module
  layout; there is no automatic merge path.
- Accepted behavior changes become deliberate product surface and must stay
  reflected in docs and tests when ported.
