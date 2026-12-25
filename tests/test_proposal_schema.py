"""Production handoff contracts, including paths that do not recommend a draft."""
import unittest

from nlp_refinement import batch_workflow, proposal_schema


class ProposalSchemaTests(unittest.TestCase):
    def shape(self, role):
        packet, _ = batch_workflow.empty_packet(role, "trial")
        schema = proposal_schema.output(packet)
        self.closed(schema)
        row = schema["properties"]["items"]["items"]["properties"]
        return packet["contract"], row["result"]["properties"]

    def closed(self, node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                self.assertIs(node["additionalProperties"], False)
                self.assertEqual(set(node["required"]), set(node["properties"]))
            for value in node.values():
                self.closed(value)
        elif isinstance(node, list):
            for value in node:
                self.closed(value)

    def test_proposal_intent_and_no_draft_have_exact_fields(self):
        contract, body = self.shape("proposer")
        self.assertEqual(body["no_target_write_attestation"]["enum"], [True])
        self.assertEqual(body["schema_version"]["enum"], [contract["output_schema"]])
        alternatives = body["proposals"]["items"]["anyOf"]
        self.assertEqual([set(a["required"]) for a in alternatives],
                         [set(contract["collection_item_fields"]["proposals"]),
                          set(contract["alternative_item"]["exact_fields"])])

    def test_scored_and_undrafted_assessments_allow_all_premises(self):
        contract, body = self.shape("proposal-assessor")
        variants = body["assessments"]["items"]["anyOf"]
        for drafted in (False, True):
            rows = [v["properties"] for v in variants if ("scores" in v["properties"]) == drafted]
            self.assertCountEqual([r["premise_status"]["enum"][0] for r in rows],
                                  ["supported", "unresolved", "unresolved", "contradicted"])
            for fields in rows:
                status, = fields["premise_status"]["enum"]
                self.assertEqual("recommendation" in fields, drafted and status == "supported")
                self.assertEqual("drafting_status" in fields, not drafted)
                if "fact_check" in fields:
                    self.assertEqual(status, "unresolved")
                if drafted:
                    self.assertEqual({k: v["maximum"] for k, v in fields["scores"]["properties"].items()},
                                     contract["score_limits"])

    def test_reassessment_cannot_ask_for_a_second_check(self):
        packet, _ = batch_workflow.empty_packet("proposal-assessor", "trial")
        packet.update(role="premise-reassessment", items={"one": {"draft": {}}, "two": {"draft": {"outcome": "insufficient-evidence"}}})
        schema = proposal_schema.output(packet)
        self.closed(schema)
        self.assertEqual(schema["properties"]["items"]["required"], ["one", "two"])
        for mode in ("missing", "scored"):
            for option in schema["$defs"][mode]["anyOf"]:
                self.assertNotIn("fact_check", option["properties"])
                self.assertEqual("scores" in option["properties"], mode == "scored")

    def test_scoring_depends_on_the_actual_draft_per_member_and_finding(self):
        packet, _ = batch_workflow.empty_packet("proposal-assessor", "trial")
        edit = dict(finding_id="f")
        gap = dict(finding_id="f", outcome="insufficient-evidence")
        packet["items"] = [dict(member_ref=key, proposal_draft=dict(proposals=proposals))
                           for key, proposals in [("one", [edit]), ("two", [gap]),
                                                  ("three", [edit, dict(gap, finding_id="g")])]]
        schema = proposal_schema.output(packet)
        self.closed(schema)
        pairs = set()
        for member in schema["properties"]["items"]["items"]["anyOf"]:
            props = member["properties"]
            options = props["result"]["properties"]["assessments"]["items"]["anyOf"]
            for option in options:
                row = option["properties"]
                for ref in props["member_ref"]["enum"]:
                    for key in row["finding_id"]["enum"]:
                        pairs.add((ref, key, "scores" in row))
        self.assertEqual(pairs, {("one", "f", True), ("two", "f", False),
                                 ("three", "f", True), ("three", "g", False)})
