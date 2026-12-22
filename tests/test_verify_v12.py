from contextlib import nullcontext
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import verify_v12 as gate
finally:
    sys.path.pop(0)


class VerificationCosts(unittest.TestCase):
    def test_usage_is_optional_numeric_and_allowlisted(self):
        row = json.dumps(dict(type="turn.completed", usage=dict(
            input_tokens=20, cached_input_tokens=8, output_tokens=True,
            reasoning_output_tokens=-1, secret="private"))).encode()
        self.assertEqual(gate.counters(row), {"input_tokens": 20, "cached_input_tokens": 8})
        self.assertEqual(gate.counters(row + b"\n" + row), {})
        self.assertEqual(gate.counters(b'{"type":"turn.completed"}'), {})
        self.assertEqual(gate.counters(b'not json'), {})

    def test_zero_and_missing_are_distinct(self):
        meter = gate.Meter()
        with patch.object(gate.subprocess, "run") as run:
            for usage in ({"output_tokens": 0}, {}):
                run.return_value.stdout = json.dumps(dict(type="turn.completed", usage=usage)).encode()
                meter.run(input=b'{"role":"reviewer","text":"private"}')
        self.assertEqual(dict(meter.totals["reviewer"]),
                         dict(calls=2, output_tokens=0, output_tokens_reported=1))

    def test_stability_does_not_compensate_for_errors(self):
        self.assertEqual(gate.check_pair("CN", ["SD", "SD"]), (0, 1))
        self.assertEqual(gate.check_pair("CN", ["XX", "XX"]), (0, 0))
        self.assertEqual(gate.check_pair("CN", ["SD", "CN"]), (1, 0))
        with self.assertRaises(ValueError):
            gate.check_pair("CN", ["CN"])

    def test_ambient_live_flag_does_not_dispatch(self):
        with patch.dict(gate.os.environ, NLP_REFINEMENT_LIVE_ROLE_TESTS="1"), \
                patch.object(sys, "argv", ["verify_v12.py"]), \
                patch.object(gate, "runtime_id", return_value=gate.VERIFIED), \
                patch.object(gate.subprocess, "run") as command, \
                patch.object(gate, "regression", return_value=dict(affected=[], threads=166, correct=88, stable_pairs=44)) as replay, \
                patch.object(gate, "roles") as roles, gate.redirect_stdout(gate.io.StringIO()) as out:
            gate.main()
            self.assertNotIn("NLP_REFINEMENT_LIVE_ROLE_TESTS", gate.os.environ)
            roles.assert_not_called()
            replay.assert_called_once_with(False)
            self.assertFalse(json.loads(out.getvalue())["live_acceptance"])
            self.assertEqual(command.call_count, 3)

    def test_change_requires_full_without_automatic_spend(self):
        for runtime, changed in (("other", []), (gate.VERIFIED, ["sample"])):
            with patch.object(sys, "argv", ["verify_v12.py"]), \
                    patch.object(gate, "runtime_id", return_value=runtime), \
                    patch.object(gate.subprocess, "run"), \
                    patch.object(gate, "regression", return_value=dict(affected=changed, threads=166, correct=88, stable_pairs=44)), \
                    gate.redirect_stdout(gate.io.StringIO()) as out:
                with self.assertRaises(SystemExit):
                    gate.main()
                self.assertTrue(json.loads(out.getvalue())["full_required"])

    def test_live_full_cannot_pass_with_one_error_or_one_unstable_pair(self):
        complete = dict(affected=[], threads=166, correct=88, stable_pairs=44)
        for result in (dict(complete, correct=87), dict(complete, stable_pairs=43), complete):
            with patch.dict(gate.os.environ), patch.object(sys, "argv", ["verify_v12.py", "--live-full"]), \
                    patch.object(gate, "runtime_id", return_value="changed"), \
                    patch.object(gate.subprocess, "run"), patch.object(gate, "roles", return_value=8), \
                    patch.object(gate, "regression", side_effect=[complete, result]), \
                    gate.redirect_stdout(gate.io.StringIO()) as out:
                if result == complete:
                    gate.main()
                else:
                    with self.assertRaises(SystemExit):
                        gate.main()
                self.assertEqual(json.loads(out.getvalue())["live_acceptance"], result == complete)

    def test_qualification_uses_size_only_and_never_duplicates_subset(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                gate.baseline.GROUPS, {"one": 2, "boundary": 1}, clear=True):
            dest = Path(folder)
            cases = {"z": {"files": {"a": "汉"}}, "a": {"files": {"b": "ab"}}}
            (dest / "one.view.json").write_text(json.dumps(cases))
            for refs in ({"z": "CN", "a": "SD"}, {"z": "SD", "a": "CN"}):
                (dest / "one.oracle.json").write_text(json.dumps(refs))
                self.assertEqual([row[1] for row in gate.case_order(dest, True)], ["a", "z"])
                self.assertEqual([row[1] for row in gate.case_order(dest, False)], ["z", "a"])

    def test_first_miss_rejects_without_retry_even_in_second_round(self):
        jobs = [("test", str(i), {}, "CN") for i in range(2)]
        for values, attempts in [(["IN"], 1), (["CN", "IN"], 2), (["CN"] * 4, 4)]:
            with patch.object(gate, "case_order", return_value=jobs), \
                    patch.object(gate, "fixture", return_value=(lambda *a: {}, unittest.mock.Mock(side_effect=values))):
                result = gate.run_cases(Path("."), True, economical=True)
                self.assertEqual(result["attempted"], attempts)
                self.assertEqual(result.get("stopped") is not None, attempts < 4)
                self.assertEqual(result["stable_pairs"], 0 if attempts < 4 else 2)

    def test_incomplete_qualification_never_runs_roles_or_passes(self):
        replay = dict(affected=[], threads=166, correct=88, stable_pairs=44)
        failure = dict(stopped="accuracy-unreachable", attempted=1)
        with patch.dict(gate.os.environ), patch.object(sys, "argv", ["verify_v12.py", "--qualify"]), \
                patch.object(gate.subprocess, "run"), patch.object(gate, "roles") as roles, \
                patch.object(gate, "regression", side_effect=[replay, failure]), \
                gate.redirect_stdout(gate.io.StringIO()) as out:
            with self.assertRaises(SystemExit):
                gate.main()
            roles.assert_not_called()
            summary = json.loads(out.getvalue())
            self.assertFalse(summary["live_acceptance"])
            self.assertTrue(summary["full_required"])

    def test_qualifying_success_needs_both_rounds_and_role_acceptance(self):
        complete = dict(affected=[], threads=166, correct=88, stable_pairs=44, attempted=88)
        for failure in (None, ValueError("roles failed")):
            with patch.dict(gate.os.environ), patch.object(sys, "argv", ["verify_v12.py", "--qualify"]), \
                    patch.object(gate.subprocess, "run"), \
                    patch.object(gate, "roles", return_value=8, side_effect=failure) as roles, \
                    patch.object(gate, "regression", return_value=complete) as check, \
                    gate.redirect_stdout(gate.io.StringIO()) as out:
                if failure:
                    with self.assertRaises(ValueError):
                        gate.main()
                else:
                    gate.main()
                check.assert_called_with(True, economical=True)
                roles.assert_called_once()
                self.assertEqual(json.loads(out.getvalue())["live_acceptance"], not failure)

    def test_every_possible_first_miss_has_the_same_gate_decision_as_full(self):
        jobs = [("group", str(i), {}, "CN") for i in range(44)]
        with patch.object(gate, "case_order", return_value=jobs), \
                patch.object(gate.tempfile, "TemporaryDirectory", return_value=nullcontext(".")):
            for miss in range(89):
                rows = ["IN" if i == miss else "CN" for i in range(88)]
                for economical in (True, False):
                    score = unittest.mock.Mock(side_effect=rows)
                    with patch.object(gate, "fixture", return_value=(lambda *a: {}, score)):
                        summary = gate.run_cases(Path("."), True, economical=economical)
                    self.assertEqual(score.call_count, min(88, miss + 1) if economical else 88)
                    self.assertEqual(summary["correct"] == 88 and summary["stable_pairs"] == 44, miss == 88)
