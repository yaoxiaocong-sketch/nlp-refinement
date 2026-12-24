---
name: nlp-refine-setup
description: Set up the separately distributed NLP-refinement CLI after the user explicitly approves the pinned installation plan.
---

# NLP-refinement local-runtime setup

This onboarding Skill configures the local Python CLI required by
`$nlp-review-propose`. It is not a normal review command and must never start
the Codex app-server or inspect a target artifact.

## Required consent boundary

Run only the packaged `scripts/nlp_refinement_runtime_setup.py` from the
absolute Plugin root provided by the host. For the initial preview, pass that
directory as a single argument to `--plugin-root`:
`python3 -IB scripts/nlp_refinement_runtime_setup.py --plugin-root "<absolute Plugin root>"`.

The wrapper reads the Plugin-owned
`runtime-bootstrap-config.json` and checks the Plugin's registered controller, falling back to inherited PATH only when no installation has been selected (run with `login=false`). It takes the resolved controller file’s
parent directory and appends `nlp-refinement` to locate the maintenance CLI. For each program
it checks `--version` and `runtime-identity` against the pinned version,
executable path, required commands and that program's own interface.

During preview, `ALREADY_INSTALLED` means the selected commands passed the required checks. Tell the user that this runtime needs no installation. If the user wants an existing verified installation remembered, keep the preview command's `--plugin-root` value and append `--select-controller <absolute executable>` after their explicit choice. Use the path returned by the diagnostic or preview. Selection verifies both programs without downloading or running pip.
A missing, mismatched or incompatible command sends the preview through the
pinned bootstrap to prepare a plan. If preparation fails, report its error.
The preview does not install anything.

If it returns `PLAN_READY`, present the **plan only**. The plan
must state the fixed CLI version, package name, release-manifest URL, manifest
SHA-256, wheel URL, byte size and SHA-256, Python requirement, interpreter
path and version, user site, scripts directory, the absolute executable path returned in
`plugin_default_controller`, and the returned `plan_sha256`. Show that path and
explain that confirmation selects it for future Plugin operations. If the field
is missing or its value is not an absolute path, report that the registration
target is unavailable and stop before requesting confirmation or applying the plan.
Do not execute an installer until the
user explicitly confirms this exact plan in the current conversation.

After an explicit confirmation, rerun that same
`scripts/nlp_refinement_runtime_setup.py` command with the same `--plugin-root` value and append
`--apply --confirmed-plan-sha256 <plan_sha256>`, using the digest from the
displayed and confirmed preview. For `INSTALL_PLAN_CHANGED` or
`INSTALL_PLAN_CONFIRMATION_REQUIRED`, show a fresh preview and obtain a new
confirmation before applying. Do not
infer, search for, or guess a Plugin cache path. The wrapper passes only its
checked Plugin configuration to the hash-pinned bootstrap. Use `--apply` only
after the plan has been shown and confirmed.

If the host does not provide an absolute Plugin root, or the Plugin lacks a
valid pinned `runtime-bootstrap-config.json`, stop with
`BOOTSTRAP_ROOT_OR_RELEASE_UNAVAILABLE`. Do not compose a shell download
command, use a model-supplied URL, or bypass the bootstrap's HTTPS and
SHA-256 checks.

The bootstrap result is authoritative for this setup attempt:

- `PLAN_READY`: follow the preview and confirmation rules above.
- `ALREADY_INSTALLED`: report that the controller and its sibling passed their pinned
  version and interface checks and setup can finish.
- `INSTALLED`: report the verified absolute executable now registered for this user. They can choose 开始审查 here or in a fresh Codex session. Check PATH separately only if asked about running the bare command in a terminal.
- `BLOCKED`: show only its code, completed stages, and next action. Do not
  retry automatically or uninstall a possibly pre-existing CLI.
