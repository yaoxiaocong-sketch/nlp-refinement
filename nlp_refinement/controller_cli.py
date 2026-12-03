"""Foreground entry point for the host-owned NLP-refinement controller."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
from typing import Any

from nlp_refinement.app_server_transport import CodexAppServerTransport
from nlp_refinement.artifact_inventory import scan_artifact_inventory
from nlp_refinement.controller import ControllerInputError, ControllerRunner, HostTransportError, resolve_target_root
from nlp_refinement.controller_journal import ControllerAlreadyRunning, ControllerJournal
from nlp_refinement.refine import now_epoch, project_identity, project_key
from nlp_refinement.state_store import FINAL_STATES, LEDGER_SCHEMA_VERSION, StateStore
from nlp_refinement.tui_workflow import find_resumable_batches, workflow_disposition
from nlp_refinement.version import CLI_VERSION


CONTROLLER_INTERFACE = "nlp-refinement-foreground-controller/v1"
CONTROLLER_SUBCOMMANDS = ("runtime-identity", "start", "resume", "status", "probe")
OUTPUT_MODES = ("jsonl", "tui-final")
_OUTPUT_LOCK = threading.Lock()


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
    configured = os.environ.get("NLP_REFINEMENT_CONTROLLER_STATE_ROOT")
    return Path(configured).expanduser() if configured else Path("~/.codex/nlp-refinement-controller").expanduser()


def _output(value: dict[str, Any]) -> None:
    # Heartbeats are emitted from the single in-flight child monitor thread.
    # Serialize complete JSONL records so an interactive reader never sees a
    # concatenated or partial pair of records.
    with _OUTPUT_LOCK:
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


def _launch_receipt(
    *, store: StateStore, root: Path, app_server: dict[str, Any],
) -> dict[str, Any]:
    """Return local launch facts without adding paths to a child handoff or ledger."""
    return {
        "schema_version": "nlp-refinement-controller-launch-receipt/v1",
        "controller_interface": CONTROLLER_INTERFACE,
        "target_root": str(root),
        "state_root": str(store.database_path.parent.resolve()),
        "app_server": {
            "connected": app_server.get("connected") is True,
        },
    }


def _run_controller(
    store: StateStore, root: Path, batch_id: str, *, emit_progress: bool,
) -> dict[str, Any]:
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
            if emit_progress:
                _progress(event="app-server-connecting", batch_id=batch_id)
            app_server = transport.connect()
            if emit_progress:
                _progress(event="app-server-connected", batch_id=batch_id)
            result = ControllerRunner(
                store,
                transport,
                target_root=root,
                journal=journal,
                session_id=session_id,
                progress=(
                    (lambda event: _progress(
                        event=str(event["event"]), batch_id=batch_id,
                        run_id=str(event["run_id"]), role=str(event["role"]),
                    ))
                    if emit_progress else None
                ),
            ).run_batch(batch_id)
            return {
                **result,
                "controller_session_id": session_id,
                "abandoned_prior_attempt_ids": abandoned_attempt_ids,
                "launch_receipt": _launch_receipt(
                    store=store, root=root, app_server=app_server,
                ),
            }
        finally:
            transport.close()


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
            "statement": source.get("statement"),
            "evidence": source.get("evidence"),
            "recommendation": source.get("recommendation"),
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
    return {
        "relative_path": item["relative_path"],
        "run_id": run_id,
        "disposition": disposition,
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


def _render_report(batch_id: str, summaries: list[dict[str, Any]]) -> str:
    lines = [
        "# NLP-refinement human-only report",
        "",
        f"Batch: `{batch_id}`",
        "",
        "No target file was modified, no proposal was applied, and no proposal was tested.",
        "",
    ]
    for item in summaries:
        lines.extend([f"## `{item['relative_path']}`", "", f"Disposition: `{item['disposition']}`", ""])
        review = item["review"]
        lines.extend(["### Review", "", str(review["summary"] or "No accepted review."), ""])
        for finding in item["findings"]:
            lines.extend([
                f"### {finding['finding_id']} ({finding['severity']}, {finding['gate']})",
                "",
                f"Statement: {finding['statement'] or 'Unavailable from accepted review.'}",
                "",
                f"Evidence: {finding['evidence'] or 'Unavailable from accepted review.'}",
                "",
                f"Recommendation: {finding['recommendation'] or 'Unavailable from accepted review.'}",
                "",
            ])
            proposal = finding["proposal"]
            if proposal is not None:
                lines.extend([
                    "#### Human-only proposal", "", f"Rationale: {proposal['rationale']}", "",
                    f"Assessment: {proposal['assessment_recommendation']}", "",
                    f"Runtime effectiveness: {proposal['runtime_effectiveness']}", "",
                    f"Verification plan: {proposal['verification_plan']}", "",
                    f"Regression plan: {proposal['regression_plan']}", "",
                    f"Known risks: {proposal['known_risks']}", "",
                    f"Not yet verified: {proposal['claims_not_yet_verified']}", "",
                    "```diff", str(proposal["unified_diff"] or ""), "```", "",
                ])
    return "\n".join(lines)


def _write_report(store: StateStore, batch_id: str, summaries: list[dict[str, Any]]) -> Path:
    report_dir = store.database_path.parent / "reports"
    if report_dir.is_symlink() or (report_dir.exists() and not report_dir.is_dir()):
        raise ControllerInputError("REPORT_DIRECTORY_INVALID")
    report_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if report_dir.is_symlink() or not report_dir.is_dir():
        raise ControllerInputError("REPORT_DIRECTORY_INVALID")
    report_dir.chmod(0o700)
    destination = report_dir / f"{batch_id}.md"
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=report_dir, prefix=f".{batch_id}.", delete=False,
    ) as handle:
        temporary = Path(handle.name)
        handle.write(_render_report(batch_id, summaries))
        handle.flush()
        os.fsync(handle.fileno())
    try:
        temporary.chmod(0o600)
        os.replace(temporary, destination)
        destination.chmod(0o600)
    finally:
        if temporary.exists():
            temporary.unlink()
    return destination


def _tui_terminal_result(store: StateStore, result: dict[str, Any]) -> dict[str, Any]:
    batch_id = str(result["batch_id"])
    batch = store.get_batch(batch_id)
    summaries = _batch_summaries(store, batch)
    report_path = _write_report(store, batch_id, summaries)
    return {
        **result,
        "output_mode": "tui-final",
        "artifact_summaries": summaries,
        "report_path": str(report_path),
    }


def _batch_summaries(store: StateStore, batch: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _artifact_summary(store, dict(item))
        for item in batch["items"]
        if item["member_status"] == "ACTIVE"
    ]


def _status_batches(store: StateStore, root: Path) -> list[dict[str, Any]]:
    identity, _ = project_identity(root, None)
    rendered: list[dict[str, Any]] = []
    for batch in store.list_batches_for_project(project_key(identity)):
        report_path = store.database_path.parent / "reports" / f"{batch['batch_id']}.md"
        summaries = _batch_summaries(store, batch)
        dispositions = {str(summary["disposition"]) for summary in summaries}
        workflow_status = (
            "PARTIAL" if "BLOCKED" in dispositions or "SNAPSHOT_STALE" in dispositions
            else "RUNNING" if dispositions & {"NEEDS_REVIEW", "NEEDS_PROPOSAL"}
            else "COMPLETE"
        )
        rendered.append({
            "batch_id": batch["batch_id"],
            "status": batch["status"],
            "workflow_status": workflow_status,
            "artifact_summaries": summaries,
            "report_path": str(report_path) if report_path.is_file() and not report_path.is_symlink() else None,
        })
    return rendered


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nlp-refinement-controller")
    parser.add_argument("--version", action="version", version=CLI_VERSION)
    parser.add_argument("--state-root", type=Path, default=default_controller_state_root())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("runtime-identity", help="report the machine-readable controller interface without creating state")
    start = commands.add_parser("start", help="create and drain a Batch for the invocation cwd")
    start.add_argument("--output", choices=OUTPUT_MODES, default="jsonl")
    resume = commands.add_parser("resume", help="drain the one resumable Batch for the invocation cwd")
    resume.add_argument("--output", choices=OUTPUT_MODES, default="jsonl")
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
                "batches": _status_batches(store, root),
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
        output_mode = str(args.output)
        if output_mode == "jsonl":
            _progress(event="controller-started", batch_id=batch_id)
        result = _run_controller(store, root, batch_id, emit_progress=output_mode == "jsonl")
        terminal = _tui_terminal_result(store, result) if output_mode == "tui-final" else result
        _output({"command": args.command, **terminal})
        return 0
    except (ControllerInputError, ControllerAlreadyRunning) as error:
        _output({"command": args.command, "disposition": str(error), "no_target_write_attestation": True})
        return 2
    except HostTransportError as error:
        _output({"command": args.command, "disposition": str(error).upper().replace("-", "_"), "no_target_write_attestation": True})
        return 2


if __name__ == "__main__":
    sys.exit(main())
