# NLP-refinement

Run a human-only review from the project root. New reviews search eligible project files and send matching excerpts to the model. Start only where that sharing is permitted.

```sh
nlp-refinement-controller start
nlp-refinement-controller status
nlp-refinement-controller resume
```

The same commands back the Codex Plugin Skill `$nlp-review-propose`. Invoking the Skill alone shows four actions: start a review, view progress or results, resume a review, or view restricted-file records. An explicit action runs directly. Status lists existing batches by ID, creation time and status. When several batches can resume, choose a listed batch in the Skill or run `nlp-refinement-controller resume BATCH_ID` in the terminal. A completed review with zero findings shows its counts. Human decisions concern final assessed proposals. Start reviews all AUTO assets from nl-artifact-policy/v1. Recognized assets over 1,000,000 bytes or outside strict UTF-8 are reported separately. The maintainer can inspect grouped restriction events across projects in the local ledger with `nlp-refinement capability-review status`.

For interface instructions, distinguish choosing a valid input from forwarding a value supplied by someone else. When the controller safely rejects invalid input and returns an actionable result, the forwarding step need not duplicate its checks. When the caller must choose or construct a valid input, the instructions must provide enough information to do so.

Use `nlp-refinement-controller --brief start` for compact findings and report links. The controller still runs all verification stages and writes the full reports.

The reviewer identifies candidates. Before accepting the review, the controller sends each file's remaining candidates to a fresh, tool-disabled defect verifier. This step receives the claims and evidence without proposed edits or severity ratings. The controller checks quote membership, proof requirements and current snapshots. Only supported findings owned by the NL file reach the proposer. An independent assessor then checks the committed draft and original premise. Execution permissions come from the invoking environment.

### Candidate checks

M0+E is the default. Only an accurate, supported claim about the reviewed file goes directly to independent verification. For other first-pass results, the verifier revisits the relevant instruction in the same response. It can report a new finding about the same problem, explain why no change is needed, or request specific evidence. A replacement has its own identity and must pass the evidence checks and independent verification. The original remains in the review history. A failed independent check does not reinstate an earlier candidate.

The CLI exposes these checks in `candidate_rechecks` and specific requests in `evidence_requests`. A request and a finding can coexist. Reviewers should check whether an external contract already supplies the information before adding instructions. Missing access to a source alone does not establish an instruction defect.

### Evidence for a new review

Run `nlp-refinement-controller start`. New batches use a single M0+E workflow. Before the reviewer proposes candidates, the controller searches eligible project files using filenames and identifiers in the selected artifacts. It first matches project-relative paths or unique bare filenames against the eligible source and contract index. Use a quoted path for spaces or non-ASCII names. If indexing is incomplete, use an exact path such as `./reply.contract.md`. Named files up to 6,500 characters share the lookup budget with symbol matches. Larger files can still supply matching excerpts. The reviewer receives matching excerpts and explicitly supplied source and contract snapshots that fit the remaining packet budget. These references are shared within the reviewer packet. Automatic contract discovery requires a recognizable path such as `contracts/list-v3.md` or `list.contract.md`. Use `--verify-source contract:list-v3.md` for an otherwise unmarked contract. When the reviewer returns candidates, the controller collects matching project evidence before the verifier’s first turn. It uses identifiers and CLI options from the candidates to search source, callers, named contracts and tests. The first verification packet contains the original text and any matching excerpts. This lookup requires no preliminary model judgment. The older `--verify-project` flag remains accepted for compatibility.

For A, eligible Python source can supply a unique top-level entry and up to two direct call edges. The controller parses syntax only. It follows same-module functions and explicit imports, including simple aliases, using the remaining search budget. It does not resolve an unbound callee by choosing a same-named function elsewhere. Dynamic dispatch, runtime overrides, missing modules and code outside parser limits can leave this path incomplete. Ordinary identifier matching remains available. A match does not establish that a protection runs.

If a claim remains unresolved, the verifier can request more evidence within the existing three follow-up turns per artifact. The first lookup and follow-up searches share the same limits. Independent verification uses the collected snapshots. The controller never runs target code. Empty or partial results cannot establish that a branch is impossible. Resume retains the scope saved with the batch.

The fallback search follows named interfaces, direct calls in return statements and declared names such as `order_details_v2` when the reviewed rule identifies both the interface and version. These text matches are leads. A missing field alone cannot identify its producer. A conflicting judgment with cited evidence may be reconsidered once without new excerpts within the same three follow-up turns. This uses a fresh context and bypasses cached decisions. A corrected decision still requires the normal independent check. When the budget is exhausted, the unresolved claim remains visible.

