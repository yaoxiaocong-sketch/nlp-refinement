---
name: nlp-review-propose
description: "Use when the user invokes $nlp-review-propose, asks to begin a human-only NL review, continue a prior review, or check NLP-refinement workflow progress in Codex TUI."
---

# NLP review propose

## Scope

This Plugin Skill is the TUI launcher procedure for the installed foreground
controller. The installed foreground controller owns the actual workflow.
The Skill chooses one controller command. It does **not** create child threads,
invoke `create_thread`, start an app-server itself, or write target files.

When a supported intent is received, use the host's available **shell/exec
tool** to invoke the listed command with the current workspace as its cwd.
Do not reinterpret this as a request for an abstract "TUI command tool" and do
not run discovery, a shell alias, `python -m`, or a guessed cache path first.
That process remains inside the TUI session's command permission policy;
invoking it does not move a process outside that policy.

## TUI launcher contract v1

| User intent after `$nlp-review-propose` | Controller command | TUI behavior |
|---|---|---|
| bare invocation | `nlp-refinement-controller status` | Read the current workspace ledger once, then show the appropriate action. |
| `start / 开始审查` | `nlp-refinement-controller start --output tui-final` | Invoke the controller once in the current workspace. |
| `resume / 继续` | `nlp-refinement-controller resume --output tui-final` | Invoke the controller once in the current workspace. |
| `status / 查看进度` | `nlp-refinement-controller status` | Invoke the controller once in the current workspace. |
| `maintenance` | `nlp-refinement capability-review status` | Show maintainer-only capability events. |

For a bare invocation, perform exactly one read-only `nlp-refinement-controller
status` invocation in the current workspace. Bare invocation performs one
read-only status query and must not create a Batch or dispatch a child. Use its
ledger result as follows:

- no Batch: recommend `开始审查`;
- a Batch whose `workflow_status` is `RUNNING` or `PARTIAL`: recommend `继续`;
- a Batch whose `workflow_status` is `COMPLETE`: render its accepted
  `artifact_summaries` and `report_path`, then offer `查看进度` for a later
  reread;
- any other reported state: render the returned state without guessing and
  offer `查看进度`.

For an intent that does not match a table row, ask the user to choose one of
the three actions. Do not invoke the controller for an ambiguous intent.

## Required launcher action

For a supported bare invocation, `start`, `resume`, or `status` intent, perform exactly one
shell/exec-tool invocation before giving a workflow result:

| Intent | Exact argv | cwd |
|---|---|---|
| `start / 开始审查` | `nlp-refinement-controller start --output tui-final` | current workspace |
| `resume / 继续` | `nlp-refinement-controller resume --output tui-final` | current workspace |
| `status / 查看进度` | `nlp-refinement-controller status` | current workspace |
| bare invocation | `nlp-refinement-controller status` | current workspace |

Wait for that foreground command to finish. For `start` and `resume`,
`--output tui-final` emits only one terminal JSON object after the controller
has reached a terminal result. Do not treat an absent result, a shell progress
display, or a model-made workflow summary as completion. Render the terminal
record's `artifact_summaries` and `report_path` for the user; do not invent,
truncate, apply, or test a proposal.

If, before any process starts, no shell/exec tool is available or the exact
controller command cannot be located, reply with exactly this bounded failure
shape, replacing `<action>` with the selected explicit subcommand:

```text
CONTROLLER_LAUNCH_UNAVAILABLE
No Batch or child was created by this failed launch.
Run this from the current workspace in a terminal:
nlp-refinement-controller <action>
```

Do not claim that a controller, Batch, child, review, proposal, or assessor
ran after this failure. This fallback is a launcher result, not permission to
construct a workflow in the TUI.

The terminal backup uses the same explicit commands when the user is already
in the target project. Do not ask the user to repeat `cd` or supply a project
path when they are already in the intended directory. The controller resolves
its invocation cwd strictly and binds it as the target root.

## Start and resume

1. `start` scans the current project under the deterministic NL policy,
   records RESTRICTED items as facts, creates a Batch for AUTO items, and
   serially runs reviewer → proposer → independent assessor until all runs
   reach `AWAITING_HUMAN`, `BLOCKED`, or `SNAPSHOT_STALE`.
2. `resume` accepts only a Batch whose immutable project identity matches the
   current cwd. The controller replaces an orphaned in-flight child and
   rebuilds handoffs only from accepted ledger facts.
3. Do not offer manual artifact selection, force inclusion, automatic apply,
   testing, target writes, or a way to reuse a prior child transcript.
4. If the shell/exec tool rejects or cannot locate the controller before a
   process starts, use the exact bounded failure shape above. Do not fall back
   to a guessed cache path, `python -m`, or a different executable on `PATH`.

## Boundaries to report accurately

- Reviewer, proposer, and assessor are three distinct host child contexts.
- Each receives a complete inline contract/handoff and has no need to read the
  owner-local SQLite ledger.
- The controller requests an empty cwd, read-only sandbox, and no tools, but
  those settings are not claims of per-child OS sandbox enforcement or native
  custom role-file loading unless an app-server receipt proves them.
- Every accepted final proposal is human-only and carries
  `no_target_write_attestation: true`.
- A malformed child output is rejected, hashed only, and blocks its run; it is
  never repaired in place or passed to a dependent child.

## Maintenance

For `$nlp-review-propose maintenance`, direct a maintainer to:

```sh
nlp-refinement capability-review status
```

This is a maintenance-only path for policy capability events. It does not
review, decode, transcode, truncate, or force-include RESTRICTED artifacts.
