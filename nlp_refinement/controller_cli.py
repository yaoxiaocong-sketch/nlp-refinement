"""Foreground terminal and TUI entry point for batch review."""

from __future__ import annotations

import argparse
import hashlib
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import secrets
import sys
import sqlite3
from typing import Any

from nlp_refinement.batch_workflow import run_batch
from nlp_refinement import evidence_broker, premise_verification
from nlp_refinement.codex_exec import TurnError, canonical, decode, digest, safe_strings
from nlp_refinement.presentation import compact
from nlp_refinement.reports import report_roles, reports
from nlp_refinement.artifact_inventory import scan_artifact_inventory
from nlp_refinement.controller_lock import ControllerAlreadyRunning, exclusive
from nlp_refinement.refine import default_state_root, now_epoch, project_identity, project_key
from nlp_refinement.state_store import LEDGER_SCHEMA_VERSION, StateStore, StateStoreError
from nlp_refinement.tui_workflow import find_resumable_batches, is_no_draft, workflow_disposition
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


def _create_batch(store: StateStore, root: Path, *, only_path=None, include=()) -> dict[str, Any]:
    inventory = scan_artifact_inventory(root, directory=True, include=include)
    _observe_restricted(store, root, inventory)
    selected = [entry for entry in inventory["auto"] if only_path is None or entry["relative_path"] == only_path]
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
    if scan_artifact_inventory(root, directory=True, include=include)["inventory_hash"] != inventory["inventory_hash"]:
        raise ControllerInputError("INVENTORY_STALE")
    batch = store.create_batch_with_ready_children(
        {"batch_id": batch_id, "project_key": key, "inventory_hash": inventory["inventory_hash"]},
        children,
        now=now_epoch(),
    )
    return {"disposition": "BATCH_CREATED", "batch": batch, "restricted": inventory["restricted"]}


