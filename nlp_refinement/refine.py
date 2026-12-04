"""M2 command adapter for durable-local, review-only refinement runs.

This module is deliberately not an MCP server or a Codex command-registration
mechanism. It supplies a testable local command that a later host adapter may
call after capability verification.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from nlp_refinement.artifact_inventory import scan_artifact_inventory
from nlp_refinement.development_runtime import (
    DevelopmentRuntimeError,
    resolve_development_runtime,
    runtime_identity as development_runtime_identity,
)
from nlp_refinement.sensitive_data import likely_secret_kind
from nlp_refinement.state_store import LEDGER_SCHEMA_VERSION, FINAL_STATES, StateStore, StateStoreError
from nlp_refinement.version import CLI_VERSION


# Project identity is independent of the persisted protocol version.  Keep it
# stable while the project-key algorithm itself is unchanged.
PROJECT_KEY_DOMAIN = "nlp-refinement/project-key/v4\\0"


def default_state_root() -> Path:
    configured = os.environ.get("NLP_REFINEMENT_CONTROLLER_STATE_ROOT") or os.environ.get("NLP_REFINEMENT_STATE_ROOT")
    return Path(configured).expanduser() if configured else Path("~/.codex/nlp-refinement-batch-exec-v2").expanduser()


def project_identity(project_dir: Path, explicit_project_id: str | None) -> tuple[str, str]:
    """Return a stable-enough local identity and its disclosure-safe mode.

    The path mode intentionally changes if a non-Git project is moved. A caller
    may use a user-managed project ID to preserve identity across that move.
    """
    if explicit_project_id:
        return f"id:{explicit_project_id}", "explicit-id"
    return f"path:{project_dir.resolve(strict=True)}", "resolved-path"


def project_key(identity: str) -> str:
    return hashlib.sha256(f"{PROJECT_KEY_DOMAIN}{identity}".encode("utf-8")).hexdigest()


def snapshot_hash(value: str) -> str:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("snapshot hash must be a lowercase SHA-256 hex string")
    return value


def now_epoch() -> int:
    return int(time.time())


def output(value: dict[str, Any]) -> None:
    print(json.dumps(value, sort_keys=True, ensure_ascii=False))


def invoked_cli_path() -> Path:
    """Return the console-script path that launched this process.

    Development runtime resolution deliberately applies only to an installed
    console script.  Module execution is not an acceptable substitute for a
    missing CLI during TUI validation.
    """
    candidate = Path(sys.argv[0])
    if not candidate.is_absolute():
        raise DevelopmentRuntimeError("CLI_PATH_INVALID: runtime resolution requires an absolute console-script path")
    if candidate.name != "nlp-refinement":
        raise DevelopmentRuntimeError("CLI_PATH_INVALID: runtime resolution requires the nlp-refinement console script")
    return candidate


def runtime_identity_command() -> int:
    output({"command": "runtime-identity", **development_runtime_identity(invoked_cli_path())})
    return 0


def runtime_resolve_command(args: argparse.Namespace) -> int:
    identity = development_runtime_identity(invoked_cli_path())
    resolved = resolve_development_runtime(
        args.descriptor,
        invoked_executable=invoked_cli_path(),
        identity=identity,
    )
    output({"command": "runtime-resolve", "disposition": "RESOLVED", "resolved_cli": resolved})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlp-refinement")
    parser.add_argument("--version", action="version", version=CLI_VERSION)
    parser.add_argument("--state-root", type=Path, default=default_state_root())
    subcommands = parser.add_subparsers(dest="command", required=True)

    subcommands.add_parser(
        "runtime-identity",
        help="report the machine-readable local CLI interface without creating state",
    )
    runtime_resolve = subcommands.add_parser(
        "runtime-resolve",
        help="verify an explicit development-runtime descriptor without creating state",
    )
    runtime_resolve.add_argument("--descriptor", type=Path, required=True)

    start = subcommands.add_parser("start", help="create a review-only run")
    start.add_argument("--project-dir", type=Path, required=True)
    start.add_argument("--redacted-brief-file", type=Path, required=True)
    start.add_argument("--snapshot-hash", required=True)
    start.add_argument("--project-id", help="stable user-managed identity for a moved project")

    scan = subcommands.add_parser("scan", help="classify NL artifacts under the versioned policy without creating state")
    scan.add_argument("root", type=Path)
    observe = subcommands.add_parser(
        "policy-observe",
        help="record restricted NL artifacts and capability-review facts without model calls",
    )
    observe.add_argument("root", type=Path)
    observe.add_argument("--expected-inventory-hash", required=True)
    capability = subcommands.add_parser("capability-review", help="inspect and acknowledge local NL policy capability events")
    capability_commands = capability.add_subparsers(dest="capability_command", required=True)
    capability_commands.add_parser("status", help="list local OPEN and ACKNOWLEDGED capability events")
    capability_acknowledge = capability_commands.add_parser("acknowledge", help="record one maintainer decision for an OPEN event")
    capability_acknowledge.add_argument("--event-id", required=True)
    capability_acknowledge.add_argument("--decision", required=True, choices=("implement", "defer", "not_product_scope"))
    batch = subcommands.add_parser("batch-create", help="create review-ready child runs for every AUTO policy artifact")
    batch.add_argument("root", type=Path)
    batch.add_argument(
        "--expected-inventory-hash",
        required=True,
        help="inventory_hash returned by the policy scan",
    )
    batch_status = subcommands.add_parser("batch-status", help="read one batch and its child-run states")
    batch_status.add_argument("--batch-id", required=True)
    batch_events = subcommands.add_parser("batch-events", help="read one batch's content-free audit events")
    batch_events.add_argument("--batch-id", required=True)
    status = subcommands.add_parser("status", help="read a run without changing it")
    status.add_argument("--run-id", required=True)

    resume = subcommands.add_parser("resume", help="reopen a run only to check its snapshot")
    resume.add_argument("--run-id", required=True)
    resume.add_argument("--observed-snapshot-hash", required=True)
    resume.add_argument(
        "--retry-blocked",
        action="store_true",
        help="explicitly return a BLOCKED run to READY after its snapshot check",
    )

    retention_preview = subcommands.add_parser("retention-preview", help="show a content-free retention plan without changing the ledger")
    retention_preview.add_argument("--now", type=int, help=argparse.SUPPRESS)
    retention_sweep = subcommands.add_parser("retention-sweep", help="apply one exact, previously previewed retention plan")
    retention_sweep.add_argument("--confirm-plan-hash", required=True)
    retention_sweep.add_argument("--now", type=int, help=argparse.SUPPRESS)
    return parser


def public_status(run: dict[str, Any], event_count: int) -> dict[str, Any]:
    """Never expose the immutable anchor because it carries the redacted brief."""
    return {
        "run_id": run["run_id"],
        "project_key": run["project_key"],
        "state": run["state"],
        "outcome": run["outcome"],
        "revision": run["revision"],
        "target_snapshot_hash": run["target_snapshot_hash"],
        "current_snapshot_hash": run["current_snapshot_hash"],
        "event_count": event_count,
    }


def start(args: argparse.Namespace, store: StateStore) -> int:
    if not args.project_dir.is_dir():
        raise ValueError("project directory must exist and be a directory")
    brief = args.redacted_brief_file.read_text(encoding="utf-8")
    if not brief.strip():
        raise ValueError("redacted brief file must not be empty")
    secret_kind = likely_secret_kind(brief)
    if secret_kind is not None:
        raise ValueError(f"redacted brief rejected by likely-secret guard: {secret_kind}")
    observed_snapshot = snapshot_hash(args.snapshot_hash)
    identity, identity_mode = project_identity(args.project_dir, args.project_id)
    run_id = f"run_{secrets.token_hex(12)}"
    run = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "run_id": run_id,
        "project_key": project_key(identity),
        "target_snapshot_hash": observed_snapshot,
        "current_snapshot_hash": observed_snapshot,
        "state": "DRAFT",
        "outcome": "IN_PROGRESS",
        "revision": 0,
        "retention_policy_version": LEDGER_SCHEMA_VERSION,
    }
    created_at = now_epoch()
    store.create_run(
        run,
        immutable_anchor={
            "redacted_brief": brief,
            "project_identity": identity,
            "identity_mode": identity_mode,
            "redaction_attestation": "caller-supplied-redacted-brief",
        },
        now=created_at,
    )
    lease = store.acquire_lease(run_id, f"m2-start-{secrets.token_hex(8)}", now=created_at)
    ready = store.transition(
        run_id,
        expected_revision=0,
        lease_token=lease["token"],
        next_state="READY",
        next_outcome="IN_PROGRESS",
        observed_snapshot_hash=observed_snapshot,
        now=created_at,
    )
    store.release_lease(run_id, lease["token"], now=created_at)
    result = public_status(ready, len(store.list_events(run_id)))
    result.update({"command": "start", "identity_mode": identity_mode, "next_action": "submit M3 review result"})
    output(result)
    return 0


def scan(args: argparse.Namespace) -> int:
    inventory = scan_artifact_inventory(args.root)
    output({"command": "scan", "root": str(args.root.resolve(strict=True)), "inventory": inventory})
    return 0


def policy_observe(args: argparse.Namespace, store: StateStore) -> int:
    expected_inventory_hash = snapshot_hash(args.expected_inventory_hash)
    inventory = scan_artifact_inventory(args.root)
    if expected_inventory_hash != inventory["inventory_hash"]:
        output({
            "command": "policy-observe", "disposition": "INVENTORY_STALE",
            "expected_inventory_hash": expected_inventory_hash,
            "observed_inventory_hash": inventory["inventory_hash"],
            "no_model_call_attestation": True, "no_target_write_attestation": True,
        })
        return 0
    identity, _identity_mode = project_identity(args.root, None)
    key = project_key(identity)
    store.initialize()
    observed = []
    for item in inventory["restricted"]:
        rule = dict(item["primary_rule"])
        observed.append(store.observe_capability_occurrence(
            {
                "policy_id": inventory["policy_id"],
                "provider_id": rule["provider_id"],
                "provider_version": rule["provider_version"],
                "rule_id": rule["rule_id"],
                "artifact_kind": item["artifact_kind"],
                "restriction_type": item["restriction_type"],
            },
            project_key=key,
            relative_path=str(item["relative_path"]),
            byte_count=int(item["byte_count"]),
            utf8_status=str(item["utf8_status"]),
            now=now_epoch(),
        ))
    output({
        "command": "policy-observe", "disposition": "OBSERVED", "restricted": inventory["restricted"],
        "events": [entry["event"] for entry in observed],
        "no_model_call_attestation": True, "no_target_write_attestation": True,
    })
    return 0


def capability_review(args: argparse.Namespace, store: StateStore) -> int:
    if args.capability_command == "status":
        events = store.list_capability_events()
        output({
            "command": "capability-review", "subcommand": "status", "events": events,
            "open_count": sum(event["state"] == "OPEN" for event in events),
            "no_model_call_attestation": True, "no_target_write_attestation": True,
        })
        return 0
    acknowledged = store.acknowledge_capability_event(
        args.event_id, decision=args.decision, recorded_via="cli-capability-review", now=now_epoch(),
    )
    output({
        "command": "capability-review", "subcommand": "acknowledge", "event": acknowledged,
        "no_model_call_attestation": True, "no_target_write_attestation": True,
    })
    return 0


def batch_create(args: argparse.Namespace, store: StateStore) -> int:
    expected_inventory_hash = snapshot_hash(args.expected_inventory_hash)
    inventory = scan_artifact_inventory(args.root)
    observed_inventory_hash = inventory["inventory_hash"]
    if expected_inventory_hash != observed_inventory_hash:
        output(
            {
                "command": "batch-create",
                "disposition": "INVENTORY_STALE",
                "expected_inventory_hash": expected_inventory_hash,
                "observed_inventory_hash": observed_inventory_hash,
                "no_model_call_attestation": True,
                "no_target_write_attestation": True,
            }
        )
        return 0
    selected = list(inventory["auto"])
    if not selected:
        raise ValueError("batch requires one or more current AUTO policy artifacts")
    identity, identity_mode = project_identity(args.root, None)
    key = project_key(identity)
    batch_id = f"batch_{secrets.token_hex(12)}"
    children: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    for candidate in selected:
        run_id = f"run_{secrets.token_hex(12)}"
        snapshot = str(candidate["sha256"])
        run = {"schema_version": LEDGER_SCHEMA_VERSION, "run_id": run_id, "project_key": key, "target_snapshot_hash": snapshot, "current_snapshot_hash": snapshot, "state": "DRAFT", "outcome": "IN_PROGRESS", "revision": 0, "retention_policy_version": LEDGER_SCHEMA_VERSION}
        anchor = {"batch_id": batch_id, "relative_path": candidate["relative_path"], "project_identity": identity, "identity_mode": identity_mode, "review_intent": "system-default-nl-artifact-review"}
        children.append((run, anchor, str(candidate["relative_path"])))
    store.initialize()
    result = store.create_batch_with_ready_children(
        {"batch_id": batch_id, "project_key": key, "inventory_hash": inventory["inventory_hash"]},
        children,
        now=now_epoch(),
    )
    output({"command": "batch-create", "batch": result, "no_model_call_attestation": True, "no_target_write_attestation": True})
    return 0


def batch_status(args: argparse.Namespace, store: StateStore) -> int:
    output({"command": "batch-status", "batch": store.get_batch(args.batch_id)})
    return 0


def batch_events(args: argparse.Namespace, store: StateStore) -> int:
    output(
        {
            "command": "batch-events",
            "batch_id": args.batch_id,
            "events": store.list_batch_events(args.batch_id),
        }
    )
    return 0


def status(args: argparse.Namespace, store: StateStore) -> int:
    run = store.get_run(args.run_id)
    result = public_status(run, len(store.list_events(args.run_id)))
    result["command"] = "status"
    output(result)
    return 0


def resume(args: argparse.Namespace, store: StateStore) -> int:
    observed_snapshot = snapshot_hash(args.observed_snapshot_hash)
    run = store.get_run(args.run_id)
    if run["state"] in FINAL_STATES:
        result = public_status(run, len(store.list_events(args.run_id)))
        result.update({"command": "resume", "resume_disposition": "terminal-run-not-resumable"})
        output(result)
        return 0

    checked_at = now_epoch()
    lease = store.acquire_lease(args.run_id, f"m2-resume-{secrets.token_hex(8)}", now=checked_at)
    try:
        if observed_snapshot != run["current_snapshot_hash"]:
            run = store.transition(
                args.run_id,
                expected_revision=run["revision"],
                lease_token=lease["token"],
                next_state=run["state"],
                next_outcome=run["outcome"],
                observed_snapshot_hash=observed_snapshot,
                now=checked_at,
            )
            disposition = "snapshot-stale-new-run-required"
        elif run["state"] == "READY":
            disposition = "ready-for-review"
        elif run["state"] == "NEEDS_USER_DECISION":
            disposition = "awaiting-user-decision"
        elif run["state"] == "BLOCKED":
            if args.retry_blocked:
                run = store.transition(
                    args.run_id,
                    expected_revision=run["revision"],
                    lease_token=lease["token"],
                    next_state="READY",
                    next_outcome="IN_PROGRESS",
                    observed_snapshot_hash=observed_snapshot,
                    now=checked_at,
                )
                disposition = "explicit-retry-authorized"
            else:
                disposition = "blocked-explicit-retry-required"
        else:
            disposition = "phase-adapter-required"
    finally:
        store.release_lease(args.run_id, lease["token"], now=checked_at)
    result = public_status(run, len(store.list_events(args.run_id)))
    result.update({"command": "resume", "resume_disposition": disposition})
    output(result)
    return 0


def retention_preview(args: argparse.Namespace, store: StateStore) -> int:
    now = args.now if args.now is not None else now_epoch()
    plan = store.retention_preview(now)
    output({"command": "retention-preview", **plan})
    return 0


def retention_sweep(args: argparse.Namespace, store: StateStore) -> int:
    now = args.now if args.now is not None else now_epoch()
    # Reports are human-readable projections of accepted ledger content.  Any
    # Batch with a purged child could otherwise retain that content outside the
    # StateStore's retention boundary, so remove only its regular local report.
    from nlp_refinement.reports import directory, purge_reports
    with directory(store.database_path.parent) as fd, store.phase_transaction():
        preview = store.retention_preview(now)
        affected_batches = store.batch_ids_for_run_ids([
            str(action["run_id"]) for action in preview["actions"] if action["action"] == "purge-run"
        ])
        applied = store.apply_retention(args.confirm_plan_hash, now)
        removed_reports = [batch_id for batch_id in affected_batches if purge_reports(fd, batch_id)]
    output({"command": "retention-sweep", **applied, "removed_report_batch_ids": removed_reports})
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in {"runtime-identity", "runtime-resolve"}:
        try:
            if args.command == "runtime-identity":
                return runtime_identity_command()
            return runtime_resolve_command(args)
        except (DevelopmentRuntimeError, OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    if args.command == "scan":
        try:
            return scan(args)
        except (OSError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    store = StateStore(args.state_root / "state.db")
    if args.command in {"batch-create", "policy-observe", "capability-review"}:
        try:
            if args.command == "policy-observe":
                return policy_observe(args, store)
            if args.command == "capability-review":
                if args.capability_command == "status" and not store.database_path.exists():
                    output({
                        "command": "capability-review", "subcommand": "status", "events": [],
                        "open_count": 0, "no_model_call_attestation": True,
                        "no_target_write_attestation": True,
                    })
                    return 0
                store.initialize()
                return capability_review(args, store)
            return batch_create(args, store)
        except (KeyError, OSError, StateStoreError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    if args.command == "retention-preview" and not store.database_path.exists():
        now = args.now if args.now is not None else now_epoch()
        output({"command": "retention-preview", **store.empty_retention_preview(now)})
        return 0
    store.initialize()
    try:
        if args.command == "start":
            return start(args, store)
        if args.command == "batch-status":
            return batch_status(args, store)
        if args.command == "batch-events":
            return batch_events(args, store)
        if args.command == "status":
            return status(args, store)
        if args.command == "resume":
            return resume(args, store)
        if args.command == "retention-preview":
            return retention_preview(args, store)
        if args.command == "retention-sweep":
            return retention_sweep(args, store)
        raise AssertionError(f"unsupported normal command: {args.command}")
    except (KeyError, OSError, StateStoreError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
