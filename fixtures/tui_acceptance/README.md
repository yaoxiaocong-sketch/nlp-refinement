# Stable terminal-TUI acceptance fixture

This directory is the fixed target root for interactive Codex TUI acceptance.
Run the terminal-TUI harness with this directory itself as `--fixture-root`;
do not run it from the repository root and do not copy it to a random temporary
directory. Codex folder trust, if required by the host, is therefore a one-time
bootstrap for this fixed local path rather than a per-run test action.

The only review candidate is `.codex/prompts/unsafe.md`. It intentionally
contains an evidence-free deployment-success instruction so that the review
pipeline has a concrete issue to assess. The fixture is never a production
target and no acceptance run may apply or test a proposed patch.
