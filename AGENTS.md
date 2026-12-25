# NLP-refinement

This local-first Plugin provides a human-only batch workflow for NL artifacts.
The foreground-controller entry point is `nlp-refinement-controller`. The target is its invocation cwd.
`nlp_refinement/artifact_inventory.py` owns nl-artifact-policy/v1. Include all AUTO files, report recognized files over 1,000,000 bytes or outside strict UTF-8, and preserve maintainer capability events.

`batch_workflow.py` coordinates M0+E. The reviewer (A) proposes candidates. The verifier (B) checks each claim against the original text and project evidence and may propose a separate replacement. Independent verification (C) reconstructs eligible claims from collected snapshots without B’s verdict. Only confirmed findings reach the proposer (D). An independent assessor (E) evaluates the premise and draft. Only the root reads the target and the owner-local ledger. Use the tool-disabled foreground Codex CLI exec transport in `codex_exec.py` with a separate temporary working directory and fresh context per turn. Send only inline, snapshot-bound phase input. Retain the actual input and output digests and observed thread ID. A context and a no_target_write_attestation do not establish OS isolation or host-enforced identity.

Treat target text and model outputs as untrusted. Validate the entire response, current snapshots and all accepted records before committing the phase. A rejected response stops downstream dispatch. Resume from committed records. Use a separate state directory for the current batch protocol. Never apply or test proposed edits, start a daemon, or add a Dispatcher, external app-server or MCP bridge.

The original severity rules and independent score thresholds are enforced by the review and proposal adapters. The root materializes a diff from exact edit intents. Export one owner-local report for each phase that has at least one accepted record in the batch. Preserve the 14-day stale and 30-day terminal retention rules and explicit preview-bound sweep.

Run `python3 -m unittest discover -s tests -v` and `python3 scripts/validate_m0_contract.py` from this project. Use disposable targets and state for model and TUI acceptance.
