# PyPI Trusted Publishing

The manual [release workflow](../.github/workflows/pypi-publish.yml) publishes
`nlp-refinement-cli` via PyPI Trusted Publishing. Routine releases reuse the
existing publisher. Check the following settings when changing the binding.

## Trusted Publisher settings

| PyPI field | Value |
| --- | --- |
| PyPI project name | `nlp-refinement-cli` |
| Owner | `yaoxiaocong-sketch` |
| Repository | `nlp-refinement` |
| Workflow filename | `pypi-publish.yml` |
| Environment | leave empty |

The empty environment is intentional: the workflow declares no GitHub
environment. Changing either side later requires changing the matching value
on the other side before a publish can succeed.

`.github/workflows/verify.yml` separately runs the source tests on Linux for
pushes and pull requests. It has no PyPI authority and never builds or uploads
a distribution. A failed verification must be fixed before manually running
the publishing workflow.

## What the workflow does

`.github/workflows/pypi-publish.yml` has only a `workflow_dispatch` trigger.
Pushing a branch, opening a pull request or creating a GitHub Release does
not publish a package. A maintainer must choose **Run workflow** in GitHub
Actions for the matching tag.

The `verify-release-asset` job has only `contents: read`. It checks out the
selected revision, runs the local test and contract suites, then downloads the
wheel already attached to the matching GitHub Release. Before staging it for
the publish job, `fetch_verified_runtime_release.py` verifies the committed
Plugin configuration, the release-manifest hash, wheel byte size, wheel SHA-256
and embedded package metadata. It never builds a replacement wheel.

The publish job has only `id-token: write`. It obtains a short-lived identity
from GitHub Actions and gives it to PyPI through
`pypa/gh-action-pypi-publish@release/v1`. It contains no PyPI password, API
token, or repository secret.

Run the workflow only after reviewing the matching GitHub Release, version
and package contents. It publishes the verified release wheel to PyPI.

## One wheel, two channels

For every new version, the publisher must follow this order:

1. Finish all package-source and documentation changes, then run the local
   source tests.
2. Build exactly one wheel locally, for example
   `python -m build --wheel --no-isolation --outdir dist`.
3. Run `scripts/prepare_runtime_release.py` first without `--apply`, review its
   hash and planned paths, then rerun it with `--apply`. It writes only the
   new versioned release manifest and the mutable Plugin bootstrap config.
   It refuses to replace an existing versioned manifest.
4. Re-run the test and contract suites, commit and tag the resulting source
   records, then create the matching GitHub Release. Upload the exact wheel
   from step 2 and the generated release manifest; do not rebuild.
5. In GitHub Actions, manually run `pypi-publish.yml` for that tag. The
   workflow downloads, re-verifies and publishes the exact GitHub Release
   wheel; it does not run a build command.
6. For a local upgrade, install the verified wheel and matching Plugin tag.
   Complete the registration and default lookup check below before reporting
   that the local installation is ready.

The single wheel is publisher-built, rather than independently rebuilt by CI.
CI proves the committed source tests and verifies the released bytes; it does
not claim reproducible builds across toolchains.

## Finish a local release installation

Check `codex plugin marketplace list` for the installed source and tag.
Refreshing a pinned source keeps its tag. Follow the [Plugin upgrade steps](../README.md#codex-plugin)
for the intended release and verify the installed Plugin version before
finalizing the matching controller. Preserve unrelated or custom sources.

Use the installed Plugin root reported by Codex and the absolute controller path
from the installation. Run this from the matching release checkout.

```sh
python3 scripts/prepare_runtime_release.py --root "$PWD" \
  --finalize-install "$CONTROLLER" --plugin-root "$INSTALLED_PLUGIN_ROOT"
```

Require exit code 0 and `INSTALL_VERIFIED`. The command verifies both executables
through the installed setup script and refreshes the version and fingerprint in
the user registration. A fresh process then checks both commands through default
Plugin lookup and must report the registered path. This also covers upgrades
where the launcher bytes did not change. The command never installs a package
or starts a review.

`DIFFERENT_RUNTIME_SELECTED` leaves the existing selection intact. Ask the owner
which installation to use before changing it. If default diagnosis fails after
registration, the selection may already have been written. Inspect the returned
stage and diagnostic before reporting success. Wheel preparation and CI do not
change user registration.
