# TUI-native review → proposal decision

> **Historical decision.** This document describes the released TUI-root
> architecture. The approved successor is
> [Host-owned foreground controller](HOST_OWNED_CONTROLLER_DECISION.md).
> It remains here only to explain historical receipts and must not be used as
> the current implementation or release specification.

## Status

The original selection design was implemented and released in `v0.12.2`. The manual TUI acceptance and
release-candidate receipts are recorded in
`docs/TUI_NATIVE_REVIEW_PROPOSE_ACCEPTANCE.md`. The documented limits on
host-enforced role binding, child cwd observability, and per-child sandbox
isolation remain unchanged.

**Current-policy supersession:** `nl-artifact-policy/v1` now replaces the
selection UX in this document. `start` automatically creates a Batch for all
AUTO artifacts; it reports but never offers to include RESTRICTED artifacts.
The historical selection statements and receipts below are retained only as
evidence for the prior interface, not as a description of the current start
behavior.

## Goal

Provide an explicit project Skill with two user entries:

```text
$nlp-review-propose start
$nlp-review-propose resume
```

The TUI root classifies NL artifacts under the versioned policy, creates a
Batch and one run per AUTO
artifact, then serially delegates to three distinct native child contexts:

```text
root → reviewer child → verified ledger facts → proposer child → draft gate
     → assessor child → v6 composition gate → human review
```

`start` reports any RESTRICTED artifacts as factual notices, then creates a
Batch for every AUTO artifact. The normal path runs without another user
command unless a defined stop condition occurs.

## Non-goals

- No target-artifact write, diff application, testing of a proposed diff, or
  target-worktree repair.
- No Plugin-launched app-server, host controller, external daemon, MCP bridge,
  or Dispatcher dependency.
- No claim that a custom child role creates a separate OS sandbox.
- No revival of a disconnected child context or its private transcript.

## Roles and authority

| Actor | Authority | Output |
| --- | --- | --- |
| TUI root | Policy-driven AUTO batching, serial delegation, schema gates, user-facing summary | Native-child final output routed to the Plugin adapters |
| `reviewer` generic TUI child | Read the snapshot-bound artifact and generated reviewer contract | Exactly one `review-result/v5` JSON object |
| Plugin adapters and StateStore | Inventory, Batch/run persistence, snapshot checks, schema checks, findings and artifacts | Immutable ledger facts and bounded status |
| `proposer` generic TUI child | Read the same snapshot-bound artifact, validated handoff facts, and generated proposer contract | Exactly one unpersisted `proposal-draft/v2` edit-intent JSON object; root deterministically materializes its unified diff |
| `proposal-assessor` generic TUI child | Read one root-validated draft, accepted evidence, and generated assessor contract | Exactly one unpersisted `proposal-assessment/v1` JSON object with an ID distinct from the proposer |
| Human | Resolves prompts, maintains policy capability decisions, reads and manually applies any proposal | Explicit decision |

The root never passes the reviewer's private conversation to the proposer.
It only supplies a `ProposalHandoff` assembled from accepted StateStore data.

## Required invariants

1. Every AUTO artifact has one `run_id`, stored relative path, and
   SHA-256 snapshot.
2. A proposer is created only after review JSON is schema-valid, the snapshot
   still matches, and the review artifact plus findings are atomically stored.
3. The handoff contains the run ID, relative path, snapshot hash, review
   artifact ID, and only open validated findings.
4. A final v6 proposal is composed only after a draft and independent assessment
   both bind to the handoff review artifact, open finding IDs, and snapshot; the
   assessor ID must differ from the proposer ID.
5. Draft and assessment are transient protocol inputs: they are never ledger
   artifacts. Only a final v6 proposal that passes the existing adapter is
   persisted.
6. Every accepted proposal asserts `no_target_write_attestation: true` and is
   evidence for human review, never an instruction to apply a target change.
7. `resume` first resolves a retained target project root from a verified immutable
   anchor in the owner-local ledger, then reconstructs work only from the Batch manifest, run, accepted
   findings, review artifact, and current hash check. It starts fresh proposer
   and assessor children for an unfinished proposal phase; it never restores
   transient child output.
