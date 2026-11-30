"""Foreground entry point for the host-owned NLP-refinement controller."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any

from nlp_refinement.app_server_transport import CodexAppServerTransport
from nlp_refinement.artifact_inventory import scan_artifact_inventory
from nlp_refinement.controller import ControllerInputError, ControllerRunner, HostTransportError, resolve_target_root
from nlp_refinement.controller_journal import ControllerAlreadyRunning, ControllerJournal
from nlp_refinement.refine import now_epoch, project_identity, project_key
from nlp_refinement.state_store import FINAL_STATES, LEDGER_SCHEMA_VERSION, StateStore
from nlp_refinement.tui_workflow import find_resumable_batches
from nlp_refinement.version import CLI_VERSION


CONTROLLER_INTERFACE = "nlp-refinement-foreground-controller/v1"
CONTROLLER_SUBCOMMANDS = ("runtime-identity", "start", "resume", "status", "probe")


def _controller_identity() -> dict[str, Any]:
    executable = Path(sys.argv[0])
    try:
        resolved = executable.resolve(strict=True)
    except OSError as error:
        raise ControllerInputError("CONTROLLER_PATH_INVALID") from error
    if resolved.name != "nlp-refinement-controller" or not resolved.is_file():
        raise ControllerInputError("CONTROLLER_PATH_INVALID")
    return {
        "schema_version": "nlp-refinement-controller-runtime-identity/v1",
        "distribution_name": "nlp-refinement-cli",
        "distribution_version": CLI_VERSION,
        "interface_version": CONTROLLER_INTERFACE,
        "commands": list(CONTROLLER_SUBCOMMANDS),
        "executable": str(resolved),
        "no_target_write_attestation": True,
    }


def default_controller_state_root() -> Path:
    configured = os.environ.get("NLP_REFINEMENT_CONTROLLER_STATE_ROOT")
    return Path(configured).expanduser() if configured else Path("~/.codex/nlp-refinement-controller").expanduser()


def _output(value: dict[str, Any]) -> None:
    print(json.dumps(value, sort_keys=True, ensure_ascii=False))


def _observe_restricted(store: StateStore, root: Path, inventory: dict[str, Any]) -> None:
    identity, _ = project_identity(root, None)
    for item in inventory["restricted"]:
        rule = dict(item["primary_rule"])
        store.observe_capability_occurrence(
            {
                "policy_id": inventory["policy_id"],
                "provider_id": rule["provider_id"],
                "provider_version": rule["provider_version"],
                "rule_id": rule["rule_id"],
                "artifact_kind": item["artifact_kind"],
                "restriction_type": item["restriction_type"],
            },
            project_key=project_key(identity),
            relative_path=str(item["relative_path"]),
            byte_count=int(item["byte_count"]),
            utf8_status=str(item["utf8_status"]),
            now=now_epoch(),
        )


def _create_batch(store: StateStore, root: Path) -> dict[str, Any]:
    inventory = scan_artifact_inventory(root)
    store.initialize()
    _observe_restricted(store, root, inventory)
    selected = list(inventory["auto"])
    if not selected:
        return {"disposition": "NO_AUTO_ARTIFACTS", "inventory": inventory}
    identity, identity_mode = project_identity(root, None)
    key = project_key(identity)
    batch_id = f"batch_{secrets.token_hex(12)}"
    children: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for candidate in selected:
        run_id = f"run_{secrets.token_hex(12)}"
        snapshot = str(candidate["sha256"])
        children.append((
            {
                "schema_version": LEDGER_SCHEMA_VERSION,
                "run_id": run_id,
                "project_key": key,
                "target_snapshot_hash": snapshot,
                "current_snapshot_hash": snapshot,
                "state": "DRAFT",
                "outcome": "IN_PROGRESS",
                "revision": 0,
                "retention_policy_version": LEDGER_SCHEMA_VERSION,
            },
            {
                "batch_id": batch_id,
                "relative_path": candidate["relative_path"],
                "project_identity": identity,
                "identity_mode": identity_mode,
                "review_intent": "system-default-nl-artifact-review",
            },
            str(candidate["relative_path"]),
        ))
    batch = store.create_batch_with_ready_children(
        {"batch_id": batch_id, "project_key": key, "inventory_hash": inventory["inventory_hash"]},
        children,
        now=now_epoch(),
    )
    return {"disposition": "BATCH_CREATED", "batch": batch, "restricted": inventory["restricted"]}


def _resumable_batch(store: StateStore, root: Path) -> dict[str, Any] | None:
    batch_ids = find_resumable_batches(store, root)
    if len(batch_ids) == 1:
        return store.get_batch(batch_ids[0])
    if len(batch_ids) > 1:
        raise ControllerInputError("MULTIPLE_RESUMABLE_BATCHES")
    return None


def _run_controller(store: StateStore, root: Path, batch_id: str) -> dict[str, Any]:
    journal = ControllerJournal(store.database_path.parent / "controller.db")
    with journal.exclusive():
        # Any former process can no longer hold the advisory file lock.  Its
        # in-flight host turns are never trusted after a restart; the ledger
        # remains at the last accepted phase and receives a fresh child.
        abandoned_attempt_ids = journal.abandon_inflight_for_batch(batch_id)
        batch = store.get_batch(batch_id)
        session_id = journal.start_session(
            batch_id=batch_id,
            project_key=str(batch["project_key"]),
        )
        transport = CodexAppServerTransport()
        try:
            transport.connect()
            result = ControllerRunner(
                store,
                transport,
                target_root=root,
                journal=journal,
                session_id=session_id,
            ).run_batch(batch_id)
            return {
                **result,
                "controller_session_id": session_id,
                "abandoned_prior_attempt_ids": abandoned_attempt_ids,
            }
        finally:
            transport.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlp-refinement-controller")
    parser.add_argument("--version", action="version", version=CLI_VERSION)
    parser.add_argument("--state-root", type=Path, default=default_controller_state_root())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("runtime-identity", help="report the machine-readable controller interface without creating state")
    commands.add_parser("start", help="create and drain a Batch for the invocation cwd")
    commands.add_parser("resume", help="drain the one resumable Batch for the invocation cwd")
    commands.add_parser("status", help="show resumable Batch status for the invocation cwd")
    commands.add_parser("probe", help="run a disposable app-server capability probe")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "runtime-identity":
        try:
            _output({"command": "runtime-identity", **_controller_identity()})
            return 0
        except ControllerInputError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    store = StateStore(args.state_root / "state.db")
    try:
        if args.command == "probe":
            transport = CodexAppServerTransport()
            try:
                _output({"command": "probe", **transport.probe(), "no_target_write_attestation": True})
            finally:
                transport.close()
            return 0
        root = resolve_target_root()
        if args.command == "status":
            if not (args.state_root / "state.db").exists():
                _output({"command": "status", "batches": [], "no_target_write_attestation": True})
                return 0
            _output({
                "command": "status",
                "batches": [store.get_batch(batch_id) for batch_id in find_resumable_batches(store, root)],
                "no_target_write_attestation": True,
            })
            return 0
        if args.command == "start":
            if (args.state_root / "state.db").exists() and _resumable_batch(store, root) is not None:
                _output({"command": "start", "disposition": "RESUME_REQUIRED", "no_target_write_attestation": True})
                return 2
            prepared = _create_batch(store, root)
            if prepared["disposition"] != "BATCH_CREATED":
                _output({"command": "start", **prepared, "no_target_write_attestation": True})
                return 0
            batch_id = str(prepared["batch"]["batch_id"])
        else:
            if not (args.state_root / "state.db").exists():
                _output({"command": "resume", "disposition": "NO_RESUMABLE_BATCH", "no_target_write_attestation": True})
                return 0
            batch = _resumable_batch(store, root)
            if batch is None:
                _output({"command": "resume", "disposition": "NO_RESUMABLE_BATCH", "no_target_write_attestation": True})
                return 0
            batch_id = str(batch["batch_id"])
        _output({"command": args.command, **_run_controller(store, root, batch_id)})
        return 0
    except (ControllerInputError, ControllerAlreadyRunning) as error:
        _output({"command": args.command, "disposition": str(error), "no_target_write_attestation": True})
        return 2
    except HostTransportError as error:
        _output({"command": args.command, "disposition": str(error).upper().replace("-", "_"), "no_target_write_attestation": True})
        return 2


if __name__ == "__main__":
    sys.exit(main())
