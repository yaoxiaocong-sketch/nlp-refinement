#!/usr/bin/env python3
"""Exercise deterministic controller crash recovery outside the product wheel.

This maintainer-only acceptance fixture has a narrow purpose: prove that a
fresh foreground controller abandons a durable, planned proposer attempt and
continues from accepted ledger facts.  It uses a generated JSON-RPC app-server
stand-in because a real model cannot be reliably paused at that exact durable
boundary.  It is therefore controller-recovery evidence, not evidence that a
real model child resumed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

from run_tui_pty_release_candidate import (
    AcceptanceError,
    require_directory,
    require_empty_state_root,
    require_file,
    tree_digest,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_deterministic_codex(directory: Path) -> Path:
    """Create a private app-server replacement with deterministic JSON output."""
    executable = directory / "codex"
    payload = r'''#!__PYTHON__
import json
import os
from pathlib import Path
import sys
import time

if sys.argv[1:] != ["app-server", "--stdio"]:
    raise SystemExit("unexpected deterministic Codex invocation")

counter = 0
threads = {}

def send(value):
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()

def packet(prompt):
    body = prompt.split("BEGIN-ROOT-INLINE-HANDOFF\n", 1)[1].split("\nEND-ROOT-INLINE-HANDOFF\n", 1)[0]
    return json.loads(body)

def final(role, prompt):
    handoff = packet(prompt)["phase_handoff"]
    if role == "reviewer":
        return {
            "schema_version": "5.0", "phase_name": "review", "reviewer_id": "acceptance-reviewer",
            "summary": "One deterministic finding.", "findings": [{
                "fingerprint": "a" * 64, "origin_severity": "P1", "effective_gate": "blocking",
                "invariant_id": "I-ACCEPTANCE", "last_probe": "deterministic-fixture",
                "statement": "Deterministic acceptance finding.", "evidence": "Fixture evidence.",
                "recommendation": "Prepare a human-only proposal.", "subject_kind": "nl_artifact",
                "evidence_plane": "static", "category": "semantic_workflow",
                "evidence_confidence": "E2-direct", "impact_scope": "single-artifact",
                "claim_status": "direct-static",
            }],
        }
    if role == "proposer":
        finding = handoff["validated_findings"][0]
        target = handoff["artifact_relative_path"]
        return {
            "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft",
            "proposer_id": "acceptance-proposer", "summary": "Deterministic human-only proposal.",
            "base_snapshot_hash": handoff["snapshot_hash"], "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True, "proposals": [{
                "finding_id": finding["finding_id"], "target_reference": target,
                "exact_old_text": handoff["artifact_model_view"],
                "replacement_text": handoff["artifact_model_view"] + "\n# Human review recommendation recorded.\n",
                "rationale": "Human applies this proposal.", "target_invariants": [finding["invariant_id"]],
                "causal_claim": "The proposal addresses the finding.",
                "causal_evidence_refs": [handoff["review_artifact_id"]],
                "authorization_basis": "review-only-human-application",
                "verification_plan": "Human re-reviews after application.",
                "regression_plan": "Run relevant checks after human application.",
                "known_risks": "Runtime behavior remains unverified.",
                "alternatives_considered": "Leave the finding unresolved.",
                "claims_not_yet_verified": "The diff was not applied or tested.",
            }],
        }
    if role == "proposal-assessor":
        draft = handoff["proposal_draft"]
        scores = {"coverage": 20, "causal": 20, "scope": 15, "verification": 15, "regression": 10, "evidence": 10, "alternatives": 5, "clarity": 5}
        encoded = json.dumps(draft, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        finding_id = draft["proposals"][0]["finding_id"]
        return {
            "schema_version": "proposal-assessment/v1", "phase_name": "proposal-assessment",
            "assessor_id": "acceptance-assessor", "draft_sha256": __import__("hashlib").sha256(encoded).hexdigest(),
            "base_snapshot_hash": handoff["snapshot_hash"], "review_artifact_id": handoff["review_artifact_id"],
            "assessments": [{
                "finding_id": finding_id, "assessor_id": "acceptance-assessor",
                "evidence_refs": [handoff["review_artifact_id"]], "scores": scores,
                "total_score": sum(scores.values()), "recommendation": "recommend",
                "runtime_effectiveness": "unverified",
            }],
        }
    raise SystemExit("unexpected role")

for raw in sys.stdin:
    request = json.loads(raw)
    method = request.get("method")
    if method == "initialize":
        send({"id": request["id"], "result": {"platformOs": "acceptance", "userAgent": "deterministic"}})
    elif method == "thread/start":
        counter += 1
        thread_id = "acceptance-thread-" + str(counter)
        threads[thread_id] = None
        send({"id": request["id"], "result": {"thread": {"id": thread_id}}})
    elif method == "turn/start":
        thread_id = request["params"]["threadId"]
        prompt = request["params"]["input"][0]["text"]
        role = packet(prompt)["role"]
        counter += 1
        turn_id = "acceptance-turn-" + str(counter)
        send({"id": request["id"], "result": {"turn": {"id": turn_id}}})
        pause_file = os.environ.get("NLP_REFINEMENT_ACCEPTANCE_PAUSE_FILE")
        if pause_file and role == "proposer":
            Path(pause_file).write_text(json.dumps({"role": role, "thread_id": thread_id, "turn_id": turn_id}), encoding="utf-8")
            while True:
                time.sleep(1)
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "items": [{"type": "agentMessage", "text": json.dumps(final(role, prompt), separators=(",", ":"))}]}}})
'''.replace("__PYTHON__", sys.executable)
    executable.write_text(payload, encoding="utf-8")
    executable.chmod(0o700)
    return executable


def wait_for_file(path: Path, *, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if path.is_file():
            return
        time.sleep(0.05)
    raise AcceptanceError("RECOVERY_PAUSE_NOT_REACHED")


def _run_controller(command: list[str], *, cwd: Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=str(cwd), env=environment, check=False, capture_output=True, text=True)


def final_controller_result(stdout: str) -> dict[str, Any]:
    """Read the terminal result after zero or more controller JSONL progress records."""
    records: list[dict[str, Any]] = []
    try:
        for line in stdout.splitlines():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("record is not an object")
            records.append(value)
    except (json.JSONDecodeError, ValueError) as error:
        raise AcceptanceError("RECOVERY_RESUME_NON_JSON") from error
    if not records or "controller_status" not in records[-1]:
        raise AcceptanceError("RECOVERY_RESUME_TERMINAL_RESULT_MISSING")
    return records[-1]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", type=Path, required=True)
    parser.add_argument("--fixture-root", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--scratch-root", type=Path, required=True, help="new empty private directory for the fake app-server and pause receipt")
    parser.add_argument("--timeout-seconds", type=float, default=30.0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.timeout_seconds <= 0:
        raise AcceptanceError("--timeout-seconds must be positive")
    controller = require_file(args.controller, "--controller")
    fixture = require_directory(args.fixture_root, "--fixture-root")
    state_root = require_empty_state_root(args.state_root)
    scratch = require_empty_state_root(args.scratch_root)
    before = tree_digest(fixture)
    fake_bin = scratch / "bin"
    fake_bin.mkdir(mode=0o700)
    write_deterministic_codex(fake_bin)
    pause_file = scratch / "proposer-planned.json"
    initial_environment = dict(os.environ)
    initial_environment["PATH"] = str(fake_bin) + os.pathsep + initial_environment.get("PATH", "")
    initial_environment["NLP_REFINEMENT_ACCEPTANCE_PAUSE_FILE"] = str(pause_file)
    process = subprocess.Popen(
        [str(controller), "--state-root", str(state_root), "start"],
        cwd=str(fixture), env=initial_environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        wait_for_file(pause_file, timeout_seconds=args.timeout_seconds)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    pause = json.loads(pause_file.read_text(encoding="utf-8"))
    if pause.get("role") != "proposer":
        raise AcceptanceError("RECOVERY_PAUSE_ROLE_INVALID")
    resume_environment = dict(os.environ)
    resume_environment["PATH"] = str(fake_bin) + os.pathsep + resume_environment.get("PATH", "")
    resumed = _run_controller(
        [str(controller), "--state-root", str(state_root), "resume"], cwd=fixture, environment=resume_environment,
    )
    if resumed.returncode != 0:
        raise AcceptanceError("RECOVERY_RESUME_FAILED")
    result = final_controller_result(resumed.stdout)
    abandoned = result.get("abandoned_prior_attempt_ids")
    if not isinstance(abandoned, list) or len(abandoned) != 1:
        raise AcceptanceError("RECOVERY_ABANDONED_ATTEMPT_MISSING")
    if result.get("controller_status") != "COMPLETE":
        raise AcceptanceError("RECOVERY_NOT_COMPLETE")
    after = tree_digest(fixture)
    receipt = {
        "receipt_schema": "controller-fresh-resume-acceptance/v1",
        "transport": "deterministic-app-server-fixture",
        "controller": str(controller),
        "controller_sha256": _sha256(controller),
        "fixture_root": str(fixture),
        "state_root": str(state_root),
        "pause": pause,
        "abandoned_prior_attempt_ids": abandoned,
        "controller_status": result["controller_status"],
        "target_before_sha256": before,
        "target_after_sha256": after,
        "no_target_write_observed": before == after,
        "limitation": "Deterministic app-server fixture proves controller recovery, not real model-child recovery.",
    }
    print(json.dumps(receipt, sort_keys=True))
    return 0 if before == after else 3


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AcceptanceError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        raise SystemExit(2)