def prepare_cross_followup(store, root, project, args, resumable):
    original = store.get_batch(args.recheck)
    if original["project_key"] != project:
        raise ControllerInputError("PROJECT_MISMATCH")
    pending = [(m, c) for m in original["items"] if m["member_status"] == "ACTIVE"
               for c in store.phase_record(m["child_run_id"], "cross-file-checks") or []
               if c["verdict"] == "insufficient" and c.get("candidate")
               and (not args.candidate or c["candidate_fingerprint"] == args.candidate)]
    if len(pending) != 1:
        return {"disposition": "CHOOSE_PENDING_CANDIDATE" if pending else "NO_RECHECKABLE_CANDIDATE",
                "candidates": [c["candidate_fingerprint"] for _, c in pending]}
    member, check = pending[0]
    snapshots = {source["relative_path"]: source["snapshot_hash"] for source in check["sources"]}
    if not premise_verification.sources_current(root, {"source_snapshots": snapshots}):
        return {"disposition": "CANDIDATE_SNAPSHOT_CHANGED"}
    if args.evidence:
        path = args.evidence.resolve(strict=True)
        if path.is_relative_to(root) or not path.is_file() or path.stat().st_size > 32_000:
            raise ControllerInputError("USE_OWNER_LOCAL_EVIDENCE_RECEIPT")
        with path.open("rb") as stream:
            raw = stream.read(32_001)
        if len(raw) > 32_000:
            raise ControllerInputError("EVIDENCE_RECEIPT_TOO_LARGE")
        receipt = decode(raw)
        safe_strings(receipt)
        fields = {"schema", "candidate_fingerprint", "batch_id", "conditions", "observed", "source_snapshots"}
        if (not isinstance(receipt, dict) or set(receipt) != fields or receipt["schema"] != evidence_broker.CROSS_V1
                or receipt["batch_id"] != original["batch_id"] or receipt["candidate_fingerprint"] != check["candidate_fingerprint"]
                or not all(isinstance(receipt[k], str) and receipt[k].strip() for k in ("conditions", "observed"))):
            raise ControllerInputError("INVALID_EVIDENCE_RECEIPT")
        expected = set(snapshots)
        if check["gap"]["kind"] == "diagnostic-lookup":
            expected.add("scripts/nlp_refinement_runtime_diagnose.py")
        hashes = receipt["source_snapshots"]
        if (not isinstance(hashes, dict) or set(hashes) != expected or any(hashes[k] != h for k, h in snapshots.items())
                or not premise_verification.sources_current(root, receipt)):
            raise ControllerInputError("EVIDENCE_RECEIPT_SNAPSHOT_MISMATCH")
        observation = {"kind": check["gap"]["kind"], "scope": "owner-attested observation for the stated conditions only",
                       "conditions": receipt["conditions"], "observed": receipt["observed"], "source_snapshots": hashes}
    else:
        observation = premise_verification.cross_observation(root, check["gap"], check["sources"])
    if not observation or observation == check.get("observation"):
        return {"disposition": "NO_NEW_EVIDENCE", "gap": check["gap"]}
    key = digest(canonical([args.recheck, check["candidate_fingerprint"], observation]).encode())
    existing = store.phase_record(member["child_run_id"], "cross-followup:" + key)
    if existing:
        disposition = "RESUME_REQUIRED" if existing["batch_id"] in resumable else "ALREADY_RECHECKED"
        return {"disposition": disposition, "batch_id": existing["batch_id"]}
    if resumable:
        return {"disposition": "RESUME_REQUIRED", "candidates": resumable}
    with store.phase_transaction():
        path = member["relative_path"]
        prepared = _create_batch(store, root, only_path=path, include=[path])
        if prepared["disposition"] != "BATCH_CREATED":
            return prepared
        batch = prepared["batch"]
        evidence_broker.bind(store, batch, {"project": True, "sources": [], "receipt": None})
        item, = batch["items"]
        if item["snapshot_hash"] != member["snapshot_hash"]:
            raise ControllerInputError("CANDIDATE_SNAPSHOT_CHANGED")
        store.save_phase(item["child_run_id"], "cross-followup",
                         {"original_batch": args.recheck, "check": check, "observation": observation})
        store.save_phase(member["child_run_id"], "cross-followup:" + key, {"batch_id": batch["batch_id"]})
        store.phase_event(batch["batch_id"], "recheck-created", {"original_batch": args.recheck,
                          "candidate_fingerprint": check["candidate_fingerprint"]}, now_epoch())
    return prepared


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
    impact = store.phase_record(run_id, "rule-impact") or {}
    independent = store.phase_record(run_id, "proposal-assessor")
    outcomes = {p["finding_id"]: p for p in (draft or {}).get("proposals", [])}
    judgments = {p["finding_id"]: p for p in (independent or {}).get("assessment", {}).get("assessments", [])}
    origins = store.phase_record(run_id, "review-evidence") or {}
    checks = store.phase_record(run_id, "cross-file-checks") or []
    defect_checks = store.phase_record(run_id, "defect-checks")
    verification = store.phase_record(run_id, "premise-verification") or {}
    rendered_findings: list[dict[str, Any]] = []
    for finding in findings:
        key = finding["finding_id"]
        edit = outcomes.get(key)
        no_draft = {}
        if is_no_draft(edit):
            no_draft = {k: edit[k] for k in ("missing_evidence", "drafting_impact")}
            if key in judgments:
                no_draft.update({k: judgments[key][k] for k in ("drafting_status", "drafting_reason")})
            edit = None
        check = verification.get(key, {})
        if check.get("outcome") in {"unresolved", "contradicted"}:
            if no_draft:
                verification[key] = dict(check, no_draft=no_draft)
            continue
        source = review_by_fingerprint.get(str(finding["fingerprint"]), {})
        proposed = proposals_by_finding.get(str(finding["finding_id"]))
        assessment = proposed.get("assessment") if isinstance(proposed, dict) else None
        rendered_findings.append({
            "finding_id": finding["finding_id"],
            "fingerprint": finding["fingerprint"],
            "severity": finding["origin_severity"],
            "gate": finding["effective_gate"],
            "status": finding["status"],
            **origins.get(finding["fingerprint"], {}),
            "evidence_line": locations.get(finding["fingerprint"]),
            "statement": source.get("statement"),
            "evidence": source.get("evidence"),
            "recommendation": source.get("recommendation"),
            "suggested_edit": edit,
            **({"rule_impact": impact[key]} if key in impact else {}),
            **({"no_draft": no_draft} if no_draft else {}),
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
    review_summary = review_result.get("summary")
    if len(rendered_findings) != len(findings):
        pending_count = sum(check["outcome"] == "unresolved" for check in verification.values())
        review_summary = f"列入本批问题清单 {len(rendered_findings)} 项，待核实 {pending_count} 项。"
    dependency = None
    if disposition == "BLOCKED":
        dependency = next((e["payload"]["dependency"] for e in reversed(store.list_events(run_id))
                           if e["event_type"] == "controller-preflight-failure" and "dependency" in e["payload"]), None)
    return {
        **({"defect_checks": defect_checks} if defect_checks else {}),
        **({"premise_verification": verification} if verification else {}),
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
            "summary": review_summary,
            "finding_count": len(rendered_findings),
        },
        "proposal": {
            "artifact_id": None if proposal is None else proposal["artifact_id"],
            "proposal_count": sum(item["proposal"] is not None for item in rendered_findings),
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


def _label_findings(summaries, events):
    decisions = {}
    for event in events:
        if event["event_type"] == "phase-accepted" and event["payload"].get("role") == "proposal-assessor":
            decisions.update(event["payload"].get("assessment_decisions_by_run", {}))
    number = 0
    for member in summaries:
        by_finding = decisions.get(member["run_id"], {})
        for finding in member["findings"]:
            number += 1
            scope = "跨文件" if finding.get("cross_file_reason") else "单文件"
            key = finding["finding_id"]
            finding["heading_prefix"] = f"第 {number} 项 · {finding['severity']} · {scope} · {key}"
            finding["assessment_premise_status"] = by_finding.get(key, {}).get("premise_status")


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
    followup = next((e["payload"] for e in events if e["event_type"] == "recheck-created"), None)
    if followup:
        row["recheck"] = followup
    if listing_only:
        return row
    roles = report_roles(summaries)
    links = reports(store.database_path.parent, batch["batch_id"], summaries, roles, write=write)
    _label_findings(summaries, events)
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
                        and e["payload"].get("packet_version") in ("batch-exec/v4", "batch-exec/v5")]
    groups = [sorted(b["artifact_relative_path"] for b in r["member_bindings"].values()) for r in accepted_reviews]
    unresolved = [{"relative_path": item["relative_path"], "reason": check["reason"],
                   "candidate_fingerprint": check["candidate_fingerprint"], **({"gap": check["gap"]} if check.get("gap") else {})}
                  for item in summaries for check in item.get("cross_file_checks", []) if check["verdict"] == "insufficient"]
    split = len(groups) > 1
    pending = [{"relative_path": m["relative_path"], "finding_id": key, "fact_to_verify": check["fact_to_verify"],
                **({"no_draft": check["no_draft"]} if "no_draft" in check else {})}
               for m in summaries for key, check in m.pop("premise_verification", {}).items()
               if check["outcome"] == "unresolved"]
    from . import diagnosis
    outcomes = Counter()
    evidence_requests = []
    rechecks = []
    separate = []
    for member in summaries:
        verification = member.get("defect_checks", {})
        rounds = verification.get("investigation", [])
        for check in verification.get("checks", []):
            outcome = check["outcome"]
            if check.get("superseded"):
                outcomes["retired"] += 1
                continue
            if check.get("separate_issue"):
                outcomes["separate"] += 1
                separate.append({k: check[k] for k in ("candidate_fingerprint", "statement", "outcome")} |
                                {"relative_path": member["relative_path"]})
                continue
            if check.get("pending_relations"):
                pending.append(dict(relative_path=member["relative_path"], statement=check["statement"],
                                    candidate_fingerprint=check["candidate_fingerprint"],
                                    related_fingerprints=check["pending_relations"], need_type="verification",
                                    fact_to_verify="核实回查候选与这项原始义务的关系。"))
            if check.get("history_only") and outcome == "supported":
                outcome = "retired"
            outcomes[outcome] += 1
            for gap in check.get("gaps", []):
                evidence_requests.append(dict(relative_path=member["relative_path"],
                    candidate_fingerprint=check["candidate_fingerprint"], request=diagnosis.request_text(gap), **gap))
            if check.get("recheck_status"):
                rechecks.append(dict(relative_path=member["relative_path"],
                    candidate_fingerprint=check["candidate_fingerprint"], status=check["recheck_status"],
                    related_fingerprints=check["related_fingerprints"], **check["recheck"]))
                if (check["recheck_status"] in ("confirmed", "no-related-finding")
                        and not check.get("gaps") and check.get("proof_scope") != "observed"
                        and check["judgment"]["verdict"] == "unresolved"):
                    continue
            if check["outcome"] == "unresolved":
                category = ("external-evidence" if check.get("gaps") else
                            "verification" if check.get("proof_scope") == "observed" else
                            "candidate-clarification" if check.get("quality") not in (None, "accurate") else
                            "verification")
                pending.append({"relative_path": member["relative_path"], "statement": check["statement"],
                                "need_type": category,
                                "candidate_fingerprint": check["candidate_fingerprint"],
                                **({"investigation_stop": check.get("investigation_stop", rounds[-1]["stop"])} if rounds else {}),
                                "fact_to_verify": check["reason"]})
    if separate:
        row["separate_issues"] = separate
    if rechecks:
        row["candidate_rechecks"] = rechecks
    if evidence_requests:
        row["evidence_requests"] = evidence_requests
    if outcomes:
        row["defect_counts"] = dict(outcomes)
    coverage = {"accepted_review_groups": groups, "split_across_groups": split,
                "notice": f"已审文件分成 {len(groups)} 组。不同组的文件没有放在一起比较。" if split else None,
                "unresolved_candidates": unresolved}
    return {**rejection, **row, "pending_verification": pending,
            "cross_file_coverage": coverage, "status": batch["status"], "review_counts": counts,
            "artifact_summaries": summaries, "report_roles": roles, "reports": links, "last_event": last}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlp-refinement-controller")
    parser.add_argument("--version", action="version", version=CLI_VERSION)
    parser.add_argument("--target", type=Path, help="Directory to review (default: current directory)")
    parser.add_argument("--state-root", type=Path, default=default_controller_state_root())
    parser.add_argument("--brief", action="store_true", help="Return compact findings and current report links")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("runtime-identity", help="report the machine-readable controller interface without creating state")
    start = commands.add_parser("start", help="Review the target directory with automatic project search. Matching excerpts go to the model.")
    start.add_argument("--verify-project", action="store_true",
                       help="Compatibility option. Project search is enabled by default.")
    start.add_argument("--recheck", metavar="BATCH_ID", help="Recheck a saved cross-file candidate with new evidence")
    start.add_argument("--candidate", help="Select a pending candidate by its recorded fingerprint")
    start.add_argument("--evidence", type=Path, help=f"Explicit owner-local {evidence_broker.CROSS_V1} receipt for this recheck")
    start.add_argument("--verify-source", action="append", default=[], metavar="KIND:PATH",
                       help="Allow an explicit project-relative source, contract, requirement or test for verification")
    start.add_argument("--verify-receipt", type=Path, help="Absolute owner-local " + " or ".join(evidence_broker.RECEIPT_TYPES["--verify-receipt"]) + " file")
    start.add_argument("--verify-history", metavar="VERSION", help="Look up retained v2 observations for this version")
    start.add_argument("--verify-runtime", type=Path, help="Absolute runtime file to hash without executing it")
    start.add_argument("--output", choices=OUTPUT_MODES, default="jsonl")
    preview = commands.add_parser("preview", help="List local inventory without dispatch or state")
    for command in (preview, start):
        command.add_argument("--include", action="append", default=[], help="Additional target-relative NL file")
    resume = commands.add_parser("resume", help="drain the one resumable Batch for the target directory")
    resume.add_argument("batch_id", nargs="?")
    resume.add_argument("--output", choices=OUTPUT_MODES, default="jsonl")
    commands.add_parser("status", help="show batch status for the target directory").add_argument("batch_id", nargs="?")
    commands.add_parser("reports", help="export accepted records for a batch in this project").add_argument("batch_id")
    return parser


def validate_start_options(args: argparse.Namespace) -> None:
    """Check option combinations without opening project files or state."""
    if (args.candidate or args.evidence) and not args.recheck:
        raise ControllerInputError("RECHECK_BATCH_REQUIRED")
    if (args.verify_history is None) != (args.verify_runtime is None):
        raise ControllerInputError("HISTORY_VERSION_AND_RUNTIME_REQUIRED")
    if args.recheck and (args.include or args.verify_source or args.verify_receipt or args.verify_runtime):
        raise ControllerInputError("USE_CROSS_OBSERVATION_FOR_RECHECK")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project_view = compact if args.brief else dict
    try:
        if args.command == "runtime-identity":
            _output({"command": args.command, **_controller_identity()})
            return 0
        target = args.target.expanduser() if args.target else Path.cwd()
        if target.is_symlink() or not target.is_dir():
            raise ControllerInputError("INVALID_TARGET")
        root = target.resolve(strict=True)
        if args.command == "preview":
            inventory = scan_artifact_inventory(root, directory=True, include=args.include)
            _output({"command": "preview", "root": str(root), "inventory": inventory})
            return 0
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
                views.append(project_view({**view, "status_heading": heading}))
            _output({"command": "status", "batches": views,
                     "no_target_write_attestation": True})
            return 0
        with exclusive(state):
            if args.command == "reports":
                store.verify_batch_schema()
                batch = store.get_batch(args.batch_id)
                if batch["project_key"] != project_key(identity):
                    raise ControllerInputError("PROJECT_MISMATCH")
                _output(project_view(batch_view(store, args.batch_id, write=True)))
                return 0
            store.initialize()
            candidates = find_resumable_batches(store, root)
            restricted = []
            if args.command == "start":
                if not args.recheck and len(candidates) > 1:
                    raise ControllerInputError("MULTIPLE_RESUMABLE_BATCHES")
                if not args.recheck and candidates:
                    raise ControllerInputError("RESUME_REQUIRED")
                validate_start_options(args)
                if args.recheck:
                    prepared = prepare_cross_followup(store, root, project_key(identity), args, candidates)
                else:
                    selection = evidence_broker.select(root, args.verify_source, args.verify_receipt)
                    if args.verify_runtime:
                        runtime = args.verify_runtime
                        if (not args.verify_history.strip() or not runtime.is_absolute()
                                or not runtime.is_file() or args.verify_receipt):
                            raise ControllerInputError("INVALID_HISTORY_SELECTION")
                        safe_strings(args.verify_history)
                        with runtime.open("rb") as stream:
                            selection["runtime_hash"] = hashlib.file_digest(stream, "sha256").hexdigest()
                        selection["history_version"] = args.verify_history
                    selection["project"] = True
                    with store.phase_transaction():
                        prepared = _create_batch(store, root, include=args.include)
                        if prepared["disposition"] == "BATCH_CREATED":
                            evidence_broker.bind(store, prepared["batch"], selection)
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
            _output(project_view({"command": args.command, **result, **batch_view(store, batch_id, write=True),
                     "restricted": restricted, "output_mode": args.output, "no_target_write_attestation": True}))
            return code
    except (ValueError, KeyError, ControllerAlreadyRunning, StateStoreError, OSError, sqlite3.Error) as error:
        _output({"command": args.command, "disposition": str(error), "no_target_write_attestation": True})
        return 2


if __name__ == "__main__":
    sys.exit(main())
