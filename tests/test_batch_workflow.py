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
                "schema_version": "5.0", "phase_name": "review", "reviewer_id": "reviewer-a",
                "summary": "One finding.",
                "findings": [{
                    "fingerprint": "a" * 64, "origin_severity": "P1", "effective_gate": "blocking",
                    "invariant_id": "I-REVIEW", "last_probe": "probe", "statement": "Finding.",
                    "evidence": handoff["artifact_model_view"], "recommendation": "Propose a human-only change.",
                    "subject_kind": "nl_artifact", "evidence_plane": "static", "category": "semantic_workflow",
                    "evidence_confidence": "E2-direct", "impact_scope": "single-artifact", "claim_status": "direct-static",
                }],
        }
    if role == "proposer":
        finding = handoff["validated_findings"][0]
        original = handoff["artifact_model_view"]
        return {
                "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft", "proposer_id": "proposer-a",
                "summary": "Human-only proposal.", "base_snapshot_hash": handoff["snapshot_hash"],
                "review_artifact_id": handoff["review_artifact_id"], "no_target_write_attestation": True,
                "proposals": [{
                    "finding_id": finding["finding_id"], "target_reference": handoff["artifact_relative_path"],
                    "exact_old_text": original, "replacement_text": original + "# reviewed\n",
                    "rationale": "Fix the finding for human application.",
                    "target_invariants": [finding["invariant_id"]],
                    "causal_claim": "The proposal addresses the finding.",
                    "causal_evidence_refs": [handoff["review_artifact_id"]],
                    "authorization_basis": "review-only-human-application",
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
                "schema_version": "proposal-assessment/v1", "phase_name": "proposal-assessment",
                "assessor_id": "assessor-a", "draft_sha256": handoff["draft_sha256"],
                "base_snapshot_hash": handoff["snapshot_hash"], "review_artifact_id": handoff["review_artifact_id"],
                "assessments": [{
                    "finding_id": finding_id, "assessor_id": "assessor-a",
                    "evidence_refs": [handoff["review_artifact_id"]], "scores": scores,
                    "total_score": sum(scores.values()), "recommendation": "recommend",
                    "runtime_effectiveness": "unverified",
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

    def turn(self, prompt):
        p = json.loads(prompt)
        self.assertNotIn(str(self.root), prompt.decode())
        self.assertNotIn(str(self.state), prompt.decode())
        role = p["role"]
        self.calls.append((role, len(p["items"])))
        rows = []
        for item in p["items"]:
            result = result_for(role, item)
            if role == "reviewer" and item["artifact_model_view"] == "clean\n":
                result["findings"] = []
            row = dict(run_id=item["run_id"], snapshot_hash=item["snapshot_hash"], result=result)
            if role == "proposal-assessor":
                row["reasons"] = {"F-001": "保留核对要求。"}
            rows.append(row)
        self.before_return(role, rows)
        final = codex_exec.Final("thread-" + str(len(self.calls)), json.dumps({"items": rows}).encode())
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