The reviewer lookup and each verifier investigation have separate budgets. Each covers at most 512 candidate files and 8 MB, 16 distinct queries and 16 excerpts totaling at most 48,000 characters. It skips hidden paths, links, common build and dependency trees, unreadable files and detected secrets. The review report lists queries, matched line ranges, evidence hashes, judgments and the stop reason. Status and report export use recorded results. Resume retains the batch's authorization and checks previously used files before advancing.

To supply additional evidence directly, name individual files when starting the batch. Each explicitly selected file is sent in full to the verifier for each file with candidates. Use only material suitable for the model.

```sh
nlp-refinement-controller start --verify-source source:src/status.py --verify-source contract:docs/status.json
```

Supported kinds are `source`, `contract`, `requirement` and `test`. Use up to eight regular project-relative UTF-8 files totaling at most 128,000 bytes. The controller reads them as data and checks their hashes again on resume. Use a new batch to change the evidence selection. A test fixture alone cannot establish that a producer emits the simulated input.

For an observed incident, add `--verify-receipt /absolute/path/to/receipt.json`. The receipt is an owner-supplied account scoped to one target outside the control of the reviewed text. Store the file outside the project, at most 32,000 bytes. Replace the examples below with actual observations and SHA-256 hashes of exact file bytes. Use an empty `source_snapshots` object if no additional files were selected.

```json
{
  "schema": "defect-observation/v1",
  "kind": "owner-observation",
  "target": "AGENTS.md",
  "snapshot_hash": "<target SHA-256>",
  "source_snapshots": {"src/status.py": "<source SHA-256>", "docs/status.json": "<contract SHA-256>"},
  "version": "1.2.3",
  "conditions": "Same project and batch after restart",
  "observed_input": "Status returned three report paths",
  "observed_result": "The final answer included two links"
}
```

Use `isolated-experiment` for simulated runs. The controller verifies file bindings. The maintainer attests to the observations. The review report records the scope, evidence references, counterchecks and outcomes. `defect_counts` describes pre-proposal decisions, while `review_counts` reflects the final findings and proposals. Unresolved claims appear under `pending_verification`. Only an identical group of independently confirmed refutations can supply a cached first pass within the project. Owner receipts require a fresh judgment. Older batches keep their original records.

A decisive first pass triggers one fresh, tool-disabled reconstruction per artifact. It receives the original claims and evidence without the previous judgment. The controller checks the expectation, trigger, execution path, residual risk after protection and outcome. Conflicting conclusions stay pending. A cache hit still requires this reconstruction. Disputed entries are superseded without rewriting the historical report. Separate contexts can make the same reasoning error.

For a conditional finding, establish a reachable producer state and trace the reviewed instructions through applicable exceptions to their logical consequence. A claim that an incident actually happened needs the input and final result from the same owner observation. The review records the proof scope and the controller decision before independent reconstruction. Historical batches retain their original evidence.

Protection may block the consequence completely, leave a specific path open, be absent within the checked scope, or remain unknown. The last case stays pending. The narrower `runtime-unknown` status covers an explicit instruction defect with uncertain external safeguards. It requires citations to the target rule for expectation, path and consequence. The report identifies this limitation.

For history lookup, import a `defect-observation/v2` receipt in the original batch. Keep all v1 fields and add nonempty strings `run_id`, `component`, `runtime_sha256` (lowercase hex digest of the runtime file), `interface_result` and `persisted_result`. Keep the final user-visible result in `observed_result`. In a later batch use the same selected sources and supply the following pair instead of a receipt.

```sh
nlp-refinement-controller start --verify-history 1.2.3 --verify-runtime /absolute/path/to/runtime
```

The controller hashes the file without executing it. This checks the owner's stated file identity. It cannot attest which process produced the observation. Only retained primary v2 receipts from the same project with matching target, snapshots, version and runtime digest qualify. More than four distinct matches stop selection. Matching observations become part of the new batch's saved evidence and may be sent to the verifier. The verifier must cite one observation consistently. Project investigation repeats the search before reusing any previous refutation.

Proposal reports count changed clauses, conditional and exception markers and reference changes in the edited span. The assessor considers necessity and simpler alternatives. Marker counts are descriptive and carry no automatic score.

Before each turn the root measures the serialized JSON input in Unicode characters. It groups members in inventory order using the 1,048,576-character limit observed with Codex CLI 0.174.0. Review groups also respect the structured-output schema limits. Each group passes the same phase gates. A single oversized input stops locally with `model-input-too-large` and its path. If the CLI returns a smaller character limit, explicit resume uses the recorded bound. Character counts and UTF-8 bytes are retained separately.

