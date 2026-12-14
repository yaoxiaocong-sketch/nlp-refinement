#!/usr/bin/env python3
"""Resolve a Plugin-owned pinned release plan before invoking the bootstrap."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_PATH = Path(__file__).with_name("nlp_refinement_runtime_bootstrap.py")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from nlp_refinement.version import CLI_VERSION

_bootstrap_spec = importlib.util.spec_from_file_location("nlp_refinement_runtime_bootstrap", BOOTSTRAP_PATH)
assert _bootstrap_spec is not None and _bootstrap_spec.loader is not None
bootstrap = importlib.util.module_from_spec(_bootstrap_spec)
sys.modules[_bootstrap_spec.name] = bootstrap
_bootstrap_spec.loader.exec_module(bootstrap)


CONFIG_NAME = "runtime-bootstrap-config.json"


def _blocked(code: str, next_action: str) -> dict[str, object]:
    return {
        "status": "BLOCKED",
        "code": code,
        "completed_stages": [],
        "next_action": next_action,
    }


def _load_configuration(plugin_root: Path) -> tuple[Path, str, str]:
    if not plugin_root.is_absolute() or not plugin_root.is_dir():
        raise ValueError("Use the absolute directory of the installed Plugin.")
    manifest = plugin_root / "plugin.json"
    configuration = plugin_root / CONFIG_NAME
    plugin = bootstrap.read_json_object(manifest)
    if (plugin.get("name"), plugin.get("version")) != (bootstrap.PACKAGE_NAME, CLI_VERSION):
        raise ValueError(f"Plugin name or version mismatch in {manifest}.")
    config = bootstrap.read_json_object(configuration)
    release = config.get("release_manifest")
    if not (
        isinstance(release, dict)
        and config.get("schema_version") == "nlp-refinement-runtime-bootstrap/v1"
        and config.get("plugin_name") == bootstrap.PACKAGE_NAME
        and config.get("plugin_version") == CLI_VERSION
        and bootstrap._is_sha256(release.get("sha256"))
    ):
        raise ValueError(f"Invalid release identity or SHA-256 in {configuration}.")
    if not bootstrap._is_https(release.get("url")):
        raise ValueError(f"Invalid release_manifest.url in {configuration}. A pinned HTTPS URL is required.")
    return manifest, str(release["url"]), str(release["sha256"])


def _command_version(executable: Path) -> str | None:
    try:
        result = subprocess.run(
            [executable, "--version"],
            check=False,
            capture_output=True,
            encoding="utf-8",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _runtime_matches(paths) -> bool:
    if not paths:
        return False
    controller = paths["nlp-refinement-controller"]
    cli = paths["nlp-refinement"]
    try:
        return (
            _command_version(controller) == CLI_VERSION
            and bootstrap.identity_mismatch(
                bootstrap._read_runtime_identity(controller), executable=controller, version=CLI_VERSION, controller=True
            ) is None
            and _command_version(cli) == CLI_VERSION
            and bootstrap.identity_mismatch(
                bootstrap._read_runtime_identity(cli), executable=cli, version=CLI_VERSION, controller=False
            ) is None
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def run(*, plugin_root: Path, apply: bool, confirmed_plan_sha256: str | None = None,
        select_controller: Path | None = None) -> dict[str, object]:
    try:
        manifest, release_manifest_url, release_manifest_sha256 = _load_configuration(plugin_root)
    except ValueError as error:
        return _blocked("BOOTSTRAP_ROOT_OR_RELEASE_UNAVAILABLE", f"{error} Restore the matching Plugin configuration and preview again.")
    if select_controller is not None and not select_controller.is_absolute():
        return _blocked("ABSOLUTE_PATH_REQUIRED", "Supply the absolute path of the installation to select.")
    try:
        selected = select_controller if select_controller is not None else bootstrap.selected_controller(CLI_VERSION)
        paths = bootstrap.resolved_runtime_paths(selected) if selected is not None else bootstrap.runtime_paths()
    except (OSError, ValueError, RuntimeError) as error:
        if select_controller is not None:
            return _blocked("INVALID_SELECTED_RUNTIME", str(error))
        paths = {}
    if not apply and _runtime_matches(paths):
        controller = paths["nlp-refinement-controller"]
        if select_controller is not None:
            try:
                bootstrap.remember_controller(controller, CLI_VERSION)
            except OSError as error:
                return _blocked("RUNTIME_SELECTION_NOT_SAVED", str(error))

        return {
            "status": "ALREADY_INSTALLED",
            "executable": str(controller),
            "plugin_default_registered": selected is not None,
            "cli_version": CLI_VERSION,
            "plugin_version": CLI_VERSION,
            "commands": list(bootstrap.REQUIRED_COMMANDS),
            "interface_versions": [bootstrap.TUI_NATIVE_INTERFACE, bootstrap.CONTROLLER_INTERFACE],
            "completed_stages": ["commands-visible", "runtime-interface-verified"],
        }
    if select_controller is not None:
        return _blocked("INVALID_SELECTED_RUNTIME", f"Verify the version and runtime identity of {select_controller} and its sibling.")
    return bootstrap.run(
        release_manifest_url=release_manifest_url,
        release_manifest_sha256=release_manifest_sha256,
        plugin_manifest=manifest,
        apply=apply,
        confirmed_plan_sha256=confirmed_plan_sha256,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare or apply the Plugin-owned pinned NLP-refinement CLI installation.")
    parser.add_argument("--plugin-root", type=Path, required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--select-controller", type=Path, help="Remember an explicitly chosen, verified installation")
    action.add_argument("--apply", action="store_true", help="Install only after the user confirms the displayed plan.")
    parser.add_argument("--confirmed-plan-sha256", help="Digest returned by the confirmed setup preview.")
    args = parser.parse_args(argv)
    result = run(plugin_root=args.plugin_root, apply=args.apply, confirmed_plan_sha256=args.confirmed_plan_sha256,
                 select_controller=args.select_controller)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"ALREADY_INSTALLED", "PLAN_READY", "INSTALLED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
