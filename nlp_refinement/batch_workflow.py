"""Drive one shared reviewer, proposer and assessor per batch, in that order."""
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import time

from . import codex_exec
from .codex_exec import TurnError, canonical, decode, digest
from .patch_proposal_adapter import ingest_patch_proposal
from .review_adapter import FINGERPRINT_SCHEME, REVIEW_JUDGMENT_SCHEMA, ingest_review, materialize_review_judgment
from .sensitive_data import likely_secret_kind
from .state_store import ReusedThread, StateStoreError
from .tui_workflow import (
    SnapshotStaleError, bind_assessment_judgment, bind_proposal_intent, build_child_contract, build_proposal_assessment_handoff,
    build_proposal_handoff, build_reviewer_handoff, compose_assessed_v6_proposal,
    observe_current_artifact_snapshot, workflow_disposition,
)

ROLES = ("reviewer", "proposer", "proposal-assessor")


def now():
    return int(time.time())


def stage(store, run_id):
    state = workflow_disposition(store.get_run(run_id), store.list_findings(run_id), store.list_artifacts(run_id))
    if state == "NEEDS_REVIEW":
        return "reviewer"
    if state == "NEEDS_PROPOSAL":
        return "proposal-assessor" if store.phase_record(run_id, "proposer") else "proposer"
    return state


def snapshot_current(store, root, item):
    run_id = item["child_run_id"]
    try:
        observed = observe_current_artifact_snapshot(root, item["relative_path"])
    except (SnapshotStaleError, OSError):
        observed = None
    if observed == item["snapshot_hash"]:
        return True
    lease = store.acquire_lease(run_id, "batch-snapshot-check", now=now())
    try:
        revision = store.get_run(run_id)["revision"]
        if observed is None:
            store.block_for_controller_preflight(run_id, revision, lease["token"], "artifact-unavailable", now())
        else:
            store.mark_snapshot_stale(run_id, revision, lease["token"], observed, now())
    finally:
        store.release_lease(run_id, lease["token"], now=now())
    return False


def safe_strings(value):
    if isinstance(value, str):
        if likely_secret_kind(value):
            raise TurnError("redacted-copy-required")
    elif isinstance(value, dict):
        for key, item in value.items():
            safe_strings(key)
            safe_strings(item)
    elif isinstance(value, list):
        for item in value:
            safe_strings(item)


def handoff(store, root, item, role):
    run_id = item["child_run_id"]
    if role == "reviewer":
        data = build_reviewer_handoff(store, root, run_id)
    else:
        revision = store.get_run(run_id)["revision"]
        data = build_proposal_handoff(store, root, run_id)
        if role == "proposal-assessor":
            data = build_proposal_assessment_handoff(store.phase_record(run_id, "proposer"), data)
        data["run_revision"] = revision
    safe_strings(data)
    return data


def dispatch_members(inputs, role, attempt):
    if role == "reviewer":
        return list(inputs.values()), {}
    items, bindings = [], {}
    for run_id, data in inputs.items():
        binding = {"run_id": run_id, "run_revision": data["run_revision"], "snapshot_hash": data["snapshot_hash"],
                   "review_artifact_id": data["review_artifact_id"]}
        if role == "proposal-assessor":
            binding["draft_sha256"] = data["draft_sha256"]
        ref = digest(canonical([attempt, role, binding]).encode())[:16]
        if ref in bindings:
            raise TurnError("member-reference-collision")
        bindings[ref] = binding
        findings = [{k: v for k, v in f.items() if k != "evidence_refs"} for f in data["validated_findings"]]
        item = {"member_ref": ref, "artifact_relative_path": data["artifact_relative_path"],
                "artifact_model_view": data["artifact_model_view"], "validated_findings": findings}
        if role == "proposal-assessor":
            item["proposal_draft"] = data["proposal_draft"]
        items.append(item)
    return items, bindings