8. For a changed artifact, root submits the recomputed SHA-256 to the existing
   StateStore `resume` transition, which persists `SNAPSHOT_STALE`; no old
   review or proposal is silently reused.
9. Before every generic child creation, root obtains one complete,
   root-verified inline contract and phase handoff from the resolved CLI and
   passes its generated prompt verbatim. The child receives no ledger path or
   contract-retrieval command. After creation returns a thread ID, root creates a
   `tui-child-dispatch-receipt/v2` that binds the exact submitted prompt's
   SHA-256 and UTF-8 byte count to the inline handoff SHA-256, contract SHA-256,
   role, and thread ID. No child output is accepted and no dependent phase may
   start without this receipt. Root asks the bounded
   `tui-record-generated-dispatch-receipt` adapter to generate and persist the receipt before transient cleanup; the
   content-free event remains queryable through `tui-child-dispatch-receipts`.
   The receipt is root-attested protocol evidence;
   it is not host-enforced interception, native role binding, or sandbox proof.
   Role `.toml` files remain human-reviewable specifications, not evidence of
   host-enforced child-role loading.

## Compatibility boundary

The review-result/v5 contract remains the current reviewer wire contract until
a separately approved review-schema replacement. The proposal contract is
current-only: `patch-proposal-result/v6` is the sole accepted final proposal
shape and no v5 proposal reader is retained.

## Implementation surface

| Surface | Required feature work |
| --- | --- |
| `nlp_refinement/tui_workflow.py` | Run disposition, ledger-derived target locator and resumable-Batch queries, handoff builder, and child-contract generator |
| `nlp_refinement/development_runtime.py` | Development-only absolute CLI identity and capability binding; no PATH search or installation |
| `nlp_refinement/state_store.py` | Read-only project-scoped and active-Batch recovery queries needed by the workflow module |
| `nlp_refinement/refine.py` | Narrow internal CLI/query adapters only if the Skill cannot call the module safely otherwise |
| `nlp_refinement/tui_workflow.py` child-contract generator | Sole role-specific contract source for the three generic child contexts |
| `.agents/skills/nlp-review-propose/` | Explicit-only TUI procedure, policy notices, gates, resume behavior, maintenance UX, and summary format |
| `tests/` and fixtures | Deterministic protocol and recovery coverage; separate manual TUI evidence |

## Known runtime limitation

Native child contexts may be distinct conversation contexts while inheriting
the parent session's sandbox and approval policy. The feature therefore uses
role instructions, adapter boundaries, schema gates, and ledger evidence for
the no-target-write policy. It must not describe those measures as per-child
OS sandbox enforcement.

The currently observed generic TUI child-creation path does not provide a
verified `role_id`, role-file source, or child cwd parameter. Workflow location
authority instead comes from the resolved absolute CLI plus explicit state,
project, and transient-root paths; cwd is diagnostic-only and is recorded as
`unverified` when the host does not expose it. Therefore this feature calls its three independent contexts `reviewer`, `proposer`, and
`proposal-assessor` logical roles. A future host receipt that proves a native
role binding may strengthen that claim; it is not a prerequisite for the
protocol gates described here.

## Dispatch-fidelity limitation and operating rule

The Plugin exposes `build_child_dispatch_receipt` as the deterministic protocol
check for a generated bootstrap and the exact text a root says it submitted.
The current TUI tool surface has `create_thread` but no Plugin-owned dispatch
interceptor, middleware, or callback that can force every host call through
that helper. Consequently, the Skill requires the TUI root to perform the same
comparison and retain the versioned receipt for every child. The root writes
only the closed, content-free receipt fields to the existing run-event ledger
before scratch cleanup. A missing or
mismatched receipt is a protocol failure: the run is `BLOCKED`, its output is
not accepted, and no later child is created.

This is the strongest measure available without introducing a host-owned
controller. It makes a discrepant root action detectable and blocks its
protocol effects, but it does not prove that the host loaded a `.toml` role,
used a particular cwd, or enforced a child-specific sandbox. A future
host-owned adapter could add interception; it would be a separately authorized
architecture change rather than an implied property of this TUI-native design.

