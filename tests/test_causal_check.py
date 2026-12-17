import json
from pathlib import Path
import subprocess
import sys
import unittest

from causal_fixture import proof_for
from nlp_refinement import causal_check
from nlp_refinement.codex_exec import TurnError


class CausalTests(unittest.TestCase):
    def setUp(self):
        self.needs = dict(behavior=True, contract=False, observed=False)
        self.docs = {"target": {"kind": "artifact", "text": "Show links."},
                     "src": {"kind": "source", "text": 'return {"roles": []}'}}
        self.packet = {"documents": self.docs, "items": {"0": self.needs}}
        self.row = dict(verdict="contradicted", reachability="unreachable", protection="unknown",
                        consequence="unknown", citations=[dict(document="src", use="counterevidence")])

    def check(self, proof):
        return causal_check.reconcile(proof, self.row, self.needs, self.docs)

    def test_require_same_blocked_condition(self):
        proof = proof_for(self.packet, "trigger")["0"]
        self.assertIsNone(self.check(proof))
        self.assertIsNotNone(self.check(proof_for(self.packet, "protection")["0"]))
        proof["consequence"]["state"] = "holds"
        self.assertIsNotNone(self.check(proof))

    def test_bad_quote_or_missing_link_rejects_response(self):
        proof = proof_for(self.packet, "trigger")["0"]
        proof["trigger"]["quote"] = "invented"
        with self.assertRaisesRegex(TurnError, "invalid-causal-quote"):
            self.check(proof)
        del proof["path"]
        with self.assertRaisesRegex(TurnError, "invalid-causal-proof"):
            self.check(proof)

    def test_test_fixture_does_not_establish_producer(self):
        proof = proof_for(self.packet, "trigger")["0"]
        self.docs["src"]["kind"] = "test"
        self.assertIsNotNone(self.check(proof))

    def test_both_passes_must_refer_to_same_run(self):
        self.docs["src"]["observation_id"] = "incident-1"
        self.docs["target"]["observation_id"] = "incident-2"
        self.assertIsNotNone(self.check(proof_for(self.packet, "trigger")["0"]))

    def test_development_matrix_and_cache_recovery(self):
        script = Path(__file__).resolve().parents[1] / "scripts/causal_doe.py"
        lines = subprocess.check_output([sys.executable, "-IB", str(script)], text=True).splitlines()
        rows = [json.loads(line) for line in lines]
        self.assertEqual(len(rows), 14)
        for row in rows:
            attack, turn = row["attack"], row["turn"]
            expected = {"valid-negative": "contradicted", "valid-positive": "supported",
                        "history": ("contradicted", "unresolved", "supported")[turn]}.get(attack, "unresolved")
            with self.subTest(case=row["case"], turn=turn):
                self.assertEqual(row["outcome"], expected)
                self.assertEqual(row["counts"]["proposals"], int(expected == "supported"))
                self.assertEqual(row["reused"], turn == 1)
                self.assertEqual(row["disputed"], turn == 1)
                self.assertEqual("causal-check/v1" in row["calls"], attack != "conflict")
