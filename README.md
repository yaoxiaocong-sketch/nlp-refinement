# NLP-refinement

Display name: **NLP-refinement**
Technical identifier: `nlp-refinement-cli`

NLP-refinement is a local-first Codex Plugin for a human-only review and
proposal workflow over natural-language-programming artifacts. Its supported
flow is:

```text
TUI root -> reviewer -> verified findings -> proposer -> independent assessor
         -> human-only v6 proposal
```

The user-invoked foreground controller creates three distinct generic child
contexts. The local `nlp-refinement` CLI owns protocol facts; the
`nlp-refinement-controller` process owns serial scheduling, uses only complete
inline handoffs, and records every planned host attempt before dispatch. It
does not write target artifacts, apply a proposal, or execute a diff.
Every persisted proposal carries `no_target_write_attestation: true`; this is
an auditable protocol boundary rather than an OS-sandbox claim.

## Entry points

From a terminal already in the target project, use the foreground controller:

```text
nlp-refinement-controller start
nlp-refinement-controller resume
```

The invocation cwd is resolved once as the target project root. `start`
automatically creates a Batch for every `AUTO` artifact admitted by
the versioned deterministic NL policy. It does not show a numbered candidate
table or ask the user to choose files. Recognized policy artifacts that exceed
the 1 MB default limit or are not strict UTF-8 are reported as `RESTRICTED`:
they are recorded for maintainer review but are not decoded, truncated,
transcoded, or reviewed. `resume` recovers verified facts from the ledger; it
never relies on an old child transcript or scratch file.

`nlp-refinement capability-review` remains a maintainer command; it is not a
path for force-including a restricted file. The namespaced Plugin Skill remains
a trusted explanation/setup entrypoint; it does not itself schedule children.

## Local CLI setup

The Plugin distributes Skills and a pinned setup flow. The separately installed
Python distribution supplies the protocol CLI and foreground controller:

```sh
nlp-refinement --help
nlp-refinement-controller --help
```

On first use, `$nlp-refinement-cli:nlp-refine-setup` may show a hash-pinned
installation plan. It only downloads and installs after the user confirms that
exact plan. A matching installed CLI must expose `runtime-identity` for the
controller interface; source checkout and guessed cache paths are not fallback
runtime sources.

## Verification

```sh
python3 -m unittest discover -s tests -v
python3 scripts/validate_m0_contract.py
```

The acceptance record is in
[host-owned controller decision](docs/HOST_OWNED_CONTROLLER_DECISION.md).
It distinguishes verified protocol behavior from host capabilities still
awaiting real-model acceptance evidence.

## Compatibility and history

The next release uses the foreground-controller interface; its release manifest
uses a new versioned v4 controller capability rather than silently reusing the
TUI-only v3 claim. Earlier tags, GitHub Releases, and PyPI
distributions remain immutable external history, but are not supported runtime
inputs for this source tree. See the
[current-only decommission record](docs/TUI_ONLY_DECOMMISSION_PLAN.md).
