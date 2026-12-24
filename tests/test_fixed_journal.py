import unittest
from scripts.fixed_journal import aggregate


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.a = dict(stage="holdout", key="a", runtime="r",
                      calls=[dict(thread="i", repetition=0), dict(thread="j", repetition=1)],
                      scores=dict(correct=2, stable_pairs=1, attempted=2, threads=2, affected=[]))
        self.expected = {("holdout", "a"), ("holdout", "b")}

    def test_missing_duplicate_or_stale_invalidates_run(self):
        for records in ([self.a], [self.a, self.a], [self.a, dict(self.a, key="b")],
                        [dict(self.a, runtime="s")], [dict(self.a, calls=[])]):
            with self.assertRaises(ValueError):
                aggregate(records, self.expected, "r")

    def test_transport_failure_cannot_count_as_completed_pair(self):
        blocked = dict(stage="holdout", key="b", runtime="r", calls=[], transport={"routing_reason": "timeout"})
        result = aggregate([blocked, self.a], self.expected, "r")
        self.assertEqual(result["correct"], 2)
        self.assertEqual(result["attempted"], 2)
        self.assertTrue(result["affected"])
        self.assertEqual(result["transport_failures"][0][-1]["routing_reason"], "timeout")

    def test_aggregate_accepts_only_independent_complete_pairs(self):
        b = dict(self.a, key="b", calls=[dict(thread="k", repetition=0), dict(thread="l", repetition=1)])
        result = aggregate([b, self.a], self.expected, "r")
        self.assertEqual(result["correct"], 4)
        self.assertEqual(result["stable_pairs"], 2)
        self.assertEqual(result["threads"], 4)

    def test_only_unscored_host_interruption_can_be_recovered(self):
        from scripts.fixed_journal import interrupted_jobs
        jobs = [("holdout", "a", {}, None), ("holdout", "b", {}, None)]
        failed = dict(self.a, scores=dict(self.a["scores"], correct=0))
        b = dict(stage="holdout", key="b", runtime="r", calls=[],
                 transport={"code": "codex-process-timeout"})
        self.assertEqual(interrupted_jobs([failed, b], jobs, "r"), [1])
        with self.assertRaises(ValueError):
            interrupted_jobs([failed, dict(b, scores=self.a['scores'])], jobs, "r")
        with self.assertRaises(ValueError):
            interrupted_jobs([failed, dict(b, transport={"code": "invalid-response"})], jobs, "r")
