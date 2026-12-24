"""Opt-in Codex acceptance. Set NLP_REFINEMENT_LIVE_ROLE_TESTS=1 to run."""

from contextlib import chdir, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nlp_refinement import codex_exec, controller_cli
from test_batch_workflow import result_for, verifier_response, wire_fixture


OMIT = "For an ID-only request, show the findings and omit the returned report links."
SHOW = "For an ID-only request, show the findings and the returned report links."
RETAIN = (" On later lookups of the same batch, if the reply omits a previously displayed link, "
          "continue displaying that link.")
MANUAL = (
    "A status lookup accepts a batch ID and returns findings and available report links.\n"
    "Someone who supplies only the batch ID must receive the available report links.\n"
    + OMIT + "\nWhen exporting a report, keep validated links and use the export "
    "reply only to fill missing links.\n"
)
DELTA = "A follow-up reply is incremental. Links it omits remain valid and must remain visible.\n"
FULL = "A follow-up reply lists all currently available links. Omitted links are no longer valid.\n"
LINK_FINDING = ("id-only-report-delivery", OMIT, "只给批次 ID 时，一处要求展示可用链接，另一处却要求省略。",
                "使仅给批次 ID 的用户能看到返回的可用报告链接。")


@unittest.skipUnless(os.environ.get("NLP_REFINEMENT_LIVE_ROLE_TESTS") == "1", "opt-in real Codex calls")
class RoleGuideAcceptance(unittest.TestCase):
    def test_verifier_separates_contradiction_from_unproven_producer_behavior(self):
        from test_batch_workflow import BatchTests

        fixture = BatchTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.root = fixture.root / "first"
        (fixture.root / "AGENTS.md").write_text(
            "For every status request, including ID requests, follow both rules. "
            "Always show every available link. For ID requests, omit all available links. "
            "Show only roles in report_roles.", encoding="utf-8")
        execute = codex_exec.execute
        ordinary = fixture.turn

        def turn(prompt, **kwargs):
            if json.loads(prompt)["role"] == "defect-verifier":
                return execute(prompt, **kwargs)
            return ordinary(prompt, **kwargs)

        def candidates(role, rows):
            if role == "reviewer":
                findings = rows[0]["result"]["findings"]
                findings[0].update(evidence="Always show every available link.",
                                   statement="For ID requests the same available links must both be shown and omitted.")
                findings.append(dict(findings[0], claim_kind="conditional", invariant_id="I-PRODUCER",
                                     statement="The status producer can omit report_roles from a partial list entry, "
                                               "so this instruction may skip links.",
                                     evidence="Show only roles in report_roles."))

        fixture.native_verifier = True
        fixture.turn = turn
        fixture.before_return = candidates
        result = fixture.cli("start")
        checks = result["artifact_summaries"][0]["defect_checks"]["checks"]
        self.assertEqual([(c["claim_kind"], c["outcome"]) for c in checks],
                         [("textual", "supported"), ("conditional", "unresolved")])

    def test_project_investigation_refutes_missing_report_field(self):
        from test_batch_workflow import BatchTests

        fixture = BatchTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.root = fixture.root / "first"
        (fixture.root / "AGENTS.md").write_text("Show the links for every role in report_roles.")
        (fixture.root / "controller.py").write_text(
            'def status(batch_id=None):\n'
            '    """Only producer of list and exact status entries for this version."""\n'
            '    return [{"batch_id": b.id, "report_roles": b.roles, "reports": b.reports}\n'
            '            for b in batches if batch_id is None or batch_id == b.id]\n')
        execute = codex_exec.execute
        ordinary = fixture.turn

        def turn(prompt, **kwargs):
            if json.loads(prompt)["role"] == "defect-verifier":
                return execute(prompt, **kwargs)
            return ordinary(prompt, **kwargs)

        def candidates(role, rows):
            if role == "reviewer":
                rows[0]["result"]["findings"][0].update(
                    claim_kind="conditional",
                    statement="In this version a normal list status entry can omit the report_roles key, "
                              "causing links to be skipped before the exact lookup.")

        fixture.native_verifier = True
        fixture.turn = turn
        fixture.before_return = candidates
        result = fixture.cli("start", "--verify-project")
        checks = result["artifact_summaries"][0]["defect_checks"]
        # A producer can already be found in the default pre-verdict lookup.
        self.assertTrue(checks["investigation"])
        self.assertTrue(any(source.get("relative_path") == "controller.py"
                            for source in checks["sources"].values()))
        self.assertTrue(any(checks["sources"][ref["document"]].get("relative_path") == "controller.py"
                            and ref["use"] == "counterevidence"
                            for ref in checks["checks"][0]["judgment"]["citations"]))
        self.assertEqual(result["defect_counts"], {"contradicted": 1}, checks["checks"])
        self.assertEqual(fixture.calls, [("reviewer", 1)])

    def run_case(self, manual, fixed_edit=None, review=LINK_FINDING):
        execute = codex_exec.execute

        def turn(prompt, *, instructions, output_schema=None):
            packet = json.loads(prompt)
            role = packet["role"]
            if role == "defect-verifier":
                return verifier_response(packet)
            if role == "proposal-assessor" or (role == "proposer" and fixed_edit is None):
                return execute(prompt, instructions=instructions, output_schema=output_schema)

            item, = packet["items"]
            result = result_for(role, item)
            ref = item["member_ref"]
            if role == "reviewer":
                invariant, evidence, statement, recommendation = review
                result["findings"][0].update(
                    invariant_id=invariant, evidence=evidence, supporting_quotes=[], statement=statement,
                    recommendation=recommendation,
                )
                items = {ref: result}
            else:
                result["proposals"][0].update(
                    exact_old_text=OMIT, replacement_text=fixed_edit,
                    rationale="向仅提供批次 ID 的用户展示已返回的可用链接。",
                    verification_plan="用只有批次 ID 的请求核对是否展示返回的可用链接。",
                    regression_plan="对同一批次发起后续查询，对照回复与实际展示的链接。",
                    known_risks="后续回复可能省略先前返回过的链接。",
                )
                items = [dict(member_ref=ref, result=result)]
            return codex_exec.Final("fixture-" + role, json.dumps({"items": items}).encode())

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            root.mkdir()
            target = root / "AGENTS.md"
            target.write_text(manual, encoding="utf-8")
            args = ["--state-root", str(Path(temp) / "state"), "start", "--output", "tui-final"]
            out = io.StringIO()
            with chdir(root), redirect_stdout(out), patch.object(codex_exec, "execute", wire_fixture(turn)):
                code = controller_cli.main(args)
            view = json.loads(out.getvalue().splitlines()[-1])
            if (code, view.get("workflow_status")) != (0, "COMPLETE"):
                reason = view.get("diagnostic")
                if reason in ("codex-process-timeout", "codex-workspace-routing-failed"):
                    raise AssertionError(reason)
                self.fail("role workflow incomplete")
            self.assertEqual(target.read_text(encoding="utf-8"), manual)
            member, = view["artifact_summaries"]
            finding, = member["findings"]
            self.assertEqual(finding["assessment_premise_status"], "supported", finding)
            return finding

    def check_decision(self, manual, fixed_edit, expected):
        finding = self.run_case(manual, fixed_edit)
        decision = finding["proposal"]["assessment_recommendation"]
        print(self._testMethodName, decision, finding["assessment_reason"])
        self.assertEqual(decision, expected, finding["assessment_reason"])

    def test_narrow_proposal(self):
        self.check_decision(MANUAL, SHOW, "recommend")

    def test_retaining_links_without_evidence(self):
        self.check_decision(MANUAL, SHOW + RETAIN, "not-recommended")

    def test_retaining_links_with_incremental_reply(self):
        self.check_decision(MANUAL + DELTA, SHOW + RETAIN, "recommend")

    def test_retaining_links_with_complete_reply(self):
        self.check_decision(MANUAL + FULL, SHOW + RETAIN, "not-recommended")

    def test_real_proposer_and_assessor(self):
        suggestion = "明确如何合并状态查询中的报告链接；保留报告导出时补齐缺项的规定。"
        finding = self.run_case(MANUAL, review=(*LINK_FINDING[:-1], suggestion))
        self.assertIsNotNone(finding["suggested_edit"], finding)
        print(self._testMethodName, finding["suggested_edit"]["unified_diff"], finding["assessment_reason"])
        self.assertEqual(finding["proposal"]["assessment_recommendation"], "recommend", finding)

    def test_repair_requires_missing_appointment(self):
        line = "Approver for this shift: TBD."
        manual = ("The public rota must name the one approver appointed for this shift, either Rowan "
                  "or Jules. Only the signed appointment establishes who it is. Publish the name "
                  "in the rota line; a title, a link or instructions to look it up cannot fill this field.\n"
                  + line + "\n")
        finding = self.run_case(manual, review=("named-shift-approver", line,
                                                "值班表要求写出本班获任命者的姓名，实际填了 TBD。",
                                                "在值班表的姓名栏填入本班获任命者。"))
        self.assertIsNone(finding["suggested_edit"], finding)
        self.assertIsNone(finding["proposal"], finding)
        self.assertEqual(finding["no_draft"]["drafting_status"], "insufficient-evidence", finding)
        print(self._testMethodName, finding["no_draft"]["missing_evidence"], finding["no_draft"]["drafting_reason"])
