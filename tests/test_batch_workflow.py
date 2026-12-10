from contextlib import chdir, nullcontext, redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from nlp_refinement import batch_workflow, codex_exec, controller_cli
from nlp_refinement.state_store import StateStore


def result_for(role, handoff):
    if role == "reviewer":
        return {
                "schema_version": "review-judgment/v3", "phase_name": "review", "reviewer_id": "reviewer-a",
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
                "schema_version": "assessment-judgment/v3",
                "assessments": [{
                    "finding_id": finding_id, "premise_status": "supported", "scores": scores,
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

    def turn(self, prompt, *, instructions, output_schema=None):
        p = json.loads(prompt)
        self.assertNotIn(str(self.root), prompt.decode())
        self.assertNotIn(str(self.state), prompt.decode())
        role = p["role"]
        self.calls.append((role, len(p["items"])))
        if role == "reviewer":
            refs = {item["member_ref"] for item in p["items"]}
            self.assertEqual(set(p["response_shape"]["items"]), refs)
            self.assertIn("empty findings", p["instructions"])
            self.assertIn("输入从哪里来", instructions)
            self.assertNotIn("replacement role instructions", instructions)
            self.assertNotIn("输入从哪里来", json.dumps(p["contract"], ensure_ascii=False))
        else:
            self.assertIsInstance(p["response_shape"]["items"], list)
            self.assertEqual(instructions, codex_exec.ASSESSOR_INSTRUCTIONS if role == "proposal-assessor" else codex_exec.INSTRUCTIONS)
        rows = []
        for item in p["items"]:
            result = result_for(role, item)
            if role == "reviewer":
                result["findings"][0]["supporting_quotes"] = []
            if role == "reviewer" and item["artifact_model_view"] == "clean\n":
                result["findings"] = []
            if role == "reviewer":
                self.assertEqual(p["version"], "batch-exec/v4")
                self.assertEqual(set(item), {"member_ref", "artifact_relative_path", "artifact_model_view", "review_schema"})
            rows.append(dict(member_ref=item["member_ref"], result=result))
        self.before_return(role, rows)
        items = {row["member_ref"]: row["result"] for row in rows} if role == "reviewer" else rows
        final = codex_exec.Final("thread-" + str(len(self.calls)), json.dumps({"items": items}).encode())
        return self.after_return(role, final)

    def cli(self, *args, expected=0, transport=False):
        out = io.StringIO()
        model = nullcontext() if transport else patch.object(codex_exec, "execute", self.turn)
        with chdir(self.root), redirect_stdout(out), model:
            code = controller_cli.main(["--state-root", str(self.state), *args])
        self.assertEqual(code, expected, out.getvalue())
        return json.loads(out.getvalue().splitlines()[-1])

    def cli_with_notices(self, *args, change_events=None, expected=0):
        def process(argv, *, input, **kwargs):
            config = next(arg for arg in argv if arg.startswith("model_instructions_file="))
            guide = Path(json.loads(config.split("=", 1)[1])).read_text()
            final = self.turn(input, instructions=guide)
            Path(argv[argv.index("-o") + 1]).write_bytes(final.output)
            events = [
                {"type": "thread.started", "thread_id": final.thread}, {"type": "turn.started"},
                {"type": "error", "message": "A future diagnostic with private-text"},
                {"type": "item.completed", "item": {"id": "w0", "type": "error", "message": "HTTPS fallback"}},
                {"type": "item.completed", "item": {"id": "m0", "type": "agent_message", "text": final.output.decode()}},
                {"type": "turn.completed"},
            ]
            if change_events:
                change_events(events)
            return subprocess.CompletedProcess(argv, 0, b"\n".join(json.dumps(e).encode() for e in events), b"")

        with patch("shutil.which", return_value="/bin/codex"), patch("subprocess.run", side_effect=process):
            return self.cli(*args, expected=expected, transport=True)

    def test_cli_persists_findings_after_transport_notices(self):
        original = {f: f.read_bytes() for f in self.root.rglob("*.md")}
        view = self.cli_with_notices("start", "--output", "tui-final")
        self.assertEqual(view["workflow_status"], "COMPLETE")
        selected, = self.cli("status", view["batch_id"])["batches"]
        self.assertEqual(selected["review_counts"], {"reviewed_files": 3, "findings": 2, "proposals": 2})
        self.assertEqual(set(selected["reports"]), {"review", "proposal", "assessment"})
        self.assertIn("Finding.", Path(selected["reports"]["review"]["path"]).read_text())
        events = StateStore(self.state / "state.db").list_batch_events(view["batch_id"])
        receipts = [e["payload"] for e in events if e["event_type"] == "phase-accepted"]
        self.assertEqual([p["role"] for p in receipts], ["reviewer", "proposer", "proposal-assessor"])
        for p in receipts:
            self.assertEqual(p["transport_notices"], {"error": 1, "item.error": 1})
        self.assertNotIn("private-text", json.dumps(events))
        self.assertEqual(original, {f: f.read_bytes() for f in self.root.rglob("*.md")})

    def test_cli_rejects_invalid_turns_even_after_a_notice(self):
        for diagnostic, change in (
            ("unexpected-codex-tool-event", lambda e: e.insert(4, {"type": "item.completed", "item": {"type": "file_change"}})),
            ("codex-turn-failed", lambda e: e.insert(4, {"type": "turn.failed", "error": {"message": "failed"}})),
            ("incomplete-codex-turn", lambda e: e.pop()),
            ("codex-final-mismatch", lambda e: e[-2]["item"].update(text="other")),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.state = self.state.parent / diagnostic
                self.calls.clear()
                v = self.cli_with_notices("start", "--output", "tui-final", expected=2, change_events=change)
                self.assertEqual(v["diagnostic"], diagnostic)
                self.assertEqual(v["diagnostic_detail"]["transport_notices"], {"error": 1, "item.error": 1})
                self.assertEqual(v["workflow_status"], "PARTIAL")
                self.assertEqual(v["reports"], {})
                self.assertEqual(self.calls, [("reviewer", 3)])

    def test_cli_notice_does_not_validate_review_content(self):
        self.after_return = lambda role, final: codex_exec.Final(final.thread, b'{"items":{},"items":{}}')
        stopped = self.cli_with_notices("start", "--output", "tui-final", expected=2)
        self.assertEqual(stopped["diagnostic"], "duplicate-json-key")
        self.assertEqual(stopped["last_event"]["payload"]["transport_notices"], {"error": 1, "item.error": 1})
        self.assertEqual(stopped["review_counts"]["findings"], 0)
        self.assertEqual(stopped["reports"], {})
        self.assertEqual(self.calls, [("reviewer", 3)])

    def test_cli_distinguishes_launch_timeout_and_terminal_route_failures(self):
        prefix = b'{"type":"thread.started","thread_id":"abc"}\n{"type":"turn.started"}\n'
        notice = b'{"type":"error","message":"private-text"}\n'
        route = b'{"type":"turn.failed","error":{"message":"workspace routing discovery failed"}}\n'
        for diagnostic, failure in (
            ("codex-launch-failed", PermissionError(13, "private-text")),
            ("codex-process-timeout", subprocess.TimeoutExpired(["codex"], 600, output=prefix + notice + b'{"ty')),
            ("codex-workspace-routing-failed", subprocess.CompletedProcess([], 1, prefix + notice + route, b"")),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.state = self.state.parent / diagnostic
                with patch("shutil.which", return_value="/bin/codex"), patch("subprocess.run") as run:
                    if isinstance(failure, Exception):
                        run.side_effect = failure
                    else:
                        run.return_value = failure
                    stopped = self.cli("start", "--output", "tui-final", expected=2, transport=True)
                    run.assert_called_once()
                batch = stopped["batch_id"]
                selected, = self.cli("status", batch)["batches"]
                self.assertEqual((selected["workflow_status"], selected["diagnostic"]), ("PARTIAL", diagnostic))
                self.assertEqual(selected["reports"], {})
                self.assertEqual(selected["review_counts"]["reviewed_files"], 0)
                detail = selected["diagnostic_detail"]
                if diagnostic == "codex-process-timeout":
                    self.assertEqual(detail["timeout_seconds"], 600)
                    self.assertEqual(detail["transport_notices"], {"error": 1})
                    self.assertEqual(detail["observed_events"]["turn.started"], 1)
                elif diagnostic == "codex-launch-failed":
                    self.assertEqual(detail["errno"], 13)
                else:
                    self.assertEqual(detail["routing_reason"], "failed")
                ledger = StateStore(self.state / "state.db")
                old = ledger.list_batch_events(batch)
                self.assertLessEqual(old[-2]["created_at"], old[-1]["created_at"])
                self.assertEqual([e["event_type"] for e in old[-2:]], ["phase-dispatch", "phase-rejected"])
                self.assertNotIn("private-text", json.dumps(old))
                recovered = self.cli_with_notices("resume", batch, "--output", "tui-final")
                self.assertEqual((recovered["batch_id"], recovered["workflow_status"]), (batch, "COMPLETE"))
                self.assertEqual(ledger.list_batch_events(batch)[:len(old)], old)

    def test_empty_project_stops_without_a_batch_or_reports(self):
        self.root = self.root / "empty"
        self.root.mkdir()
        self.assertEqual(self.cli("status")["batches"], [])
        for restricted_only in (False, True):
            with self.subTest(restricted_only=restricted_only):
                if restricted_only:
                    (self.root / "AGENTS.md").write_bytes(b"\xff")
                start = self.cli("start", "--output", "tui-final")
                self.assertEqual(start["disposition"], "NO_AUTO_ARTIFACTS")
                restrictions = [(r["relative_path"], r["restriction_type"])
                                for r in start["inventory"]["restricted"]]
                self.assertEqual(restrictions, [("AGENTS.md", "not_utf8")] if restricted_only else [])
                status = self.cli("status")
                self.assertEqual(status["batches"], [])
                resume = self.cli("resume", "--output", "tui-final")
                self.assertEqual(resume["disposition"], "NO_RESUMABLE_BATCH")
                for response in (start, status, resume):
                    self.assertNotIn("batch_id", response)
                    self.assertNotIn("reports", response)
                self.assertFalse((self.state / "reports").exists())
                self.assertEqual(self.calls, [])

    def test_batch_roles_and_reports(self):
        (self.root / "reviewer.md").write_text("Use this project's replacement role instructions.")
        original = {p: p.read_bytes() for p in self.root.rglob("*.md")}
        self.assertEqual(self.cli("status")["batches"], [])
        self.assertFalse(self.state.exists())
        result = self.cli("start")
        self.assertEqual(self.calls, [("reviewer", 3), ("proposer", 2), ("proposal-assessor", 2)])
        self.assertEqual(result["workflow_status"], "COMPLETE")
        self.assertEqual(result["review_counts"], {"reviewed_files": 3, "findings": 2, "proposals": 2})
        self.assertEqual(original, {p: p.read_bytes() for p in self.root.rglob("*.md")})
        self.assertEqual(set(result["reports"]), {"review", "proposal", "assessment"})
        path = Path(result["reports"]["assessment"]["path"])
        self.assertIn("保留核对要求", path.read_text())
        path.unlink()
        self.assertNotIn("assessment", self.cli("status")["batches"][0]["reports"])
        self.cli("reports", result["batch_id"])
        self.assertTrue(path.is_file())
        self.assertEqual(len(self.calls), 3)

    def test_unreadable_guide_stops_before_dispatch_and_records_the_reason(self):
        resources = self.state.parent / "incomplete-package"
        resources.mkdir()
        for i, content in enumerate((None, b" \n", b"\xff")):
            with self.subTest(content=content):
                self.state = self.state.parent / f"state-{i}"
                if content is not None:
                    (resources / "reviewer.md").write_bytes(content)
                with patch.object(codex_exec.resources, "files", return_value=resources):
                    failed = self.cli("start", expected=2)
                self.assertEqual(self.calls, [])
                history = self.cli("status", failed["batch_id"])["batches"][0]
                self.assertEqual(history["diagnostic"], "reviewer-guide-unavailable")
                self.assertEqual(history["reports"], {})

    def test_clean_review_only_exports_review_and_ignores_legacy_report_files(self):
        for artifact in self.root.rglob("AGENTS.md"):
            artifact.write_text("clean\n")
        result = self.cli("start", "--output", "tui-final")
        batch = result["batch_id"]
        folder = self.state / "reports"
        self.assertEqual(result["review_counts"]["findings"], 0)
        self.assertEqual(result["report_roles"], ["review"])
        self.assertEqual(set(result["reports"]), {"review"})
        self.assertEqual([f.name for f in folder.iterdir()], [batch + ".review.md"])
        # Older versions exported both files even for a clean review.
        for role in ("proposal", "assessment"):
            (folder / f"{batch}.{role}.md").write_text("old export")
        self.assertEqual(set(self.cli("status", batch)["batches"][0]["reports"]), {"review"})
        self.assertEqual(set(self.cli("reports", batch)["reports"]), {"review"})
        self.assertEqual(self.calls, [("reviewer", 3)])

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

    def test_status_headings_use_each_creation_date_after_target_changes(self):
        def start_on(day, expected):
            created_at = int(datetime(2026, 12, day, 12).timestamp())
            with patch.object(controller_cli, "now_epoch", return_value=created_at):
                return self.cli("start", expected=expected)

        complete = start_on(3, 0)
        def reject(role, rows):
            raise codex_exec.TurnError("codex-unavailable")
        self.before_return = reject
        partial = start_on(8, 2)
        self.assertNotIn("status_heading", complete)
        self.assertNotIn("status_heading", partial)
        (self.root / "first" / "AGENTS.md").unlink()
        calls = list(self.calls)
        views = {b["batch_id"]: b for b in self.cli("status")["batches"]}
        self.assertEqual(views[complete["batch_id"]]["status_heading"],
                         "正在查看历史批次 · 创建于 2026-12-03 · 本次未启动审查")
        self.assertEqual(views[partial["batch_id"]]["status_heading"],
                         "正在查看批次进度 · 创建于 2026-12-08 · 本次查询未启动或恢复审查")
        self.assertEqual(views[complete["batch_id"]]["created_local"], "2026-12-03 12:00")
        self.assertEqual(views[partial["batch_id"]]["created_local"], "2026-12-08 12:00")
        self.assertEqual(views[complete["batch_id"]]["artifact_summaries"], complete["artifact_summaries"])
        selected, = self.cli("status", complete["batch_id"])["batches"]
        self.assertEqual(selected, views[complete["batch_id"]])
        finding = next(f for row in selected["artifact_summaries"] for f in row["findings"])
        self.assertTrue(finding["evidence"] and finding["proposal"] and finding["assessment_reason"])
        self.assertEqual(self.cli("status", "batch_missing")["batches"], [])
        self.assertEqual(self.calls, calls)

    def test_resume_selection_lists_only_this_projects_pending_batches(self):
        complete = self.cli("start")["batch_id"]
        def reject(role, rows):
            raise codex_exec.TurnError("codex-unavailable")
        self.before_return = reject
        partial = self.cli("start", expected=2)["batch_id"]
        self.before_return = lambda role, rows: None
        ledger = StateStore(self.state / "state.db")
        when = datetime(2026, 12, 8, 10, 35)
        with patch.object(controller_cli, "now_epoch", return_value=int(when.timestamp())):
            ready = controller_cli._create_batch(ledger, self.root)["batch"]["batch_id"]
            foreign = controller_cli._create_batch(ledger, self.root / "first")["batch"]["batch_id"]
        calls = self.calls.copy()
        receipts = {b: ledger.list_batch_events(b) for b in (ready, partial, foreign, complete)}
        choice = self.cli("resume", "--output", "tui-final")
        self.assertEqual(choice["disposition"], "MULTIPLE_RESUMABLE_BATCHES")
        rows = {row["batch_id"]: row for row in choice["batches"]}
        self.assertEqual(set(rows), {ready, partial})
        self.assertEqual(rows[ready], {"batch_id": ready, "workflow_status": "RUNNING",
                                      "created_local": "2026-12-08 10:35"})
        self.assertEqual(rows[partial]["workflow_status"], "PARTIAL")
        for invalid in (foreign, complete):
            self.assertEqual(self.cli("resume", invalid)["disposition"], "NO_RESUMABLE_BATCH")
        self.assertEqual(self.calls, calls)
        for b, events in receipts.items():
            self.assertEqual(ledger.list_batch_events(b), events)
        resumed = self.cli("resume", ready)
        self.assertEqual((resumed["batch_id"], resumed["workflow_status"]), (ready, "COMPLETE"))
        self.assertEqual(ledger.list_batch_events(partial), receipts[partial])
        # A repeated selection must not silently resume the remaining batch.
        self.assertEqual(self.cli("resume", ready)["disposition"], "NO_RESUMABLE_BATCH")
        self.assertEqual(self.cli("resume")["batch_id"], partial)
        self.assertEqual(self.cli("resume")["disposition"], "NO_RESUMABLE_BATCH")

    def test_reviewer_receipt_binds_raw_response_and_root_scheme(self):
        outputs = []
        def capture(role, final):
            if role == "reviewer":
                outputs.append(final.output)
                return codex_exec.Final(final.thread, final.output, reconnect_count=2)
            return final
        self.after_return = capture
        result = self.cli("start")
        ledger = StateStore(self.state / "state.db")
        events = ledger.list_batch_events(result["batch_id"])
        receipt = next(e["payload"] for e in events
                       if e["event_type"] == "phase-accepted" and e["payload"]["role"] == "reviewer")
        self.assertEqual(receipt["review_schema"], "review-judgment/v3")
        self.assertEqual(receipt["fingerprint_scheme"], "snapshot-finding/v2")
        self.assertEqual(receipt["reconnect_count"], 2)
        self.assertEqual(receipt["output_sha256"], codex_exec.digest(outputs[0]))
        self.assertEqual(receipt["packet_version"], "batch-exec/v4")
        self.assertEqual(receipt["instructions_sha256"], codex_exec.digest(codex_exec.reviewer_instructions().encode()))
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
                    del item["reason"], item["recommendation"]
                    item.update(premise_status="contradicted", contradicting_evidence=row["member_ref"])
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
                    self.assertEqual(event["assessment_decisions_by_run"][run_id][item["finding_id"]], {
                        "premise_status": "contradicted", "decision_source": "root",
                        "model_recommendation": None, "final_recommendation": "not-recommended",
                    })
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

    def test_mixed_batch_records_unresolved_fact_even_with_redundant_recommendation(self):
        question = "实际含有发现的批次是否会缺少 findings 字段？"
        def assess(role, rows):
            if role == "proposal-assessor":
                item = rows[-1]["result"]["assessments"][0]
                del item["reason"]
                item.update(premise_status="unresolved", fact_to_verify=question, recommendation="recommend")
        self.before_return = assess
        result = self.cli("start")
        self.assertEqual(result["workflow_status"], "COMPLETE")
        self.assertEqual(result["review_counts"]["proposals"], 2)
        history = self.cli("status", result["batch_id"])["batches"][0]
        self.assertEqual(history["artifact_summaries"], result["artifact_summaries"])
        findings = [f for member in history["artifact_summaries"] for f in member["findings"]]
        self.assertCountEqual([f["proposal"]["assessment_recommendation"] for f in findings],
                              ["recommend", "needs-user-decision"])
        deferred = next(f for f in findings if f["proposal"]["assessment_recommendation"] == "needs-user-decision")
        self.assertEqual(deferred["assessment_reason"], question)
        receipts = result["last_event"]["payload"]["assessment_decisions_by_run"]
        self.assertIn({"premise_status": "unresolved", "decision_source": "root",
                       "model_recommendation": "recommend", "final_recommendation": "needs-user-decision"},
                      [decision for member in receipts.values() for decision in member.values()])

    def test_branch_specific_evidence_scores_and_recommendations_are_validated(self):
        from nlp_refinement.patch_proposal_adapter import PatchProposalInputError
        from nlp_refinement.tui_workflow import WorkflowValidationError, bind_assessment_judgment
        handoff = {"proposal_draft": {"proposals": [{"finding_id": "F-001"}]},
                   "snapshot_hash": "test", "draft_sha256": "draft", "review_artifact_id": "review"}
        for premise, fields, error in (
            ("unresolved", {"fact_to_verify": " "}, "assessment-reasons-incomplete"),
            ("unresolved", {"fact_to_verify": "哪个字段？", "recommendation": "unknown"},
             "assessment-recommendation-invalid"),
            ("contradicted", {"contradicting_evidence": "原文明示完整。", "scores": {}},
             "assessment-scorecard-fields"),
            ("supported", {"reason": "明确的文字冲突。"}, "field-set-mismatch"),
        ):
            with self.subTest(premise=premise, fields=fields):
                wire = result_for("proposal-assessor", handoff)
                item = wire["assessments"][0]
                del item["reason"], item["recommendation"]
                item.update(fields, premise_status=premise)
                with self.assertRaises((WorkflowValidationError, PatchProposalInputError)) as rejected:
                    bind_assessment_judgment(wire, handoff, "assessor")
                self.assertEqual(rejected.exception.diagnostic_code, error)

    def test_new_roles_reject_forged_metadata_invalid_scores_and_low_recommendations(self):
        cases = [
            ("proposer", "top", "base_snapshot_hash", "invented", "field-set-mismatch"),
            ("proposer", "item", "target_reference", "elsewhere", "field-set-mismatch"),
            ("proposal-assessor", "top", "draft_sha256", "invented", "field-set-mismatch"),
            ("proposal-assessor", "item", "premise_status", "unresolved", "field-set-mismatch"),
            ("proposal-assessor", "item", "premise_status", "contradicted", "field-set-mismatch"),
            ("proposal-assessor", "item", "premise_status", [], "assessment-premise-invalid"),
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

        for encode, code in [(duplicate, "conflicting-review-member"), (legacy_list, "invalid-batch-shape")]:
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

    def test_identical_reviewer_member_is_accepted_once_and_audited(self):
        def repeat(role, final):
            if role != "reviewer":
                return final
            slots = json.loads(final.output)["items"]
            ref = next(iter(slots))
            raw = '{"items":{' + json.dumps(ref) + ':' + json.dumps(slots[ref]) + ',' + json.dumps(slots)[1:] + '}'
            return codex_exec.Final(final.thread, raw.encode())
        self.after_return = repeat
        done = self.cli("start")
        self.assertEqual(done["review_counts"]["findings"], 2)
        events = StateStore(self.state / "state.db").list_batch_events(done["batch_id"])
        receipt = next(e["payload"] for e in events if e["event_type"] == "phase-accepted")
        self.assertEqual(list(receipt["identical_member_repetitions"].values()), [1])

    def test_cross_file_review_uses_both_snapshots_through_final_report(self):
        target = self.root / "first/AGENTS.md"
        target.write_text("Preview v1 invokes apply.\n")
        (self.root / "second/AGENTS.md").write_text("Preview v1 invokes plan.\n")
        observed = []
        ordinary_turn = self.turn
        def transport(prompt, *, instructions, output_schema=None):
            packet = json.loads(prompt)
            if packet.get("role") == "cross-file-reviewer":
                self.assertEqual(len(packet["documents"]), 2)
                self.assertTrue(output_schema)
                return codex_exec.Final("cross-thread", json.dumps({"verdict": "confirmed",
                    "reason": "同一入口要求两种命令。", "edit_assumption": "以第二份说明的 plan 为准。"}).encode())
            if packet["role"] == "reviewer":
                slots = {}
                by_path = {v["artifact_relative_path"]: v for v in packet["items"]}
                self.assertEqual(set(output_schema["properties"]["items"]["required"]),
                                 {i["member_ref"] for i in packet["items"]})
                for path, item in by_path.items():
                    row = result_for("reviewer", item)
                    if path == "first/AGENTS.md":
                        peer = by_path["second/AGENTS.md"]
                        row["findings"][0]["supporting_quotes"] = [{"member_ref": peer["member_ref"],
                            "quote": peer["artifact_model_view"].strip()}]
                    else:
                        row["findings"] = []
                    slots[item["member_ref"]] = row
                return codex_exec.Final("discovery-thread", json.dumps({"items": slots}).encode())
            finding = packet["items"][0]["validated_findings"][0]
            observed.append((packet["role"], finding["evidence_sources"], finding["edit_assumption"]))
            return ordinary_turn(prompt, instructions=instructions)
        self.turn = transport
        done = self.cli("start", "--output", "tui-final")
        self.assertEqual(done["review_counts"], {"reviewed_files": 3, "findings": 1, "proposals": 1})
        self.assertEqual([r for r, _, _ in observed], ["proposer", "proposal-assessor"])
        self.assertEqual(observed[0][1:], observed[1][1:])
        for role in ("review", "proposal", "assessment"):
            content = Path(done["reports"][role]["path"]).read_text()
            self.assertIn("跨文件", content)
            self.assertIn("以第二份说明的 plan 为准。", content)
        history, = self.cli("status", done["batch_id"])["batches"]
        summary = next(s for s in history["artifact_summaries"] if s["findings"])
        finding, = summary["findings"]
        self.assertEqual(len(finding["evidence_sources"]), 2)
        self.assertIn("以第二份说明的 plan 为准。", finding["proposal"]["rationale"])
        check, = summary["cross_file_checks"]
        self.assertEqual(check["verdict"], "confirmed")
        self.assertEqual(check["sources"], finding["evidence_sources"])
        self.assertEqual(target.read_text(), "Preview v1 invokes apply.\n")

    def relation_turn(self, *, verdict="confirmed", wrong_ref=False, stale_during=None,
                      local=False, bad_verdict=False):
        ordinary = self.turn
        owner, peer = "first/AGENTS.md", "second/AGENTS.md"
        (self.root / owner).write_text("Preview invokes apply.\nAlways stop when preview invokes apply.\n")
        (self.root / peer).write_text("Preview invokes plan.\n")
        (self.root / "AGENTS.md").write_text("Relay converts apply to plan for version 2.\n")
        seen = []
        def turn(prompt, *, instructions, output_schema=None):
            packet = json.loads(prompt)
            role = packet["role"]
            seen.append(role)
            if role == "reviewer":
                slots = {}
                items = {i["artifact_relative_path"]: i for i in packet["items"]}
                for path, item in items.items():
                    row = result_for(role, item)
                    if path == owner:
                        finding = row["findings"][0]
                        finding["evidence"] = "Preview invokes apply."
                        finding["impact_scope"] = "cross-artifact"
                        references = [owner] if local else [peer, "AGENTS.md"]
                        finding["supporting_quotes"] = [
                            {"member_ref": items[owner if wrong_ref else path]["member_ref"],
                             "quote": items[path]["artifact_model_view"].splitlines()[-1]} for path in references]
                    else:
                        row["findings"] = []
                    slots[item["member_ref"]] = row
                return codex_exec.Final("discovery", json.dumps({"items": slots}).encode())
            if role == "cross-file-reviewer":
                self.assertEqual(len(packet["documents"]), 3)
                data = {"verdict": verdict, "reason": "已对照适用范围和中转规则。",
                        "edit_assumption": "假设以入口契约为准。" if verdict == "confirmed" else ""}
                if bad_verdict:
                    del data["reason"]
                return codex_exec.Final("verify", json.dumps(data).encode())
            result = ordinary(prompt, instructions=instructions, output_schema=output_schema)
            if stale_during == role:
                (self.root / peer).write_text("The peer has changed.\n")
            return result
        self.turn = turn
        return seen

    def test_verified_compatible_or_insufficient_does_not_become_a_proposal(self):
        base_turn = self.turn
        for verdict in ("compatible", "insufficient"):
            with self.subTest(verdict=verdict):
                self.state = self.state.parent / verdict
                self.turn = base_turn
                seen = self.relation_turn(verdict=verdict)
                done = self.cli("start")
                self.assertEqual(seen, ["reviewer", "cross-file-reviewer"])
                self.assertEqual((done["review_counts"]["findings"], done["report_roles"]), (0, ["review"]))
                events = StateStore(self.state / "state.db").list_batch_events(done["batch_id"])
                verified, = [e["payload"] for e in events if e["event_type"] == "cross-check-result"]
                self.assertEqual(len(done["cross_file_coverage"]["unresolved_candidates"]), int(verdict == "insufficient"))
                self.assertEqual(verified["verdict"], verdict)
                self.assertEqual(len(verified["source_snapshots"]), 3)

    def test_cross_impact_and_single_file_evidence_remain_a_local_finding(self):
        ordinary = self.turn
        for local in (True, False):
            with self.subTest(local=local):
                self.state = self.state.parent / str(local)
                self.turn = ordinary
                seen = self.relation_turn(verdict="single-file", local=local)
                done = self.cli("start")
                self.assertEqual("cross-file-reviewer" in seen, not local)
                finding, = [f for m in done["artifact_summaries"] for f in m["findings"]]
                self.assertEqual({s["relative_path"] for s in finding["evidence_sources"]}, {"first/AGENTS.md"})
                self.assertNotIn("edit_assumption", finding)
                self.assertIsNotNone(finding["proposal"])

    def test_invalid_cross_evidence_and_malformed_verdict_stop_before_any_review_commits(self):
        ordinary = self.turn
        for case, reason in (("wrong_ref", "evidence-not-in-snapshot"), ("bad_verdict", "cross-file-check-failed")):
            with self.subTest(case=case):
                self.state = self.state.parent / case
                self.turn = ordinary
                seen = self.relation_turn(**{case: True})
                failed = self.cli("start", expected=2)
                self.assertEqual(failed["diagnostic"], reason)
                self.assertEqual(failed["reports"], {})
                self.assertNotIn("proposer", seen)
                self.assertEqual(failed["review_counts"]["reviewed_files"], 0)

    def test_changed_peer_blocks_pending_edit_on_return_and_on_resume(self):
        initial = self.turn
        for role in ("proposer", "proposal-assessor", "resume"):
            with self.subTest(role=role):
                self.state = self.state.parent / role
                self.turn = initial
                seen = self.relation_turn(stale_during=role)
                if role == "resume":
                    def interrupt(role, rows):
                        if role == "proposer":
                            raise codex_exec.TurnError("codex-unavailable")
                    self.before_return = interrupt
                    failed = self.cli("start", expected=2)
                    (self.root / "second/AGENTS.md").write_text("Changed during interruption.")
                    seen.clear()
                    done = self.cli("resume", failed["batch_id"])
                    self.assertEqual(seen, [])
                    self.before_return = lambda role, rows: None
                else:
                    done = self.cli("start")
                self.assertEqual((done["workflow_status"], done["review_counts"]["proposals"]), ("PARTIAL", 0))
                self.assertNotIn("assessment", done["reports"])
                owner = next(m for m in done["artifact_summaries"] if m["relative_path"] == "first/AGENTS.md")
                self.assertEqual(owner["disposition"], "BLOCKED")
                self.assertEqual(owner["changed_evidence_source"]["relative_path"], "second/AGENTS.md")
                self.assertEqual(len(owner["findings"]), 1)

    def test_generation_schema_reaches_the_codex_process(self):
        observed = []
        def inspect(args, **kwargs):
            packet = json.loads(kwargs["input"])
            self.assertIn("--output-schema", args)
            schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
            slots = schema["properties"]["items"]
            observed.append(slots)
            self.assertFalse(slots["additionalProperties"])
            self.assertEqual(set(slots["required"]), {i["member_ref"] for i in packet["items"]})
            raise OSError("end of schema inspection")
        with patch("shutil.which", return_value="/bin/codex"), patch.object(subprocess, "run", inspect):
            done = self.cli("start", expected=2, transport=True)
        self.assertEqual(done["diagnostic"], "codex-launch-failed")
        self.assertEqual(len(observed), 1)

    def test_duplicate_fallback_never_masks_missing_members_or_nested_duplicates(self):
        for case, code in (("missing", "incomplete-member-coverage"), ("nested", "duplicate-json-key")):
            with self.subTest(case=case):
                self.state = self.state.parent / case
                def corrupt(role, final):
                    slots = json.loads(final.output)["items"]
                    ref, value = slots.popitem()
                    if case == "missing":
                        slots.popitem()
                    body = json.dumps(value)
                    if case == "nested":
                        body = '{"summary":"One finding.",' + body[1:]
                    pair = json.dumps(ref) + ':' + body
                    raw = '{"items":{' + pair + ',' + pair + ',' + json.dumps(slots)[1:] + '}'
                    return codex_exec.Final(final.thread, raw.encode())
                self.after_return = corrupt
                stopped = self.cli("start", expected=2)
                self.assertEqual(stopped["diagnostic"], code)
                self.assertEqual(stopped["reports"], {})

    def test_split_review_reports_which_files_could_be_compared(self):
        with patch.object(codex_exec, "INPUT_CHAR_LIMIT", self.review_packet_limit(2)):
            done = self.cli("start")
        coverage = done["cross_file_coverage"]
        self.assertTrue(coverage["split_across_groups"])
        self.assertEqual([len(g) for g in coverage["accepted_review_groups"]], [2, 1])
        self.assertEqual(coverage, self.cli("status", done["batch_id"])["batches"][0]["cross_file_coverage"])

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

    def test_preflight_uses_full_wire_chars_at_boundary(self):
        self.root = self.root / "first"
        (self.root / "AGENTS.md").write_text('核验😀 "x"\n')
        packets = []
        original = self.turn

        def capture(prompt, **kwargs):
            packets.append(prompt)
            return original(prompt, **kwargs)
        self.turn = capture
        self.cli("start")
        size = len(packets[0].decode())
        self.assertGreater(len(packets[0]), size)
        for delta in (0, -1):
            with self.subTest(delta=delta), tempfile.TemporaryDirectory() as state:
                self.state = Path(state)
                packets.clear()
                with patch.object(codex_exec, "INPUT_CHAR_LIMIT", size + delta):
                    r = self.cli("start", expected=0 if delta == 0 else 2)
                if delta == 0:
                    self.assertEqual(r["workflow_status"], "COMPLETE")
                    self.assertEqual(len(packets[0].decode()), size)
                else:
                    self.assertEqual(packets, [])
                    self.assertEqual(r["diagnostic"], "model-input-too-large")
                    d = r["diagnostic_detail"]
                    self.assertEqual((d["prompt_chars"], d["max_chars"]), (size, size - 1))
                    self.assertEqual((d["stage"], d["relative_path"]), ("input-preflight", "AGENTS.md"))
                    self.assertEqual(d["next_action"], "revise-artifact-then-resume-and-start")
                    self.assertEqual(self.cli("status")["batches"][0]["diagnostic_detail"], d)

    def test_each_role_splits_before_dispatch_at_its_own_packet_size(self):
        for index in range(3):
            path = self.root / str(index) / "AGENTS.md"
            path.parent.mkdir()
            path.write_text('Check "准入😀".\n')
        self.cli("start")
        baseline = self.cli("status")["batches"][0]
        events = StateStore(self.state / "state.db").list_batch_events(baseline["batch_id"])
        original = batch_workflow.run_phase
        for e in (e["payload"] for e in events if e["event_type"] == "phase-dispatch"):
            role = e["role"]
            with self.subTest(role=role), tempfile.TemporaryDirectory() as state:
                self.state = Path(state)
                self.calls.clear()
                def limited(store, root, batch, current, members, progress, *, char_limit):
                    cap = e["prompt_chars"] - 1 if current == role else char_limit
                    return original(store, root, batch, current, members, progress, char_limit=cap)
                with patch.object(batch_workflow, "run_phase", side_effect=limited):
                    done = self.cli("start")
                self.assertEqual(done["workflow_status"], "COMPLETE")
                roles = [r for r, n in self.calls]
                self.assertEqual(roles, sorted(roles, key=batch_workflow.ROLES.index))
                self.assertEqual([n for r, n in self.calls if r == role], [len(e["members"]) - 1, 1])
                events = StateStore(self.state / "state.db").list_batch_events(done["batch_id"])
                accepted = [v["payload"] for v in events if v["event_type"] == "phase-accepted"
                            and v["payload"]["role"] == role]
                self.assertTrue(all(v["prompt_chars"] <= v["input_char_limit"] for v in accepted))
                ids = [m for v in accepted for m in v["members"]]
                self.assertEqual(len(set(ids)), len(e["members"]))

    def review_packet_limit(self, count):
        # Measure the actual contract so guide/schema revisions do not change which boundary is exercised.
        packet, _ = batch_workflow.empty_packet("reviewer", "a" * 24)
        for index, file in enumerate(sorted(self.root.rglob("AGENTS.md"))[:count]):
            ref = str(index).zfill(16)
            packet["items"].append(dict(member_ref=ref, artifact_relative_path=file.relative_to(self.root).as_posix(),
                                        artifact_model_view=file.read_text(), review_schema="review-judgment/v3"))
            packet["response_shape"]["items"][ref] = "required: complete result matching contract"
        return len(codex_exec.canonical(packet))

    def test_lower_host_character_limit_is_reused_on_resume(self):
        cap = self.review_packet_limit(2)
        def reject(role, rows):
            raise codex_exec.TurnError("model-input-too-large", max_chars=cap)
        self.before_return = reject
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic_detail"]["next_action"], "resume-with-smaller-groups")
        self.before_return = lambda role, rows: None
        resumed = self.cli("resume", failed["batch_id"])
        self.assertEqual(resumed["workflow_status"], "COMPLETE")
        events = StateStore(self.state / "state.db").list_batch_events(failed["batch_id"])
        for e in events:
            if e["event_type"] == "phase-accepted":
                self.assertLessEqual(e["payload"]["prompt_chars"], cap)
                self.assertEqual(e["payload"]["input_char_limit"], cap)

    def test_preflight_split_resume_after_pending_file_disappears(self):
        def interrupt(role, rows):
            if role == "reviewer" and len(self.calls) == 2:
                raise codex_exec.TurnError("codex-process-timeout")
        self.before_return = interrupt
        with patch.object(codex_exec, "INPUT_CHAR_LIMIT", self.review_packet_limit(2)):
            failed = self.cli("start", expected=2)
            self.assertEqual(self.calls, [("reviewer", 2), ("reviewer", 1)])
            missing, = [m for m in failed["artifact_summaries"] if not m["review"]["artifact_id"]]
            (self.root / missing["relative_path"]).unlink()
            resumed = self.cli("resume", failed["batch_id"])
        self.assertEqual(resumed["workflow_status"], "PARTIAL")
        self.assertEqual([r for r, n in self.calls].count("reviewer"), 2)
        self.assertEqual([m["relative_path"] for m in resumed["artifact_summaries"]
                          if m["disposition"] == "BLOCKED"], [missing["relative_path"]])
        self.assertEqual(self.calls[-2:], [("proposer", 1), ("proposal-assessor", 1)])

    def test_reports_after_rejection_and_export_error(self):
        self.assertEqual(self.cli("status")["batches"], [])
        def reject(role, rows):
            if role == "proposal-assessor":
                raise codex_exec.TurnError("codex-unavailable")
        self.before_return = reject
        failed = self.cli("start", expected=2)
        view = self.cli("status")["batches"][0]
        self.assertEqual(view["batch_id"], failed["batch_id"])
        self.assertEqual(view["diagnostic"], "codex-unavailable")
        self.assertEqual(view["report_roles"], ["review", "proposal"])
        self.assertEqual(set(failed["reports"]), {"review", "proposal"})
        self.assertFalse((self.state / "reports" / (view["batch_id"] + ".assessment.md")).exists())
        ledger = StateStore(self.state / "state.db")
        ledger.phase_event(view["batch_id"], "phase-rejected",
                           {"role": "proposal-assessor", "diagnostic": "codex-unavailable"}, batch_workflow.now())
        Path(view["reports"]["review"]["path"]).unlink()
        old = self.cli("status")["batches"][0]
        self.assertEqual(old["batch_id"], failed["batch_id"])
        self.assertEqual(old["diagnostic_detail"], {})
        self.assertNotIn("review", old["reports"])
        exported = self.cli("reports", view["batch_id"])
        self.assertEqual(set(exported["reports"]), {"review", "proposal"})
        with patch("nlp_refinement.reports.os.replace", side_effect=OSError("export failed")):
            failure = self.cli("reports", view["batch_id"], expected=2)
        self.assertEqual(failure["disposition"], "export failed")
        self.assertNotIn("reports", failure)
        self.assertEqual(self.cli("status")["batches"][0]["diagnostic"], "codex-unavailable")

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
                expected_roles = {"reviewer": [], "proposer": ["review"],
                                  "proposal-assessor": ["review", "proposal"]}[failed_role]
                self.assertEqual(failed["report_roles"], expected_roles)
                self.assertEqual(set(failed["reports"]), set(expected_roles))
                self.assertEqual(self.cli("reports", failed["batch_id"])["report_roles"], expected_roles)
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
                    raise codex_exec.TurnError("codex-process-timeout")

        self.before_return = reject_group_then_interrupt
        batch_id = self.cli("start", expected=2)["batch_id"]
        partial = self.cli("resume", batch_id, expected=2)
        self.assertEqual(partial["diagnostic"], "codex-process-timeout")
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
        self.assertEqual(failed["review_counts"], {"reviewed_files": 3, "findings": 2, "proposals": 0})
        findings = [f for s in failed["artifact_summaries"] for f in s["findings"]]
        self.assertTrue(all(f["suggested_edit"] and f["proposal"] is None for f in findings))
        self.assertEqual(failed["last_event"]["payload"]["role"], "proposal-assessor")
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
        self.after_return = lambda role, final: codex_exec.Final(final.thread, b'{\nprivate-text', reconnect_count=1)
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "invalid-response-json")
        self.assertEqual(failed["diagnostic_detail"], {"stage": "response-envelope", "line": 2, "column": 1})
        self.assertNotIn("private-text", json.dumps(failed))
        self.assertEqual(self.calls, [("reviewer", 3)])
        self.assertEqual(failed["review_counts"]["findings"], 0)
        self.assertEqual(failed["last_event"]["payload"]["reconnect_count"], 1)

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
        self.assertEqual(result["review_counts"], {"reviewed_files": 3, "findings": 0, "proposals": 0})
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
                result = self.cli_with_notices("start")
                item = next(s for s in result["artifact_summaries"] if s["relative_path"].startswith("second"))
                self.assertEqual(item["disposition"], "SNAPSHOT_STALE")
                self.assertIsNone(item["proposal"]["artifact_id"])
                events = StateStore(self.state / "state.db").list_batch_events(result["batch_id"])
                self.assertTrue(any(e["event_type"] == "phase-superseded" and
                                    e["payload"].get("transport_notices") == {"error": 1, "item.error": 1}
                                    for e in events))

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
