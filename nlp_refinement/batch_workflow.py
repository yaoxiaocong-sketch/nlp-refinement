"""Drive one shared reviewer, proposer and assessor per batch, in that order."""
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import time

from . import codex_exec, cross_review
from .codex_exec import TurnError, canonical, decode, digest
from .patch_proposal_adapter import ingest_patch_proposal
from .review_adapter import (
    FINGERPRINT_SCHEME, REVIEW_JUDGMENT_SCHEMA, SOURCED_FINGERPRINT_SCHEME, finding_fingerprint, ingest_review,
)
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
    revision = store.get_run(run_id)["revision"]
    if role == "reviewer":
        data = build_reviewer_handoff(store, root, run_id)
    else:
        data = build_proposal_handoff(store, root, run_id)
        if role == "proposal-assessor":
            data = build_proposal_assessment_handoff(store.phase_record(run_id, "proposer"), data)
    data["run_revision"] = revision
    safe_strings(data)
    return data


def dispatch_member(run_id, data, role, attempt):
    binding = {"run_id": run_id, "run_revision": data["run_revision"], "snapshot_hash": data["snapshot_hash"]}
    if role == "reviewer":
        binding["artifact_relative_path"] = data["artifact_relative_path"]
    else:
        binding["review_artifact_id"] = data["review_artifact_id"]
    if role == "proposal-assessor":
        binding["draft_sha256"] = data["draft_sha256"]
    ref = digest(canonical([attempt, role, binding]).encode())[:16]
    item = {"member_ref": ref, "artifact_relative_path": data["artifact_relative_path"],
            "artifact_model_view": data["artifact_model_view"]}
    if role == "reviewer":
        item["review_schema"] = data["review_schema"]
    else:
        item["validated_findings"] = [
            {k: v for k, v in finding.items() if k != "evidence_refs"} for finding in data["validated_findings"]
        ]
    if role == "proposal-assessor":
        item["proposal_draft"] = data["proposal_draft"]
    return ref, item, binding


def reviewer_results(slots, bindings):
    if slots.keys() - bindings.keys():
        raise TurnError("invalid-member-binding", field="items", rule="unknown member")
    if slots.keys() != bindings.keys():
        raise TurnError("incomplete-member-coverage", field="items", expected_count=len(bindings),
                        received_count=len(slots))
    results = {}
    for ref, judgment in slots.items():
        run_id = bindings[ref]["run_id"]
        if not isinstance(judgment, dict):
            raise TurnError("invalid-member-shape", run_id=run_id, field="result", rule="expected JSON object")
        results[run_id] = judgment
    return results


def validate_rows(raw, inputs, bindings, role, repetitions):
    try:
        value = cross_review.decode_review(raw, bindings, repetitions) if role == "reviewer" else decode(raw)
    except json.JSONDecodeError as error:
        raise TurnError("invalid-response-json", line=error.lineno, column=error.colno) from error
    except UnicodeDecodeError as error:
        raise TurnError("invalid-response-encoding", byte_offset=error.start) from error
    collection_type = dict if role == "reviewer" else list
    if not isinstance(value, dict) or set(value) != {"items"} or not isinstance(value["items"], collection_type):
        raise TurnError("invalid-batch-shape")
    safe_strings(value)
    if role == "reviewer":
        return reviewer_results(value["items"], bindings)
    rows = {}
    for index, row in enumerate(value["items"]):
        if not isinstance(row, dict) or set(row) != {"member_ref", "result"} or not isinstance(row["result"], dict):
            raise TurnError("invalid-member-shape", field=f"items[{index}]")
        reference = row["member_ref"]
        if not isinstance(reference, str) or reference not in bindings:
            raise TurnError("invalid-member-binding", field=f"items[{index}].member_ref", rule="unknown member")
        key = bindings[reference]["run_id"]
        if key in rows:
            raise TurnError("invalid-member-binding", run_id=key, field=f"items[{index}].member_ref", rule="duplicate member")
        rows[key] = row["result"]
    if rows.keys() != inputs.keys():
        raise TurnError("incomplete-member-coverage")
    return rows


