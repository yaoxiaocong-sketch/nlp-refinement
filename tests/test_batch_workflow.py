from contextlib import chdir, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nlp_refinement import codex_exec, controller_cli
from nlp_refinement.state_store import StateStore


def result_for(role, handoff):
    if role == "reviewer":
        return {
                "schema_version": "review-judgment/v2", "phase_name": "review", "reviewer_id": "reviewer-a",
                "summary": "One finding.",
                "findings": [{
                    "origin_severity": "P1", "effective_gate": "blocking",
                    "invariant_id": "I-REVIEW", "last_probe": "probe", "statement": "Finding.",
                    "evidence": handoff["artifact_model_view"], "recommendation": "Propose a human-only change.",
                    "evidence_plane": "static", "category": "semantic_workflow",
                    "evidence_confidence": "E2-direct", "impact_scope": "single-artifact", "claim_status": "direct-static",
                }],
        }
    if role == "proposer":
        finding = handoff["validated_findings"][0]
        original = handoff["artifact_model_view"]
        return {
                "schema_version": "proposal-intent/v1",
                "summary": "Human-only proposal.",
                "no_target_write_attestation": True,
                "proposals": [{
                    "finding_id": finding["finding_id"],
                    "exact_old_text": original, "replacement_text": original + "# reviewed\n",
                    "rationale": "Fix the finding for human application.",
                    "additional_target_invariants": [],
                    "causal_claim": "The proposal addresses the finding.",
                    "verification_plan": "A human can re-review after application.",
                    "regression_plan": "Run relevant checks after human application.",
                    "known_risks": "Runtime behavior remains unverified.",
                    "alternatives_considered": "Leave the finding unresolved.",
                    "claims_not_yet_verified": "The diff was not applied or tested.",
                }],
        }
    if role == "proposal-assessor":
        draft = handoff["proposal_draft"]
        finding_id = draft["proposals"][0]["finding_id"]
        scores = {"coverage": 20, "causal": 20, "scope": 15, "verification": 15, "regression": 10, "evidence": 10, "alternatives": 5, "clarity": 5}
        return {
                "schema_version": "assessment-judgment/v1",
                "assessments": [{
                    "finding_id": finding_id, "scores": scores,
                    "recommendation": "recommend", "reason": "保留核对要求。",
                }],
        }


class BatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "target"
        self.state = Path(temp.name) / "state"
        for sub in ("first", "second"):
            (self.root / sub).mkdir(parents=True)
            (self.root / sub / "AGENTS.md").write_text("Verify before claiming success.\n")
        (self.root / "AGENTS.md").write_text("clean\n")
        self.calls = []
        self.before_return = lambda role, rows: None
        self.after_return = lambda role, final: final

    def turn(self, prompt, *, instructions):
        p = json.loads(prompt)
        self.assertNotIn(str(self.root), prompt.decode())
        self.assertNotIn(str(self.state), prompt.decode())
        role = p["role"]
        self.calls.append((role, len(p["items"])))
        if role == "reviewer":
            refs = {item["member_ref"] for item in p["items"]}
            self.assertEqual(set(p["response_shape"]["items"]), refs)
            self.assertIn("empty findings", p["instructions"])
            self.assertIn("where the actor obtains it", instructions)
            self.assertNotIn("where the actor obtains it", json.dumps(p["contract"]))
        else:
            self.assertIsInstance(p["response_shape"]["items"], list)
            self.assertEqual(instructions, codex_exec.INSTRUCTIONS)
        rows = []
        for item in p["items"]:
            result = result_for(role, item)
            if role == "reviewer" and item["artifact_model_view"] == "clean\n":
                result["findings"] = []
            if role == "reviewer":
                self.assertEqual(p["version"], "batch-exec/v3")
                self.assertEqual(set(item), {"member_ref", "artifact_relative_path", "artifact_model_view", "review_schema"})
            rows.append(dict(member_ref=item["member_ref"], result=result))
        self.before_return(role, rows)
        items = {row["member_ref"]: row["result"] for row in rows} if role == "reviewer" else rows
        final = codex_exec.Final("thread-" + str(len(self.calls)), json.dumps({"items": items}).encode())
        return self.after_return(role, final)

    def cli(self, *args, expected=0):
        out = io.StringIO()
        with chdir(self.root), redirect_stdout(out), patch.object(codex_exec, "execute", self.turn):
            code = controller_cli.main(["--state-root", str(self.state), *args])
        self.assertEqual(code, expected, out.getvalue())
        return json.loads(out.getvalue().splitlines()[-1])

    def test_batch_roles_and_reports(self):
        original = {p: p.read_bytes() for p in self.root.rglob("*.md")}
        self.assertEqual(self.cli("status")["batches"], [])
        self.assertFalse(self.state.exists())
        result = self.cli("start")
        self.assertEqual(self.calls, [("reviewer", 3), ("proposer", 2), ("proposal-assessor", 2)])
        self.assertEqual(result["workflow_status"], "COMPLETE")
        self.assertEqual(original, {p: p.read_bytes() for p in self.root.rglob("*.md")})
        self.assertEqual(set(result["reports"]), {"review", "proposal", "assessment"})
        path = Path(result["reports"]["assessment"]["path"])
        self.assertIn("保留核对要求", path.read_text())
        path.unlink()
        self.assertNotIn("assessment", self.cli("status")["batches"][0]["reports"])
        self.cli("reports", result["batch_id"])
        self.assertTrue(path.is_file())
        self.assertEqual(len(self.calls), 3)

    def test_batch_assesses_last_line_edit_without_final_lf(self):
        artifact = self.root / "first" / "AGENTS.md"
        source = "Check the result.\nAlways report success."
        artifact.write_bytes(source.encode("utf-8"))

        def edit_last_line(role, rows):
            if role == "proposer":
                for row in rows:
                    proposal = row["result"]["proposals"][0]
                    if proposal["exact_old_text"] == source:
                        proposal.update(exact_old_text="Always report success.",
                                        replacement_text="Report the observed result.")

        self.before_return = edit_last_line
        result = self.cli("start")
        self.assertEqual(result["workflow_status"], "COMPLETE")
        self.assertEqual(self.calls, [("reviewer", 3), ("proposer", 2), ("proposal-assessor", 2)])
        self.assertEqual(artifact.read_bytes(), source.encode("utf-8"))

    def test_reviewer_receipt_binds_raw_response_and_root_scheme(self):
        outputs = []
        def capture(role, final):
            if role == "reviewer":
                outputs.append(final.output)
            return final
        self.after_return = capture
        result = self.cli("start")
        ledger = StateStore(self.state / "state.db")
        events = ledger.list_batch_events(result["batch_id"])
        receipt = next(e["payload"] for e in events
                       if e["event_type"] == "phase-accepted" and e["payload"]["role"] == "reviewer")
        self.assertEqual(receipt["review_schema"], "review-judgment/v2")
        self.assertEqual(receipt["fingerprint_scheme"], "snapshot-finding/v2")
        self.assertEqual(receipt["output_sha256"], codex_exec.digest(outputs[0]))
        self.assertEqual(receipt["packet_version"], "batch-exec/v3")
        self.assertEqual(receipt["instructions_sha256"], codex_exec.digest(codex_exec.REVIEWER_INSTRUCTIONS.encode()))
        for ref, judgment in json.loads(outputs[0])["items"].items():
            for finding in judgment["findings"]:
                self.assertNotIn("fingerprint", finding)
            self.assertRegex(ref, "^[0-9a-f]{16}$")
            dispatch = next(e["payload"] for e in events if e["event_type"] == "phase-dispatch")
            binding = dispatch["member_bindings"][ref]
            self.assertEqual(binding, receipt["member_bindings"][ref])
            summary = next(s for s in result["artifact_summaries"] if s["run_id"] == binding["run_id"])
            self.assertEqual(binding["artifact_relative_path"], summary["relative_path"])
            self.assertEqual(binding["snapshot_hash"], summary["snapshot_hash"])
            stored = ledger.list_findings(binding["run_id"])
            for finding in stored:
                self.assertRegex(finding["fingerprint"], "^[a-f0-9]{64}$")
            self.assertEqual(len(stored), len(judgment["findings"]))

    def test_root_binds_reordered_members_and_preserves_independent_recommendation(self):
        from nlp_refinement.tui_workflow import proposal_draft_hash
        def reorder(role, rows):
            if role == "proposer":
                for row in rows:
                    row["result"]["summary"] = row["member_ref"]
            if role == "proposal-assessor":
                for row in rows:
                    item = row["result"]["assessments"][0]
                    item.update(recommendation="not-recommended", reason=row["member_ref"])
            rows.reverse()
        self.before_return = reorder
        result = self.cli("start")
        ledger = StateStore(self.state / "state.db")
        events = [e["payload"] for e in ledger.list_batch_events(result["batch_id"])
                  if e["event_type"] == "phase-accepted" and e["payload"]["role"] != "reviewer"]
        self.assertEqual(len(events), 2)
        summaries = {s["run_id"]: s for s in result["artifact_summaries"]}
        for event in events:
            for ref, binding in event["member_bindings"].items():
                run_id = binding["run_id"]
                summary = summaries[run_id]
                draft = ledger.phase_record(run_id, "proposer")
                edit = draft["proposals"][0]
                self.assertEqual(draft["base_snapshot_hash"], summary["snapshot_hash"])
                self.assertEqual(edit["target_reference"], summary["relative_path"])
                self.assertEqual(edit["causal_evidence_refs"], [summary["review"]["artifact_id"]])
                if event["role"] == "proposer":
                    self.assertEqual(draft["summary"], ref)
                    self.assertEqual(draft["proposer_id"], event["thread"])
                else:
                    stored = ledger.phase_record(run_id, "proposal-assessor")
                    item = stored["assessment"]["assessments"][0]
                    self.assertEqual(item["total_score"], 100)
                    self.assertEqual(item["recommendation"], "not-recommended")
                    self.assertEqual(stored["reasons"][item["finding_id"]], ref)
                    self.assertEqual(item["assessor_id"], event["thread"])
                    self.assertEqual(binding["draft_sha256"], proposal_draft_hash(draft))
                    self.assertEqual(stored["assessment"]["draft_sha256"], binding["draft_sha256"])

    def test_judgments_bind_multiple_findings_by_id_instead_of_position(self):
        from nlp_refinement.tui_workflow import bind_assessment_judgment, bind_proposal_intent
        source = "First rule.\nSecond rule.\n"
        findings = [{"finding_id": "F-001", "invariant_id": "I-first"},
                    {"finding_id": "F-002", "invariant_id": "I-second"}]
        handoff = dict(artifact_model_view=source, artifact_relative_path="AGENTS.md", validated_findings=findings,
                       snapshot_hash="a" * 64, review_artifact_id="review-A", open_finding_ids=["F-001", "F-002"],
                       required_target_invariant_by_finding={"F-001": "I-first", "F-002": "I-second"})
        wire = result_for("proposer", handoff)
        first = dict(wire["proposals"][0], exact_old_text="First rule.", replacement_text="First edit.")
        second = dict(first, finding_id="F-002", exact_old_text="Second rule.", replacement_text="Second edit.",
                      additional_target_invariants=["I-extra"])
        wire["proposals"] = [second, first]
        draft = bind_proposal_intent(wire, handoff, "proposer-thread")
        self.assertEqual([p["target_invariants"] for p in draft["proposals"]],
                         [["I-second", "I-extra"], ["I-first"]])
        from nlp_refinement.tui_workflow import build_proposal_assessment_handoff, compose_assessed_v6_proposal
        assessment_input = build_proposal_assessment_handoff(draft, handoff | {"run_id": "run-test"})
        wire = result_for("proposal-assessor", assessment_input)
        second_score = wire["assessments"][0]
        wire["assessments"] = [dict(second_score, finding_id="F-001", recommendation="not-recommended",
                                    reason="The first edit is wrong."), second_score]
        assessment, reasons = bind_assessment_judgment(wire, assessment_input, "assessor-thread")
        proposal = compose_assessed_v6_proposal(draft, assessment, handoff)
        self.assertEqual([p["assessment"]["recommendation"] for p in proposal["proposals"]],
                         ["recommend", "not-recommended"])
        self.assertEqual(reasons["F-001"], "The first edit is wrong.")

    def test_new_roles_reject_forged_metadata_invalid_scores_and_low_recommendations(self):
        cases = [
            ("proposer", "top", "base_snapshot_hash", "invented", "field-set-mismatch"),
            ("proposer", "item", "target_reference", "elsewhere", "field-set-mismatch"),
            ("proposal-assessor", "top", "draft_sha256", "invented", "field-set-mismatch"),
            ("proposal-assessor", "item", "total_score", 100, "field-set-mismatch"),
            ("proposal-assessor", "score", "causal", True, "assessment-score-out-of-range"),
            ("proposal-assessor", "score", "causal", 11, "assessment-recommendation-below-threshold"),
        ]
        for role, level, field, value, code in cases:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as isolated:
                self.state = Path(isolated) / "state"
                self.calls.clear()
                def corrupt(current, rows):
                    if current != role:
                        return
                    result = rows[-1]["result"]
                    item = result["proposals" if role == "proposer" else "assessments"][0]
                    location = result if level == "top" else item if level == "item" else item["scores"]
                    location[field] = value
                self.before_return = corrupt
                failed = self.cli("start", expected=2)
                self.assertEqual(failed["diagnostic"], code)
                self.assertEqual(self.calls[-1][0], role)
                db = StateStore(self.state / "state.db")
                for row in failed["artifact_summaries"]:
                    self.assertIsNone(db.phase_record(row["run_id"], role))
                    self.assertIsNone(row["proposal"]["artifact_id"])

    def test_changed_ledger_revision_rejects_inflight_proposal(self):
        import sqlite3
        def advance_revision(role, rows):
            if role == "proposer":
                with sqlite3.connect(self.state / "state.db") as db:
                    db.execute("UPDATE runs SET revision=revision+1 WHERE state='TRIAGING'")
        self.before_return = advance_revision
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "dispatch-revision-changed")
        self.assertEqual(self.calls[-1][0], "proposer")
        db = StateStore(self.state / "state.db")
        for row in failed["artifact_summaries"]:
            self.assertIsNone(db.phase_record(row["run_id"], "proposer"))

    def test_reviewer_binding_errors_reject_entire_batch(self):
        def swap_results(rows):
            rows[0]["result"], rows[-1]["result"] = rows[-1]["result"], rows[0]["result"]

        cases = [
            ("unknown", lambda rows: rows[0].update(member_ref="unknown"), "invalid-member-binding"),
            ("extra", lambda rows: rows.append(dict(member_ref="foreign", result={})), "invalid-member-binding"),
            ("null", lambda rows: rows[0].update(result=None), "invalid-member-shape"),
            ("empty object", lambda rows: rows[0].update(result={}), "review-fields-mismatch"),
            ("empty summary", lambda rows: rows[0]["result"].update(summary=" "), "review-string-required"),
            ("missing", lambda rows: rows.pop(), "incomplete-member-coverage"),

            ("wrong evidence", swap_results, "evidence-not-in-snapshot"),
        ]
        for label, corrupt, expected in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as d:
                self.state = Path(d) / "state"
                self.calls.clear()
                self.before_return = lambda role, rows: corrupt(rows) if role == "reviewer" else None
                failed = self.cli("start", expected=2)
                self.assertEqual(failed["diagnostic"], expected)
                self.assertEqual(self.calls, [("reviewer", 3)])
                self.assertTrue(all(s["review"]["artifact_id"] is None for s in failed["artifact_summaries"]))

    def test_reviewer_rejects_duplicate_wire_key_and_list_envelope(self):
        def duplicate(slots):
            key = next(iter(slots))
            return '{"items":{' + json.dumps(key) + ':null,' + json.dumps(slots)[1:] + '}'

        def legacy_list(slots):
            return json.dumps({"items": [{"member_ref": k, "result": v} for k, v in slots.items()]})

        for encode, code in [(duplicate, "duplicate-json-key"), (legacy_list, "invalid-batch-shape")]:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as d:
                self.state = Path(d) / "state"
                self.calls.clear()
                def corrupt(role, final):
                    slots = json.loads(final.output)["items"]
                    return codex_exec.Final(final.thread, encode(slots).encode())
                self.after_return = corrupt
                failed = self.cli("start", expected=2)
                self.assertEqual(failed["diagnostic"], code)
                self.assertEqual(self.calls, [("reviewer", 3)])
                self.assertTrue(all(s["review"]["artifact_id"] is None for s in failed["artifact_summaries"]))

    def test_six_dispatched_files_require_six_judgments(self):
        for folder in ("third", "fourth", "fifth"):
            directory = self.root / folder
            directory.mkdir()
            (directory / "AGENTS.md").write_text("clean\n")
        result = self.cli("start")
        self.assertEqual(self.calls, [("reviewer", 6), ("proposer", 2), ("proposal-assessor", 2)])
        self.assertEqual(result["workflow_status"], "COMPLETE")
        self.assertEqual(sum(s["review"]["finding_count"] == 0 for s in result["artifact_summaries"]), 4)

    def test_reviewer_rejects_previous_attempt_ref_and_recovers(self):
        previous = []
        def replay(role, rows):
            if role == "reviewer":
                previous.append(rows[0]["member_ref"])
                rows[0]["member_ref"] = previous[0] if len(previous) > 1 else "unknown"
        self.before_return = replay
        for command in ("start", "resume"):
            self.assertEqual(self.cli(command, expected=2)["diagnostic"], "invalid-member-binding")
        self.assertNotEqual(*previous)
        self.assertEqual(self.calls, [("reviewer", 3), ("reviewer", 3)])
        self.before_return = lambda role, rows: None
        self.assertEqual(self.cli("resume")["workflow_status"], "COMPLETE")

    def test_previous_attempt_member_ref_cannot_be_replayed_on_resume(self):
        rejected = []
        def stale(role, rows):
            if role == "proposer":
                rejected.append(rows[-1]["member_ref"])
                rows[-1]["member_ref"] = rejected[0] if len(rejected) > 1 else "unknown"
        self.before_return = stale
        for command in ("start", "resume"):
            self.assertEqual(self.cli(command, expected=2)["diagnostic"], "invalid-member-binding")
        self.assertNotEqual(*rejected)
        self.assertNotIn("proposal-assessor", [role for role, _ in self.calls])

    def test_context_limit_resumes_in_smaller_groups_only_for_failed_role(self):
        for failed_role in ("reviewer", "proposer", "proposal-assessor"):
            with self.subTest(role=failed_role), tempfile.TemporaryDirectory() as state:
                self.state = Path(state)
                self.calls.clear()

                def enforce_capacity(role, rows):
                    if role == failed_role and len(rows) > 1:
                        raise codex_exec.TurnError("model-context-limit")

                self.before_return = enforce_capacity
                failed = self.cli("start", expected=2)
                detail = failed["diagnostic_detail"]
                self.assertEqual(failed["diagnostic"], "model-context-limit")
                self.assertEqual(failed["workflow_status"], "PARTIAL")
                self.assertEqual(detail["next_action"], "resume-with-smaller-groups")
                self.assertEqual(detail["resume_member_limit"], 1)
                self.assertEqual(self.cli("status")["batches"][0]["diagnostic_detail"], detail)
                result = self.cli("resume", failed["batch_id"])
                self.assertEqual(result["workflow_status"], "COMPLETE")
                self.assertEqual([row["review"]["finding_count"] for row in result["artifact_summaries"]].count(1), 2)
                ledger = StateStore(self.state / "state.db")
                accepted = [e["payload"] for e in ledger.list_batch_events(failed["batch_id"])
                            if e["event_type"] == "phase-accepted"]
                for role, count in (("reviewer", 3), ("proposer", 2), ("proposal-assessor", 2)):
                    groups = [e["members"] for e in accepted if e["role"] == role]
                    self.assertEqual(len(groups), count if role == failed_role else 1)
                    members = [m for group in groups for m in group]
                    self.assertEqual(len(members), count)
                    self.assertEqual(len(set(members)), count)

    def test_regrouped_resume_preserves_committed_siblings_after_interruption(self):
        def reject_group_then_interrupt(role, rows):
            if role == "reviewer":
                if len(rows) > 1:
                    raise codex_exec.TurnError("model-context-limit")
                if self.calls.count(("reviewer", 1)) == 2:
                    raise codex_exec.TurnError("codex-launch-or-timeout")

        self.before_return = reject_group_then_interrupt
        batch_id = self.cli("start", expected=2)["batch_id"]
        partial = self.cli("resume", batch_id, expected=2)
        self.assertEqual(partial["diagnostic"], "codex-launch-or-timeout")
        self.assertEqual(sum(bool(s["review"]["artifact_id"]) for s in partial["artifact_summaries"]), 1)
        self.assertTrue(all(role == "reviewer" for role, _ in self.calls))
        self.before_return = lambda role, rows: None
        done = self.cli("resume", batch_id)
        self.assertEqual(done["workflow_status"], "COMPLETE")
        accepted = [event["payload"]["members"] for event in
                    StateStore(self.state / "state.db").list_batch_events(batch_id)
                    if event["event_type"] == "phase-accepted" and event["payload"]["role"] == "reviewer"]
        self.assertEqual(sorted(m for group in accepted for m in group),
                         sorted(s["run_id"] for s in done["artifact_summaries"]))

    def test_single_member_context_limit_identifies_snapshot_and_manual_recovery(self):
        self.root = self.root / "first"

        def too_large(role, rows):
            raise codex_exec.TurnError("model-context-limit")
        self.before_return = too_large
        failed = self.cli("start", expected=2)
        detail = failed["diagnostic_detail"]
        self.assertEqual(detail["next_action"], "revise-artifact-then-resume-and-start")
        self.assertEqual(detail["relative_path"], "AGENTS.md")
        self.assertEqual(self.calls, [("reviewer", 1)])
        (self.root / "AGENTS.md").write_text("clean\n")
        self.before_return = lambda role, rows: None
        stale = self.cli("resume", failed["batch_id"])
        self.assertEqual(stale["artifact_summaries"][0]["disposition"], "SNAPSHOT_STALE")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.cli("start")["workflow_status"], "COMPLETE")

    def test_failed_assessment_resumes_from_durable_draft(self):
        def interrupt(role, rows):
            if role == "proposal-assessor":
                raise codex_exec.TurnError("codex-unavailable")
        self.before_return = interrupt
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["workflow_status"], "PARTIAL")
        self.before_return = lambda role, rows: None
        self.assertEqual(self.cli("resume")["workflow_status"], "COMPLETE")
        self.assertEqual(self.calls[-2:], [("proposal-assessor", 2)] * 2)

    def test_rejects_entire_phase_on_invalid_second_result(self):
        def corrupt(role, rows):
            rows[-1]["result"]["findings"][0]["evidence"] = "missing evidence"
        self.before_return = corrupt
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "evidence-not-in-snapshot")
        self.assertEqual(self.calls, [("reviewer", 3)])
        self.assertTrue(all(r["review"]["artifact_id"] is None for r in failed["artifact_summaries"]))

    def test_p2_blocking_rejects_the_entire_reviewer_batch(self):
        def corrupt(role, rows):
            rows[-1]["result"]["findings"][0].update(origin_severity="P2", effective_gate="blocking")
        self.before_return = corrupt
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic_detail"]["rule"], "P2 cannot use blocking gate")
        self.assertEqual(self.calls, [("reviewer", 3)])
        self.assertTrue(all(r["review"]["artifact_id"] is None for r in failed["artifact_summaries"]))

    def test_reviewer_rejection_identifies_member_field_and_rule_without_copying_text(self):
        for field, value, code in [
            ("fingerprint", "a" * 64, "review-fields-mismatch"),
            ("effective_gate", "recordable-risk", "review-finding-rule"),
            ("private-model-text", "extra", "review-fields-mismatch"),
            ("subject_kind", "nl_artifact", "review-fields-mismatch"),
        ]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as isolated:
                self.calls.clear()
                self.state = Path(isolated) / "state"
                def corrupt(role, rows):
                    finding = rows[-1]["result"]["findings"][0]
                    finding[field] = value
                    if field == "private-model-text":
                        del finding["recommendation"]
                self.before_return = corrupt
                failed = self.cli("start", expected=2)
                info = failed["diagnostic_detail"]
                self.assertEqual(failed["diagnostic"], code)
                self.assertEqual(info["stage"], "accept-member")
                self.assertEqual(info["relative_path"], "second/AGENTS.md")
                self.assertEqual(info, self.cli("status")["batches"][0]["diagnostic_detail"])
                if code == "review-finding-rule":
                    self.assertEqual(info["rule"], "P1 cannot use recordable-risk gate")
                    self.assertEqual(info["effective_gate"], value)
                else:
                    self.assertEqual(info["missing_fields"], ["recommendation"] if field == "private-model-text" else [])
                    self.assertEqual(info["unexpected_count"], 1)
                expected_path = "result.findings[0]"
                if code != "review-fields-mismatch":
                    expected_path += "." + field
                self.assertEqual(info["field"], expected_path)
                self.assertNotIn("private-model-text", json.dumps(failed))
                self.assertTrue(all(s["review"]["artifact_id"] is None for s in failed["artifact_summaries"]))
                self.assertEqual(self.calls, [("reviewer", 3)])
                self.before_return = lambda role, rows: None
                self.assertEqual(self.cli("resume")["workflow_status"], "COMPLETE")

    def test_fingerprint_length_alone_rejects_otherwise_identical_review(self):
        from nlp_refinement.review_adapter import ReviewRuleError, validate_review_result
        result = result_for("reviewer", {"artifact_model_view": "example"})
        result["schema_version"] = "6.0"
        result["findings"][0]["fingerprint"] = "a" * 64
        validate_review_result(result)
        result["findings"][0]["fingerprint"] += "a"
        with self.assertRaises(ReviewRuleError) as rejected:
            validate_review_result(result)
        self.assertEqual(rejected.exception.diagnostic_code, "review-fingerprint-format")
        self.assertEqual(rejected.exception.detail["length"], 65)
        self.assertTrue(rejected.exception.detail["lowercase_hex"])

    def test_root_fingerprint_is_snapshot_bound_and_independent_of_explanation(self):
        from nlp_refinement.review_adapter import materialize_review_judgment
        handoff = dict(artifact_model_view="证据\n", snapshot_hash="a" * 64, artifact_relative_path="AGENTS.md")
        judgment = result_for("reviewer", handoff)
        expected = "494468f98d4383c2c167139fe790b34c4567819b090cda706e7ef1f57708e4ba"
        record, lines = materialize_review_judgment(judgment, handoff)
        self.assertEqual(record["findings"][0]["fingerprint"], expected)
        self.assertEqual(lines, {expected: 1})
        self.assertNotIn("fingerprint", judgment["findings"][0])
        judgment["findings"][0]["statement"] = "Another explanation"
        self.assertEqual(materialize_review_judgment(judgment, handoff)[1], lines)
        for changed in ({"snapshot_hash": "b" * 64}, {"artifact_relative_path": "other/AGENTS.md"}):
            self.assertNotIn(expected, materialize_review_judgment(judgment, handoff | changed)[1])

    def test_duplicate_grounded_identity_rolls_back_batch(self):
        def duplicate(role, rows):
            findings = rows[-1]["result"]["findings"]
            findings.append(dict(findings[0], recommendation="Different prose"))
        self.before_return = duplicate
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "review-duplicate-identity")
        self.assertEqual(failed["diagnostic_detail"]["field"], "result.findings[1]")
        self.assertEqual(self.calls, [("reviewer", 3)])
        self.assertTrue(all(s["review"]["artifact_id"] is None for s in failed["artifact_summaries"]))

    def test_json_syntax_rejection_has_position_without_raw_output(self):
        self.after_return = lambda role, final: codex_exec.Final(final.thread, b'{\nprivate-text')
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "invalid-response-json")
        self.assertEqual(failed["diagnostic_detail"], {"stage": "response-envelope", "line": 2, "column": 1})
        self.assertNotIn("private-text", json.dumps(failed))

    def test_changed_snapshot_during_assessment(self):
        def change(role, rows):
            if role == "proposal-assessor":
                (self.root / "second" / "AGENTS.md").write_text("changed\n")
        self.before_return = change
        result = self.cli("start")
        self.assertEqual(result["workflow_status"], "PARTIAL")
        self.assertEqual(self.calls[-2:], [("proposal-assessor", 2), ("proposal-assessor", 1)])
        stale = next(s for s in result["artifact_summaries"] if s["relative_path"].startswith("second"))
        self.assertEqual(stale["disposition"], "SNAPSHOT_STALE")
        self.assertIsNone(stale["proposal"]["artifact_id"])
        events = StateStore(self.state / "state.db").list_batch_events(result["batch_id"])
        self.assertIn("phase-superseded", {e["event_type"] for e in events})

    def test_context_reuse_cannot_advance(self):
        self.after_return = lambda role, final: codex_exec.Final("same-thread", final.output)
        self.assertEqual(self.cli("start", expected=2)["diagnostic"], "thread-reused")
        self.assertEqual(len(self.calls), 2)

    def test_first_phase_only_for_clean_batch(self):
        for path in self.root.rglob("*.md"):
            path.write_text("clean\n")
        result = self.cli("start")
        self.assertEqual(self.calls, [("reviewer", 3)])
        self.assertTrue(all(not s["findings"] for s in result["artifact_summaries"]))
        ledger = StateStore(self.state / "state.db")
        self.assertTrue(all(ledger.get_run(s["run_id"])["state"] == "AWAITING_HUMAN"
                            for s in result["artifact_summaries"]))

    def test_ledger_failure_rolls_back_batch_phase(self):
        from nlp_refinement.state_store import StateStoreError
        with patch.object(StateStore, "save_phase", side_effect=StateStoreError("test write failure")):
            result = self.cli("start", expected=2)
        self.assertEqual(result["diagnostic"], "ledger-rejected")
        self.assertEqual(self.calls, [("reviewer", 3)])
        self.assertTrue(all(item["review"]["artifact_id"] is None for item in result["artifact_summaries"]))

    def test_concurrent_start_is_excluded_before_creating_a_batch(self):
        from nlp_refinement.controller_lock import exclusive
        with exclusive(self.state):
            self.assertEqual(self.cli("start", expected=2)["disposition"], "CONTROLLER_ALREADY_RUNNING")
        self.assertEqual(self.cli("status")["batches"], [])

    def test_live_snapshot_gate_at_review_and_draft(self):
        for role in ("reviewer", "proposer"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as isolated:
                self.state = Path(isolated) / "state"
                changed = self.root / "second" / "AGENTS.md"
                changed.write_text("Verify before claiming success.\n")
                def change(current, rows):
                    if current == role:
                        changed.write_text("changed during model turn\n")
                self.before_return = change
                result = self.cli("start")
                item = next(s for s in result["artifact_summaries"] if s["relative_path"].startswith("second"))
                self.assertEqual(item["disposition"], "SNAPSHOT_STALE")
                self.assertIsNone(item["proposal"]["artifact_id"])

    def test_report_operations_require_a_real_directory(self):
        from nlp_refinement.reports import directory
        self.state.mkdir(mode=0o700)
        outside = self.state.parent / "outside"
        outside.mkdir()
        (self.state / "reports").symlink_to(outside, target_is_directory=True)
        for write in (True, False):
            with self.assertRaises(OSError), directory(self.state, create=write):
                self.fail("opened linked directory")
        self.assertEqual(list(outside.iterdir()), [])

    def test_process_exit_after_draft_uses_fresh_assessor_on_resume(self):
        import subprocess
        import sys
        # Exit without unwinding the foreground lock or returning a final.
        script = """
import os,sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'tests'))
from test_batch_workflow import BatchTests
from nlp_refinement import controller_cli,codex_exec
fixture = BatchTests()
fixture.root, fixture.state = map(Path, sys.argv[1:])
fixture.calls = []
def interrupt(role, rows):
    if role == 'proposal-assessor':
        os._exit(93)
fixture.before_return = interrupt
fixture.after_return = lambda role, final: final
codex_exec.execute = fixture.turn
os.chdir(fixture.root)
controller_cli.main(['--state-root', str(fixture.state), 'start'])
"""
        child = subprocess.run([sys.executable, "-c", script, str(self.root), str(self.state)],
                               cwd=Path(__file__).resolve().parents[1], capture_output=True)
        self.assertEqual(child.returncode, 93, child.stderr)
        self.after_return = lambda role, final: codex_exec.Final("replacement-thread", final.output)
        result = self.cli("resume")
        self.assertEqual(self.calls, [("proposal-assessor", 2)])
        self.assertEqual(result["workflow_status"], "COMPLETE")
        events = StateStore(self.state / "state.db").list_batch_events(result["batch_id"])
        abandoned = [e["payload"] for e in events if e["event_type"] == "phase-abandoned"]
        self.assertEqual([f["role"] for f in abandoned], ["proposal-assessor"])