If Codex reports a context limit, the controller records `model-context-limit` and stops before the next role. Use `status` to see the failing role, member count and prompt bytes. For a multi-file group, `resume` halves the maximum member count for that role and continues from committed records under the same contract. Further explicit limit failures can reduce it again. A single-file limit identifies the path: if the maintainer chooses to shorten or reorganize that asset, run `resume` to record its changed snapshot and finish pending work, then `start` to review the new snapshot.

The reviewer receives the complete severity and disposition table used by the root validator. Its response has one required key for every file in the current dispatch. Each key holds a review with a nonempty summary and a findings array, which may be empty. The controller supplies these required keys to Codex via `--output-schema` and also checks the raw final JSON. If a dispatched member key repeats with the exact same decoded value, the controller records the repetition and counts the review once. Conflicting values, missing or unknown members, and duplicate keys anywhere else stop acceptance.

For a finding, the primary quote belongs to the proposed edit target. The reviewer identifies every additional necessary quote and its source member. The controller checks each quote against its snapshot. Candidates that require several files go to a fresh reviewer context with the cited documents to examine their scope, precedence and any intermediate transformations. Confirmed cross-file findings carry the verified sources and an explicit editing assumption into the proposal and independent assessment. A changed source blocks downstream acceptance. Status records which files were reviewed together. Files in different review groups have no joint coverage.

For proposals and assessments, each response identifies the dispatched artifact with an attempt-specific member reference and each finding with its finding ID. The root binds the snapshot, review, path and exact draft from the dispatch receipt. The proposer supplies the edit and its rationale. The assessor supplies eight component scores, a recommendation and a reason per finding. The root validates the score ranges, sums the scores and enforces the minimums for a positive recommendation. A high score still permits an independent negative recommendation.

The final result links one Markdown report per stage with accepted records. A clean review links the review report alone. An accepted draft adds the proposal report, and an accepted independent assessment adds the assessment report. Run `nlp-refinement-controller reports BATCH_ID` to rebuild them from the project's ledger. Each report retains the accepted evidence, changes or assessment. A rejection includes a diagnostic; resume explicitly retries the unfinished stage. The no_target_write_attestation describes the human-only protocol. A person decides whether to apply and test any proposed edit.

The two entry points share owner-local state under `~/.codex/nlp-refinement-batch-exec-v2`. Set `NLP_REFINEMENT_STATE_ROOT` for an alternate location outside the target (the controller-specific override also applies to both commands). Old development ledgers require an explicit reset or a new location. See [the integration criteria](docs/WORKFLOW_INTEGRATION_ACCEPTANCE.md).

## Installation and verification

Install the Plugin from the project's Codex marketplace:

```sh
codex plugin marketplace add https://github.com/yaoxiaocong-sketch/nlp-refinement.git
codex plugin add nlp-refinement-cli@nlp-refinement
```

In a new Codex session, use `$nlp-refine-setup` to preview and confirm the pinned CLI installation. For a terminal-only installation, install `nlp-refinement-cli==0.22.0` from PyPI. Verify that `nlp-refinement-controller runtime-identity` reports version `0.22.0`, the intended executable and interface `nlp-refinement-batch-codex-exec/v1`.

```sh
python3 -m unittest discover -s tests -v
python3 scripts/validate_m0_contract.py
```

### V12 verification and maintainer checks

`python3 scripts/lint_evidence.py` checks evidence retrieval and handoff offline using isolated fixtures and a simulated model transport. It checks named sources, contracts, counterevidence, budget limits, stale snapshots, and the actual packets delivered to each role. Required checks that fail, disappear or skip return a nonzero exit code. The M0 contract command runs the same lint in CI. Passing this lint establishes coverage of the fixtures only. Model recall and decision quality require separate live evaluation.

New reviews use V12 within M0+E. The controller resolves citations against the current snapshot. An independent check distinguishes related findings, separate issues and uncertain links. Only confirmed findings enter proposal generation. Existing batches retain their recorded scope.

The commands above work in a public checkout. The following maintainer checks also require private V12 archives under `variants/astra-isolated-20261221/`. These data are excluded from the release. Run live checks only when sharing these isolated samples with the model is authorized.

- `python3 scripts/verify_v12.py` runs local checks and offline replay. A change requiring live acceptance stops without launching models.
- `python3 scripts/verify_v12.py --qualify` tests smaller inputs first and stops at the first miss. Acceptance still requires 44 conditions twice and all eight role tests.
- `python3 scripts/verify_v12.py --live-full` collects the full distribution of model errors. Both live modes report available token counts.
