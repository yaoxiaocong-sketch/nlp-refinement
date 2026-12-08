# M7 Finding Severity and Proposal Score

> **Status:** current v5/v6 scoring reference. The TUI workflow uses these
> semantics through validated contracts and exposes no separate user entrypoint.

The current protocol preserves `origin_severity` and `effective_gate`, and adds
`evidence_confidence`, `impact_scope`, and `claim_status`. Severity describes
consequence if true; it is not evidence strength. P0 is blocking with E2/E3
evidence, P1 is never recordable only, P2 is never blocking, and P3 is always
recordable. E1 requires an inferred claim, E2 a direct static or observed
runtime claim matching its evidence plane, and E3 a corroborated hybrid claim.

A proposal must bind to an open finding, its invariant, and existing evidence;
it must state its review-only authority, verification and regression plans,
risks, alternatives, and unverified claims. Its named assessor must differ
from the proposer, cite linked evidence, and retain `unverified` runtime
effectiveness. `assessor_id` is an auditable declaration, not proof that the
assessor was an independent person or Agent.

The scorecard totals 100: coverage 20, causal 20, scope 15, verification 15,
regression 10, evidence 10, alternatives 5, clarity 5. `recommend` requires
70 overall plus causal 12, verification 10, and evidence 7. A recommendation
is for human inspection only; it cannot close or lower the finding.

The independent assessor first checks the premise of the recorded finding,
then the proposed edit. A material fact missing from the handoff calls for
`needs-user-decision` with that fact named first. Evidence contradicting the
premise calls for `not-recommended`. A clearer edit alone does not establish
the original defect. A directly supported textual defect can receive
`recommend` even when the change's runtime effectiveness remains unverified.

The assessor reports `premise_status` for the recorded finding's exact claim.
On a supported premise the assessor chooses a recommendation and gives its reason.
On an unresolved premise it supplies the precise fact to verify, and the root
records `needs-user-decision`. On a contradicted premise it identifies the
contrary evidence, and the root records `not-recommended`. For these two
branches a redundant valid recommendation is retained only as a model observation
in the acceptance receipt. Each receipt binds the premise, decision source,
model recommendation (if present), and final disposition to the run and finding.
Scores, snapshot binding, and whole-phase validation still apply.
