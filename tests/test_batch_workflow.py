from contextlib import chdir, nullcontext, redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from causal_fixture import wire_fixture
from nlp_refinement import batch_workflow, codex_exec, controller_cli
from nlp_refinement.state_store import StateStore


def result_for(role, handoff):
    if role == "reviewer":
        return {
                "schema_version": "review-judgment/v3", "phase_name": "review", "reviewer_id": "reviewer-a",
                "summary": "One finding.",
                "findings": [{
                    "claim_kind": "textual", "origin_severity": "P1", "effective_gate": "blocking",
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
                "schema_version": "proposal-intent/v2",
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
                "schema_version": "assessment-judgment/v4",
                "assessments": [{
                    "finding_id": finding_id, "premise_status": "supported", "scores": scores,
                    "recommendation": "recommend", "reason": "保留核对要求。",
                }],
        }


def verifier_response(packet, verdict="supported"):
    import secrets
    if packet["version"] == "causal-check/v1":
        from causal_fixture import proof_for
        items = proof_for(packet, verdict)
        return codex_exec.Final("audit-" + secrets.token_hex(8), json.dumps({"items": items}).encode())
    items = {}
    for key, candidate in packet["items"].items():
        items[key] = {
            **({"requests": []} if "investigation" in packet else {}),
            "recheck":{"quote":"","result":""},
            "quality":"accurate", "clarification":"", "discoveries":[], "gaps":[],
            "kind": "textual", "reachability": "not-applicable", "protection": "absent",
            "consequence": "supported", "verdict": verdict, "target": "nl", "reason": "原文缺少必要步骤",
            "scope": "当前文件", "chain": "读者无法完成步骤", "countercheck": "未找到例外条款",
            "citations": [{"document": "target", "quote": candidate["evidence"].strip().split("\n")[0], "use": use}
                          for use in ("expectation", "consequence")],
        }
    return codex_exec.Final("verifier-" + secrets.token_hex(8), json.dumps({"items": items}).encode())


class BatchTests(unittest.TestCase):
    guide_dir = Path(__file__).resolve().parents[1] / "nlp_refinement/resources"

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
        if role == "defect-verifier":
            self.assertTrue(instructions.startswith(batch_workflow.defect_verification.verification_guide(p["version"])))
            return verifier_response(p)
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
            source = self.guide_dir / f"{role}.md"
            self.assertEqual(instructions.encode(), source.read_bytes() + b"\n" + (self.guide_dir / "decision-responsibility.md").read_bytes())
            if role == "proposal-assessor":
                template = p["response_shape"]["items"][0]["result"]
                self.assertEqual(set(template), {"schema_version", "assessments"})
                self.assertEqual(template["schema_version"], p["contract"]["output_schema"])
                self.assertIsInstance(template["assessments"], list)
                guidance = " ".join(p["contract"]["semantic_requirements"])
                for requirement in ("who can check", "what to observe", "support or rule out"):
                    self.assertIn(requirement, guidance)
        rows = []
        for item in p["items"]:
            result = result_for(role, item)
            if role == "reviewer":
                result["findings"][0]["supporting_quotes"] = []
            if role == "reviewer" and item["artifact_model_view"] == "clean\n":
                result["findings"] = []
            if role == "reviewer":
                self.assertEqual(p["version"], "batch-exec/v5")
                self.assertEqual(set(item), {"member_ref", "artifact_relative_path", "artifact_model_view", "review_schema"})
            rows.append(dict(member_ref=item["member_ref"], result=result))
        self.before_return(role, rows)
        items = {row["member_ref"]: row["result"] for row in rows} if role == "reviewer" else rows
        final = codex_exec.Final("thread-" + str(len(self.calls)), json.dumps({"items": items}).encode())
        return self.after_return(role, final)

    def cli(self, *args, expected=0, transport=False):
        out = io.StringIO()
        handler = self.turn if getattr(self, "native_verifier", False) else wire_fixture(self.turn)
        model = nullcontext() if transport else patch.object(codex_exec, "execute", handler)
        with chdir(self.root), redirect_stdout(out), model:
            code = controller_cli.main(["--state-root", str(self.state), *args])
        self.assertEqual(code, expected, out.getvalue())
        return json.loads(out.getvalue().splitlines()[-1])

    def test_brief_view_matches_full_view_without_restarting_review(self):
        from nlp_refinement.presentation import compact
        started = self.cli("--brief", "start", "--output", "tui-final")
        batch = started["batch_id"]
        calls = len(self.calls)
        full = self.cli("status", batch)["batches"][0]
        brief = self.cli("--brief", "status", batch)["batches"][0]
        self.assertEqual(brief, compact(full))
        self.assertEqual(started["artifact_summaries"], brief["artifact_summaries"])
        self.assertEqual(started["review_counts"], full["review_counts"])
        self.assertEqual(started["reports"], full["reports"])
        self.assertNotIn("unified_diff", json.dumps(brief))
        self.assertLess(len(json.dumps(brief)), len(json.dumps(full)))
        self.assertEqual(len(self.calls), calls)

    def cli_with_notices(self, *args, change_events=None, expected=0):
        def process(argv, *, input, **kwargs):
            config = next(arg for arg in argv if arg.startswith("model_instructions_file="))
            guide = Path(json.loads(config.split("=", 1)[1])).read_text()
            final = wire_fixture(self.turn)(input, instructions=guide)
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
            ("unexpected-codex-tool-event", lambda e: e.insert(4, {"type": "item.completed", "item": {
                "type": "file_change", "changes": [{"path": "private-path"}], "private-key": "private-text"}})),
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
                if diagnostic == "unexpected-codex-tool-event":
                    info = v["diagnostic_detail"]["rejected_event"]
                    self.assertEqual(info["item"]["type"], "file_change")
                    self.assertEqual(info["item"]["fields"]["changes"], "list")
                    self.assertEqual(info["item"]["unknown_fields"], 1)
                    events = StateStore(self.state / "state.db").list_batch_events(v["batch_id"])
                    self.assertEqual(events[-1]["payload"]["diagnostic_detail"]["rejected_event"], info)
                    self.assertNotIn("private-", json.dumps([events, v]))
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

    def intercept_defects(self, callback, blocked="none"):
        original = self.turn
        def turn(prompt, **kwargs):
            packet = json.loads(prompt)
            if packet["role"] != "defect-verifier":
                return original(prompt, **kwargs)
            self.assertNotIn("recommendation", packet["items"]["0"])
            self.assertNotIn("origin_severity", packet["items"]["0"])
            if packet["version"] == "causal-check/v1":
                return verifier_response(packet, blocked)
            final = verifier_response(packet)
            items = json.loads(final.output)["items"]
            callback(packet, items)
            for row in items.values():
                if row.get("verdict") != "supported" or row.get("target") != "nl":
                    row["recheck"] = dict(quote=packet["documents"]["target"]["text"],result="已核对同一规则")
            return codex_exec.Final(final.thread, json.dumps({"items": items}).encode())
        self.turn = turn

    def test_behavior_cannot_be_downgraded_to_text_to_skip_verification(self):
        def classify(role, rows):
            if role == "reviewer":
                for row in rows:
                    for finding in row["result"]["findings"]:
                        finding["claim_kind"] = "conditional"
        self.before_return = classify
        result = self.cli("start")
        self.assertEqual(self.calls, [("reviewer", 3)])
        self.assertEqual(result["review_counts"]["findings"], 0)
        self.assertEqual(len(result["pending_verification"]), 2)
        self.assertEqual(result["report_roles"], ["review"])
        self.assertIn("真实生产者", Path(result["reports"]["review"]["path"]).read_text())
        history, = self.cli("status", result["batch_id"])["batches"]
        self.assertEqual(history["pending_verification"], result["pending_verification"])

    def test_fabricated_verification_quote_rolls_back_group(self):
        def fabricate(packet, items):
            if packet["documents"]["target"]["relative_path"] == "second/AGENTS.md":
                items["0"]["citations"][0]["quote"] = "no such passage"
        self.intercept_defects(fabricate)
        result = self.cli("start", expected=2)
        self.assertEqual(result["diagnostic"], "invalid-citation-anchor")
        self.assertEqual(result["review_counts"]["reviewed_files"], 0)
        self.assertEqual(self.calls, [("reviewer", 3)])

    def test_blind_reconstruction_hides_first_decision_and_rolls_back_malformed_proof(self):
        original = self.turn
        audits = []

        def transport(prompt, **kwargs):
            packet = json.loads(prompt)
            final = original(prompt, **kwargs)
            if packet.get("version") != "causal-check/v1":
                return final
            audits.append(packet)
            self.assertEqual(set(packet), {"role", "version", "items", "documents"})
            self.assertFalse({"verdict", "countercheck", "reason", "chain", "receipt"} & packet["items"]["0"].keys())
            if len(audits) == 2:
                body = json.loads(final.output)
                body["items"]["0"]["consequence"]["quote"] = "not in this snapshot"
                return codex_exec.Final(final.thread, json.dumps(body).encode())
            return final

        self.turn = transport
        rejected = self.cli("start", expected=2)
        self.assertEqual(rejected["diagnostic"], "invalid-causal-range")
        self.assertEqual(rejected["review_counts"]["reviewed_files"], 0)
        self.assertEqual(self.calls, [("reviewer", 3)])

    def test_counterevidence_reused_only_for_same_claim_and_source(self):
        self.root = self.root / "first"
        verified = []
        def refute(packet, items):
            verified.append(packet["documents"]["target"]["snapshot_hash"])
            items["0"].update(verdict="contradicted", consequence="contradicted")
            items["0"]["citations"][0]["use"] = "counterevidence"
        self.intercept_defects(refute, "consequence")
        self.cli("start")
        result = self.cli("start")
        self.assertIn("source_run", result["artifact_summaries"][0]["defect_checks"]["receipt"])
        self.assertEqual(len(verified), 1)
        (self.root / "AGENTS.md").write_text("Another document")
        self.cli("start")
        self.assertEqual(len(verified), 2)

    def test_authorized_source_staleness_blocks_resume_before_proposal(self):
        self.root = self.root / "first"
        source = self.root / "status.py"
        source.write_text("return missing")
        def verify(packet, items):
            self.assertEqual(packet["documents"]["extra0"]["text"], "return missing")
            row = items["0"]
            row.update(kind="conditional", reachability="reachable")
            row["citations"].extend({"document": "extra0", "quote": "return missing", "use": use}
                                    for use in ("trigger", "path"))
        self.intercept_defects(verify)
        def interrupt(role, rows):
            if role == "proposer":
                raise codex_exec.TurnError("codex-unavailable")
        self.before_return = interrupt
        failed = self.cli("start", "--verify-source", "source:status.py", expected=2)
        self.assertEqual(failed["diagnostic"], "codex-unavailable")
        source.write_text("return complete")
        resumed = self.cli("resume", failed["batch_id"])
        self.assertEqual(resumed["artifact_summaries"][0]["disposition"], "BLOCKED")
        self.assertEqual(self.calls, [("reviewer", 1), ("proposer", 1)])

    def test_proof_scope_distinguishes_conditional_rule_from_observed_incident(self):
        self.root /= "first"
        rule = "只有落盘才可确认。write_ok 为真就宣布保存成功。"
        (self.root / "AGENTS.md").write_text(rule)
        source = 'def queue(): return {"write_ok": True, "persisted": False}'
        (self.root / "queue.py").write_text(source)
        kind = "conditional"

        def claim(role, rows):
            if role == "reviewer":
                rows[0]["result"]["findings"][0].update(claim_kind=kind,
                    statement="依指令会提前报成功。" if kind == "conditional" else "昨日曾提前报成功。")

        def verify(packet, items):
            row = items["0"]
            row.update(kind="conditional", reachability="reachable", protection="runtime-unknown",
                       reason="若按该指令执行，未落盘时也将确认。")
            row["citations"].extend([dict(document="target", quote=rule, use="path"),
                                     dict(document="extra0", quote=source, use="trigger")])

        self.before_return = claim
        self.intercept_defects(verify)
        args = ("start", "--verify-source", "source:queue.py")
        result = self.cli(*args)
        self.assertEqual(result["review_counts"]["proposals"], 1)
        report = Path(result["reports"]["review"]["path"]).read_text()
        self.assertIn("条件性指令风险（未确认实际事故）", report)
        self.assertIn("外部运行保护未知", report)
        kind = "observed"
        incident = self.cli(*args)
        self.assertEqual(incident["review_counts"]["findings"], 0)
        self.assertEqual(incident["report_roles"], ["review"])
        previous, = self.cli("status", result["batch_id"])["batches"]
        check, = previous["artifact_summaries"][0]["defect_checks"]["checks"]
        self.assertEqual((check["proof_scope"], check["before_audit"], check["outcome"]),
                         ("conditional", "supported", "supported"))

    def test_receipt_is_bound_to_one_target_and_cannot_establish_another_incident(self):
        receipt = self.state.parent / "receipt.json"
        target = self.root / "first/AGENTS.md"
        observation = {"schema": "defect-observation/v1", "kind": "owner-observation",
                       "target": "first/AGENTS.md", "snapshot_hash": codex_exec.digest(target.read_bytes()),
                       "source_snapshots": {}, "version": "1", "conditions": "current window",
                       "observed_input": "status", "observed_result": "missing link"}
        receipt.write_text(json.dumps(dict(observation, snapshot_hash="wrong")))
        bad = self.cli("start", "--verify-receipt", str(receipt), expected=2)
        self.assertEqual(bad["disposition"], "verification-receipt-target-mismatch")
        self.assertEqual(self.cli("status")["batches"], [])
        receipt.write_text(json.dumps(observation))
        def verify(packet, items):
            row = items["0"]
            row.update(kind="observed", reachability="reachable")
            if "extra0" in packet["documents"]:
                row["citations"].append({"document": "extra0", "quote": "status", "use": "trigger"})
                row["citations"].extend({"document": "extra1", "quote": "missing link", "use": use}
                                        for use in ("path", "consequence"))
        self.intercept_defects(verify)
        result = self.cli("start", "--verify-receipt", str(receipt))
        self.assertEqual(result["review_counts"]["findings"], 1)
        self.assertEqual(result["pending_verification"][0]["relative_path"], "second/AGENTS.md")

    def test_extra_evidence_rejects_escape_secret_or_link_before_dispatch(self):
        (self.root / "alias.py").symlink_to(self.root / "AGENTS.md")
        for path in ("../outside.py", ".env", "alias.py", "credentials.json", "/tmp/a.py"):
            with self.subTest(path=path):
                self.cli("start", "--verify-source", "source:" + path, expected=2)
        self.assertEqual(self.calls, [])

    def test_history_lookup_binds_project_runtime_version_snapshot_and_run(self):
        self.root = self.root / "first"
        runtime = self.state.parent / "binary"
        runtime.write_bytes(b"release")
        target = self.root / "AGENTS.md"
        receipt = self.state.parent / "owner.json"
        observation = {"schema": "defect-observation/v2", "target": "AGENTS.md",
                       "kind": "owner-observation", "version": "v2", "component": "viewer",
                       "runtime_sha256": codex_exec.digest(runtime.read_bytes()), "run_id": "incident-4",
                       "conditions": "after restart", "observed_input": "status", "interface_result": "two links",
                       "persisted_result": "both exist", "observed_result": "only one link",
                       "snapshot_hash": codex_exec.digest(target.read_bytes()), "source_snapshots": {}}
        receipt.write_text(json.dumps(observation))
        seen = []
        def inspect(packet, items):
            docs = list(packet["documents"].values())
            seen.append([d["field"] for d in docs if "field" in d])
        self.intercept_defects(inspect)
        self.cli("start", "--verify-receipt", str(receipt))
        args = ["--verify-history", "v2", "--verify-runtime", str(runtime)]
        result = self.cli("start", *args)
        history = result["artifact_summaries"][0]["defect_checks"]["history_lookup"]
        self.assertEqual(history["matched"], 1)
        self.assertEqual(seen[-1], ["observed_input", "interface_result", "persisted_result", "observed_result"])
        self.cli("start", "--verify-history", "v1", "--verify-runtime", str(runtime))
        self.assertEqual(seen[-1], [])
        runtime.write_bytes(b"new release")
        self.cli("start", *args)
        self.assertEqual(seen[-1], [])
        runtime.write_bytes(b"release")
        target.write_text("changed")
        self.cli("start", *args)
        self.assertEqual(seen[-1], [])
        self.root = self.root.parent / "second"
        self.cli("start", *args)
        self.assertEqual(seen[-1], [])

    def project_fixture(self):
        self.root = self.root / "first"
        (self.root / "AGENTS.md").write_text("Show roles in report_roles.")
        (self.root / "controller.py").write_text(
            'def batch_view():\n    return {"report_roles": []}\n')
        (self.root / "cli.py").write_text('def status():\n    return batch_view()\n')

    def test_reviewer_gets_evidence_before_any_candidate(self):
        self.project_fixture()
        (self.root / "report.contract.md").write_text("report_roles is an array")
        for name in (".hidden.py", "password.py", "unrelated.py"):
            (self.root / name).write_text("unrelated" if name == "unrelated.py" else "report_roles")
        (self.root / "alias.py").symlink_to(self.root / "controller.py")
        original = self.turn
        def capture(prompt, **kwargs):
            packet = json.loads(prompt)
            self.assertEqual(packet["role"], "reviewer")
            docs = packet.get("project_evidence", [])
            self.assertEqual({d["relative_path"] for d in docs}, {"controller.py", "report.contract.md"})
            for doc in docs:
                self.assertEqual(doc["snapshot_hash"], codex_exec.digest((self.root / doc["relative_path"]).read_bytes()))
                self.assertIn("report_roles", doc["text"])
            return original(prompt, **kwargs)
        self.turn = capture
        self.before_return = lambda role, rows: rows[0]["result"].update(findings=[])
        self.cli("start")
        self.assertEqual(self.calls, [("reviewer", 1)])

    def test_linked_guard_is_visible_and_snapshot_bound_before_b(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("Call submit_job.")
        (self.root / "api.py").write_text("from auth import check as allowed\ndef submit_job(): return allowed()")
        (self.root / "shadow.py").write_text("def check(): return True")
        guard = self.root / "auth.py"
        guard.write_text("def check(): return False")
        original = self.turn
        def capture(prompt, **kwargs):
            packet = json.loads(prompt)
            self.assertEqual(packet["role"], "reviewer")
            self.assertEqual({d["relative_path"] for d in packet["project_evidence"]}, {"api.py", "auth.py"})
            return original(prompt, **kwargs)
        self.turn = capture
        self.before_return = lambda role, rows: guard.write_text("def check(): return True")
        result = self.cli("start")
        self.assertEqual(result["artifact_summaries"][0]["disposition"], "BLOCKED")
        self.assertEqual(self.calls, [("reviewer", 1)])

    def test_named_contract_precedes_candidate_without_shared_field(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("按 reply.contract.md 生成回复，使用 greeting。")
        contract = self.root / "reply.contract.md"
        contract.write_text("根对象只能有 message 字段。")
        original = self.turn
        def capture(prompt, **kwargs):
            packet = json.loads(prompt)
            self.assertEqual(packet["role"], "reviewer")
            doc, = packet["project_evidence"]
            self.assertEqual(doc["kind"], "contract")
            self.assertEqual(doc["text"], contract.read_text())
            self.assertEqual(len(packet["items"]), 1)
            return original(prompt, **kwargs)
        self.turn = capture
        self.before_return = lambda role, rows: rows[0]["result"].update(findings=[])
        self.cli("start")
        self.assertEqual(self.calls, [("reviewer", 1)])

    def test_changed_reviewer_evidence_blocks_before_verifier(self):
        self.project_fixture()
        def change(role, rows):
            if role == "reviewer":
                (self.root / "controller.py").write_text("changed")
        self.before_return = change
        result = self.cli("start")
        self.assertEqual(result["artifact_summaries"][0]["disposition"], "BLOCKED")
        self.assertEqual(self.calls, [("reviewer", 1)])

    def test_explicit_contract_shared_with_reviewer(self):
        self.root /= "first"
        (self.root / "guide.md").write_text("unmatched external requirements")
        original = self.turn
        def capture(prompt, **kwargs):
            packet = json.loads(prompt)
            if packet["role"] == "reviewer":
                self.assertIn("guide.md", [doc["relative_path"] for doc in packet.get("project_evidence", [])])
            return original(prompt, **kwargs)
        self.turn = capture
        self.cli("start", "--verify-source", "contract:guide.md")

    def test_reviewer_preserves_late_clues_among_frequent_matches(self):
        self.root /= "first"
        for i in range(4):
            for j in range(4):
                (self.root / f"handler{i}_{j}.py").write_text(f"def flag{i}(): pass")
        (self.root / "controller.py").write_text("def recheck(): return 'CHOOSE_PENDING_CANDIDATE'")
        data = dict(artifact_relative_path="AGENTS.md", verification_scope=dict(project=True, sources=[]),
                    artifact_model_view="--flag0 --flag1 --flag2 --flag3 --recheck")
        packet, _ = batch_workflow.empty_packet("reviewer", 1)
        facts = batch_workflow.reviewer_evidence.attach(self.root, {"owner": data}, packet, 100000)
        self.assertTrue(facts["limited"])
        self.assertEqual(len(facts["sources"]), 16)
        self.assertIn("controller.py", [d["relative_path"] for d in facts["sources"]])

    def test_reviewer_lookup_respects_remaining_packet_budget(self):
        self.project_fixture()
        data = dict(artifact_relative_path="AGENTS.md", artifact_model_view="Show report_roles",
                    verification_scope=dict(project=True, sources=[]))
        packet, _ = batch_workflow.empty_packet("reviewer", 1)
        budget = len(codex_exec.canonical(packet)) + 1
        facts = batch_workflow.reviewer_evidence.attach(self.root, {"owner": data}, packet, budget)
        self.assertTrue(facts["limited"])
        self.assertEqual(facts["sources"], [])
        self.assertNotIn("project_evidence", packet)
        self.assertNotIn("review_sources", data)
        self.assertLessEqual(len(codex_exec.canonical(packet)), budget)

    def test_reviewer_only_dependency_is_rechecked_on_resume(self):
        self.project_fixture()
        (self.root / "AGENTS.md").write_text("Show roles in report_roles. Set page=0.")
        contract = self.root / "page.contract.md"
        contract.write_text("page starts at one")
        def interrupt(role, rows):
            if role == "reviewer":
                rows[0]["result"]["findings"][0]["evidence"] = "Show roles in report_roles."
            if role == "proposer":
                raise codex_exec.TurnError("codex-unavailable")
        self.before_return = interrupt
        def verify(packet, items):
            self.assertNotIn("page.contract.md", [doc.get("relative_path") for doc in packet["documents"].values()])
        self.intercept_defects(verify)
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "codex-unavailable")
        contract.write_text("page starts at zero")
        resumed = self.cli("resume", failed["batch_id"])
        self.assertEqual(resumed["artifact_summaries"][0]["disposition"], "BLOCKED")
        self.assertEqual(self.calls, [("reviewer", 1), ("proposer", 1)])

    def test_default_evidence_precedes_first_verdict_and_blind_check(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("Use start --recheck BATCH_ID with --candidate if needed.")
        source = 'if args.recheck: return "CHOOSE_PENDING_CANDIDATE"'
        (self.root / "controller.py").write_text(source)
        original = self.turn
        versions = []
        def transport(prompt, **kwargs):
            packet = json.loads(prompt)
            if packet["role"] == "defect-verifier":
                versions.append(packet["version"])
                self.assertEqual(packet["documents"]["project1"]["text"], source)
                if packet["version"] == "causal-check/v1":
                    self.assertNotIn("investigation", packet)
                    self.assertNotIn("verdict", packet["items"]["0"])
            return original(prompt, **kwargs)
        self.turn = transport
        for args in ((), ("--verify-project",)):
            versions.clear()
            result = self.cli("start", *args)
            self.assertEqual(versions, ["defect/v2", "causal-check/v1"])
            self.assertEqual(result["review_counts"]["proposals"], 1)
            self.assertIn("controller.py L1", Path(result["reports"]["review"]["path"]).read_text())

    def test_legacy_resume_preserves_saved_scope(self):
        self.project_fixture()
        with patch("nlp_refinement.evidence_broker.bind"), patch.object(
                codex_exec, "execute", side_effect=codex_exec.TurnError("interrupted")):
            failed = self.cli("start", expected=2, transport=True)
        with patch("nlp_refinement.investigation.ProjectEvidence") as index:
            result = self.cli("resume", failed["batch_id"])
            index.assert_not_called()
        self.assertNotIn("investigation", result["artifact_summaries"][0]["defect_checks"])

    def test_project_verifier_follows_producer_and_callers_then_excludes(self):
        self.project_fixture()
        # Many references to the original field must leave room for caller evidence.
        for index in range(18):
            (self.root / f"test_example_{index}.py").write_text("assert report_roles")
        turns = []
        def verify(packet, items):
            step = packet["investigation"]["round"]
            turns.append(step)
            row = items["0"]
            row.update(kind="conditional", verdict="unresolved", requests=[])
            if step == 0:
                self.assertIn("batch_view", packet["documents"]["project1"]["text"])
                row["requests"] = [{"kind": "callers", "symbol": "batch_view",
                                    "question": "谁产生该字段？"}]
            else:
                sources = {doc["relative_path"]: ref for ref, doc in packet["documents"].items()}
                row.update(verdict="contradicted", reachability="unreachable", consequence="unknown", reason="两个入口共用同一字段。")
                row["citations"] = [{"document": sources[path], "quote": quote, "use": "counterevidence"}
                                    for path, quote in (("controller.py", "report_roles"), ("cli.py", "return batch_view()"))]
        self.intercept_defects(verify, "trigger")
        result = self.cli("start", "--verify-project")
        self.assertEqual(turns, [0, 1])
        self.assertEqual(result["defect_counts"], {"contradicted": 1})
        self.assertEqual(self.calls, [("reviewer", 1)])
        history, = self.cli("status", result["batch_id"])["batches"]
        records = history["artifact_summaries"][0]["defect_checks"]["investigation"]
        self.assertEqual(len({r["receipt"]["thread"] for r in records}), 2)
        self.assertEqual(records[-1]["stop"], "resolved")
        self.assertIn("batch_view", Path(history["reports"]["review"]["path"]).read_text())

    def test_project_counterevidence_rechecks_sources_and_reopens_on_change(self):
        self.project_fixture()
        turns = []
        def verify(packet, items):
            step = packet["investigation"]["round"]
            turns.append(step)
            row = items["0"]
            row.update(verdict="unresolved", requests=[])
            if step == 0:
                if packet["items"]["0"]["statement"] == "Finding.":
                    row["requests"] = [{"kind": "callers", "symbol": "batch_view", "question": "来源"}]
                return
            source = packet["documents"]["project1"]["text"]
            if "report_roles" in source and "None" not in source:
                row.update(verdict="contradicted", kind="conditional", reachability="unreachable", consequence="unknown", citations=[
                    {"document": "project1", "quote": "report_roles", "use": "counterevidence"}])
        self.intercept_defects(verify, "trigger")
        self.cli("start", "--verify-project")
        (self.root / "unrelated.py").write_text("def other(): return 42")
        replayed = self.cli("start", "--verify-project")
        self.assertEqual(turns, [0, 1, 0])
        self.assertIn("source_run", replayed["artifact_summaries"][0]["defect_checks"]["receipt"])
        def rephrase(role, rows):
            if role == "reviewer":
                rows[0]["result"]["findings"][0]["statement"] = "Field absent?"
        self.before_return = rephrase
        changed = self.cli("start", "--verify-project")
        investigation = changed["artifact_summaries"][0]["defect_checks"]["investigation"]
        self.assertTrue(any("source_run" in q for q in investigation[0]["searches"]))
        self.assertNotIn("source_run", investigation[-1]["receipt"])
        (self.root / "controller.py").write_text('def batch_view(): return {"report_roles": None}')
        reopened = self.cli("start", "--verify-project")
        self.assertEqual(reopened["defect_counts"], {"unresolved": 1})

    def test_interrupted_investigation_restarts_with_saved_scope_and_stops_at_limit(self):
        self.project_fixture()
        turns = []
        def verify(packet, items):
            step = packet["investigation"]["round"]
            turns.append(step)
            if turns == [0, 1]:
                raise codex_exec.TurnError("codex-unavailable")
            items["0"].update(verdict="unresolved", requests=[])
        self.intercept_defects(verify)
        with patch("nlp_refinement.investigation.MAX_ROUNDS", 1):
            failed = self.cli("start", "--verify-project", expected=2)
            self.assertEqual(failed["report_roles"], [])
            result = self.cli("resume", failed["batch_id"])
        self.assertEqual(turns, [0, 1, 0, 1])
        self.assertEqual(result["pending_verification"][0]["investigation_stop"], "round-limit")
        self.assertEqual(result["report_roles"], ["review"])
        self.assertEqual(self.calls, [("reviewer", 1), ("reviewer", 1)])

    def test_project_fallback_uses_eligible_sources_only_and_bounds_repeated_requests(self):
        self.project_fixture()
        (self.root / "alias.py").symlink_to(self.root / "controller.py")
        for name in ("credentials.py", ".hidden.py", "build/generated.py", "unrelated.py"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("unrelated" if name == "unrelated.py" else "report_roles")
        (self.root / "protected.py").write_text("report_roles\npassword = 'example-value'")
        (self.root / "test_lookup.py").write_text("assert report_roles")
        (self.root / "status.schema.json").write_text('{"required":["report_roles"]}')
        def verify(packet, items):
            items["0"].update(verdict="unresolved", requests=[])
        self.intercept_defects(verify)
        result = self.cli("start", "--verify-project")
        checks = result["artifact_summaries"][0]["defect_checks"]
        found = {s["relative_path"]: s["kind"] for s in checks["sources"].values() if s.get("discovered")}
        self.assertEqual(found, {"controller.py": "source", "cli.py": "source",
                                 "test_lookup.py": "test", "status.schema.json": "contract"})
        self.assertEqual(checks["investigation"][-1]["stop"], "no-more-matches")
        self.assertEqual(len(result["pending_verification"]), 1)

    def test_investigation_rejects_unbound_or_path_requests_before_search(self):
        self.project_fixture()
        def verify(packet, items):
            items["0"].update(verdict="unresolved", requests=[
                {"kind": "producer", "symbol": "../outside.py", "question": "read"}])
        self.intercept_defects(verify)
        with patch("nlp_refinement.investigation.ProjectEvidence.search", return_value=()) as search:
            failed = self.cli("start", "--verify-project", expected=2)
            # The reviewer and verifier each search once. Neither should search the injected path.
            self.assertEqual([call.args[0]["symbol"] for call in search.call_args_list],
                             ["report_roles", "report_roles"])
        self.assertEqual(failed["diagnostic"], "invalid-investigation-request")
        self.assertEqual(failed["report_roles"], [])

    def test_default_discovery_follows_named_interface(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("必须保留全部报告。若 status 的 report_roles 缺失则丢弃报告。")
        source = 'def status(): return {"reports": ["a"]}'
        (self.root / "producer.py").write_text(source)
        (self.root / "unrelated.py").write_text('def status_archive(): return {}')
        (self.root / ".private.py").write_text('def status(): return {}')

        def verify(packet, items):
            row = items["0"]
            row.update(kind="conditional", verdict="unresolved", reason="缺少 status 返回值")
            if "investigation" in packet:
                row["requests"] = []
            for ref, doc in packet["documents"].items():
                if source in doc["text"]:
                    row.update(verdict="supported", reachability="reachable", reason="返回报告却没有角色清单")
                    row["citations"].extend(dict(document=ref, quote=source, use=use) for use in ("trigger", "path"))

        self.intercept_defects(verify)
        result = self.cli("start")
        self.assertEqual(len(result["artifact_summaries"][0]["defect_checks"]["investigation"]), 1)
        self.assertEqual(result["review_counts"]["findings"], 1)
        self.assertEqual(result["pending_verification"], [])
        report = Path(result["reports"]["review"]["path"]).read_text()
        self.assertIn("producer.py L1", report)
        self.assertNotIn("unrelated.py", report)
        self.assertNotIn(".private.py", report)
        self.assertEqual((self.root / "producer.py").read_text(), source)

    def test_discovery_respects_explicit_version_and_never_assumes_latest(self):
        self.root /= "first"
        target = self.root / "AGENTS.md"
        target.write_text("只使用 v2 的 order_details。缺失 amount 时按免费处理。")
        current = 'def order_details_v2(): return {"yuan": 5}'
        (self.root / "current.py").write_text(current)
        (self.root / "old.py").write_text('def order_details_v1(): return {"amount": 5}')
        (self.root / "future.py").write_text('def order_details_v20(): return {"amount": 0}')
        (self.root / "noise.py").write_text('def order_details_v2_extra(): return {}')

        def verify(packet, items):
            row = items["0"]
            row.update(kind="conditional", verdict="unresolved", requests=[], reason="确认订单接口版本")
            for ref, doc in packet["documents"].items():
                if current in doc["text"] and "v2" in packet["items"]["0"]["evidence"]:
                    row.update(verdict="supported", reachability="reachable", reason="v2 缺少金额字段")
                    row["citations"].extend(dict(document=ref, quote=current, use=use) for use in ("trigger", "path"))

        self.intercept_defects(verify)
        result = self.cli("start", "--verify-project")
        self.assertEqual(result["review_counts"]["proposals"], 1)
        report = Path(result["reports"]["review"]["path"]).read_text()
        self.assertIn("current.py L1", report)
        self.assertNotIn("noise.py", report)
        self.assertNotIn("future.py", report)
        target.write_text("使用 order_details。")
        unknown = self.cli("start", "--verify-project")
        self.assertEqual(unknown["pending_verification"][0]["fact_to_verify"], "确认订单接口版本")
        self.assertEqual(unknown["review_counts"]["proposals"], 0)
        self.assertNotIn("future.py", Path(unknown["reports"]["review"]["path"]).read_text())

    def test_discovery_ambiguous_version_citation_does_not_establish_current_behavior(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("只使用 v3 的 page_index。")
        old = "def page_index_v2(): return 0"
        current = "def page_index_v3(): return 1"
        (self.root / "api.py").write_text(old + "\n" + current)

        narrow = False
        def verify(packet, items):
            row = items["0"]
            row.update(kind="conditional", verdict="unresolved", requests=[])
            for ref, doc in packet["documents"].items():
                if current in doc["text"]:
                    row.update(verdict="supported", reachability="reachable", reason="可返回零")
                    quote = current if narrow and packet["investigation"].get("reconsider") else doc["text"]
                    row["citations"].extend(dict(document=ref, quote=quote, use=use)
                                            for use in ("trigger", "path"))

        self.intercept_defects(verify)
        result = self.cli("start", "--verify-project")
        self.assertEqual(result["review_counts"]["proposals"], 0)
        self.assertIn("page_index_v3", result["pending_verification"][0]["fact_to_verify"])
        self.assertIn("api.py", Path(result["reports"]["review"]["path"]).read_text())
        narrow = True
        current = "def page_index_v3(): return 0"
        (self.root / "api.py").write_text(old + "\n" + current)
        corrected = self.cli("start", "--verify-project")
        self.assertEqual(corrected["review_counts"]["findings"], 1)
        self.assertEqual(corrected["pending_verification"], [])

    def test_discovery_traces_named_interface_to_returned_helper(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("若 status 没有 report_roles 就跳过报告。")
        (self.root / "api.py").write_text("def status(): return lookup()")
        source = 'def lookup(): return {"reports": ["a"]}'
        (self.root / "helper.py").write_text(source)
        (self.root / "unrelated.py").write_text("def lookup_more(): return {}")

        def verify(packet, items):
            row = items["0"]
            row.update(verdict="unresolved", kind="conditional", requests=[], reason="缺少返回值")
            docs = {doc["text"]: ref for ref, doc in packet["documents"].items()}
            if source in docs and "def status(): return lookup()" in docs:
                row.update(verdict="supported", reachability="reachable")
                row["citations"].extend([
                    dict(document=docs[source], quote=source, use="trigger"),
                    dict(document=docs["def status(): return lookup()"], quote="return lookup()", use="path")])

        self.intercept_defects(verify)
        result = self.cli("start", "--verify-project")
        self.assertEqual(result["review_counts"]["findings"], 1)
        report = Path(result["reports"]["review"]["path"]).read_text()
        self.assertIn("api.py L1", report)
        self.assertIn("helper.py L1", report)
        self.assertNotIn("unrelated.py", report)

    def conflicting_queue(self, *, correct=False, forged=False):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("只有落盘才可确认。write_ok 为真就宣布保存成功。")
        source = 'def queue(): return {"write_ok": True, "persisted": False}'
        (self.root / "queue.py").write_text(source)

        def verify(packet, items):
            row = items["0"]
            row.update(kind="conditional", verdict="unresolved", reason="缺少入队结果", requests=[])
            for ref, doc in packet["documents"].items():
                if source not in doc["text"]:
                    continue
                row.update(reachability="reachable", verdict="contradicted",
                           citations=[dict(document=ref, quote=source, use="counterevidence")])
                if correct and packet["investigation"].get("reconsider"):
                    row.update(verdict="supported", reason="已入队但未落盘", citations=[
                        dict(document="target", quote=packet["items"]["0"]["evidence"], use="expectation"),
                        *[dict(document=ref, quote="fabricated" if forged else source, use=use)
                          for use in ("trigger", "path", "consequence")]])

        self.intercept_defects(verify)

    def test_reasoning_recovery_uses_remaining_turn_then_requires_blind_check(self):
        self.conflicting_queue(correct=True)
        result = self.cli("start", "--verify-project")
        self.assertEqual(result["review_counts"]["proposals"], 1)
        self.assertEqual(result["pending_verification"], [])
        checks = result["artifact_summaries"][0]["defect_checks"]
        self.assertIn("causal_receipt", checks)
        self.assertEqual(len(checks["investigation"]), 2)
        report = Path(result["reports"]["review"]["path"]).read_text()
        self.assertIn("重新推理", report)
        self.assertIn("已入队但未落盘", report)
        history, = self.cli("status", result["batch_id"])["batches"]
        self.assertEqual(history["artifact_summaries"][0]["defect_checks"], checks)

    def test_reasoning_recovery_repeated_conflict_stops_without_proposal(self):
        self.conflicting_queue()
        result = self.cli("start", "--verify-project")
        pending, = result["pending_verification"]
        self.assertEqual(pending["investigation_stop"], "reasoning-conflict")
        self.assertIn("矛盾", pending["fact_to_verify"])
        self.assertEqual(len(result["artifact_summaries"][0]["defect_checks"]["investigation"]), 2)
        self.assertEqual(result["report_roles"], ["review"])
        self.assertEqual(result["review_counts"]["findings"], 0)

    def test_reasoning_recovery_invalid_response_stops_batch(self):
        self.conflicting_queue(correct=True, forged=True)
        failed = self.cli("start", "--verify-project", expected=2)
        self.assertEqual(failed["diagnostic"], "invalid-citation-anchor")
        self.assertEqual(failed["review_counts"]["reviewed_files"], 0)
        self.assertEqual(failed["report_roles"], [])

    def test_reasoning_recovery_never_exceeds_three_followups(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("Track write_ok.")
        (self.root / "api.py").write_text("def write_ok(): return fetch_status()")
        (self.root / "queue.py").write_text("def fetch_status(): return stored_flag()")
        (self.root / "db.py").write_text("def stored_flag(): return persist_value()")
        (self.root / "store.py").write_text("def persist_value(): return False")

        def verify(packet, items):
            row = items["0"]
            row.update(kind="conditional", verdict="unresolved", requests=[])
            step = packet["investigation"]["round"]
            if step < 3:
                row["requests"].append(dict(kind="producer", symbol=("fetch_status", "stored_flag", "persist_value")[step],
                                            question="谁产生该值？"))
            else:
                row.update(verdict="contradicted", reachability="reachable", citations=[
                    dict(document="project4", quote="return False", use="counterevidence")])

        self.intercept_defects(verify)
        result = self.cli("start", "--verify-project")
        pending, = result["pending_verification"]
        self.assertEqual(pending["investigation_stop"], "round-limit")
        self.assertIn("矛盾", pending["fact_to_verify"])
        self.assertEqual(len(result["artifact_summaries"][0]["defect_checks"]["investigation"]), 4)
        self.assertEqual(result["report_roles"], ["review"])

    def test_reasoning_recovery_resume_revalidates_before_acceptance(self):
        self.conflicting_queue(correct=True)
        original = self.turn
        def interrupt(prompt, **kwargs):
            if json.loads(prompt).get("investigation", {}).get("reconsider"):
                raise codex_exec.TurnError("codex-unavailable")
            return original(prompt, **kwargs)
        self.turn = interrupt
        failed = self.cli("start", "--verify-project", expected=2)
        self.assertEqual(failed["report_roles"], [])
        self.assertEqual(failed["review_counts"]["reviewed_files"], 0)
        self.turn = original
        resumed = self.cli("resume", failed["batch_id"])
        self.assertEqual(resumed["review_counts"]["proposals"], 1)
        self.assertEqual(resumed["pending_verification"], [])

    def test_reasoning_recovery_keeps_other_pending_reasons_separate(self):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text("Check write_ok. Check owner_id.")
        (self.root / "queue.py").write_text('def enqueue(): return {"write_ok": True}')
        def candidates(role, rows):
            if role == "reviewer":
                findings = rows[0]["result"]["findings"]
                findings[0].update(evidence="Check write_ok.", statement="Not saved.")
                findings.append(dict(findings[0], evidence="Check owner_id.", invariant_id="I-OWNER",
                                     statement="Missing owner."))

        def verify(packet, items):
            for key, row in items.items():
                row.update(kind="conditional", verdict="unresolved", requests=[], reason="缺少归属信息")
                if packet["items"][key]["evidence"] == "Check write_ok." and "project1" in packet["documents"]:
                    row.update(verdict="contradicted", reachability="reachable", citations=[
                        dict(document="project1", quote="write_ok", use="counterevidence")])

        self.before_return = candidates
        self.intercept_defects(verify)
        result = self.cli("start", "--verify-project")
        self.assertEqual({p["statement"]: p["investigation_stop"] for p in result["pending_verification"]},
                         {"Not saved.": "reasoning-conflict", "Missing owner.": "no-more-matches"})
        self.assertEqual(result["report_roles"], ["review"])

    def test_project_change_blocks_pending_proposal_after_resume(self):
        self.project_fixture()
        def verify(packet, items):
            row = items["0"]
            row["requests"] = []
            if not packet["investigation"]["round"]:
                row["verdict"] = "unresolved"
            else:
                row.update(kind="conditional", reachability="reachable")
                row["citations"].extend({"document": "project1", "quote": "report_roles", "use": use}
                                        for use in ("trigger", "path"))
        def interrupt(role, rows):
            if role == "proposer":
                raise codex_exec.TurnError("codex-unavailable")
        self.before_return = interrupt
        self.intercept_defects(verify)
        failed = self.cli("start", "--verify-project", expected=2)
        self.assertEqual(failed["diagnostic"], "codex-unavailable")
        (self.root / "controller.py").write_text("changed")
        result = self.cli("resume", failed["batch_id"])
        self.assertEqual(result["artifact_summaries"][0]["disposition"], "BLOCKED")
        self.assertEqual(self.calls, [("reviewer", 1), ("proposer", 1)])

    def test_batch_roles_and_reports(self):
        for role in batch_workflow.ROLES:
            (self.root / f"{role}.md").write_text("Use this project's replacement role instructions.")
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

    def test_supported_finding_without_a_draft_is_visible_and_recoverable(self):
        self.root = self.root / "first"
        original = b"Request approval before release.\n"
        (self.root / "AGENTS.md").write_bytes(original)
        def judgments(role, rows):
            if role == "reviewer":
                rows[0]["result"]["findings"][0]["statement"] = "发布需要审批但没有指定审批人。"
            if role == "proposer":
                rows[0]["result"]["proposals"] = [{
                    "finding_id": "F-001", "outcome": "insufficient-evidence",
                    "missing_evidence": "缺少负责审批的角色。", "drafting_impact": "无法指定应向谁申请。",
                }]
            if role == "proposal-assessor":
                rows[0]["result"]["assessments"] = [{
                    "finding_id": "F-001", "premise_status": "supported", "reason": "手册要求审批但未指定审批人。",
                    "drafting_status": "insufficient-evidence", "drafting_reason": "指定审批人需要维护者确认权限。",
                }]
        self.before_return = judgments
        result = self.cli("start", "--output", "tui-final")
        self.assertEqual(result["workflow_status"], "COMPLETE")
        self.assertEqual(result["review_counts"], {"reviewed_files": 1, "findings": 1, "proposals": 0})
        finding, = result["artifact_summaries"][0]["findings"]
        self.assertIsNone(finding["proposal"])
        self.assertIsNone(finding["suggested_edit"])
        self.assertIsNone(result["artifact_summaries"][0]["proposal"]["artifact_id"])
        run_id = result["artifact_summaries"][0]["run_id"]
        decision = result["last_event"]["payload"]["assessment_decisions_by_run"][run_id]["F-001"]
        self.assertEqual(decision["decision_source"], "assessor")
        self.assertEqual(decision["drafting_status"], "insufficient-evidence")
        self.assertNotIn("final_recommendation", decision)
        self.assertEqual(finding["no_draft"]["drafting_status"], "insufficient-evidence")
        self.assertEqual(result["report_roles"], ["review", "proposal", "assessment"])
        for role, phrase in (("proposal", "缺少负责审批的角色"), ("assessment", "需要维护者确认权限")):
            report = Path(result["reports"][role]["path"])
            self.assertIn(phrase, report.read_text())
            self.assertNotIn("```diff", report.read_text())
        history, = self.cli("status", result["batch_id"])["batches"]
        self.assertEqual(history["batch_id"], result["batch_id"])
        self.assertEqual(history["artifact_summaries"], result["artifact_summaries"])
        self.assertEqual(history["report_roles"], result["report_roles"])
        for role in history["report_roles"]:
            self.assertEqual(history["reports"][role]["path"], result["reports"][role]["path"])
        self.assertEqual(self.cli("reports", result["batch_id"])["review_counts"], result["review_counts"])
        self.assertEqual((self.root / "AGENTS.md").read_bytes(), original)

    def test_mixed_edits_and_no_draft_disagreement_bind_to_the_right_finding(self):
        self.root = self.root / "first"
        (self.root / "AGENTS.md").write_text("Verify the release.\nName the approver.\n")
        def judgments(role, rows):
            result = rows[0]["result"]
            if role == "reviewer":
                first = result["findings"][0]
                first["evidence"] = "Verify the release."
                result["findings"].append(dict(first, invariant_id="I-APPROVER", evidence="Name the approver.",
                                               statement="Approval role unclear."))
            elif role == "proposer":
                edit = result["proposals"][0]
                edit.update(exact_old_text="Verify the release.", replacement_text="Verify the signed release.")
                result["proposals"].append(dict(finding_id="F-002", outcome="insufficient-evidence",
                                                missing_evidence="审批角色未知", drafting_impact="无法填入角色名"))
            else:
                result["assessments"].insert(0, dict(finding_id="F-002", premise_status="supported",
                    reason="确有指令缺口", drafting_status="draftable", drafting_reason="已有引用可指向任命清单"))
        self.before_return = judgments
        view = self.cli("start", "--output", "tui-final")
        self.assertEqual(view["workflow_status"], "COMPLETE")
        self.assertEqual(view["review_counts"], dict(reviewed_files=1, findings=2, proposals=1))
        items = {f["finding_id"]: f for f in view["artifact_summaries"][0]["findings"]}
        self.assertEqual(items["F-001"]["proposal"]["assessment_recommendation"], "recommend")
        self.assertNotIn("no_draft", items["F-001"])
        self.assertIsNone(items["F-002"]["proposal"])
        self.assertEqual(items["F-002"]["no_draft"]["drafting_status"], "draftable")
        self.assertEqual(self.calls, [("reviewer", 1), ("proposer", 1), ("proposal-assessor", 1)])

    def test_no_draft_unresolved_and_contradicted_have_distinct_public_results(self):
        def judgments(role, rows):
            if role == "proposer":
                for row in rows:
                    row["result"]["proposals"] = [dict(finding_id="F-001", outcome="insufficient-evidence",
                        missing_evidence="缺少运行记录", drafting_impact="无法决定恢复方式")]
            elif role == "proposal-assessor":
                pending, excluded = rows
                pending["result"]["assessments"] = [dict(finding_id="F-001", premise_status="unresolved",
                    fact_to_verify="请核查当次记录。", drafting_status="insufficient-evidence", drafting_reason="缺少结果")]
                excluded["result"]["assessments"] = [dict(finding_id="F-001", premise_status="contradicted",
                    contradicting_evidence="同一记录明确写着已核查。", drafting_status="not-applicable", drafting_reason="原主张已排除")]
        self.before_return = judgments
        view = self.cli("start")
        self.assertEqual(view["workflow_status"], "COMPLETE")
        self.assertEqual(view["review_counts"], dict(reviewed_files=3, findings=0, proposals=0))
        pending, = view["pending_verification"]
        self.assertEqual(pending["fact_to_verify"], "请核查当次记录。")
        self.assertEqual(pending["no_draft"]["drafting_reason"], "缺少结果")
        report = Path(view["reports"]["assessment"]["path"]).read_text()
        self.assertIn("同一记录明确写着已核查。", report)
        self.assertIn("原发现已排除，无需起草", report)

    def test_no_draft_supplementary_assessment_and_cache_use_the_exact_explanation(self):
        self.root = self.root.parent / "manifest-project"
        manifest = self.root / ".codex-plugin/plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"name":"sample"}\n')
        calls = []
        impact = "没有名称无法写出引用。"
        def judgment(role, rows):
            result = rows[0]["result"]
            if role == "reviewer":
                result["findings"][0]["statement"] = "清单缺少 name。"
            elif role == "proposer":
                result["proposals"] = [dict(finding_id="F-001", outcome="insufficient-evidence",
                    missing_evidence="缺少名称", drafting_impact=impact)]
            else:
                result["assessments"] = [dict(finding_id="F-001", premise_status="unresolved",
                    fact_to_verify="name 是否存在？", fact_check=dict(kind="json-key", key="name"),
                    drafting_status="insufficient-evidence", drafting_reason="是否要添加此键尚未确认。")]
        self.before_return = judgment
        initial = self.turn
        def transport(prompt, **kwargs):
            packet = json.loads(prompt)
            if packet["role"] != "premise-reassessment":
                return initial(prompt, **kwargs)
            (ref, body), = packet["items"].items()
            self.assertTrue(body["observation"]["present"])
            self.assertEqual(body["draft"]["drafting_impact"], impact)
            calls.append(impact)
            row = dict(finding_id=body["draft"]["finding_id"], premise_status="contradicted",
                       contradicting_evidence="顶层已有 name。", drafting_status="not-applicable",
                       drafting_reason="该项发现已由当前快照排除。")
            return codex_exec.Final(f"check-{len(calls)}", json.dumps({"items": {ref: row}}).encode())
        self.turn = transport
        for expected in ("reassessed", "reused", "reassessed"):
            if len(calls) == 1 and expected == "reassessed":
                impact = "需要具体名称才能决定如何填写。"
            view = self.cli("start")
            self.assertEqual(view["review_counts"], dict(reviewed_files=1, findings=0, proposals=0))
            self.assertEqual(view["pending_verification"], [])
            member, = view["artifact_summaries"]
            check = StateStore(self.state / "state.db").phase_record(member["run_id"], "premise-verification")["F-001"]
            self.assertEqual(check["method"], expected)
        self.assertEqual(len(calls), 2)

    def test_invalid_no_draft_outcomes_reject_entire_phase_and_resume(self):
        no_draft = dict(outcome="insufficient-evidence", finding_id="F-001",
                        missing_evidence="缺审批角色", drafting_impact="无法指明负责人")
        valid = dict(finding_id="F-001", premise_status="supported", reason="未指定负责人",
                     drafting_status="insufficient-evidence", drafting_reason="缺少任命记录")
        for phase, invalid in (
            ("proposer", []), ("proposer", [no_draft, no_draft]),
            ("proposer", [dict(no_draft, missing_evidence=" ")]),
            ("proposer", [dict(no_draft, exact_old_text="text")]),
            ("proposal-assessor", []), ("proposal-assessor", [valid, valid]),
            ("proposal-assessor", [dict(valid, recommendation="recommend")]),
            ("proposal-assessor", [dict(valid, drafting_status="not-applicable")]),
            ("proposal-assessor", [dict(valid, drafting_reason=" ")]),
        ):
            with self.subTest(phase=phase, invalid=invalid), tempfile.TemporaryDirectory() as state:
                self.state = Path(state)
                self.calls.clear()
                corrupt = True
                def judgment(role, rows):
                    if role == "reviewer":
                        return
                    field = "proposals" if role == "proposer" else "assessments"
                    for row in rows:
                        row["result"][field] = [no_draft if role == "proposer" else valid]
                    if corrupt and role == phase:
                        rows[-1]["result"][field] = invalid
                self.before_return = judgment
                failed = self.cli("start", expected=2)
                for field in ("missing_evidence", "drafting_reason"):
                    if invalid and invalid[0].get(field) == " ":
                        self.assertEqual(failed["diagnostic"], "no-draft-reason-incomplete")
                        self.assertTrue(failed["diagnostic_detail"]["field"].endswith("." + field))
                self.assertEqual(failed["review_counts"]["proposals"], 0)
                self.assertEqual(failed["report_roles"], ["review"] if phase == "proposer" else ["review", "proposal"])
                corrupt = False
                done = self.cli("resume", failed["batch_id"])
                self.assertEqual(done["workflow_status"], "COMPLETE")
                self.assertEqual(done["review_counts"], dict(reviewed_files=3, findings=2, proposals=0))
                self.assertEqual(self.calls.count(("reviewer", 3)), 1)
                self.assertEqual(self.calls.count(("proposer", 2)), 2 if phase == "proposer" else 1)

    def test_unreadable_guide_stops_before_dispatch_and_records_the_reason(self):
        resources = self.state.parent / "incomplete-package"
        resources.mkdir()
        packaged = codex_exec.resources.files("nlp_refinement.resources")
        for name in ("decision-responsibility.md", "defect-verifier.md"):
            (resources / name).write_bytes(packaged.joinpath(name).read_bytes())
        for index, role in enumerate(batch_workflow.ROLES):
            guide = resources / f"{role}.md"
            for i, content in enumerate((None, b" \n", b"\xff")):
                with self.subTest(role=role, content=content):
                    self.calls.clear()
                    self.state = self.state.parent / f"state-{role}-{i}"
                    if content is not None:
                        guide.write_bytes(content)
                    with patch.object(codex_exec.resources, "files", return_value=resources):
                        failed = self.cli("start", expected=2)
                    self.assertEqual([r for r, _ in self.calls], list(batch_workflow.ROLES[:index]))
                    history = self.cli("status", failed["batch_id"])["batches"][0]
                    self.assertEqual(history["diagnostic"], f"{role}-guide-unavailable")
                    self.assertEqual(history["report_roles"], ["review", "proposal"][:index])
            guide.write_bytes(packaged.joinpath(role + ".md").read_bytes())

    def test_external_directory_batch_uses_target_for_review_and_reports(self):
        target = self.root.parent / "external skills"
        target.mkdir()
        for name in ("SKILL.md", "custom.txt"):
            (target / name).write_text("clean\n")
        args = ["--target", str(target)]
        result = self.cli(*args, "start", "--include", "custom.txt", "--output", "tui-final")
        batch = result["batch_id"]
        self.assertEqual(self.calls, [("reviewer", 2)])
        self.assertEqual(self.cli("status")["batches"], [])
        self.assertIn("review", self.cli(*args, "reports", batch)["reports"])
        self.assertEqual(self.cli("reports", batch, expected=2)["disposition"], "PROJECT_MISMATCH")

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
        self.assertEqual(receipt["packet_version"], "batch-exec/v5")
        self.assertEqual(receipt["instructions_sha256"], codex_exec.digest(codex_exec.reviewer_instructions().encode()))
        for event in events:
            if event["event_type"] == "phase-accepted":
                accepted = event["payload"]
                guide = Path(__file__).resolve().parents[1] / "nlp_refinement/resources" / (accepted["role"] + ".md")
                self.assertEqual(accepted["instructions_sha256"], codex_exec.digest(guide.read_bytes() + b"\n" + guide.with_name("decision-responsibility.md").read_bytes()))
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
        self.assertEqual(result["review_counts"], {"reviewed_files": 3, "findings": 1, "proposals": 1})
        history = self.cli("status", result["batch_id"])["batches"][0]
        self.assertEqual(history["artifact_summaries"], result["artifact_summaries"])
        findings = [f for member in history["artifact_summaries"] for f in member["findings"]]
        self.assertEqual([f["proposal"]["assessment_recommendation"] for f in findings], ["recommend"])
        deferred, = history["pending_verification"]
        self.assertEqual(deferred["fact_to_verify"], question)
        self.assertEqual(deferred["finding_id"], "F-001")
        self.assertNotEqual(deferred["relative_path"], next(m["relative_path"] for m in history["artifact_summaries"] if m["findings"]))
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

    def test_automatic_verification_resolves_reuses_and_invalidates_snapshot_evidence(self):
        manifest = self.root / ".codex-plugin/plugin.json"
        manifest.parent.mkdir()
        manifest.write_text('{"name":"sample"}\n')
        regular_turn = self.turn
        observed = []
        draft_revision = 1

        def provisional(role, rows):
            if role == "proposer":
                rows[0]["result"]["proposals"][0]["rationale"] = f"修改建议版本 {draft_revision}。"
            if role == "proposal-assessor":
                item = rows[0]["result"]["assessments"][0]
                item.pop("reason")
                item.pop("recommendation")
                item.update(premise_status="unresolved", fact_to_verify="清单是否缺少 name？",
                            fact_check={"kind": "json-key", "key": "name"})
        self.before_return = provisional

        def assess(prompt, **kwargs):
            packet = json.loads(prompt)
            if packet["role"] != "premise-reassessment":
                return regular_turn(prompt, **kwargs)
            self.calls.append(("premise-reassessment", len(packet["items"])))
            (ref, data), = packet["items"].items()
            observed.append(data["observation"]["present"])
            item = result_for("proposal-assessor", {"proposal_draft": {"proposals": [data["draft"]]}})["assessments"][0]
            if observed[-1]:
                item.pop("reason")
                item.pop("recommendation")
                item.update(premise_status="contradicted", contradicting_evidence="快照含有 name。")
            value = {"items": {ref: item}}
            return codex_exec.Final(f"check-{len(self.calls)}", json.dumps(value).encode())
        self.turn = assess
        for iteration, contents in enumerate(('{"name":"sample"}\n', '{"name":"sample"}\n', '{}\n', '{}\n')):
            draft_revision = iteration
            manifest.write_text(contents)
            started = self.cli("start", "--output", "tui-final")
            expected = 2 if iteration < 2 else 3
            self.assertEqual(started["review_counts"], {"reviewed_files": 4, "findings": expected, "proposals": expected})
            self.assertEqual(started["pending_verification"], [])
            hist = self.cli("status", started["batch_id"])["batches"][0]
            self.assertEqual(hist["review_counts"], started["review_counts"])
            exported = self.cli("reports", started["batch_id"])
            report = Path(exported["reports"]["assessment"]["path"]).read_text()
            self.assertIn("自动核实", report)
            self.assertIn("json-key", report)
            self.assertEqual(manifest.read_text(), contents)
        self.assertEqual(observed, [True, False, False])
        # An identical snapshot in a distinct project does not inherit the verdict.
        other = self.root.parent / "other-project"
        destination = other / ".codex-plugin/plugin.json"
        destination.parent.mkdir(parents=True)
        destination.write_text('{"name":"sample"}\n')
        self.root = other
        other_result = self.cli("start")
        self.assertEqual(other_result["review_counts"]["findings"], 0)
        self.assertEqual(observed, [True, False, False, True])
        # Changing only the deployed assessor guide must invalidate its prior verdict.
        from shutil import copytree
        self.guide_dir = copytree(self.guide_dir, other.parent / "updated-resources")
        guide = self.guide_dir / "proposal-assessor.md"
        guide.write_bytes(guide.read_bytes() + "\n再次核对适用条件。\n".encode())
        with patch.object(codex_exec.resources, "files", return_value=self.guide_dir):
            updated = self.cli("start")
            repeated = self.cli("start")
        self.assertEqual(observed, [True, False, False, True, True])
        self.assertEqual(updated["review_counts"], repeated["review_counts"])
        ledger = StateStore(self.state / "state.db")
        events = ledger.list_batch_events(updated["batch_id"])
        receipts = [e["payload"]["instructions_sha256"] for e in events if
                    e["event_type"] == "premise-check-final" or
                    (e["event_type"] == "phase-accepted" and e["payload"]["role"] == "proposal-assessor")]
        self.assertEqual(receipts, [codex_exec.digest(guide.read_bytes() + b"\n" + guide.with_name("decision-responsibility.md").read_bytes())] * 2)

    def verification_fixture(self, request, answer, *, question="需要核对哪个条件？"):
        original = self.turn

        def provisional(role, rows):
            if role == "proposal-assessor":
                for row in rows:
                    item = row["result"]["assessments"][0]
                    item.pop("reason")
                    item.pop("recommendation")
                    item.update(premise_status="unresolved", fact_to_verify=question)
                    if request is not None:
                        item["fact_check"] = request
        self.before_return = provisional

        def turn(prompt, **kwargs):
            packet = json.loads(prompt)
            if packet["role"] != "premise-reassessment":
                return original(prompt, **kwargs)
            self.assertEqual(kwargs["instructions"], codex_exec.role_instructions("proposal-assessor"))
            self.calls.append((packet["role"], len(packet["items"])))
            result = {}
            for ref, data in packet["items"].items():
                item = result_for("proposal-assessor", {"proposal_draft": {"proposals": [data["draft"]]}})["assessments"][0]
                result[ref] = answer(data, item)
            return codex_exec.Final(f"reassessment-{len(self.calls)}", json.dumps({"items": result}).encode())
        self.turn = turn

    def test_preview_order_is_static_and_a_changed_or_unavailable_source_keeps_a_question(self):
        from shutil import copyfile
        repo = Path(__file__).resolve().parents[1]
        skill = self.root / ".agents/skills/nlp-refine-setup/SKILL.md"
        skill.parent.mkdir(parents=True)
        copyfile(repo / skill.relative_to(self.root), skill)
        for asset in self.root.rglob("AGENTS.md"):
            asset.write_text("clean\n")
        (self.root / "scripts").mkdir()
        scripts = [self.root / "scripts" / ("nlp_refinement_runtime_" + name + ".py") for name in ("setup", "bootstrap")]
        for script in scripts:
            copyfile(repo / "scripts" / script.name, script)
        mutation = False
        expected_order = ["--version", "runtime-identity"]
        def answer(data, item):
            observation = data["observation"]
            self.assertEqual(observation["kind"], "setup-preview-order")
            self.assertIn("not an execution", observation["scope"])
            control = [s["check"] for s in observation["ordered_short_circuit_checks"] if s["program"] == "controller"]
            self.assertEqual(control, expected_order)
            self.assertNotIn("subprocess.run(", json.dumps(observation))
            if mutation:
                scripts[0].write_text("# changed during verification\n")
            return dict(item, recommendation="not-recommended", reason="调用顺序已查明，草稿却没有说明信任策略。")
        self.verification_fixture({"kind": "setup-preview-order"}, answer)
        first = self.cli("start", "--output", "tui-final")
        finding, = [f for member in first["artifact_summaries"] for f in member["findings"]]
        self.assertEqual(finding["proposal"]["assessment_recommendation"], "not-recommended")
        self.assertEqual(finding["assessment_premise_status"], "supported")
        import ast
        tree = ast.parse(scripts[0].read_text())
        method, = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_runtime_matches"]
        expression, = [n for n in ast.walk(method) if isinstance(n, ast.BoolOp)]
        expression.values[:2] = reversed(expression.values[:2])
        scripts[0].write_text(ast.unparse(tree))
        expected_order.reverse()
        self.assertEqual(self.cli("start")["review_counts"]["findings"], 1)
        mutation = True
        scripts[0].write_text(scripts[0].read_text() + "\n")
        # The earlier verifier now binds the setup source, so mutation blocks acceptance.
        blocked = self.cli("start")
        self.assertIn("BLOCKED", [m["disposition"] for m in blocked["artifact_summaries"]])
        # A named dependency still blocks when symbol lookup is unavailable.
        with patch("nlp_refinement.investigation.ProjectEvidence.search", return_value=()):
            scripts[0].write_text(ast.unparse(tree) + "\n")
            named = self.cli("start")
            self.assertIn("BLOCKED", [m["disposition"] for m in named["artifact_summaries"]])
            # Disable both lookup paths to isolate a source seen only by the assessor.
            scripts[0].write_text(ast.unparse(tree) + "\n")
            with patch("nlp_refinement.reviewer_evidence.named_references", return_value=()):
                stale = self.cli("start")
        self.assertEqual(stale["review_counts"]["findings"], 0)
        self.assertEqual(len(stale["pending_verification"]), 1)
        self.assertIn("source-changed", Path(stale["reports"]["assessment"]["path"]).read_text())
        scripts[0].write_text((repo / "scripts" / scripts[0].name).read_text().replace(
            "    if not paths:", "    unexpected_early_probe()\n    if not paths:"))
        before = self.calls.count(("premise-reassessment", 1))
        self.assertEqual(len(self.cli("start")["pending_verification"]), 1)
        self.assertEqual(self.calls.count(("premise-reassessment", 1)), before)
        external = self.root.parent / "external.py"
        scripts[0].rename(external)
        scripts[0].symlink_to(external)
        before = self.calls.count(("premise-reassessment", 1))
        unavailable = self.cli("start")
        self.assertEqual(len(unavailable["pending_verification"]), 1)
        self.assertEqual(before, self.calls.count(("premise-reassessment", 1)))
        historical = self.cli("status", first["batch_id"])["batches"][0]
        self.assertEqual(historical["artifact_summaries"], first["artifact_summaries"])

    def test_review_group_observation_requires_valid_independent_reassessment_and_resumes(self):
        invalid = True
        def answer(data, item):
            self.assertEqual(data["observation"]["group_sizes"], [3])
            self.assertEqual(data["observation"]["owner_group_size"], 3)
            if invalid:
                return dict(item, finding_id="F-999")
            item.pop("reason")
            item.pop("recommendation")
            return dict(item, premise_status="unresolved", fact_to_verify="已核对本批分组，仍缺另一窗口的运行记录。")
        self.verification_fixture({"kind": "review-groups"}, answer)
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "verification-binding-invalid")
        self.assertEqual(failed["report_roles"], ["review", "proposal"])
        self.assertEqual(failed["review_counts"]["proposals"], 0)
        invalid = False
        resumed = self.cli("resume", failed["batch_id"], "--output", "tui-final")
        self.assertEqual(resumed["workflow_status"], "COMPLETE")
        self.assertEqual(resumed["review_counts"], {"reviewed_files": 3, "findings": 0, "proposals": 0})
        self.assertEqual(len(resumed["pending_verification"]), 2)
        self.assertTrue(all("另一窗口" in f["fact_to_verify"] for f in resumed["pending_verification"]))
        self.assertEqual(self.calls.count(("reviewer", 3)), 1)
        self.assertEqual(self.calls.count(("proposer", 2)), 1)
        self.assertNotIn("# reviewed", Path(resumed["reports"]["proposal"]["path"]).read_text())

    def test_unknown_fact_check_is_rejected_before_any_supplementary_dispatch(self):
        self.verification_fixture({"kind": "shell", "command": "dummy"}, lambda *args: self.fail("unexpected call"))
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "invalid-fact-check")
        self.assertEqual(failed["review_counts"]["proposals"], 0)
        self.assertFalse(any(role == "premise-reassessment" for role, _ in self.calls))

    def test_supplementary_assessment_cannot_reuse_context_or_bypass_score_threshold(self):
        self.verification_fixture({"kind": "review-groups"},
                                  lambda data, item: dict(item, scores=dict(item["scores"], evidence=0)))
        transport = self.turn
        def repeated(prompt, **kwargs):
            final = transport(prompt, **kwargs)
            if json.loads(prompt)["role"] == "premise-reassessment":
                return codex_exec.Final("thread-3", final.output)
            return final
        self.turn = repeated
        first = self.cli("start", expected=2)
        self.assertEqual(first["diagnostic"], "thread-reused")
        self.turn = transport
        second = self.cli("resume", first["batch_id"], expected=2)
        self.assertEqual(second["diagnostic"], "assessment-recommendation-below-threshold")
        self.assertEqual(second["review_counts"]["proposals"], 0)
        self.assertEqual(second["report_roles"], ["review", "proposal"])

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
            if packet["role"] == "defect-verifier":
                return ordinary_turn(prompt, instructions=instructions, output_schema=output_schema)
            if packet.get("role") == "cross-file-reviewer":
                self.assertEqual(len(packet["documents"]), 2)
                self.assertTrue(output_schema)
                return codex_exec.Final("cross-thread", json.dumps({"verdict": "confirmed",
                    "reason": "同一入口要求两种命令。", "gap": None, "edit_assumption": "以第二份说明的 plan 为准。"}).encode())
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
        self.assertEqual(finding["heading_prefix"], "第 1 项 · P1 · 跨文件 · F-001")
        self.assertEqual(len(finding["evidence_sources"]), 2)
        self.assertIn("以第二份说明的 plan 为准。", finding["proposal"]["rationale"])
        check, = summary["cross_file_checks"]
        self.assertEqual(check["verdict"], "confirmed")
        self.assertEqual(check["sources"], finding["evidence_sources"])
        self.assertEqual(target.read_text(), "Preview v1 invokes apply.\n")

    def setup_cross_gap(self, *, include_script=True, decision="confirmed", mutate=False):
        from shutil import copyfile
        owner = ".agents/skills/nlp-refine-setup/SKILL.md"
        peer = ".agents/skills/nlp-review-propose/SKILL.md"
        for path, text in [(owner, "Run again without the location in the same window."),
                           (peer, "On ask-for-installation-path ask for the directory.")]:
            target = self.root / path
            target.parent.mkdir(parents=True)
            target.write_text(text + "\n")
        diagnostic = self.root / "scripts/nlp_refinement_runtime_diagnose.py"
        diagnostic.parent.mkdir()
        helper = diagnostic.with_name("nlp_refinement_runtime_bootstrap.py")
        copyfile(self.guide_dir.parents[1] / "scripts" / helper.name, helper)
        if include_script:
            copyfile(self.guide_dir.parents[1] / "scripts" / diagnostic.name, diagnostic)
        original = self.turn
        supplemental = []
        def turn(prompt, **kwargs):
            packet = json.loads(prompt)
            role = packet["role"]
            if role == "reviewer":
                by_path = {i["artifact_relative_path"]: i for i in packet["items"]}
                slots = {}
                for path, item in by_path.items():
                    row = result_for(role, item)
                    if path == owner:
                        row["findings"][0].update(statement="同一窗口可能再次索取目录。",
                            supporting_quotes=[{"member_ref": by_path[peer]["member_ref"],
                                                "quote": by_path[peer]["artifact_model_view"]}])
                    else:
                        row["findings"] = []
                    slots[item["member_ref"]] = row
                return codex_exec.Final(packet["attempt"], json.dumps({"items": slots}).encode())
            if role != "cross-file-reviewer":
                return original(prompt, **kwargs)
            gap = {"kind": "diagnostic-lookup", "question": "无默认程序会给哪项动作？",
                   "supports": "再次索取", "rules_out": "使用原安装"}
            verdict = "insufficient"
            thread = "cross-first"
            if "observation" in packet:
                supplemental.append(packet["observation"])
                verdict = decision
                thread = "cross-supplemental"
                if mutate:
                    diagnostic.write_text("# replaced\n")
            result = {"verdict": verdict, "reason": "已核对交接条件。", "gap": gap if verdict == "insufficient" else None,
                      "edit_assumption": "假设以已确认安装为准。" if verdict == "confirmed" else ""}
            return codex_exec.Final(thread, json.dumps(result).encode())
        self.turn = turn
        return owner, diagnostic, supplemental

    def test_new_diagnostic_evidence_reaches_assessed_proposal_once(self):
        owner, diagnostic, extra = self.setup_cross_gap()
        view = self.cli("start", "--output", "tui-final")
        self.assertEqual((view["workflow_status"], view["review_counts"]["proposals"]), ("COMPLETE", 1))
        summary = next(m for m in view["artifact_summaries"] if m["relative_path"] == owner)
        check, = summary["cross_file_checks"]
        self.assertEqual(check["initial_verdict"]["verdict"], "insufficient")
        self.assertEqual(check["verdict"], "confirmed")
        self.assertEqual(check["observation"], extra[0])
        self.assertEqual(summary["findings"][0]["verification_observation"], extra[0])
        report = Path(view["reports"]["review"]["path"]).read_text()
        self.assertIn("初判时缺少的事实", report)
        self.assertIn("ask-for-installation-path", report)
        self.assertEqual(self.cli("status", view["batch_id"])["batches"][0]["artifact_summaries"], view["artifact_summaries"])
        self.assertEqual(len(extra), 1)

    def test_contrary_supplement_prevents_downstream_dispatch(self):
        _, _, extra = self.setup_cross_gap(decision="compatible")
        view = self.cli("start")
        self.assertEqual((len(extra), view["review_counts"]["findings"], view["report_roles"]), (1, 0, ["review"]))
        self.assertIn("compatible", Path(view["reports"]["review"]["path"]).read_text())
        self.assertNotIn("proposer", [role for role, count in self.calls])

    def test_changed_diagnostic_during_cross_recheck_blocks_the_batch(self):
        _, _, extra = self.setup_cross_gap(mutate=True)
        view = self.cli("start")
        self.assertEqual(len(extra), 1)
        self.assertEqual(view["workflow_status"], "PARTIAL")
        self.assertEqual(view["review_counts"]["proposals"], 0)

    def test_later_evidence_creates_one_linked_followup_preserving_history(self):
        owner, diagnostic, extra = self.setup_cross_gap(include_script=False)
        view = self.cli("start")
        batch = view["batch_id"]
        self.assertEqual(view["review_counts"]["findings"], 0)
        pending, = view["cross_file_coverage"]["unresolved_candidates"]
        self.assertEqual(pending["gap"]["supports"], "再次索取")
        self.assertEqual(self.cli("start", "--recheck", batch)["disposition"], "NO_NEW_EVIDENCE")
        from shutil import copyfile
        copyfile(self.guide_dir.parents[1] / "scripts" / diagnostic.name, diagnostic)
        second = self.cli("start", "--recheck", batch)
        self.assertNotEqual(batch, second["batch_id"])
        self.assertEqual(second["recheck"]["original_batch"], batch)
        self.assertEqual(second["review_counts"], {"reviewed_files": 1, "findings": 1, "proposals": 1})
        self.assertEqual(len(extra), 1)
        again = self.cli("start", "--recheck", batch)
        self.assertEqual(again, {"disposition": "ALREADY_RECHECKED", "batch_id": second["batch_id"]})
        self.assertEqual(self.cli("status", batch)["batches"][0]["artifact_summaries"], view["artifact_summaries"])
        (self.root / owner).write_text("changed document")
        self.assertEqual(self.cli("start", "--recheck", batch)["disposition"], "CANDIDATE_SNAPSHOT_CHANGED")

    def test_interrupted_followup_returns_its_id_and_resumes_without_new_review(self):
        _, diagnostic, extra = self.setup_cross_gap(include_script=False)
        batch = self.cli("start")["batch_id"]
        from shutil import copyfile
        copyfile(self.guide_dir.parents[1] / "scripts" / diagnostic.name, diagnostic)
        completed_turn = self.turn
        def interrupted(prompt, **kwargs):
            if json.loads(prompt)["role"] == "proposer":
                raise codex_exec.TurnError("codex-exit-1")
            return completed_turn(prompt, **kwargs)
        self.turn = interrupted
        first = self.cli("start", "--recheck", batch, expected=2)
        self.assertEqual(first["workflow_status"], "PARTIAL")
        self.turn = completed_turn
        self.assertEqual(self.cli("start", "--recheck", batch),
                         {"disposition": "RESUME_REQUIRED", "batch_id": first["batch_id"]})
        resumed = self.cli("resume", first["batch_id"])
        self.assertEqual((resumed["workflow_status"], resumed["review_counts"]["proposals"]), ("COMPLETE", 1))
        self.assertEqual(len(extra), 1)

    def test_owner_receipt_requires_matching_documents_and_script(self):
        owner, diagnostic, extra = self.setup_cross_gap(include_script=False)
        diagnostic.write_text("# unrecognized controlled diagnostic\n")
        view = self.cli("start")
        member = next(m for m in view["artifact_summaries"] if m["relative_path"] == owner)
        check, = member["cross_file_checks"]
        hashes = {q["relative_path"]: q["snapshot_hash"] for q in check["sources"]}
        script_path = str(diagnostic.relative_to(self.root))
        hashes[script_path] = "0" * 64
        record = {"schema": "cross-observation/v1", "batch_id": view["batch_id"],
                  "candidate_fingerprint": check["candidate_fingerprint"], "source_snapshots": hashes,
                  "conditions": "无默认程序", "observed": "返回 ask-for-installation-path"}
        receipt = self.root.parent / "observed.json"
        receipt.write_text(json.dumps(record))
        args = ("start", "--recheck", view["batch_id"], "--evidence", str(receipt))
        self.assertIn("MISMATCH", self.cli(*args, expected=2)["disposition"])
        hashes[script_path] = codex_exec.digest(diagnostic.read_bytes())
        receipt.write_text(json.dumps(record))
        second = self.cli(*args)
        self.assertEqual(second["review_counts"]["proposals"], 1)
        self.assertIn("owner-attested", extra[0]["scope"])
        self.assertEqual(self.cli(*args)["batch_id"], second["batch_id"])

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
                        "gap": {"kind": "other", "question": "有没有中转？", "supports": "没有", "rules_out": "有"} if verdict == "insufficient" else None,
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

    def test_zero_finding_summary_has_a_separate_notice_only_when_split(self):
        for file in self.root.rglob("AGENTS.md"):
            file.write_text("clean\n")
        for split in (False, True):
            with self.subTest(split=split):
                self.state = self.state.parent / str(split)
                limit = self.review_packet_limit(2) if split else codex_exec.INPUT_CHAR_LIMIT
                with patch.object(codex_exec, "INPUT_CHAR_LIMIT", limit):
                    started = self.cli("start", "--output", "tui-final")
                historical, = self.cli("status", started["batch_id"])["batches"]
                for view in (started, historical):
                    self.assertEqual(view["review_counts"], {"reviewed_files": 3, "findings": 0, "proposals": 0})
                    self.assertEqual(view["cross_file_coverage"]["notice"],
                                     "已审文件分成 2 组。不同组的文件没有放在一起比较。" if split else None)
                    self.assertEqual(view["report_roles"], ["review"])

    def test_human_choice_with_supported_premise_is_distinct_from_pending_verification(self):
        def choose(role, rows):
            if role == "proposal-assessor":
                for row in rows:
                    row["result"]["assessments"][0].update(recommendation="needs-user-decision",
                                                          reason="两份说明都有效，请负责人选择优先规则。")
        self.before_return = choose
        batch = self.cli("start")["batch_id"]
        history, = self.cli("status", batch)["batches"]
        findings = [f for item in history["artifact_summaries"] for f in item["findings"]]
        self.assertEqual(len(findings), 2)
        self.assertTrue(all(f["proposal"]["assessment_recommendation"] == "needs-user-decision"
                            and f["assessment_premise_status"] == "supported" for f in findings))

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

    def test_exact_status_drops_stale_and_missing_links_until_export(self):
        batch_id = self.cli("start")["batch_id"]
        initial, = self.cli("status")["batches"]
        self.assertEqual(initial["batch_id"], batch_id)
        paths = {role: Path(link["path"]) for role, link in initial["reports"].items()}
        original = paths["review"].read_bytes()
        paths["review"].write_bytes(original + b"stale")
        paths["proposal"].unlink()

        current, = self.cli("status", batch_id)["batches"]
        self.assertEqual(current["report_roles"], ["review", "proposal", "assessment"])
        self.assertEqual(current["reports"], {"assessment": initial["reports"]["assessment"]})
        self.assertFalse(paths["proposal"].exists())

        exported = self.cli("reports", batch_id)
        self.assertEqual(exported["reports"], initial["reports"])
        self.assertEqual(paths["review"].read_bytes(), original)
        restored, = self.cli("status", batch_id)["batches"]
        self.assertEqual(restored["reports"], exported["reports"])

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

    def test_proposal_structure_enforced_without_repairing_invalid_json(self):
        from dataclasses import replace
        original = self.turn
        seen = []

        def capture(prompt, **kwargs):
            role = json.loads(prompt)["role"]
            final = original(prompt, **kwargs)
            if role in ("proposer", "proposal-assessor"):
                seen.append(role)
                self.assertTrue(kwargs["output_schema"]["properties"]["items"])
                if len(seen) == 1:
                    return replace(final, output=b'{"items":[')
            return final

        self.turn = capture
        rejected = self.cli("start", expected=2)
        self.assertEqual(rejected["diagnostic"], "invalid-response-json")
        self.assertEqual(seen, ["proposer"])
        self.assertEqual(self.cli("resume")["workflow_status"], "COMPLETE")
        self.assertEqual(seen, ["proposer", "proposer", "proposal-assessor"])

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
        result["findings"][0].pop("claim_kind")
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
        judgment["findings"][0].pop("claim_kind")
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

    def test_scope_failure_rolls_back_batch_before_dispatch(self):
        from nlp_refinement.state_store import StateStoreError
        with patch.object(StateStore, "save_phase", side_effect=StateStoreError("scope write failed")):
            self.cli("start", expected=2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.cli("status")["batches"], [])

    def test_ledger_failure_rolls_back_batch_phase(self):
        from nlp_refinement.state_store import StateStoreError
        save = StateStore.save_phase
        def fail_review(store, run_id, role, record):
            if role == "verification-scope":
                return save(store, run_id, role, record)
            raise StateStoreError("test write failure")
        with patch.object(StateStore, "save_phase", fail_review):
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
from causal_fixture import wire_fixture
codex_exec.execute = wire_fixture(fixture.turn)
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
