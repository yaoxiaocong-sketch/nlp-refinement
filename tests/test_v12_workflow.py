"""V12 production controller tests. No transport adaptation on the verification path."""
import json
from pathlib import Path
import unittest

import test_batch_workflow as batch
from test_candidate_rechecks import NEW, TEXT, RECHECK
from nlp_refinement import codex_exec, causal_check, proof_scope


class Workflow(unittest.TestCase):
    setUp = batch.BatchTests.setUp
    cli = batch.BatchTests.cli
    guide_dir = batch.BatchTests.guide_dir
    native_verifier = True

    def prepare(self, count=1, kind="textual"):
        self.root /= "first"
        (self.root / "AGENTS.md").write_text(TEXT)
        self.seen = []

        def review(role, rows):
            if role == "reviewer":
                findings = rows[0]["result"]["findings"]
                findings[:] = [dict(findings[0], invariant_id=f"ISSUE-{i}", claim_kind=kind,
                                    statement=f"审查主张 {i}") for i in range(count)]
        self.before_return = review

    def turn(self, prompt, **kwargs):
        p = json.loads(prompt)
        if p["role"] != "defect-verifier":
            return batch.BatchTests.turn(self, prompt, **kwargs)
        self.seen.append(p["version"])
        self.assertNotIn("text", p["documents"]["target"])
        self.assertIn("lines", p["documents"]["target"])
        self.assertIn("basis", kwargs["output_schema"]["$defs"]["judgment"]["required"])
        blind = p["version"] == causal_check.POLICY
        items = {}
        for key, item in p["items"].items():
            if blind:
                self.assertFalse({"verdict", "quality", "relation", "basis"} & item.keys())
                row = {stage: dict(condition="条件", reason="验证", state="holds", document="target",
                                   first=1, count=1) for stage in causal_check.STAGES}
                row["basis"] = "standard"
            else:
                row = dict(basis="standard", quality="accurate", clarification="", gaps=[], discoveries=[],
                           kind="textual", reachability="not-applicable", protection="absent", target="none",
                           consequence="contradicted", verdict="contradicted", reason="原文不支持",
                           scope="适用范围", chain="推导", countercheck="反例", recheck=RECHECK,
                           citations=[dict(anchor="d0L1", count=1, use="counterevidence")], requests=[])
            self.modify(blind, key, item, row)
            items[key] = row
        return codex_exec.Final("v12-" + str(len(self.seen)), json.dumps(dict(items=items)).encode())

    def shared(self, decisions):
        self.prepare(2)

        def respond(blind, key, item, row):
            if not blind:
                row["discoveries"] = [dict(NEW, relation="关联" + key)]
            elif key in ("0", "1"):
                row["consequence"]["state"] = "blocked"
            else:
                self.assertEqual(item["original_statements"], {"0": "审查主张 0", "1": "审查主张 1"})
                row["relation_checks"] = {
                    str(i): dict(original_question="原义务", new_question="新义务", test="关联依据", decision=v)
                    for i, v in enumerate(decisions)}
        self.modify = respond

    def test_shared_finding_only_links_the_correct_parent_and_survives_resume(self):
        self.shared(["separate", "necessary"])
        view = self.cli("start")
        self.assertEqual(self.seen, ["defect/v2", "causal-check/v1"])
        self.assertEqual(view["review_counts"]["proposals"], 1)
        self.assertEqual([r["status"] for r in view["candidate_rechecks"]], ["no-related-finding", "confirmed"])
        first, second, recovered = view["artifact_summaries"][0]["defect_checks"]["checks"]
        self.assertFalse(first["related_fingerprints"])
        self.assertEqual(second["related_fingerprints"], [recovered["candidate_fingerprint"]])
        self.assertEqual(len(recovered["relation_checks"]), 2)
        self.assertEqual(recovered["recovered_from"], second["candidate_fingerprint"])
        status, = self.cli("status", view["batch_id"])["batches"]
        self.assertEqual(view["candidate_rechecks"], status["candidate_rechecks"])
        self.assertIn("关联依据", Path(status["reports"]["review"]["path"]).read_text())

    def test_shared_uncertain_edge_cannot_inherit_confirmation(self):
        self.shared(["uncertain", "same"])
        view = self.cli("start")
        self.assertEqual([r["status"] for r in view["candidate_rechecks"]], ["verification-pending", "confirmed"])
        self.assertEqual(view["review_counts"]["findings"], 1)
        self.assertEqual(len(view["pending_verification"]), 1)

    def test_separate_observation_is_retained_but_not_proposed(self):
        self.shared(["separate", "separate"])
        view = self.cli("start")
        self.assertEqual(view["review_counts"]["findings"], 0)
        self.assertEqual(view["report_roles"], ["review"])
        self.assertEqual(view["separate_issues"][0]["statement"], NEW["statement"])
        self.assertIn("独立事项", Path(view["reports"]["review"]["path"]).read_text())

    def test_missing_relation_rejects_the_entire_group(self):
        self.shared(["same"])
        view = self.cli("start", expected=2)
        self.assertEqual(view["diagnostic"], "invalid-relation")
        self.assertEqual(view["review_counts"]["reviewed_files"], 0)
        self.assertEqual(self.calls, [("reviewer", 1)])

    def scope_pair(self, final, missing=False):
        self.prepare(kind="conditional")
        (self.root / "logic.py").write_text("def accepts(value): return False")

        def respond(blind, key, item, row):
            if blind:
                row["basis"] = "rule-conditional"
                row["consequence"]["document"] = "extra0"
                if missing:
                    row["protection"]["state"] = "unknown"
            else:
                row.update(kind="conditional", reachability="reachable", target="nl",
                           consequence="supported", verdict="supported", reason="指令与接口不相容", recheck=dict(quote="", result=""),
                           basis="standard" if len(self.seen) == 1 else final,
                           citations=[dict(anchor=anchor, count=1, use=use) for anchor, use in (
                               ("d0L1", "expectation"), ("d0L1", "path"),
                               ("d1L1", "trigger"), ("d1L1", "consequence"))])
        self.modify = respond
        return self.cli("start", "--verify-source", "source:logic.py")

    def test_complete_scope_conflict_is_reconsidered_once(self):
        view = self.scope_pair("rule-conditional")
        self.assertEqual(self.seen, ["defect/v2", "causal-check/v1"] * 2)
        self.assertEqual(view["defect_counts"], {"supported": 1})
        audit = view["artifact_summaries"][0]["defect_checks"]["adjudications"]["0"]
        self.assertTrue(audit["accepted"])

    def test_persistent_scope_conflict_stays_unknown(self):
        view = self.scope_pair("standard")
        self.assertEqual(len(self.seen), 4)
        self.assertEqual(view["defect_counts"], {"unresolved": 1})

    def test_missing_protection_cannot_trigger_scope_arbitration(self):
        view = self.scope_pair("rule-conditional", missing=True)
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(view["defect_counts"], {"unresolved": 1})

    def conflict(self, final):
        self.prepare(kind="conditional")
        (self.root / "logic.py").write_text("def read(): return False")

        def respond(blind, key, item, row):
            if not blind:
                row.update(kind="conditional", reachability="unreachable", consequence="unknown")
                row["citations"][0]["anchor"] = "d1L1"
            else:
                row["trigger"]["document"] = "extra0"
                if len(self.seen) == 4:
                    row["trigger"]["state"] = final
                    row["consequence"]["state"] = "unknown"
        self.modify = respond
        return self.cli("start", "--verify-source", "source:logic.py")

    def test_conflict_is_reconsidered_once_and_receipts_retained(self):
        view = self.conflict("blocked")
        self.assertEqual(self.seen, ["defect/v2", "causal-check/v1"] * 2)
        audit = view["artifact_summaries"][0]["defect_checks"]
        extra = audit["adjudications"]["0"]
        self.assertTrue(extra["accepted"])
        self.assertEqual(view["defect_counts"], {"contradicted": 1})
        self.assertEqual(len({a[k]["thread"] for a in (audit, extra) for k in ("receipt", "causal_receipt")}), 4)

    def test_both_verification_receipts_preserve_transport_counts(self):
        turn = self.turn
        def observed(prompt, **kwargs):
            result = turn(prompt, **kwargs)
            if json.loads(prompt)["role"] == "defect-verifier":
                return codex_exec.Final(result.thread, result.output, reconnect_count=4,
                                        transport_notices={"error": 4, "item.warning": 1})
            return result
        self.turn = observed
        view = self.conflict("unknown")
        checks = view["artifact_summaries"][0]["defect_checks"]
        for key in ("receipt", "causal_receipt"):
            self.assertEqual(checks[key]["reconnect_count"], 4)
            self.assertEqual(checks[key]["transport_notices"], {"error": 4, "item.warning": 1})

    def test_unresolved_conflict_stays_pending(self):
        view = self.conflict("unknown")
        self.assertEqual(len(self.seen), 4)
        self.assertEqual(len(view["pending_verification"]), 1)
        self.assertEqual(view["report_roles"], ["review"])

    def test_scope_metadata_survives_pending_and_matches_dispatch(self):
        view = self.conflict("unknown")
        check, = view["artifact_summaries"][0]["defect_checks"]["checks"]
        self.assertEqual((check["claim_status"], check["evidence_plane"]), ("direct-static", "static"))
        for status in ("direct-static", "inferred", "observed-runtime", "corroborated"):
            for plane in ("static", "hybrid", "runtime"):
                item = dict(claim_kind="conditional", claim_status=status, evidence_plane=plane)
                allowed = proof_scope.eligible(item, "conditional", dict(kind="conditional"))
                self.assertEqual(allowed, status == "direct-static" and plane == "static")
                self.assertEqual(bool(proof_scope.guidance({"0": item})), not allowed)
        self.assertFalse(proof_scope.guidance({"0": dict(claim_kind="textual")}))

    def test_observations_never_use_a_static_scope_exception(self):
        self.assertFalse(proof_scope.eligible(dict(claim_status="observed-runtime", evidence_plane="static"),
                                              "conditional", dict(kind="conditional")))
        self.assertFalse(proof_scope.cache_matches({}, {"0": {}}))

    def test_invalid_anchor_and_range_never_reach_proposer(self):
        self.prepare()
        def invalid(blind, key, item, row):
            self.assertFalse(blind)
            row["citations"][0]["count"] = True
        self.modify = invalid
        failed = self.cli("start", expected=2)
        self.assertEqual(failed["diagnostic"], "invalid-citation-anchor")
        self.assertEqual(self.seen, ["defect/v2"])

        def overflow(blind, key, item, row):
            if blind:
                row["consequence"]["count"] = 13
        self.modify = overflow
        failed = self.cli("resume", failed["batch_id"], expected=2)
        self.assertEqual(failed["diagnostic"], "invalid-causal-range")
        self.assertEqual(failed["review_counts"]["reviewed_files"], 0)
        self.assertEqual(self.calls, [("reviewer", 1), ("reviewer", 1)])

    def test_reused_refutation_restores_scope_and_reruns_blind_review(self):
        self.prepare(kind="conditional")
        def refute(blind, key, item, row):
            row["basis"] = "rule-refuted"
            if blind:
                row["consequence"]["state"] = "blocked"
            else:
                row.update(kind="conditional", reachability="unknown")
        self.modify = refute
        first = self.cli("start")
        second = self.cli("start")
        self.assertEqual(self.seen, ["defect/v2", "causal-check/v1", "causal-check/v1"])
        self.assertEqual(first["defect_counts"], second["defect_counts"])
        self.assertEqual(second["defect_counts"], {"contradicted": 1})
        audit = second["artifact_summaries"][0]["defect_checks"]
        self.assertEqual(audit["verification_policy"], "V12")
        self.assertEqual(audit["proof_basis"]["verification"], {"0": "rule-refuted"})
        self.assertIn("source_run", audit["receipt"])

    def test_no_cache_or_promotion_after_invalid_blind_proof(self):
        self.prepare()
        def malformed(blind, key, item, row):
            if blind:
                del row["basis"]
        self.modify = malformed
        result = self.cli("start", expected=2)
        self.assertEqual(result["diagnostic"], "invalid-basis")
        self.assertEqual(result["review_counts"]["reviewed_files"], 0)
        self.assertEqual(self.calls, [("reviewer", 1)])