def accept_member(store, role, data, result, thread):
    run_id = data["run_id"]
    if role == "reviewer":
        result, locations, origins = result
        if data.get("cross_checks"):
            store.save_phase(run_id, "cross-file-checks", data["cross_checks"])
        if origins:
            store.save_phase(run_id, "review-evidence", origins)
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
        wire = result
        result, reasons = bind_assessment_judgment(wire, data, thread)
        ids = {p["finding_id"] for p in draft["proposals"]}
        base = dict(data, open_finding_ids=sorted(ids), required_target_invariant_by_finding={
            f["finding_id"]: f["invariant_id"] for f in data["validated_findings"]
        })
        proposal = compose_assessed_v6_proposal(draft, result, base)
        ingest_patch_proposal(store, run_id, proposal, data["snapshot_hash"], "caller-attested-redacted", now())
        store.save_phase(run_id, role, {"assessment": result, "reasons": reasons})
        return {
            bound["finding_id"]: {
                "premise_status": item["premise_status"],
                "model_recommendation": item.get("recommendation"),
                "final_recommendation": bound["recommendation"],
                "decision_source": "assessor" if item["premise_status"] == "supported" else "root",
            }
            for item, bound in zip(wire["assessments"], result["assessments"], strict=True)
        }


def verify_relations(store, root, batch_id, attempt, prepared, inputs, members, char_limit, progress):
    members_by_path = {m["relative_path"]: m for m in members}
    by_path = {d["artifact_relative_path"]: d for d in inputs.values()}
    for run_id, (review, locations, origins) in prepared.items():
        for finding in list(review["findings"]):
            fingerprint = finding["fingerprint"]
            origin = origins.get(fingerprint)
            if not origin:
                continue
            sources = origin["evidence_sources"]
            paths = sorted({s["relative_path"] for s in sources})
            if len(paths) < 2:
                continue
            stale = [members_by_path[p]["child_run_id"] for p in paths
                     if not snapshot_current(store, root, members_by_path[p])]
            if stale:
                return stale
            target = inputs[run_id]["artifact_relative_path"]
            packet = cross_review.verification_packet(finding, target, sources, by_path)
            wire = canonical(packet)
            receipt = {"parent_attempt": attempt, "fingerprint": fingerprint, "run_id": run_id,
                       "source_snapshots": {s["relative_path"]: s["snapshot_hash"] for s in sources},
                       "prompt_sha256": digest(wire.encode()), "prompt_chars": len(wire),
                       "model": codex_exec.MODEL, "instructions_sha256": digest(cross_review.VERIFY_INSTRUCTIONS.encode()),
                       "output_schema_sha256": digest(canonical(cross_review.VERIFY_SCHEMA).encode())}
            if len(wire) > char_limit:
                raise TurnError("cross-file-input-too-large", prompt_chars=len(wire), max_chars=char_limit)
            store.phase_event(batch_id, "cross-check-dispatch", receipt, now())
            progress("cross-file-reviewer")
            try:
                final = codex_exec.execute(wire.encode(), instructions=cross_review.VERIFY_INSTRUCTIONS,
                                           output_schema=cross_review.VERIFY_SCHEMA)
                receipt.update(output_sha256=digest(final.output), transport_notices=final.transport_notices,
                               codex_executable=final.executable)
                if not isinstance(final.thread, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", final.thread):
                    raise TurnError("invalid-thread-id")
                receipt["thread"] = final.thread
                store.claim_thread(batch_id, final.thread)
                value = decode(final.output)
                safe_strings(value)
                verdict = cross_review.validate_verdict(value)
                store.phase_event(batch_id, "cross-check-result", dict(receipt, verdict=verdict["verdict"]), now())
                inputs[run_id].setdefault("cross_checks", []).append({
                    "candidate_fingerprint": fingerprint, "statement": finding["statement"], "sources": sources,
                    "thread": final.thread, **verdict,
                })
            except ReusedThread as error:
                raise TurnError("thread-reused") from error
            except (ValueError, RecursionError) as error:
                store.phase_event(batch_id, "cross-check-failed", receipt, now())
                if isinstance(error, TurnError) and str(error) not in {"model-context-limit", "model-input-too-large"}:
                    raise
                raise TurnError("cross-file-check-failed", cause=str(error) if isinstance(error, TurnError)
                                else "invalid-cross-file-response") from error
            if verdict["verdict"] == "confirmed":
                origin.update(edit_assumption=verdict["edit_assumption"], cross_file_reason=verdict["reason"])
            elif verdict["verdict"] == "single-file":
                finding["statement"] = verdict["reason"]
                local = [s for s in sources if s["relative_path"] == target]
                new_key = finding_fingerprint(inputs[run_id], finding, local)
                finding["fingerprint"] = new_key
                del origins[fingerprint]
                origins[new_key] = {"evidence_sources": local}
                if fingerprint in locations:
                    locations[new_key] = locations.pop(fingerprint)
            else:
                review["findings"].remove(finding)
                locations.pop(fingerprint, None)
                del origins[fingerprint]
                review["summary"] = f"核验后保留 {len(review['findings'])} 项发现。"
    return []


def dependencies_current(store, root, member, data):
    """A changed peer invalidates the pending owner's handoff, even on resume."""
    for finding in data.get("validated_findings", []):
        for source in finding.get("evidence_sources", []):
            path = source["relative_path"]
            if path == member["relative_path"]:
                continue
            try:
                current = observe_current_artifact_snapshot(root, path)
            except (SnapshotStaleError, OSError):
                current = None
            if current != source["snapshot_hash"]:
                run_id = member["child_run_id"]
                lease = store.acquire_lease(run_id, "cross-file-snapshot", now=now())
                try:
                    store.block_for_controller_preflight(run_id, store.get_run(run_id)["revision"], lease["token"],
                                                         "evidence-snapshot-stale", now(), dependency={
                                                             "relative_path": path, "expected": source["snapshot_hash"],
                                                             "observed": current})
                finally:
                    store.release_lease(run_id, lease["token"], now=now())
                return False
    return True


def empty_packet(role, attempt):
    contract = build_child_contract(role)
    packet_instructions = (
        "Return all assigned items exactly once. For review, evidence must be a verbatim substring; "
        "statement explains its impact. For proposer use only the source edit fields. "
        "Each assessment must justify its recommendation."
    )
    if role == "reviewer":
        version = "batch-exec/v4"
        shape = {}
        packet_instructions += (
            " In the output items object, fill every displayed key exactly once, including a complete result "
            "with empty findings for an artifact with no findings. Each key belongs to its corresponding input artifact."
        )
        model_instructions = codex_exec.reviewer_instructions()
    else:
        version = "batch-exec/v2"
        shape = [{"member_ref": "copy exactly from the corresponding item", "result": "object matching contract"}]
        model_instructions = codex_exec.INSTRUCTIONS
        if role == "proposal-assessor":
            packet_instructions = "Return each assigned item exactly once using the fields for its premise_status."
            model_instructions = codex_exec.ASSESSOR_INSTRUCTIONS
    packet = {"version": version, "role": role, "attempt": attempt, "contract": contract,
              "response_shape": {"items": shape}, "instructions": packet_instructions, "items": []}
    return packet, model_instructions


def run_phase(store, root, batch_id, role, members, progress, *, char_limit=None):
    attempt = secrets.token_hex(12)
    facts = {"role": role, "attempt": attempt, "members": []}
    if role == "reviewer":
        facts.update(review_schema=REVIEW_JUDGMENT_SCHEMA, fingerprint_scheme=FINGERPRINT_SCHEME,
                     sourced_fingerprint_scheme=SOURCED_FINGERPRINT_SCHEME)
    detail = {"stage": "handoff"}
    try:
        if char_limit is None:
            char_limit = codex_exec.INPUT_CHAR_LIMIT
        packet, model_instructions = empty_packet(role, attempt)
        inputs, bindings = {}, {}
        # Compact JSON grows by the serialized entry and a comma after the first.
        # Reviewer entries also add one key to the required output shape.
        schema_limit = cross_review.schema_member_limit(packet["contract"]) if role == "reviewer" else None
        chars = len(canonical(packet))
        consumed = 0
        selected = []
        for member in members:
            run_id = member["child_run_id"]
            detail["run_id"] = run_id
            if stage(store, run_id) != role or not snapshot_current(store, root, member):
                consumed += 1
                continue
            data = handoff(store, root, member, role)
            if not dependencies_current(store, root, member, data):
                consumed += 1
                store.phase_event(batch_id, "dependency-stale", {"run_id": run_id, "role": role}, now())
                continue
            ref, item, binding = dispatch_member(run_id, data, role, attempt)
            extra = len(canonical(item)) + bool(inputs)
            if role == "reviewer":
                slot = {ref: "required: complete result matching contract"}
                extra += len(canonical(slot)) - 2 + bool(inputs)
            if inputs and chars + extra > char_limit:
                break
            if ref in bindings:
                raise TurnError("member-reference-collision")
            selected.append(member)
            consumed += 1
            chars += extra
            inputs[run_id], bindings[ref] = data, binding
            packet["items"].append(item)
            if role == "reviewer":
                packet["response_shape"]["items"].update(slot)
            if chars >= char_limit or len(selected) == schema_limit:
                break
        if not selected:
            return consumed
        members = selected
        detail = {"stage": "input-preflight"}
        facts.update(members=list(inputs), member_bindings=bindings, output_schema=packet["contract"]["output_schema"],
                     packet_version=packet["version"], instructions_sha256=digest(model_instructions.encode()))
        wire = canonical(packet)
        prompt = wire.encode()
        facts.update(prompt_sha256=digest(prompt), prompt_bytes=len(prompt), prompt_chars=len(wire),
                     input_char_limit=char_limit, model=codex_exec.MODEL)
        if len(wire) > char_limit:
            raise TurnError("model-input-too-large", max_chars=char_limit)
        detail = {"stage": "dispatch"}
        if Path(tempfile.gettempdir()).resolve().is_relative_to(root):
            raise TurnError("temporary-directory-inside-target")
        executable = shutil.which("codex")
        if executable and Path(executable).resolve().is_relative_to(root):
            raise TurnError("codex-executable-inside-target")
        schema = cross_review.review_output_schema(bindings, packet["contract"]) if role == "reviewer" else None
        if schema:
            facts["output_schema_sha256"] = digest(canonical(schema).encode())
        store.phase_event(batch_id, "phase-dispatch", facts, now())
        progress(role)
        final = codex_exec.execute(prompt, instructions=model_instructions, output_schema=schema)
        facts["output_sha256"] = digest(final.output)
        if final.transport_notices:
            facts["transport_notices"] = final.transport_notices
        if final.reconnect_count:
            facts["reconnect_count"] = final.reconnect_count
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
        repetitions = {}
        rows = validate_rows(final.output, inputs, bindings, role, repetitions)
        if repetitions:
            facts["identical_member_repetitions"] = repetitions
        if role == "reviewer":
            prepared = {}
            for run_id, row in rows.items():
                detail = {"stage": "accept-member", "run_id": run_id}
                prepared[run_id] = cross_review.ground_judgment(row, inputs[run_id], inputs, bindings)
            if any(origins for _, _, origins in prepared.values()):
                detail = {"stage": "cross-file-review"}
                stale = verify_relations(store, root, batch_id, attempt, prepared, inputs, members, char_limit, progress)
                if stale:
                    store.phase_event(batch_id, "phase-superseded", dict(facts, stale=stale), now())
                    return 0
            rows = prepared
        with store.phase_transaction():
            detail = {"stage": "snapshot-check"}
            stale = [item["child_run_id"] for item in members if not snapshot_current(store, root, item)
                     or not dependencies_current(store, root, item, inputs[item["child_run_id"]])]
            if stale:
                store.phase_event(batch_id, "phase-superseded", dict(facts, stale=stale), now())
                return 0
            assessment_decisions = {}
            for run_id, data in inputs.items():
                detail = {"stage": "accept-member", "run_id": run_id}
                if stage(store, run_id) != role:
                    raise TurnError("phase-state-changed")
                if store.get_run(run_id)["revision"] != data["run_revision"]:
                    raise TurnError("dispatch-revision-changed")
                decisions = accept_member(store, role, data, rows[run_id], final.thread)
                if role == "proposal-assessor":
                    assessment_decisions[run_id] = decisions
            if role == "proposal-assessor":
                facts["assessment_decisions_by_run"] = assessment_decisions
            detail = {"stage": "phase-commit"}
            store.phase_event(batch_id, "phase-accepted", facts, now())
        return consumed
    except (StateStoreError, sqlite3.Error) as error:
        store.phase_event(batch_id, "phase-rejected", dict(facts, diagnostic="ledger-rejected", diagnostic_detail=detail), now())
        raise TurnError("ledger-rejected") from error
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError) as error:
        code = str(error) if isinstance(error, TurnError) else getattr(error, "diagnostic_code", None) or "invalid-" + role + "-output"
        detail.update(getattr(error, "detail", {}))
        if code in {"model-context-limit", "model-input-too-large"}:
            detail.update(role=role, prompt_bytes=facts["prompt_bytes"], prompt_chars=facts["prompt_chars"],
                          member_count=len(members))
            if len(members) > 1:
                detail["next_action"] = "resume-with-smaller-groups"
                if code == "model-context-limit":
                    detail["resume_member_limit"] = len(members) // 2
            else:
                detail.update(next_action="revise-artifact-then-resume-and-start", run_id=members[0]["child_run_id"])
        store.phase_event(batch_id, "phase-rejected", dict(facts, diagnostic=code, diagnostic_detail=detail), now())
        raise TurnError(code) from error


