# NLP-refinement

Review natural-language instructions in a repository, trace findings to evidence and get independently assessed edit proposals. Run the workflow from Codex or a terminal. Applying and testing changes is **human-only**.

**[v0.23.0](https://github.com/yaoxiaocong-sketch/nlp-refinement/releases/tag/v0.23.0)** · [Python package](https://pypi.org/project/nlp-refinement-cli/0.23.0/) · [First review](#first-review) · [Recheck a cross-file candidate](#recheck-a-cross-file-candidate)

The review asks **who makes the decision**. A Skill that chooses an input needs enough information to choose correctly. A Skill that forwards a user-supplied value can rely on the controller to reject invalid input and explain what to do next.

## Install or upgrade

Use Python 3.11 or later. Model-backed reviews require an authenticated Codex CLI on `PATH` with access to `gpt-6.3-astra`. The Plugin supplies the Skills. The Python package supplies the controller.

### Codex Plugin

For a new installation, register the release and install the Plugin.

```sh
codex plugin marketplace add https://github.com/yaoxiaocong-sketch/nlp-refinement.git --ref v0.23.0
codex plugin add nlp-refinement-cli@nlp-refinement
codex plugin list --marketplace nlp-refinement --json
```

Open a new Codex session and run `$nlp-refine-setup`. Review the installation preview, then select a matching existing controller or confirm the pinned installation. See [runtime setup](docs/RUNTIME_BOOTSTRAP.md) for details.

**Upgrading from an older tag?** Run `codex plugin marketplace list` first. Refreshing a pinned marketplace keeps its tag. If `nlp-refinement` points to this repository at an older tag, run `codex plugin marketplace remove nlp-refinement`, repeat the installation commands above and run setup again. Keep custom marketplace sources intact. Upgrading Python alone leaves the Plugin and its registration unchanged.

### Terminal only

In your chosen Python environment, install the pinned CLI and check which controller the shell resolves.

```sh
python3 -m pip install "nlp-refinement-cli==0.23.0"
nlp-refinement-controller runtime-identity
```

Check `distribution_version` for `0.23.0`, `executable` for the intended path and `interface_version` for `nlp-refinement-batch-codex-exec/v1`.

## Review a directory from anywhere

Open Codex in the directory you want to review, enter `$nlp-review-propose` and choose **1 · 开始审查**. The controller defaults to the current directory. To review another directory, name it in the request or use `--target`. Both use the same discovery rules.

```sh
nlp-refinement-controller --target "$HOME/.codex/skills/root-cause-investigator" preview
nlp-refinement-controller --target "$HOME/.codex/skills/root-cause-investigator" start --output tui-final
nlp-refinement-controller --target "$HOME/.codex/skills/root-cause-investigator" status
```

Use the same target for resume, reports and rechecks. Each directory has its own batch history. Keep state outside the target. Preview is local and creates no batch. Start rescans and sends all eligible files and matching project excerpts to the model. Choose a narrow directory you can share.

The controller recognizes standard project artifacts plus SKILL.md and sibling agents/openai.yaml or yml, agents/*.toml and agents/*.md, prompt text in prompts/ trees, *.prompt, *.prompt.md, *.prompt.txt, CLAUDE.md, GEMINI.md, copilot-instructions.md, *.instructions.md and nested Codex layouts. Ordinary prose is not inferred from contents. Add custom files with repeated `--include 'relative/file.txt'` after both preview and start. Supported suffixes are md, markdown, mdx, rst, txt, prompt, json, yaml, yml and toml. This adds to AUTO and can opt files in suppressed folders such as docs into review. Links and hard exclusions remain excluded.

## First review

Change into the **target directory**. To preview the controller inventory locally without calling a model, run `nlp-refinement-controller preview`. The separate `nlp-refinement scan .` command uses the legacy project policy.

The controller reviews all AUTO artifacts under `nl-artifact-policy/v1`. Examples include `AGENTS.md`, `.agents/skills/<name>/SKILL.md` and `.codex/prompts/<name>.md`. A general README alone does not qualify. Recognized files over 1,000,000 bytes or outside strict UTF-8 appear separately as restricted files.

**Before starting**, check that you can share the selected text and project evidence with the model. The local controller sends artifact snapshots, matching project excerpts and applicable supplied evidence through Codex. The inventory preview does not enumerate every excerpt a review may retrieve.

- **In Codex**, invoke `$nlp-review-propose` and choose to start, check progress or results, resume, or inspect restricted files. An explicit action runs directly.
- **In a terminal**, start a new batch with the command below. Keep the batch ID. Omit `--brief` for more detail. Compact output preserves the checks and full reports.

```sh
nlp-refinement-controller --brief start --output tui-final
```

### Find results or resume

Run the relevant command from the same project. Replace `BATCH_ID` with an ID from the status list.

| Task | Command |
| --- | --- |
| List batches | `nlp-refinement-controller status` |
| Inspect a batch | `nlp-refinement-controller status BATCH_ID` |
| Resume unfinished work from committed records | `nlp-refinement-controller resume BATCH_ID` |
| Rebuild Markdown reports from the ledger | `nlp-refinement-controller reports BATCH_ID` |
| Inspect local restriction records across projects | `nlp-refinement capability-review status` |

Status and report export use saved results without model calls. Each stage with accepted records produces a report. A clean review has only a review report. Accepted drafts and assessments add their own reports. A rejected response stops downstream work. Inspect the diagnostic before resuming.

Both commands use owner-local state under `~/.codex/nlp-refinement-batch-exec-v2`. To override it, put `--state-root /absolute/path` before the subcommand or set `NLP_REFINEMENT_CONTROLLER_STATE_ROOT` or `NLP_REFINEMENT_STATE_ROOT` in that order of precedence. Keep the state and target directory trees disjoint and reuse the same state root on every call.

### Recheck a cross-file candidate

Find the pending candidate in `cross_file_coverage.unresolved_candidates`. Use its fingerprint, since a short finding ID such as `F-001` can recur across files. The controller selects a sole pending candidate automatically. For `CHOOSE_PENDING_CANDIDATE`, choose one of the listed fingerprints. For `NO_RECHECKABLE_CANDIDATE`, stop.

```sh
nlp-refinement-controller start --recheck BATCH_ID --candidate FINGERPRINT --evidence /absolute/owner-local/receipt.json
```

Use a [cross-observation/v1 receipt](docs/CROSS_FILE_REVIEW_ACCEPTANCE.md) bound to the original batch, fingerprint and source snapshots. Store it outside the project. Omit `--evidence` to check for newly recognizable evidence. The `defect-observation/v1` and `v2` receipts below belong to new batches.

## How findings reach a proposal

New batches use M0+E with V12 citation checks. Project search runs by default before the reviewer and again for candidates before the first verification decision. The compatibility flag `--verify-project` is optional. Search can return no matches.

| Stage | Decision |
| --- | --- |
| A · Reviewer | Identify candidate defects and quote the target and any required supporting files. |
| B · Verifier | Test the original claim against the instructions and available evidence. Revisit the text if the claim fails. |
| C · Independent check | Reconstruct the claim from the collected snapshots without B’s verdict or a new project search. |
| D · Proposer | Draft edits for confirmed findings owned by the reviewed instructions. |
| E · Independent assessor | Check the draft against the original premise, score it and recommend whether to adopt it. |

A replacement claim gets its own identity and independent check. The original stays in history. The verifier can also conclude that no change is needed or request evidence. See `candidate_rechecks` and `evidence_requests` in the results. Missing access to a source alone cannot establish a defect.

The controller checks the expectation, trigger, execution path, residual risk after protection and outcome. A qualifying disagreement about the scope of cited proof can trigger one fresh pair of checks. Claims that remain unresolved stay pending. A cached first judgment still requires independent reconstruction.

Model turns use fresh contexts with tools disabled. Separate contexts and `no_target_write_attestation` describe the protocol. They cannot establish OS isolation, host-enforced identity or runtime effectiveness.

## Evidence reference

<details>
<summary>Automatic lookup, investigation limits and explicit source files</summary>

The controller searches eligible project files using filenames and identifiers in the selected artifacts. It first matches project-relative paths or unique bare filenames against the eligible source and contract index. Use a quoted path for spaces or non-ASCII names. If indexing is incomplete, use an exact path such as `./reply.contract.md`. Named files up to 6,500 characters share the lookup budget with symbol matches. Larger files can still supply matching excerpts. The reviewer receives matching excerpts and explicitly supplied source and contract snapshots that fit the remaining packet budget. These references are shared within the reviewer packet. Automatic contract discovery requires a recognizable path such as `contracts/list-v3.md` or `list.contract.md`. Use `--verify-source contract:list-v3.md` for an otherwise unmarked contract. When the reviewer returns candidates, the controller collects matching project evidence before the verifier’s first turn. It uses identifiers and CLI options from the candidates to search source, callers, named contracts and tests. The first verification packet contains the original text and any matching excerpts. This lookup requires no preliminary model judgment. The older `--verify-project` flag remains accepted for compatibility.

For A, eligible Python source can supply a unique top-level entry and up to two direct call edges. The controller parses syntax only. It follows same-module functions and explicit imports, including simple aliases, using the remaining search budget. It does not resolve an unbound callee by choosing a same-named function elsewhere. Dynamic dispatch, runtime overrides, missing modules and code outside parser limits can leave this path incomplete. Ordinary identifier matching remains available. A match does not establish that a protection runs.

If a claim remains unresolved, the verifier can request more evidence within the existing three follow-up turns per artifact. The first lookup and follow-up searches share the same limits. Independent verification uses the collected snapshots. The controller never runs target code. Empty or partial results cannot establish that a branch is impossible. Resume retains the scope saved with the batch.

The fallback search follows named interfaces, direct calls in return statements and declared names such as `order_details_v2` when the reviewed rule identifies both the interface and version. These text matches are leads. A missing field alone cannot identify its producer. A conflicting judgment with cited evidence may be reconsidered once without new excerpts within the same three follow-up turns. This uses a fresh context and bypasses cached decisions. A corrected decision still requires the normal independent check. When the budget is exhausted, the unresolved claim remains visible.

For CLI options, the reviewer looks for both declarations and the code that consumes the values. The verifier groups adjacent declarations and prioritizes links between Python functions that use the same option. These matches guide the search. The verifier must still check whether the code applies to the claim.

The reviewer lookup and each verifier investigation have separate budgets. Each covers at most 512 candidate files and 8 MB, 16 distinct queries and 16 excerpts totaling at most 48,000 characters. It skips hidden paths, links, common build and dependency trees, unreadable files and detected secrets. The review report lists queries, matched line ranges, evidence hashes, judgments and the stop reason. Status and report export use recorded results. Resume retains the batch's authorization and checks previously used files before advancing.

To supply additional evidence directly, name individual files when starting the batch. Each explicitly selected file is sent in full to the verifier for each file with candidates. Use only material suitable for the model.

```sh
nlp-refinement-controller start --verify-source source:src/status.py --verify-source contract:docs/status.json
```

Supported kinds are `source`, `contract`, `requirement` and `test`. Use up to eight regular project-relative UTF-8 files totaling at most 128,000 bytes. The controller reads them as data and checks their hashes again on resume. Use a new batch to change the evidence selection. A test fixture alone cannot establish that a producer emits the simulated input.

</details>

<details>
<summary>New-batch observation receipts and history lookup</summary>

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

For history lookup, import a `defect-observation/v2` receipt in the original batch. Keep all v1 fields and add nonempty strings `run_id`, `component`, `runtime_sha256` (lowercase hex digest of the runtime file), `interface_result` and `persisted_result`. Keep the final user-visible result in `observed_result`. In a later batch use the same selected sources and supply the following pair instead of a receipt.

```sh
nlp-refinement-controller start --verify-history 1.2.3 --verify-runtime /absolute/path/to/runtime
```

The controller hashes the file without executing it. This checks the owner's stated file identity. It cannot attest which process produced the observation. Only retained primary v2 receipts from the same project with matching target, snapshots, version and runtime digest qualify. More than four distinct matches stop selection. Matching observations become part of the new batch's saved evidence and may be sent to the verifier. The verifier must cite one observation consistently. Project investigation repeats the search before reusing any previous refutation.

</details>

<details>
<summary>Protection checks, dispatch limits and response validation</summary>

For a conditional finding, establish a reachable producer state and trace the reviewed instructions through applicable exceptions to their logical consequence. A claim that an incident actually happened needs the input and final result from the same owner observation. The review records the proof scope and the controller decision before independent reconstruction. Historical batches retain their original evidence.

Protection may block the consequence completely, leave a specific path open, be absent within the checked scope, or remain unknown. The last case stays pending. The narrower `runtime-unknown` status covers an explicit instruction defect with uncertain external safeguards. It requires citations to the target rule for expectation, path and consequence. The report identifies this limitation.

Proposal reports count changed clauses, conditional and exception markers and reference changes in the edited span. The assessor considers necessity and simpler alternatives. Marker counts are descriptive and carry no automatic score.

Before each turn the root measures the serialized JSON input in Unicode characters. It groups members in inventory order using the 1,048,576-character limit observed with Codex CLI 0.174.0. Review groups also respect the structured-output schema limits. Each group passes the same phase gates. A single oversized input stops locally with `model-input-too-large` and its path. If the CLI returns a smaller character limit, explicit resume uses the recorded bound. Character counts and UTF-8 bytes are retained separately.

If Codex reports a context limit, the controller records `model-context-limit` and stops before the next role. Use `status` to see the failing role, member count and prompt bytes. For a multi-file group, `resume` halves the maximum member count for that role and continues from committed records under the same contract. Further explicit limit failures can reduce it again. A single-file limit identifies the path: if the maintainer chooses to shorten or reorganize that asset, run `resume` to record its changed snapshot and finish pending work, then `start` to review the new snapshot.

The reviewer receives the complete severity and disposition table used by the root validator. Its response has one required key for every file in the current dispatch. Each key holds a review with a nonempty summary and a findings array, which may be empty. The controller supplies these required keys to Codex via `--output-schema` and also checks the raw final JSON. If a dispatched member key repeats with the exact same decoded value, the controller records the repetition and counts the review once. Conflicting values, missing or unknown members, and duplicate keys anywhere else stop acceptance.

For a finding, the primary quote belongs to the proposed edit target. The reviewer identifies every additional necessary quote and its source member. The controller checks each quote against its snapshot. Candidates that require several files go to a fresh reviewer context with the cited documents to examine their scope, precedence and any intermediate transformations. Confirmed cross-file findings carry the verified sources and an explicit editing assumption into the proposal and independent assessment. A changed source blocks downstream acceptance. Status records which files were reviewed together. Files in different review groups have no joint coverage.

For proposals and assessments, each response identifies the dispatched artifact with an attempt-specific member reference and each finding with its finding ID. The root binds the snapshot, review, path and exact draft from the dispatch receipt. The controller generates structured output constraints for both roles. When an edit is available, the assessor scores it across eight components and evaluates its premise. When the proposer identifies missing evidence instead of drafting an edit, the assessor evaluates the premise and whether the missing information prevents drafting. That response has no edit scores or recommendation. The root validates the score ranges, sums the scores and enforces the minimums for a positive recommendation. A high score still permits an independent negative recommendation.

</details>

## Verify a source checkout

Run these offline checks from the repository root.

```sh
python3 -m unittest discover -s tests -v
python3 scripts/validate_m0_contract.py
```

`python3 scripts/lint_evidence.py` checks evidence retrieval and handoff offline using isolated fixtures and a simulated model transport. It checks named sources, contracts, counterevidence, budget limits, stale snapshots, and the actual packets delivered to each role. Required checks that fail, disappear or skip return a nonzero exit code. The M0 contract command runs the same lint in CI. Passing this lint establishes coverage of the fixtures only. Model recall and decision quality require separate live evaluation.

The contract command also checks CLI examples in tracked root documents,
`docs/` and Plugin Skills against the two Python argument parsers. Write
complete commands in inline code or on separate shell lines. Backslash
continuations are supported. The check parses examples without running them.
It checks release pins and selected schema references. It cannot verify
free-form prose, external tools or actual file contents supplied at runtime.

### Maintainer acceptance

The commands above work in a public checkout. The following maintainer checks also require private V12 archives under `variants/astra-isolated-20261221/`. These data are excluded from the release. Run live checks only when sharing these isolated samples with the model is authorized.

- `python3 scripts/verify_v12.py` runs local checks and offline replay. A change requiring live acceptance stops without launching models.
- `python3 scripts/verify_v12.py --qualify` tests smaller inputs first and stops at the first miss. Acceptance still requires 44 conditions twice and all eight role tests.
- `python3 scripts/verify_v12.py --live-full` collects the full distribution of model errors. Both live modes report available token counts.
