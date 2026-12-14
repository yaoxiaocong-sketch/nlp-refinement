# First-use local-runtime bootstrap

`$nlp-review-propose` is the workflow entry point. The separately
distributed Python CLI is the executable component. The Plugin must not
silently install Python code merely because a user invoked a Skill.

For a published release, the Plugin contains an onboarding Skill, a
standard-library setup wrapper, and `runtime-bootstrap-config.json`. The host
must provide the absolute Plugin root. The wrapper reads its root-owned config,
checks the selected controller and its sibling maintenance CLI, and otherwise
uses the config's HTTPS URL and SHA-256 to fetch the expected release manifest.
That release manifest then pins the wheel URL and wheel SHA-256.

The first setup flow is:

1. Use the registered controller if present, otherwise search the inherited PATH. Follow its symlinks, then
   check the maintenance CLI beside the actual controller file. Check both
   versions and both runtime identities before returning `ALREADY_INSTALLED`.
2. Fetch and hash-check only the pinned release manifest and produce
   `PLAN_READY`; this does not install anything.
3. Show the version, pinned hashes, interpreter, user site, scripts directory and plan SHA-256.
4. After confirmation, pass the displayed digest with `--apply --confirmed-plan-sha256 <digest>`. The bootstrap recomputes the plan and stops before fetching the wheel if it changed. On a match, verify the wheel hash, its exact
   byte size, and its embedded package metadata, then run
   `python -m pip install --user --no-deps --no-index <verified-wheel>`.
5. Verify the two entry points installed in the confirmed scripts directory and their identities.
   Atomically save the verified controller path, version and entry-point checksum in the
   owner's `nlp-refinement-cli/runtime.json` under XDG_CONFIG_HOME (default `~/.config`).
   If saving fails after pip succeeded, report the finished stages and repair the selection;
   a verified existing pair can be registered with setup's `--select-controller ABSOLUTE_FILE`
   after the user chooses that installation.

The Plugin diagnostic resolves an explicit development controller first, otherwise its
registered installation, otherwise PATH. It checks the resolved file and its identity
before returning the absolute executable to start in the target directory. A saved installation
which fails verification requires repair or an explicit new selection. Maintenance verifies
the sibling beside that controller. Read-only candidate and `--path-only` diagnoses do not
change the default. Only command-name diagnosis requires the scripts directory on PATH.

An installer failure reports a fixed code and the stages that completed.
`WHEEL_STAGING_FAILED` means the manifest and wheel were verified and
pip has not started. Check temporary storage space and permissions before
previewing again. The installer
does not perform an automatic uninstall because that could remove a CLI that
pre-dated this setup attempt.

## Release boundary

Each released Plugin carries a version-specific configuration that pins a
publisher-controlled HTTPS release manifest. The configuration and manifest
must be committed, tested together, and released as versioned GitHub Release
assets with the matching wheel. The bootstrap accepts the asset only when its
pinned SHA-256 matches. If the host cannot provide an absolute Plugin
root, or the configuration is missing or invalid, the onboarding Skill must
report `BOOTSTRAP_ROOT_OR_RELEASE_UNAVAILABLE`. If the configured public asset
is unavailable, the bootstrap must report `RELEASE_MANIFEST_DOWNLOAD_FAILED`.
It must not invent a source.

This is desktop/CLI-local behavior only. It is not a claim that web, mobile,
or IDE Plugin surfaces can execute a local Python bootstrap. It also does not
use a lifecycle hook: public Plugin distribution and hook trust have different
host constraints.

For a public release, the GitHub Release wheel is the artifact authority. PyPI
receives the same wheel bytes through the manual trusted-publishing workflow;
it is not a second build source. The publisher prepares the versioned manifest
and bootstrap configuration from one completed wheel before creating the
GitHub Release. See [PyPI Trusted Publishing](PYPI_TRUSTED_PUBLISHING.md) for
the release sequence.