def run_batch(store, root: Path, batch_id, progress):
    batch = store.get_batch(batch_id)
    members = [item for item in batch["items"] if item["member_status"] == "ACTIVE"]
    inflight = {}
    group_limits = {}
    char_limit = codex_exec.INPUT_CHAR_LIMIT
    for event in store.list_batch_events(batch_id):
        facts = event["payload"]
        if event["event_type"] == "phase-rejected" and facts.get("diagnostic") == "model-context-limit":
            # Keep the smallest known cap for this role across controller restarts.
            limit = facts["diagnostic_detail"].get("resume_member_limit", 1)
            role = facts["role"]
            group_limits[role] = min(group_limits.get(role, limit), limit)
        if event["event_type"] == "phase-rejected" and facts.get("diagnostic") == "model-input-too-large":
            char_limit = min(char_limit, facts["diagnostic_detail"]["max_chars"])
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
                consumed = run_phase(store, root, batch_id, role, group, progress, char_limit=char_limit)
                group = group[consumed:]
    runs = [{"relative_path": m["relative_path"], "run_id": m["child_run_id"],
             "disposition": stage(store, m["child_run_id"])} for m in members]
    partial = any(r["disposition"] in {"BLOCKED", "SNAPSHOT_STALE", "STALE"} for r in runs)
    return {"batch_id": batch_id, "runs": runs, "controller_status": "PARTIAL" if partial else "COMPLETE",
            "no_target_write_attestation": True}