def validate_rows(raw, inputs, role, bindings):
    try:
        value = decode(raw)
    except json.JSONDecodeError as error:
        raise TurnError("invalid-response-json", line=error.lineno, column=error.colno) from error
    except UnicodeDecodeError as error:
        raise TurnError("invalid-response-encoding", byte_offset=error.start) from error
    if not isinstance(value, dict) or set(value) != {"items"} or not isinstance(value["items"], list):
        raise TurnError("invalid-batch-shape")
    safe_strings(value)
    rows = {}
    review = role == "reviewer"
    fields = {"run_id", "snapshot_hash", "result"} if review else {"member_ref", "result"}
    identifier = "run_id" if review else "member_ref"
    for index, row in enumerate(value["items"]):
        if not isinstance(row, dict) or set(row) != fields or not isinstance(row["result"], dict):
            raise TurnError("invalid-member-shape", field=f"items[{index}]")
        reference = row[identifier]
        known = inputs if review else bindings
        if not isinstance(reference, str) or reference not in known:
            raise TurnError("invalid-member-binding", field=f"items[{index}].{identifier}", rule="unknown member")
        key = reference if review else bindings[reference]["run_id"]
        if key in rows:
            raise TurnError("invalid-member-binding", run_id=key, field=f"items[{index}].{identifier}", rule="duplicate member")
        if review and row["snapshot_hash"] != inputs[key]["snapshot_hash"]:
            raise TurnError("invalid-member-binding", run_id=key, field=f"items[{index}].snapshot_hash",
                            rule="expected dispatched snapshot")
        rows[key] = row
    if rows.keys() != inputs.keys():
        raise TurnError("incomplete-member-coverage")
    return rows


def accept_member(store, role, data, row, thread):
    run_id, result = data["run_id"], row["result"]
    if role == "reviewer":
        result, locations = materialize_review_judgment(result, data)
        store.save_phase(run_id, role, locations)
        reviewed = ingest_review(store, run_id, result, data["snapshot_hash"], "caller-attested-redacted", now())
        if not result["findings"]:
            lease = store.acquire_lease(run_id, "complete-clean-review", now=now())
            try:
                store.transition(run_id, reviewed["run"]["revision"], lease["token"],
                                 "AWAITING_HUMAN", "AWAITING_HUMAN", data["snapshot_hash"], now())
            finally:
                store.release_lease(run_id, lease["token"], now=now())
    elif role == "proposer":
        store.save_phase(run_id, role, bind_proposal_intent(result, data, thread))
    else:
        draft = data["proposal_draft"]
        result, reasons = bind_assessment_judgment(result, data, thread)
        ids = {p["finding_id"] for p in draft["proposals"]}
        base = dict(data, open_finding_ids=sorted(ids), required_target_invariant_by_finding={
            f["finding_id"]: f["invariant_id"] for f in data["validated_findings"]
        })
        proposal = compose_assessed_v6_proposal(draft, result, base)
        ingest_patch_proposal(store, run_id, proposal, data["snapshot_hash"], "caller-attested-redacted", now())
        store.save_phase(run_id, role, {"assessment": result, "reasons": reasons})


