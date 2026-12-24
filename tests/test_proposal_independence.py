from copy import deepcopy
import unittest

from nlp_refinement.batch_workflow import dispatch_member


class ProposalIndependence(unittest.TestCase):
    def test_upstream_suggestion_is_not_an_execution_contract(self):
        finding = dict(finding_id="F-001", statement="A missing step", evidence="rule",
                       recommendation="Unverified operation", evidence_refs=["internal"],
                       defect_verification={"sources": {"doc": {"snapshot_hash": "bound"}},
                                            "independent_citations": [{"document": "doc", "quote": "contract"}]})
        data = dict(validated_findings=[finding], artifact_relative_path="AGENTS.md",
                    artifact_model_view="rule", run_revision=3, snapshot_hash="s", review_artifact_id="r")
        original = deepcopy(data)
        _, first, _ = dispatch_member("run", data, "proposer", "attempt")
        self.assertEqual(data, original)
        finding["recommendation"] = "A completely different operation"
        _, second, _ = dispatch_member("run", data, "proposer", "attempt")
        self.assertEqual(first, second)
        actual, = first["validated_findings"]
        self.assertNotIn("recommendation", actual)
        self.assertNotIn("evidence_refs", actual)
        self.assertEqual(actual["defect_verification"], finding["defect_verification"])
        self.assertEqual(actual["statement"], finding["statement"])
        self.assertEqual(actual["evidence"], finding["evidence"])
