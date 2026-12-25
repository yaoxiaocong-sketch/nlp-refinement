# Development runtime resolution

The maintenance CLI exposes `runtime-resolve` for checking a developer
descriptor against a specific installed maintenance executable. The current
review Skill does not accept a descriptor argument. For a controller check,
invoke the intended absolute controller path with `runtime-identity` and
verify it against [the controller interface](../README.md#terminal-only).

## Developer descriptor

Keep this developer-owned JSON file outside the target. Use absolute paths
for the maintenance executable and a separate disposable state directory.

```json
{
  "schema_version": "nlp-refinement-development-runtime/v1",
  "executable": "/absolute/path/to/isolated-venv/bin/nlp-refinement",
  "state_root": "/absolute/path/to/isolated-ledger",
  "wheel_sha256": "<64 lowercase hexadecimal characters>",
  "expected_identity": {
    "distribution_name": "nlp-refinement-cli",
    "distribution_version": "<feature-build-version>",
    "interface_version": "nlp-refinement-batch-protocol/v1",
    "commands": ["runtime-identity", "runtime-resolve", "scan", "policy-observe", "capability-review", "batch-create", "batch-status", "batch-events", "status", "resume", "retention-preview", "retention-sweep"]
  }
}
```

Invoke the exact executable named in the descriptor.

```sh
/absolute/path/to/isolated-venv/bin/nlp-refinement runtime-resolve \
  --descriptor /absolute/path/to/development-runtime.json
```

`RESOLVED` means only that the invoked absolute executable matches the
descriptor and advertises the expected TUI-native interface. It does not prove
that the wheel was independently authenticated at runtime, that a child has an
OS sandbox, or that native-child orchestration works. The wheel hash is
traceability data from the explicit developer build/install receipt.

The resolver returns the absolute `state_root`. Pass it explicitly with
`--state-root` before each maintenance subcommand. Resolution does not
register a controller or select a runtime for the Plugin.

## Failure behavior

The resolver stops, without creating StateStore data or calling a model, for:

- descriptor schema or field mismatch;
- a relative, missing, or non-file executable path;
- an executable path different from the one that was invoked;
- identity/version/interface disagreement;
- absent TUI-native commands.

There is no automatic fallback to `PATH`, source checkout execution,
`PYTHONPATH`, plugin cache locations, or the global CLI.

## Relation to release installation

This is a development acceptance mechanism. The public workflow remains the
hash-pinned release bootstrap in [RUNTIME_BOOTSTRAP.md](RUNTIME_BOOTSTRAP.md):
it obtains a publisher-controlled wheel only after user confirmation, then
checks the installed release. A release acceptance must still exercise that
path separately.
