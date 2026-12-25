"""Drive one shared reviewer, proposer and assessor per batch, in that order."""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import time

from . import codex_exec, cross_review, proposal_schema, defect_verification, premise_verification, reviewer_evidence, rule_impact
from .codex_exec import TurnError, canonical, decode, digest, safe_strings
from .patch_proposal_adapter import ingest_patch_proposal, validate_assessment, validate_patch_proposal
from .review_adapter import (
    FINGERPRINT_SCHEME, REVIEW_JUDGMENT_SCHEMA, SOURCED_FINGERPRINT_SCHEME, finding_fingerprint, ingest_review, materialize_review_judgment,
)
from .state_store import ReusedThread, StateStoreError
from .tui_workflow import (
    SnapshotStaleError, bind_assessment_judgment, bind_proposal_intent, build_child_contract, build_proposal_assessment_handoff,
    build_proposal_handoff, build_reviewer_handoff, compose_assessed_v6_proposal,
    observe_current_artifact_snapshot, read_current_artifact_bytes, workflow_disposition,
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


def require_pending_revision(store, data, role):
    run_id = data["run_id"]
    if stage(store, run_id) != role:
        raise TurnError("phase-state-changed")
    if store.get_run(run_id)["revision"] != data["run_revision"]:
        raise TurnError("dispatch-revision-changed")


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


def handoff(store, root, item, role):
    run_id = item["child_run_id"]
    revision = store.get_run(run_id)["revision"]
    if role == "reviewer":
        data = build_reviewer_handoff(store, root, run_id)
    else:
        data = build_proposal_handoff(store, root, run_id)
        if role == "proposal-assessor":
            data = build_proposal_assessment_handoff(store.phase_record(run_id, "proposer"), data)
            data["rule_impact"] = store.phase_record(run_id, "rule-impact") or {}
    scope = store.phase_record(run_id, "verification-scope")
    if scope:
        data["verification_scope"] = scope
        if role != "reviewer" and scope.get("project"):
            data["review_sources"] = store.phase_record(run_id, "review-sources") or []
            checks = store.phase_record(run_id, "defect-checks") or {}
            data["investigation_sources"] = [doc for doc in checks.get("sources", {}).values()
                                             if doc.get("discovered")]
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
        # Keep the original recommendation in the accepted record. The drafter
        # derives a remedy from the finding and evidence, not the reviewer's preferred edit.
        hidden = {"evidence_refs"}
        if role == "proposer":
            hidden.add("recommendation")
        item["validated_findings"] = [
            {k: v for k, v in finding.items() if k not in hidden} for finding in data["validated_findings"]
        ]
    if role == "proposal-assessor":
        item["proposal_draft"] = data["proposal_draft"]
        if data.get("rule_impact"):
            item["rule_impact"] = rule_impact.deltas(data["rule_impact"])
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


def assessed_proposal(data, wire, thread, *, recheck_root=None):
    draft = data["proposal_draft"]
    result, reasons = bind_assessment_judgment(wire, data, thread)
    threads = {}
    checks = data.get("premise_checks", {})
    final_items = []
    for index, item in enumerate(wire["assessments"]):
        key = item["finding_id"]
        check = checks.get(key)
        if check and "judgment" in check:
            candidate = dict(check["judgment"], finding_id=key)
            judging_thread = check["thread"]
            if check["method"] == "reused" and candidate["premise_status"] == "contradicted" and "scores" in item:
                # The prior verdict excludes the premise. The current assessor owns
                # the current draft's scores, even when its wording differs.
                candidate["scores"] = item["scores"]
                judging_thread = thread
            bound, reason = bind_assessment_judgment(dict(wire, assessments=[candidate]), data, judging_thread)
            entry, = bound["assessments"]
            if "drafting_status" not in entry:
                validate_assessment({k: v for k, v in entry.items() if k != "finding_id"}, draft["proposer_id"])
            if premise_verification.sources_current(recheck_root, check["observation"]):
                item = candidate
                threads[key] = judging_thread
                result["assessments"][index] = entry
                reasons.update(reason)
                check["outcome"] = item["premise_status"]
                if check["outcome"] == "unresolved":
                    check["fact_to_verify"] = item["fact_to_verify"]
            else:
                check["method"] = "source-changed"
        final_items.append(item)
    base = dict(data, open_finding_ids=sorted(p["finding_id"] for p in draft["proposals"]),
                required_target_invariant_by_finding={f["finding_id"]: f["invariant_id"] for f in data["validated_findings"]},
                reassessment_threads=threads)
    proposal = compose_assessed_v6_proposal(draft, result, base)
    if proposal is not None:
        validate_patch_proposal(proposal)
    return proposal, result, reasons, final_items


def complete_without_patch(store, run_id, snapshot):
    lease = store.acquire_lease(run_id, "complete-without-patch", now=now())
    try:
        store.transition(run_id, store.get_run(run_id)["revision"], lease["token"],
                         "AWAITING_HUMAN", "AWAITING_HUMAN", snapshot, now())
    finally:
        store.release_lease(run_id, lease["token"], now=now())


def accept_member(store, role, data, result, thread, root):
    run_id = data["run_id"]
    if role == "reviewer":
        result, locations, origins = result
        if data.get("review_sources"):
            store.save_phase(run_id, "review-sources", data["review_sources"])
        if data.get("defect_checks"):
            store.save_phase(run_id, "defect-checks", data["defect_checks"])
        if data.get("defect_cache"):
            identity, record = data["defect_cache"]
            store.save_phase(run_id, "premise-result:" + identity, record)
        for identity, record in data.get("investigation_cache", {}).items():
            store.save_phase(run_id, "premise-result:" + identity, record)
        if data.get("cross_checks"):
            store.save_phase(run_id, "cross-file-checks", data["cross_checks"])
        if origins:
            store.save_phase(run_id, "review-evidence", origins)
        store.save_phase(run_id, role, locations)
        ingest_review(store, run_id, result, data["snapshot_hash"], "caller-attested-redacted", now())
        if not result["findings"]:
            complete_without_patch(store, run_id, data["snapshot_hash"])
    elif role == "proposer":
        draft = bind_proposal_intent(result, data, thread)
        store.save_phase(run_id, role, draft)
        impact = rule_impact.compare(draft)
        if impact:
            store.save_phase(run_id, "rule-impact", impact)
    else:
        proposal, result, reasons, final_items = assessed_proposal(data, result, thread, recheck_root=root)
        if proposal is not None:
            ingest_patch_proposal(store, run_id, proposal, data["snapshot_hash"], "caller-attested-redacted", now())
        else:
            complete_without_patch(store, run_id, data["snapshot_hash"])
        store.save_phase(run_id, role, {"assessment": result, "reasons": reasons})
        checks = data.get("premise_checks", {})
        for item in final_items:
            if item["premise_status"] == "contradicted" and item["finding_id"] not in checks:
                checks[item["finding_id"]] = {"outcome": "contradicted", "method": "initial-assessment",
                                              "contradicting_evidence": item["contradicting_evidence"]}
        if checks:
            store.save_phase(run_id, "premise-verification", checks)
            for check in checks.values():
                if check["method"] == "reassessed" and check["outcome"] != "unresolved":
                    identity = check["premise_id"] if check["outcome"] == "contradicted" else check["identity"]
                    store.save_phase(run_id, "premise-result:" + identity,
                                     {"thread": check["thread"], "judgment": check["judgment"]})
        decisions = {}
        for item, bound in zip(final_items, result["assessments"], strict=True):
            decision = {"premise_status": item["premise_status"]}
            if "drafting_status" in bound:
                decision.update(drafting_status=bound["drafting_status"], decision_source="assessor",
                                assessor_id=bound["assessor_id"])
            else:
                decision.update(model_recommendation=item.get("recommendation"),
                                final_recommendation=bound["recommendation"],
                                decision_source="assessor" if item["premise_status"] == "supported" else "root")
            decisions[bound["finding_id"]] = decision
        return decisions


def cross_verdict(store, batch_id, attempt, fingerprint, run_id, packet, char_limit, progress):
    wire = canonical(packet)
    receipt = {"parent_attempt": attempt, "fingerprint": fingerprint, "run_id": run_id,
               "source_snapshots": {s["relative_path"]: s["snapshot_hash"] for s in packet["sources"]},
               "prompt_sha256": digest(wire.encode()), "prompt_chars": len(wire),
               "model": codex_exec.MODEL, "instructions_sha256": digest(cross_review.VERIFY_INSTRUCTIONS.encode()),
               "output_schema_sha256": digest(canonical(cross_review.VERIFY_SCHEMA).encode())}
    receipt["source_snapshots"].update(packet.get("observation", {}).get("source_snapshots", {}))
    if len(wire) > char_limit:
        raise TurnError("cross-file-input-too-large", prompt_chars=len(wire), max_chars=char_limit)
    if "observation" in packet:
        receipt["observation_sha256"] = digest(canonical(packet["observation"]).encode())
        for event in reversed(store.list_batch_events(batch_id)):
            prior = event["payload"]
            if (event["event_type"] == "cross-check-result" and "judgment" in prior
                    and all(prior.get(k) == receipt[k] for k in ("run_id", "fingerprint", "prompt_sha256",
                            "instructions_sha256", "output_schema_sha256", "model"))):
                return cross_review.validate_verdict(prior["judgment"]), prior["thread"]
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
        store.phase_event(batch_id, "cross-check-result", dict(receipt, verdict=verdict["verdict"], judgment=verdict), now())
        return verdict, final.thread
    except ReusedThread as error:
        raise TurnError("thread-reused") from error
    except (ValueError, RecursionError) as error:
        store.phase_event(batch_id, "cross-check-failed", receipt, now())
        if isinstance(error, TurnError) and str(error) not in {"model-context-limit", "model-input-too-large"}:
            raise
        raise TurnError("cross-file-check-failed", cause=str(error) if isinstance(error, TurnError)
                        else "invalid-cross-file-response") from error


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
            def dispatch(body):
                return cross_verdict(store, batch_id, attempt, fingerprint, run_id, body, char_limit, progress)

            verdict, thread = dispatch(packet)
            check = {"candidate_fingerprint": fingerprint, "statement": finding["statement"], "sources": sources,
                     "claim_kind": inputs[run_id]["claim_kinds"][fingerprint],
                     "thread": thread, **verdict}
            if verdict["verdict"] == "insufficient":
                check.update(initial_verdict=verdict, candidate=dict(finding))
                observation = premise_verification.cross_observation(root, verdict["gap"], sources)
                if observation:
                    stale = [members_by_path[p]["child_run_id"] for p in paths
                             if not snapshot_current(store, root, members_by_path[p])]
                    if stale:
                        return stale
                    verdict, thread = dispatch({**packet, "gap": verdict["gap"], "observation": observation})
                    check.update(**verdict, observation=observation, supplemental_thread=thread)
            inputs[run_id].setdefault("cross_checks", []).append(check)
            apply_cross_check(inputs[run_id], prepared[run_id], finding, check)
    return []


def apply_cross_check(data, prepared, finding, check):
    review, locations, origins = prepared
    fingerprint = check["candidate_fingerprint"]
    origin = origins[fingerprint]
    sources = check["sources"]
    target = data["artifact_relative_path"]
    if check["verdict"] == "confirmed":
        if "observation" in check:
            origin["verification_observation"] = check["observation"]
        origin.update(edit_assumption=check["edit_assumption"], cross_file_reason=check["reason"])
    elif check["verdict"] == "single-file":
        finding["statement"] = check["reason"]
        local = [s for s in sources if s["relative_path"] == target]
        new_key = finding_fingerprint(data, finding, local)
        finding["fingerprint"] = new_key
        data["claim_kinds"][new_key] = data["claim_kinds"].pop(fingerprint)
        del origins[fingerprint]
        origins[new_key] = {"evidence_sources": local}
        if fingerprint in locations:
            locations[new_key] = locations.pop(fingerprint)
    else:
        review["findings"].remove(finding)
        locations.pop(fingerprint, None)
        del origins[fingerprint]
        review["summary"] = f"核验后保留 {len(review['findings'])} 项发现。"


def review_followup(store, root, batch_id, member, seed, attempt, char_limit, progress):
    """Replay only the saved candidate against its original documents and a new observation."""
    run_id = member["child_run_id"]
    data = handoff(store, root, member, "reviewer")
    check = dict(seed["check"], observation=seed["observation"], original_batch=seed["original_batch"])
    data["cross_checks"] = [check]
    if not snapshot_current(store, root, member) or not dependencies_current(store, root, member, data):
        return
    documents = {}
    for source in check["sources"]:
        path = source["relative_path"]
        if path not in documents:
            _, raw = read_current_artifact_bytes(root, path)
            if digest(raw) != source["snapshot_hash"]:
                raise TurnError("cross-evidence-source-changed")
            documents[path] = {"artifact_relative_path": path, "snapshot_hash": digest(raw),
                               "artifact_model_view": raw.decode("utf-8")}
        cross_review.grounded_quote(documents[path], source["quote"])
    original = {k: v for k, v in check["candidate"].items() if k != "fingerprint"}
    review, locations = materialize_review_judgment({
        "phase_name": "review", "schema_version": REVIEW_JUDGMENT_SCHEMA, "reviewer_id": "cross-file-reviewer",
        "summary": "复核已记录的跨文件候选。", "findings": [original]}, data, source_sets=[check["sources"]])
    finding, = review["findings"]
    fingerprint = finding["fingerprint"]
    if fingerprint != check["candidate_fingerprint"]:
        raise TurnError("cross-candidate-binding-mismatch")
    data["claim_kinds"] = {fingerprint: check.get("claim_kind", "conditional")}
    packet = cross_review.verification_packet(finding, member["relative_path"], check["sources"], documents)
    packet.update(gap=check["gap"], observation=seed["observation"])
    verdict, thread = cross_verdict(store, batch_id, attempt, fingerprint, run_id, packet, char_limit, progress)
    check.update(**verdict, supplemental_thread=thread)
    prepared = (review, locations, {fingerprint: {"evidence_sources": check["sources"]}})
    apply_cross_check(data, prepared, finding, check)
    defect_verification.screen(store, root, batch_id, attempt, data, prepared, documents, char_limit, progress)
    with store.phase_transaction():
        if not snapshot_current(store, root, member) or not dependencies_current(store, root, member, data):
            return
        require_pending_revision(store, data, "reviewer")
        accept_member(store, "reviewer", data, prepared, thread, root)
        store.phase_event(batch_id, "phase-accepted", {"role": "reviewer", "thread": thread, "attempt": attempt,
                          "packet_version": "cross-followup/v1", "original_batch": seed["original_batch"],
                          "fingerprint": fingerprint}, now())


def dependencies_current(store, root, member, data):
    """A changed peer invalidates the pending owner's handoff, even on resume."""
    sources = list(data.get("verification_scope", {}).get("sources", []))
    sources.extend(data.get("review_sources", []))
    sources.extend(data.get("investigation_sources", []))
    for entry in [*data.get("cross_checks", []), *data.get("validated_findings", [])]:
        sources.extend(entry.get("sources", entry.get("evidence_sources", [])))
        for source in entry.get("defect_verification", {}).get("sources", {}).values():
            if source["kind"] == "artifact":
                sources.append(source)
        observation = entry.get("observation") or entry.get("verification_observation", {})
        sources.extend({"relative_path": path, "snapshot_hash": snapshot}
                       for path, snapshot in observation.get("source_snapshots", {}).items())
    for source in sources:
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
        "statement explains its impact. For proposer return one edit or one alternative_item per finding. "
        "Each assessment must justify its recommendation."
    )
    if role == "reviewer":
        version = "batch-exec/v5"
        shape = {}
        packet_instructions += (
            " In the output items object, fill every displayed key exactly once, including a complete result "
            "with empty findings for an artifact with no findings. Each key belongs to its corresponding input artifact."
        )
    else:
        version = "batch-exec/v2"
        shape = [{"member_ref": "copy exactly from the corresponding item", "result": "object matching contract"}]
        if role == "proposal-assessor":
            shape[0]["result"] = {"schema_version": contract["output_schema"],
                                  "assessments": ["one judgment per finding_id using the fields for its premise_status"]}
            packet_instructions = "Return each assigned item exactly once using the fields for its premise_status."
    packet = {"version": version, "role": role, "attempt": attempt, "contract": contract,
              "response_shape": {"items": shape}, "instructions": packet_instructions, "items": []}
    return packet, codex_exec.role_instructions(role)


