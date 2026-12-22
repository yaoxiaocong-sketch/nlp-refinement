import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import validate_v12_candidate as baseline
finally:
    sys.path.pop(0)


class CandidateGate(unittest.TestCase):
    def setUp(self):
        self.rows = ["group\tsample\treference\trun1\trun2"]
        for group, count in baseline.GROUPS.items():
            self.rows.extend(f"{group}\t{i}\tSD\tSD\tSD" for i in range(count))

    def test_subset_not_counted_twice(self):
        self.assertEqual(baseline.verify_scores("\n".join(self.rows)), 44)

    def test_reject_missing_repeated_unstable_or_incorrect_results(self):
        for rows in (self.rows[:-1], self.rows + self.rows[1:2],
                     self.rows[:-1] + ["boundary\t99\tSD\tSD\tSD"]):
            with self.assertRaises(ValueError):
                baseline.verify_scores("\n".join(rows))
        for first, second in (("SD", "XX"), ("SD", "--"), ("CN", "CN"), ("SD!", "SD")):
            with self.subTest(first=first, second=second), self.assertRaises(ValueError):
                rows = self.rows.copy()
                rows[1] = f"development\t0\tSD\t{first}\t{second}"
                baseline.verify_scores("\n".join(rows))

    def test_changed_snapshot_fails_closed(self):
        with self.assertRaises(ValueError):
            baseline.checked(b"changed", hashlib.sha256(b"original").hexdigest(), "fixture")
