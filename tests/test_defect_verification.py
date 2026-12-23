"""Deterministic admission tests. The judgments here are synthetic."""
from itertools import product
import unittest

from nlp_refinement.codex_exec import TurnError
from nlp_refinement.defect_verification import decide
from nlp_refinement import causal_check, rule_impact


class DefectAdmissionTests(unittest.TestCase):
    def test_rule_impact_measures_changed_text_without_scoring_necessity(self):
        edit = {"finding_id": "F-001", "exact_old_text": "显示结果。显示结果。",
                "replacement_text": "显示结果。若失败则运行 --check。Unless approved, stop."}
        impact = rule_impact.compare({"proposals": [edit]})
        self.assertEqual(impact["F-001"]["removed_clauses"], 1)
        self.assertEqual(impact["F-001"]["added_clauses"], 2)
        self.assertEqual(impact["F-001"]["added_references"], ["--check"])
        self.assertEqual(rule_impact.deltas(impact)["F-001"],
                         {"conditions": 2, "exceptions": 1, "clauses": 1, "added_references": 1})

    def setUp(self):
        self.finding = {"evidence_plane": "static", "claim_status": "direct-static"}
        self.documents = {"target": {"kind": "artifact", "text": "Show only the first report."}}
        self.row = {
            "kind": "conditional", "reachability": "reachable", "protection": "absent",
            "consequence": "supported", "verdict": "supported", "target": "nl",
            "chain": "Several reports returned, only one displayed.",
            "countercheck": "Checked the footer rule.", "scope": "Batch lookup",
            "reason": "The second link would be omitted.",
            "citations": [{"document": "target", "quote": "first report", "use": use}
                          for use in ("expectation", "path", "consequence")],
        }

    def test_producer_protection_and_reachability_matrix(self):
        sources = ["source", "contract", "test", "owner-observation", "isolated-experiment"]
        protections = ["absent", "partial", "complete", "unknown"]
        states = ["reachable", "unreachable", "unknown"]
        self.row["citations"].append({"document": "input", "quote": "reports", "use": "trigger"})
        for kind, protection, state in product(sources, protections, states):
            with self.subTest(kind=kind, protection=protection, state=state):
                doc = {"kind": kind, "text": "reports"}
                if kind in ("isolated-experiment", "owner-observation"):
                    doc["field"] = "observed_input"
                self.documents["input"] = doc
                row = dict(self.row, reachability=state, protection=protection)
                actual, _ = decide(row, self.finding, self.documents, "conditional")
                eligible = (kind in {"source", "owner-observation"} and state == "reachable"
                            and protection in {"absent", "partial"})
                self.assertEqual(actual, "supported" if eligible else "unresolved")

    def test_contract_requires_cited_contract_even_when_reclassified(self):
        self.row.update(kind="textual", reachability="not-applicable")
        self.assertEqual(decide(self.row, self.finding, self.documents, "contractual")[0], "unresolved")
        self.documents["api"] = {"kind": "contract", "text": "Include all reports"}
        self.row["citations"].append({"document": "api", "quote": "Include all reports", "use": "expectation"})
        self.assertEqual(decide(self.row, self.finding, self.documents, "contractual")[0], "supported")

    def test_contract_role_must_be_bound_independently_in_b_and_c(self):
        self.row.update(kind="contractual", reachability="not-applicable")
        self.documents["api"] = {"kind": "contract", "text": "Include all reports"}
        contract = dict(document="api", quote="Include all reports")
        self.row["citations"].append(dict(contract, use="consequence"))
        self.assertEqual(decide(self.row, self.finding, self.documents, "contractual")[0], "unresolved")
        self.row["citations"].append(dict(contract, use="expectation"))
        self.assertEqual(decide(self.row, self.finding, self.documents, "contractual")[0], "supported")
        needs = causal_check.requirements(self.row, self.finding, "contractual")
        proof = {stage: dict(condition=stage, state="not-applicable", document="", quote="", reason="static")
                 for stage in causal_check.STAGES}
        for stage in ("expectation", "consequence"):
            proof[stage].update(state="holds", document="target", quote="first report")
        self.assertIsNotNone(causal_check.reconcile(proof, self.row, needs, self.documents))
        proof["expectation"].update(contract)
        self.assertIsNone(causal_check.reconcile(proof, self.row, needs, self.documents))

    def test_observed_incident_requires_outcome_from_corresponding_run(self):
        self.documents["src"] = {"kind": "source", "text": "return reports"}
        self.row["citations"].append({"document": "src", "quote": "return reports", "use": "trigger"})
        for kind in ("test", "isolated-experiment", "owner-observation"):
            with self.subTest(kind=kind):
                self.documents["out"] = {"kind": kind, "field": "observed_result", "text": "only one",
                                         "observation_id": "run-a"}
                row = dict(self.row, citations=self.row["citations"] + [
                    {"document": "out", "quote": "only one", "use": "consequence"}])
                self.assertEqual(decide(row, self.finding, self.documents, "observed")[0], "unresolved")
                self.documents["input"] = dict(kind="owner-observation", field="observed_input",
                                               text="two reports", observation_id="run-a")
                row["citations"].append(dict(document="input", quote="two reports", use="trigger"))
                outcome, _ = decide(row, self.finding, self.documents, "observed")
                self.assertEqual(outcome, "supported" if kind == "owner-observation" else "unresolved")
                self.documents["input"]["observation_id"] = "run-b"
                self.assertEqual(decide(row, self.finding, self.documents, "observed")[0], "unresolved")

    def test_unknown_external_protection_only_supports_an_explicit_instruction_path(self):
        self.documents["src"] = dict(kind="source", text="return reports")
        self.row.update(protection="runtime-unknown")
        self.row["citations"].append(dict(document="src", quote="return reports", use="trigger"))
        for kind in ("observed", "conditional"):
            with self.subTest(kind=kind):
                outcome = decide(self.row, self.finding, self.documents, kind)[0]
                self.assertEqual(outcome, "supported" if kind == "conditional" else "unresolved")
        for c in self.row["citations"]:
            if c["use"] == "path":
                c.update(document="src", quote="return reports")
        self.assertEqual(decide(self.row, self.finding, self.documents, "conditional")[0], "unresolved")

    def test_refutation_requires_direct_citation_and_rejects_invented_source(self):
        self.row["verdict"] = "contradicted"
        self.assertEqual(decide(self.row, self.finding, self.documents, "conditional")[0], "unresolved")
        self.row["citations"].append({"document": "nonexistent", "quote": "x", "use": "counterevidence"})
        with self.assertRaisesRegex(TurnError, "invalid-defect-citation"):
            decide(self.row, self.finding, self.documents, "conditional")

    def test_other_responsibility_and_optional_edits_stay_out_of_proposals(self):
        self.row.update(kind="textual", reachability="not-applicable", target="program")
        self.assertEqual(decide(self.row, self.finding, self.documents, "textual")[0], "other-target")
        self.row.update(verdict="improvement", target="nl")
        self.assertEqual(decide(self.row, self.finding, self.documents, "textual")[0], "improvement")