def verify_members(store, root, batch_id, attempt, inputs, prepared, char_limit, progress, detail):
    """Independent file checks may overlap. Acceptance remains one root transaction."""
    jobs = [key for key, (review, _, _) in prepared.items() if review["findings"]]
    for key in prepared:
        detail["run_id"] = key
        require_pending_revision(store, inputs[key], "reviewer")
    if not jobs:
        return
    if len(jobs) == 1:
        key = jobs[0]
        detail["run_id"] = key
        defect_verification.screen(store, root, batch_id, attempt, inputs[key], prepared[key],
                                   inputs, char_limit, progress)
        return

    lock = Lock()
    failures = []

    def notify(role):
        with lock:
            if failures:
                raise TurnError("phase-cancelled")
            progress(role)

    def check(key):
        with lock:
            if failures:
                return
        try:
            defect_verification.screen(store, root, batch_id, attempt, inputs[key], prepared[key],
                                       inputs, char_limit, notify)
        except Exception as error:
            with lock:
                if not failures:
                    failures.append((key, error))

    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(check, jobs))
    if failures:
        detail["run_id"], error = failures[0]
        raise error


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
        if role == "reviewer" and len(members) == 1:
            seed = store.phase_record(members[0]["child_run_id"], "cross-followup")
            if seed:
                review_followup(store, root, batch_id, members[0], seed, attempt, char_limit, progress)
                return 1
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
        if role == "reviewer":
            lookup = reviewer_evidence.attach(root, inputs, packet, char_limit)
            if lookup is not None:
                facts["review_lookup"] = lookup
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
        schema = (cross_review.review_output_schema(bindings, packet["contract"]) if role == "reviewer"
                  else proposal_schema.output(packet))
        if schema:
            facts["output_schema_sha256"] = digest(canonical(schema).encode())
        store.phase_event(batch_id, "phase-dispatch", facts, now())
        progress(role)
        final = codex_exec.execute(prompt, instructions=model_instructions, output_schema=schema)
        facts["output_sha256"] = digest(final.output)
        facts.update(final.transport_summary())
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
            stale = [m["child_run_id"] for m in members if inputs[m["child_run_id"]].get("review_sources")
                     and not dependencies_current(store, root, m, inputs[m["child_run_id"]])]
            if stale:
                store.phase_event(batch_id, "phase-superseded", dict(facts, stale=stale), now())
                return 0
            if any(origins for _, _, origins in prepared.values()):
                detail = {"stage": "cross-file-review"}
                stale = verify_relations(store, root, batch_id, attempt, prepared, inputs, members, char_limit, progress)
                if stale:
                    store.phase_event(batch_id, "phase-superseded", dict(facts, stale=stale), now())
                    return 0
            detail = {"stage": "defect-verification"}
            verify_members(store, root, batch_id, attempt, inputs, prepared, char_limit, progress, detail)
            rows = prepared
        if role == "proposal-assessor":
            # Validate every provisional answer before any evidence leaves the root.
            for run_id, data in inputs.items():
                detail = {"stage": "accept-member", "run_id": run_id}
                require_pending_revision(store, data, role)
                assessed_proposal(data, rows[run_id], final.thread)
            detail = {"stage": "premise-verification"}
            stale = [m["child_run_id"] for m in members if not snapshot_current(store, root, m)
                     or not dependencies_current(store, root, m, inputs[m["child_run_id"]])]
            if stale:
                store.phase_event(batch_id, "phase-superseded", dict(facts, stale=stale), now())
                return 0
            to_check = premise_verification.prepare(store, root, batch_id, inputs, rows, attempt, model_instructions)
            premise_verification.reassess(store, batch_id, attempt, to_check, char_limit, progress, model_instructions)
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
                require_pending_revision(store, data, role)
                decisions = accept_member(store, role, data, rows[run_id], final.thread, root)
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
        if code in {"model-context-limit", "model-input-too-large"} and "prompt_bytes" in facts:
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
