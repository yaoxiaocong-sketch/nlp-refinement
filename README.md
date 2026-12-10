# NLP-refinement

Run a human-only review from a terminal in the project to examine.

```sh
nlp-refinement-controller start
nlp-refinement-controller status
nlp-refinement-controller resume
```

The same commands back the Codex Plugin Skill `$nlp-review-propose`. Invoking the Skill alone shows four actions: start a review, view progress or results, resume a review, or view restricted-file records. An explicit action runs directly. Status lists existing batches by ID, creation time and status. When several batches can resume, choose a listed batch in the Skill or run `nlp-refinement-controller resume BATCH_ID` in the terminal. A completed review with zero findings shows its counts. Human decisions concern final assessed proposals. Start reviews all AUTO assets from nl-artifact-policy/v1. Recognized assets over 1,000,000 bytes or outside strict UTF-8 are reported separately. The maintainer can inspect grouped restriction events across projects in the local ledger with `nlp-refinement capability-review status`.

One batch role reviews the snapshot-bound items. The next role receives validated findings and proposes precise edits. An independent assessor sees the committed draft, original evidence and snapshot. The foreground CLI runs a fresh Codex exec context for each phase. The root checks the response, current files and ledger before advancing. Execution permissions come from the invoking environment.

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

In a new Codex session, use `$nlp-refine-setup` to preview and confirm the pinned CLI installation. For a terminal-only installation, install `nlp-refinement-cli==0.18.0` from PyPI. Verify that `nlp-refinement-controller runtime-identity` reports version `0.18.0`, the intended executable and interface `nlp-refinement-batch-codex-exec/v1`.

```sh
python3 -m unittest discover -s tests -v
python3 scripts/validate_m0_contract.py
```
