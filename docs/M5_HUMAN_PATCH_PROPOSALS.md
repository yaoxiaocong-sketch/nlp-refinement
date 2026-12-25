# M5 human-only patch proposals

> **Status:** current v6 low-level proposal-adapter reference. The TUI
> workflow composes v6 only after an independent assessment; v5 proposal input
> is not supported.

## From verified finding to recorded proposal

Start a batch with `nlp-refinement-controller start`. The proposal adapter
is internal. The CLI does not accept a user-supplied proposal file.

1. The proposer returns edit intents for accepted findings or explains why
   it cannot draft an edit. The controller binds the draft to the dispatched
   snapshot and materializes the diff.
2. A fresh assessor evaluates the premise and draft. The controller checks
   [the scorecard](M7_FINDING_SEVERITY_AND_PROPOSAL_SCORE.md), the assessment
   and the evidence bindings. A saved draft alone is not a final proposal.
3. [Batch acceptance](../nlp_refinement/batch_workflow.py) calls
   [`ingest_patch_proposal`](../nlp_refinement/patch_proposal_adapter.py)
   only when an assessed proposal exists. Otherwise the member can finish
   without a patch.

The adapter validates the v6 proposal, relative target reference, unified
diff and open finding references for a review-only run in `TRIAGING`.
It records a `patch-proposal` artifact and links it to the findings.
It treats the target reference as data and never applies the diff.
A mismatched observed snapshot prevents recording the proposal.

## Manual application boundary

The human must inspect the patch, compare it against their current worktree,
and apply it with their own chosen editor or version-control workflow. Such
application is outside this plugin's authority and evidence chain. In
particular, M5 does not claim that the proposal applies cleanly, preserves
metadata, passes tests, or resolves the linked finding.
