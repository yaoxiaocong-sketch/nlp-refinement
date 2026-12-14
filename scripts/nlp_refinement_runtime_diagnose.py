#!/usr/bin/env python3
"""Read-only Plugin preflight. Query runtime identity without starting setup or a batch."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

# Load the sibling shipped with this Plugin even with Python's isolated mode.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nlp_refinement_runtime_bootstrap as bootstrap


MANIFEST = Path(__file__).resolve().parents[1] / ".codex-plugin" / "plugin.json"
CONTROLLER = "nlp-refinement-controller"
MAINTENANCE = "nlp-refinement"


def check_identity(path: Path, version: str, *, controller: bool) -> dict:
    details = {"checked_path": str(path)}
    try:
        if not path.is_file():
            return {**details, "code": "CONTROLLER_NOT_FOUND" if controller else "MAINTENANCE_NOT_FOUND"}
    except OSError:
        return {**details, "code": "PATH_UNAVAILABLE"}
    if not os.access(path, os.X_OK):
        return {**details, "code": "NOT_EXECUTABLE"}
    try:
        identity = bootstrap._read_runtime_identity(path, timeout=5)
    except subprocess.TimeoutExpired:
        return {**details, "code": "IDENTITY_TIMEOUT"}
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return {**details, "code": "IDENTITY_UNAVAILABLE"}
    mismatch = bootstrap.identity_mismatch(identity, executable=path, version=version, controller=controller)
    if mismatch:
        return {**details, "code": "IDENTITY_MISMATCH", **mismatch}
    return {}


def diagnose(args: argparse.Namespace) -> dict:
    on_path = shutil.which(CONTROLLER)
    selected = args.controller
    source = "explicit" if selected is not None else "path"
    if args.candidate is not None or args.scripts_dir is not None:
        source = "candidate"
        selected = args.candidate if args.candidate is not None else args.scripts_dir / CONTROLLER
    failure_action = {"path": "preview-setup", "candidate": "repair-candidate",
                      "explicit": "repair-specified-installation"}[source]
    result = {"status": "BLOCKED", "source": source, "path_controller": on_path, "next_action": failure_action}
    try:
        plugin = bootstrap.read_json_object(MANIFEST)
        version = plugin.get("version")
        if plugin.get("name") != bootstrap.PACKAGE_NAME or not isinstance(version, str) or not version.strip():
            raise ValueError("Invalid Plugin name or version.")
    except ValueError as error:
        return {**result, "code": "PLUGIN_MANIFEST_INVALID", "checked_path": str(MANIFEST),
                "reason": str(error), "next_action": "repair-plugin"}
    if selected is None and not args.path_only:
        try:
            selected = bootstrap.selected_controller(version)
        except (OSError, RuntimeError, ValueError) as error:
            return {**result, "code": "INVALID_RUNTIME_SELECTION", "reason": str(error),
                    "checked_path": str(bootstrap.selection_file()), "next_action": "repair-selected-installation"}
        if selected is not None:
            source = result["source"] = "registered"
            failure_action = result["next_action"] = "repair-selected-installation"
    if selected is not None and not selected.is_absolute():
        return {**result, "code": "ABSOLUTE_PATH_REQUIRED", "checked_path": str(selected)}
    if selected is None and on_path is None:
        return {**result, "code": "CONTROLLER_NOT_FOUND", "next_action": "ask-for-installation-path"}
    selected = selected if selected is not None else Path(on_path)
    try:
        paths = bootstrap.resolved_runtime_paths(selected)
    except (FileNotFoundError, NotADirectoryError):
        return {**result, "code": "CONTROLLER_NOT_FOUND", "checked_path": str(selected),
                "next_action": "check-path-or-preview-setup" if source == "candidate" else failure_action}
    except (OSError, RuntimeError, ValueError):
        return {**result, "code": "PATH_UNAVAILABLE", "checked_path": str(selected)}
    executable = paths[CONTROLLER]
    if source == "registered" and executable != selected:
        return {**result, "code": "REGISTERED_PATH_CHANGED", "checked_path": str(selected)}
    failure = check_identity(executable, version, controller=True)
    if failure:
        return {**result, **failure}
    result.update(executable=str(executable), distribution_version=version)
    if args.maintenance:
        sibling = paths[MAINTENANCE]
        failure = check_identity(sibling, version, controller=False)
        if failure:
            return {**result, **failure}
        result["maintenance_executable"] = str(sibling)

    action = "use-verified-runtime"
    if source == "candidate":
        try:
            on_path_matches = on_path is not None and Path(on_path).resolve(strict=True) == executable
        except (OSError, RuntimeError, ValueError):
            on_path_matches = False
        action = "already-on-path" if on_path_matches else "recheck-in-new-session"
    return {**result, "status": "COMPATIBLE", "next_action": action}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--path-only", action="store_true", help="Diagnose lookup by name on this PATH")
    selection.add_argument("--controller", type=Path, help="Explicit absolute controller for a development installation")
    selection.add_argument("--candidate", type=Path, help="Absolute executable to diagnose without selecting it")
    selection.add_argument("--scripts-dir", type=Path, help="Absolute scripts_dir from a confirmed installation plan")
    parser.add_argument("--maintenance", action="store_true", help="Also verify the controller's sibling maintenance CLI")
    result = diagnose(parser.parse_args())
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "COMPATIBLE" else 2


if __name__ == "__main__":
    raise SystemExit(main())
