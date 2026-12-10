"""Foreground terminal and TUI entry point for batch review."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import secrets
import sys
import sqlite3
from typing import Any

from nlp_refinement.batch_workflow import run_batch
from nlp_refinement.codex_exec import TurnError
from nlp_refinement.reports import report_roles, reports
from nlp_refinement.artifact_inventory import scan_artifact_inventory
from nlp_refinement.controller_lock import ControllerAlreadyRunning, exclusive
from nlp_refinement.refine import default_state_root, now_epoch, project_identity, project_key
from nlp_refinement.state_store import LEDGER_SCHEMA_VERSION, StateStore, StateStoreError
from nlp_refinement.tui_workflow import find_resumable_batches, workflow_disposition
from nlp_refinement.version import CLI_VERSION


class ControllerInputError(ValueError):
    pass


CONTROLLER_INTERFACE = "nlp-refinement-batch-codex-exec/v1"
CONTROLLER_SUBCOMMANDS = ("runtime-identity", "start", "resume", "status", "reports")
OUTPUT_MODES = ("jsonl", "tui-final")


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
        "output_modes": list(OUTPUT_MODES),
        "executable": str(resolved),
        "no_target_write_attestation": True,
    }


def default_controller_state_root() -> Path:
    return default_state_root()


def _output(value: dict[str, Any]) -> None:
    print(json.dumps(value, sort_keys=True, ensure_ascii=False), flush=True)


def _progress(*, event: str, batch_id: str, run_id: str | None = None, role: str | None = None) -> None:
    """Emit one content-free JSONL lifecycle record for an interactive launcher."""
    value: dict[str, Any] = {
        "schema_version": "nlp-refinement-controller-progress/v1",
        "event": event,
        "batch_id": batch_id,
    }
    if run_id is not None:
        value["run_id"] = run_id
    if role is not None:
        value["role"] = role
    _output(value)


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
    if scan_artifact_inventory(root)["inventory_hash"] != inventory["inventory_hash"]:
        raise ControllerInputError("INVENTORY_STALE")
    batch = store.create_batch_with_ready_children(
        {"batch_id": batch_id, "project_key": key, "inventory_hash": inventory["inventory_hash"]},
        children,
        now=now_epoch(),
    )
    return {"disposition": "BATCH_CREATED", "batch": batch, "restricted": inventory["restricted"]}


def _artifact_summary(store: StateStore, item: dict[str, Any]) -> dict[str, Any]:
    run_id = str(item["child_run_id"])
    run = store.get_run(run_id)
    findings = store.list_findings(run_id)
    artifacts = store.list_artifacts(run_id)
    review = next((artifact for artifact in artifacts if artifact["kind"] == "review"), None)
    proposal = next((artifact for artifact in artifacts if artifact["kind"] == "proposal"), None)
    review_result: dict[str, Any] = {}
    if review is not None:
        try:
            parsed = json.loads(str(review["body"]))
            if isinstance(parsed, dict):
                review_result = parsed
        except json.JSONDecodeError:
            pass
    review_by_fingerprint = {
        str(finding.get("fingerprint")): finding
        for finding in review_result.get("findings", [])
        if isinstance(finding, dict)
    }
    proposal_result: dict[str, Any] = {}
    if proposal is not None:
        try:
            stored = json.loads(str(proposal["body"]))
            candidate = stored.get("proposal_result") if isinstance(stored, dict) else None
            if isinstance(candidate, dict):
                proposal_result = candidate
        except json.JSONDecodeError:
            pass
    proposals_by_finding = {
        str(candidate.get("finding_id")): candidate
        for candidate in proposal_result.get("proposals", [])
        if isinstance(candidate, dict)
    }
    locations = store.phase_record(run_id, "reviewer") or {}
    draft = store.phase_record(run_id, "proposer")
    independent = store.phase_record(run_id, "proposal-assessor")
    edits = {p["finding_id"]: p for p in (draft or {}).get("proposals", [])}
    origins = store.phase_record(run_id, "review-evidence") or {}
    checks = store.phase_record(run_id, "cross-file-checks") or []
    rendered_findings: list[dict[str, Any]] = []
    for finding in findings:
        source = review_by_fingerprint.get(str(finding["fingerprint"]), {})
        proposed = proposals_by_finding.get(str(finding["finding_id"]))
        assessment = proposed.get("assessment") if isinstance(proposed, dict) else None
        rendered_findings.append({
            "finding_id": finding["finding_id"],
            "severity": finding["origin_severity"],
            "gate": finding["effective_gate"],
            "status": finding["status"],
            **origins.get(finding["fingerprint"], {}),
            "evidence_line": locations.get(finding["fingerprint"]),
            "statement": source.get("statement"),
            "evidence": source.get("evidence"),
            "recommendation": source.get("recommendation"),
            "suggested_edit": edits.get(finding["finding_id"]),
            "assessment_reason": (independent or {}).get("reasons", {}).get(finding["finding_id"]),
            "proposal": None if proposed is None else {
                "rationale": proposed.get("rationale"),
                "unified_diff": proposed.get("unified_diff"),
                "verification_plan": proposed.get("verification_plan"),
                "regression_plan": proposed.get("regression_plan"),
                "known_risks": proposed.get("known_risks"),
                "claims_not_yet_verified": proposed.get("claims_not_yet_verified"),
                "assessment_recommendation": assessment.get("recommendation") if isinstance(assessment, dict) else None,
                "runtime_effectiveness": assessment.get("runtime_effectiveness") if isinstance(assessment, dict) else None,
            },
        })
    disposition = workflow_disposition(run, findings, artifacts)
    dependency = None
    if disposition == "BLOCKED":
        dependency = next((e["payload"]["dependency"] for e in reversed(store.list_events(run_id))
                           if e["event_type"] == "controller-preflight-failure" and "dependency" in e["payload"]), None)
    return {
        **({"changed_evidence_source": dependency} if dependency else {}),
        **({"cross_file_checks": checks} if checks else {}),
        "relative_path": item["relative_path"],
        "run_id": run_id,
        "disposition": disposition,
        "snapshot_hash": item["snapshot_hash"],
        "evidence_lines": locations,
        "records": {"review": review_result or None, "proposal": draft, "assessment": independent},
        "review": {
            "artifact_id": None if review is None else review["artifact_id"],
            "summary": review_result.get("summary"),
            "finding_count": len(findings),
        },
        "proposal": {
            "artifact_id": None if proposal is None else proposal["artifact_id"],
            "proposal_count": len(proposals_by_finding),
        },
        "findings": rendered_findings,
    }


def _batch_summaries(store: StateStore, batch: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _artifact_summary(store, dict(item))
        for item in batch["items"]
        if item["member_status"] == "ACTIVE"
    ]


def batch_view(store, batch_id, *, write=False, listing_only=False):
    with store.phase_transaction(read_only=not write):
        return _batch_view(store, store.get_batch(batch_id), write, listing_only)


def _batch_view(store, batch, write, listing_only):
    summaries = _batch_summaries(store, batch)
    dispositions = {item["disposition"] for item in summaries}
    events = store.list_batch_events(batch["batch_id"])
    last = events[-1] if events else {}
    status = "COMPLETE"
    if dispositions & {"BLOCKED", "SNAPSHOT_STALE", "STALE"} or last.get("event_type") == "phase-rejected":
        status = "PARTIAL"
    elif dispositions & {"NEEDS_REVIEW", "NEEDS_PROPOSAL"}:
        status = "RUNNING"
    row = {"batch_id": batch["batch_id"], "workflow_status": status,
           "created_local": datetime.fromtimestamp(batch["created_at"]).isoformat(" ", timespec="minutes")}
    if listing_only:
        return row
    roles = report_roles(summaries)
    links = reports(store.database_path.parent, batch["batch_id"], summaries, roles, write=write)
    for summary in summaries:
        del summary["records"]
    rejection = {}
    if last.get("event_type") == "phase-rejected":
        receipt = last["payload"]
        detail = receipt.get("diagnostic_detail", {})
        member = next((s for s in summaries if s["run_id"] == detail.get("run_id")), None)
        rejection = {"diagnostic": receipt["diagnostic"], "diagnostic_detail": dict(detail)}
        if member:
            rejection["diagnostic_detail"]["relative_path"] = member["relative_path"]
    counts = {
        "reviewed_files": sum(s["review"]["artifact_id"] is not None for s in summaries),
        "findings": sum(s["review"]["finding_count"] for s in summaries),
        "proposals": sum(s["proposal"]["proposal_count"] for s in summaries),
    }
    accepted_reviews = [e["payload"] for e in events if e["event_type"] == "phase-accepted"
                        and e["payload"].get("packet_version") == "batch-exec/v4"]
    groups = [sorted(b["artifact_relative_path"] for b in r["member_bindings"].values()) for r in accepted_reviews]
    unresolved = [{"relative_path": item["relative_path"], "reason": check["reason"]}
                  for item in summaries for check in item.get("cross_file_checks", []) if check["verdict"] == "insufficient"]
    coverage = {"accepted_review_groups": groups, "split_across_groups": len(groups) > 1,
                "unresolved_candidates": unresolved}
    return {**rejection, **row, "cross_file_coverage": coverage, "status": batch["status"], "review_counts": counts,
            "artifact_summaries": summaries, "report_roles": roles, "reports": links, "last_event": last}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlp-refinement-controller")
    parser.add_argument("--version", action="version", version=CLI_VERSION)
    parser.add_argument("--state-root", type=Path, default=default_controller_state_root())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("runtime-identity", help="report the machine-readable controller interface without creating state")
    start = commands.add_parser("start", help="create and drain a Batch for the invocation cwd")
    start.add_argument("--output", choices=OUTPUT_MODES, default="jsonl")
    resume = commands.add_parser("resume", help="drain the one resumable Batch for the invocation cwd")
    resume.add_argument("batch_id", nargs="?")
    resume.add_argument("--output", choices=OUTPUT_MODES, default="jsonl")
    commands.add_parser("status", help="show batch status for the invocation cwd").add_argument("batch_id", nargs="?")
    commands.add_parser("reports", help="export accepted records for a batch in this project").add_argument("batch_id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "runtime-identity":
            _output({"command": args.command, **_controller_identity()})
            return 0
        root = Path.cwd().resolve(strict=True)
        state = args.state_root.expanduser().resolve()
        if state.is_relative_to(root) or root.is_relative_to(state):
            raise ControllerInputError("TARGET_AND_STATE_MUST_BE_DISJOINT")
        store = StateStore(state / "state.db")
        if store.database_path.is_symlink():
            raise ControllerInputError("STATE_DB_SYMLINK")
        if args.command == "status" and not store.database_path.exists():
            _output({"command": "status", "batches": [], "no_target_write_attestation": True})
            return 0
        if args.command == "resume" and not store.database_path.exists():
            _output({"command": "resume", "disposition": "NO_RESUMABLE_BATCH"})
            return 0
        identity, _ = project_identity(root, None)
        if args.command == "status":
            store.verify_batch_schema()
            batches = store.list_batches_for_project(project_key(identity))
            if args.batch_id:
                batches = [b for b in batches if b["batch_id"] == args.batch_id]
            views = []
            for batch in batches:
                view = batch_view(store, batch["batch_id"])
                created = view["created_local"].split()[0]
                if view["workflow_status"] == "COMPLETE":
                    heading = f"正在查看历史批次 · 创建于 {created} · 本次未启动审查"
                else:
                    heading = f"正在查看批次进度 · 创建于 {created} · 本次查询未启动或恢复审查"
                views.append({**view, "status_heading": heading})
            _output({"command": "status", "batches": views,
                     "no_target_write_attestation": True})
            return 0
        with exclusive(state):
            if args.command == "reports":
                store.verify_batch_schema()
                batch = store.get_batch(args.batch_id)
                if batch["project_key"] != project_key(identity):
                    raise ControllerInputError("PROJECT_MISMATCH")
                _output(batch_view(store, args.batch_id, write=True))
                return 0
            store.initialize()
            candidates = find_resumable_batches(store, root)
            restricted = []
            if args.command == "start":
                if len(candidates) > 1:
                    raise ControllerInputError("MULTIPLE_RESUMABLE_BATCHES")
                if candidates:
                    raise ControllerInputError("RESUME_REQUIRED")
                prepared = _create_batch(store, root)
                if prepared["disposition"] != "BATCH_CREATED":
                    _output(prepared)
                    return 0
                batch_id = prepared["batch"]["batch_id"]
                restricted = prepared["restricted"]
            else:
                if args.batch_id:
                    candidates = [b for b in candidates if b == args.batch_id]
                if not candidates:
                    _output({"command": "resume", "disposition": "NO_RESUMABLE_BATCH"})
                    return 0
                if len(candidates) > 1:
                    rows = [batch_view(store, candidate, listing_only=True) for candidate in candidates]
                    _output({"command": "resume", "disposition": "MULTIPLE_RESUMABLE_BATCHES", "batches": rows})
                    return 0
                batch_id = candidates[0]
            def progress(role):
                if args.output == "jsonl":
                    _progress(event="phase-dispatch", batch_id=batch_id, role=role)
            try:
                result = run_batch(store, root, batch_id, progress)
                code = 0
            except TurnError as error:
                result = {"controller_status": "PARTIAL", "diagnostic": str(error)}
                code = 2
            _output({"command": args.command, **result, **batch_view(store, batch_id, write=True),
                     "restricted": restricted, "output_mode": args.output, "no_target_write_attestation": True})
            return code
    except (ValueError, KeyError, ControllerAlreadyRunning, StateStoreError, OSError, sqlite3.Error) as error:
        _output({"command": args.command, "disposition": str(error), "no_target_write_attestation": True})
        return 2


if __name__ == "__main__":
    sys.exit(main())