def run_phase(store, root, batch_id, role, members, progress):
    attempt = secrets.token_hex(12)
    facts = {"role": role, "attempt": attempt, "members": [m["child_run_id"] for m in members]}
    if role == "reviewer":
        facts.update(review_schema=REVIEW_JUDGMENT_SCHEMA, fingerprint_scheme=FINGERPRINT_SCHEME)
    detail = {"stage": "handoff"}
    try:
        inputs = {}
        for member in members:
            run_id = member["child_run_id"]
            detail["run_id"] = run_id
            inputs[run_id] = handoff(store, root, member, role)
        detail = {"stage": "dispatch"}
        items, bindings = dispatch_members(inputs, role, attempt)
        shape = {"result": "object matching contract"}
        if role == "reviewer":
            shape.update(run_id="copy from item", snapshot_hash="copy from item")
        else:
            shape["member_ref"] = "copy exactly from the corresponding item"
        contract = build_child_contract(role)
        if bindings:
            facts.update(member_bindings=bindings, output_schema=contract["output_schema"])
        packet = {"version": "batch-exec/v1" if role == "reviewer" else "batch-exec/v2",
                  "role": role, "attempt": attempt, "contract": contract, "response_shape": {"items": [shape]},
                  "instructions": "Return all assigned items exactly once. For review, evidence must be a verbatim substring; statement explains its impact. For proposer use only the source edit fields. Each assessment must justify its recommendation.",
                  "items": items}
        if Path(tempfile.gettempdir()).resolve().is_relative_to(root):
            raise TurnError("temporary-directory-inside-target")
        executable = shutil.which("codex")
        if executable and Path(executable).resolve().is_relative_to(root):
            raise TurnError("codex-executable-inside-target")
        prompt = canonical(packet).encode()
        facts.update(prompt_sha256=digest(prompt), prompt_bytes=len(prompt), model=codex_exec.MODEL)
        store.phase_event(batch_id, "phase-dispatch", facts, now())
        progress(role)
        final = codex_exec.execute(prompt)
        facts["output_sha256"] = digest(final.output)
        if not isinstance(final.thread, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", final.thread):
            raise TurnError("invalid-thread-id")
        facts.update(thread=final.thread, codex_executable=final.executable)

        try:
            with store.phase_transaction():
                store.claim_thread(batch_id, final.thread)
                store.phase_event(batch_id, "phase-final", facts, now())
        except ReusedThread as error:
            raise TurnError("thread-reused") from error
        detail = {"stage": "response-envelope"}
        rows = validate_rows(final.output, inputs, role, bindings)
        with store.phase_transaction():
            detail = {"stage": "snapshot-check"}
            stale = [item["child_run_id"] for item in members if not snapshot_current(store, root, item)]
            if stale:
                store.phase_event(batch_id, "phase-superseded", dict(facts, stale=stale), now())
                return
            for run_id, data in inputs.items():
                detail = {"stage": "accept-member", "run_id": run_id}
                if stage(store, run_id) != role:
                    raise TurnError("phase-state-changed")
                if role != "reviewer" and store.get_run(run_id)["revision"] != data["run_revision"]:
                    raise TurnError("dispatch-revision-changed")
                accept_member(store, role, data, rows[run_id], final.thread)
            detail = {"stage": "phase-commit"}
            store.phase_event(batch_id, "phase-accepted", facts, now())
    except (StateStoreError, sqlite3.Error) as error:
        store.phase_event(batch_id, "phase-rejected", dict(facts, diagnostic="ledger-rejected", diagnostic_detail=detail), now())
        raise TurnError("ledger-rejected") from error
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError) as error:
        code = str(error) if isinstance(error, TurnError) else getattr(error, "diagnostic_code", None) or "invalid-" + role + "-output"
        detail.update(getattr(error, "detail", {}))
        if code == "model-context-limit":
            detail.update(prompt_bytes=facts["prompt_bytes"], member_count=len(members))
            if len(members) > 1:
                detail.update(next_action="resume-with-smaller-groups", resume_member_limit=len(members) // 2)
            else:
                detail.update(next_action="revise-artifact-then-resume-and-start", run_id=members[0]["child_run_id"])
        store.phase_event(batch_id, "phase-rejected", dict(facts, diagnostic=code, diagnostic_detail=detail), now())
        raise TurnError(code) from error


def run_batch(store, root: Path, batch_id, progress):
    batch = store.get_batch(batch_id)
    members = [item for item in batch["items"] if item["member_status"] == "ACTIVE"]
    inflight = {}
    group_limits = {}
    for event in store.list_batch_events(batch_id):
        facts = event["payload"]
        if event["event_type"] == "phase-rejected" and facts.get("diagnostic") == "model-context-limit":
            # Keep the smallest known cap for this role across controller restarts.
            limit = facts["diagnostic_detail"].get("resume_member_limit", 1)
            role = facts["role"]
            group_limits[role] = min(group_limits.get(role, limit), limit)
        if event["event_type"] == "phase-dispatch":
            inflight[facts["attempt"]] = facts
        elif event["event_type"] == "phase-final":
            inflight[facts["attempt"]] = facts
        elif "attempt" in facts:
            inflight.pop(facts["attempt"], None)
    for facts in inflight.values():
        store.phase_event(batch_id, "phase-abandoned", facts, now())
    for role in ROLES:
        pending = [m for m in members if stage(store, m["child_run_id"]) == role]
        limit = group_limits.get(role, len(pending) or 1)
        for start in range(0, len(pending), limit):
            group = pending[start:start + limit]
            while group:
                group = [m for m in group if stage(store, m["child_run_id"]) == role and snapshot_current(store, root, m)]
                if group:
                    run_phase(store, root, batch_id, role, group, progress)
    runs = [{"relative_path": m["relative_path"], "run_id": m["child_run_id"],
             "disposition": stage(store, m["child_run_id"])} for m in members]
    partial = any(r["disposition"] in {"BLOCKED", "SNAPSHOT_STALE", "STALE"} for r in runs)
    return {"batch_id": batch_id, "runs": runs, "controller_status": "PARTIAL" if partial else "COMPLETE",
            "no_target_write_attestation": True}
