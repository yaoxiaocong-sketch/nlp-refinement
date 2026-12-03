# TUI acceptance control root

This directory is a stable Codex workspace used only by the terminal-TUI
acceptance harness. During a strict staged run the harness temporarily creates
its generated `nlp-review-propose-acceptance` Skill here, so Codex can discover
and read it throughout the interaction.

It is deliberately separate from `../tui_acceptance`, which is the target
fixture scanned by the staged controller. The controller must never scan this
control root, and the harness must never delete the generated Skill while a
TUI session may still need to read it.
