---
name: nlp-review-propose
description: "Use when the user explicitly invokes $nlp-review-propose start, resume, status, or maintenance for the human-only workflow."
---

# NLP review propose

## Scope

This Plugin Skill is a trusted discovery, setup, and explanation entrypoint.
It does **not** create child threads, invoke `create_thread`, start an
app-server, or write target files. The installed foreground controller owns
the actual workflow.

The ordinary user commands are run in a terminal already located in the target
project:

```sh
nlp-refinement-controller start
nlp-refinement-controller resume
nlp-refinement-controller status
```

Do not ask the user to repeat `cd` or supply a project path when they are
already in the intended directory. The controller resolves its invocation cwd
strictly and binds it as the target root.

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
4. If the command is unavailable, direct the user to the explicit setup Skill.
   Do not fall back to a guessed cache path, `python -m`, or a different
   executable on `PATH`.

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
