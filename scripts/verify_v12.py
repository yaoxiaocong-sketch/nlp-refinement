"""Local V12 regression. Only --qualify or --live-full may dispatch models."""
import argparse
import ast
from collections import Counter, defaultdict
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import validate_v12_candidate as baseline

ROOT = baseline.ROOT
sys.path.insert(0, str(ROOT))
from nlp_refinement import codex_exec as cli

# 2026-12-22 live baseline with only the release version updated. Never auto-bless a change.
VERIFIED = "7550d088164091ee08e3dea809c20f438ff2ea82cb3c09b08ab8ca0421c124aa"
FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def runtime_id():
    digest = hashlib.sha256()
    for path in sorted((ROOT / "nlp_refinement").rglob("*")):
        if path.suffix in (".md", ".py", ".json"):
            digest.update(str(path.relative_to(ROOT)).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def counters(stdout):
    """Only count unambiguous completed turns. Missing usage is unknown."""
    rows = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict) and event.get("type") == "turn.completed":
            rows.append(event.get("usage"))
    if len(rows) != 1 or not isinstance(rows[0], dict):
        return {}
    return {k: v for k, v in rows[0].items() if k in FIELDS and type(v) is int and v >= 0}


class Meter:
    """Observe only the test transport. Never persist a prompt, body or event."""
    def __init__(self):
        self.totals = defaultdict(Counter)

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, *args, **kwargs):
        packet = json.loads(kwargs["input"])
        role = packet.get("role")
        label = packet.get("version") if role == "defect-verifier" else role
        if label not in ("reviewer", "defect/v1", "defect/v2", "causal-check/v1", "proposer", "proposal-assessor"):
            label = "other"
        total = self.totals[label]
        total["calls"] += 1
        response = subprocess.run(*args, **kwargs)
        for field, value in counters(response.stdout).items():
            total[field] += value
            total[field + "_reported"] += 1
        return response


class RoleResult(unittest.TextTestResult):
    """Record the failing assertion location without dumping model or fixture content."""
    def _exc_info_to_string(self, err, test):
        import traceback
        kind, error, tb = err
        frames = [frame.lineno for frame in traceback.extract_tb(tb)
                  if Path(frame.filename).name == "test_role_guide_acceptance.py"]
        reason = str(error) if str(error) in ("codex-process-timeout", "codex-workspace-routing-failed") else ""
        return f"{kind.__name__} at role test lines {frames} {reason}".strip()


def roles():
    os.environ["NLP_REFINEMENT_LIVE_ROLE_TESTS"] = "1"
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_role_guide_acceptance.py")
    with redirect_stdout(io.StringIO()):
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=RoleResult).run(suite)
    if not result.wasSuccessful() or result.skipped or result.testsRun < 8:
        failed = [(case.id(), reason) for case, reason in result.failures + result.errors]
        failed.extend((case.id(), "skipped") for case, _ in result.skipped)
        raise ValueError("Real role acceptance incomplete or failed", failed)
    return result.testsRun


def fixture(dest):
    # Extract only the pinned case builder, excluding experimental guide and arbitration overrides.
    tree = ast.parse((dest / "run.py").read_text())
    single, = [f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name == "single"]
    from nlp_refinement import controller_cli as cc, defect_verification as dv
    from nlp_refinement import evidence_broker as eb, review_adapter as ra
    from nlp_refinement.state_store import StateStore
    scope = dict(rounds="2", cli=cli, cc=cc, dv=dv, eb=eb, ra=ra, StateStore=StateStore, Path=Path)
    exec(compile(ast.Module(body=[single], type_ignores=[]), "<pinned fixture>", "exec"), scope)
    return scope["single"], runpy.run_path(str(dest / "audit.py"))["score"]


def check_pair(reference, results):
    if len(results) != 2 or not reference or reference in ("XX", "--"):
        raise ValueError("Missing reference or independent repetition")
    return sum(v == reference for v in results), int(results[0] == results[1] and results[0] not in ("XX", "--"))


def case_order(dest, economical):
    """Order by source volume alone. Never use expected or observed labels to rank cases."""
    jobs = []
    for stage, count in baseline.GROUPS.items():
        if stage == "boundary":
            continue
        cases = json.loads((dest / (stage + ".view.json")).read_text())
        refs = json.loads((dest / (stage + ".oracle.json")).read_text())
        if len(cases) != count or cases.keys() != refs.keys():
            raise ValueError("Coverage mismatch")
        jobs.extend((stage, key, case, refs[key]) for key, case in cases.items())
    if economical:
        jobs.sort(key=lambda job: sum(len(text.encode()) for text in job[2]["files"].values()))
    return jobs


def run_cases(dest, live, *, economical=False, jobs=None, receipts=None):
    single, score = fixture(dest)
    original = cli.execute
    seen = set()
    hits = stable = attempted = 0
    changed = []
    if economical and not live:
        raise ValueError("Offline replay must cover all cases")
    for stage, key, case, reference in (case_order(dest, economical) if jobs is None else jobs):
        values = []
        for i in range(2):
            path = dest / (stage + "-trial") / f"{key}-{i}.json"
            expected = {} if live else json.loads(path.read_text())
            calls = iter(expected.get("calls", ()))

            def dispatch(prompt, *, instructions, output_schema):
                if live:
                    try:
                        result = original(prompt, instructions=instructions, output_schema=output_schema)
                    except cli.TurnError as error:
                        # Stop a failing transport before paying for another case.
                        raise RuntimeError("Live transport failed", stage, key, i, str(error),
                                           error.detail.get("routing_reason")) from None
                else:
                    c = next(calls, None)
                    if not c or (c["prompt"], c["guide"], c["schema"]) != (
                            cli.digest(prompt), cli.digest(instructions.encode()),
                            cli.digest(cli.canonical(output_schema).encode())):
                        raise ValueError("Request drift")
                    result = cli.Final(c["thread"], c["raw"].encode(), "offline")
                    if cli.digest(result.output) != c["output"]:
                        raise ValueError("Output drift")
                if not result.thread or result.thread in seen:
                    raise ValueError("Missing or reused thread")
                seen.add(result.thread)
                if receipts is not None:
                    receipts.append(dict(thread=cli.digest(result.thread.encode()), repetition=i,
                                         prompt=cli.digest(prompt), guide=cli.digest(instructions.encode()),
                                         schema=cli.digest(cli.canonical(output_schema).encode()),
                                         output=cli.digest(result.output), reconnects=result.reconnect_count))
                return result

            try:
                with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "execute", dispatch):
                    record = single(Path(tmp), case)
                if not live and (next(calls, None) or record != {k: v for k, v in expected.items() if k != "calls"}):
                    raise ValueError("Outcome drift")
                value = score(record)
                if value.endswith("D") and (record["kept"] != 1 or
                        (value == "SD") == bool(record["checks"][0].get("history_only"))):
                    value = "XX"
            except (ValueError, AssertionError):
                value = "XX"
            attempted += 1
            values.append(value)
            if economical and value != reference:
                # One miss caps accuracy at 87/88. Never claim an incomplete pair is stable.
                return dict(correct=hits + i, stable_pairs=stable, threads=len(seen),
                            attempted=attempted, stopped="accuracy-unreachable",
                            affected=[[stage, key, *values]])
        correct, same = check_pair(reference, values)
        hits += correct
        stable += same
        if correct != 2:
            changed.append([stage, key, *values])
    return dict(correct=hits, stable_pairs=stable, threads=len(seen), affected=changed, attempted=attempted)


def regression(live, *, economical=False, checkpoint=None):
    with tempfile.TemporaryDirectory() as tmp, baseline.archive(
            "results.zip", baseline.RESULTS) as results, baseline.archive(
            "v12-support.zip", baseline.SUPPORT) as support:
        dest = Path(tmp)
        baseline.materialize(dest, results, support)
        baseline.verify_scores(results.read("v12/scores-trial.tsv").decode())
        if live:
            if checkpoint is not None:
                from fixed_journal import run_fixed
                return run_fixed(dest, checkpoint, case_order(dest, False))
            return run_cases(dest, True, economical=economical)
        with patch.object(cli, "subprocess", None):
            return run_cases(dest, False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--qualify", action="store_true",
                      help="Live qualification. Test smaller inputs first, stop at the first miss")
    mode.add_argument("--live-full", action="store_true", help="Spend tokens on 8 roles and 44 fixed cases twice")
    parser.add_argument("--journal", type=Path,
                        help="New private directory for per-pair --live-full receipts (three test processes)")
    args = parser.parse_args()
    if args.journal is not None and not args.live_full:
        parser.error("--journal requires --live-full")
    if args.journal is not None and args.journal.exists():
        parser.error("Use a new journal directory")
    if not __debug__ or cli.MODEL != "gpt-6.3-astra":
        raise SystemExit("Require assertions and the verified model")
    if Path.cwd().resolve() != ROOT:
        raise SystemExit("Run from project root")
    os.environ.pop("NLP_REFINEMENT_LIVE_ROLE_TESTS", None)
    fingerprint = runtime_id()
    live = args.live_full or args.qualify
    report = dict(mode="qualify" if args.qualify else "live" if live else "offline", runtime=fingerprint,
                  live_acceptance=False, full_required=fingerprint != VERIFIED)
    meter = Meter()
    try:
        for cmd in (["-m", "unittest", "discover", "-s", "tests"],
                    ["scripts/validate_m0_contract.py"]):
            subprocess.run([sys.executable, "-B", *cmd], check=True)
        report["replay"] = regression(False)
        if (report["replay"]["affected"] or report["replay"]["threads"] != 166
                or report["replay"]["correct"] != 88 or report["replay"]["stable_pairs"] != 44):
            report["full_required"] = True
        else:
            subprocess.run([sys.executable, "-B", "scripts/validate_v12_candidate.py", "--current"], check=True)
        if live:
            report["full_required"] = True
            with patch.object(cli, "subprocess", meter):
                if args.live_full:
                    report["live_roles"] = roles()
                fresh = report["fresh"] = (regression(True, checkpoint=args.journal) if args.journal is not None
                                            else regression(True, economical=args.qualify))
                if (fresh.get("stopped") or fresh["correct"] != 88 or fresh["stable_pairs"] != 44
                        or fresh["threads"] < 88 or fresh["affected"]):
                    raise SystemExit("Full acceptance failed")
                if args.qualify:
                    report["live_roles"] = roles()
        if runtime_id() != fingerprint:
            raise SystemExit("Runtime changed during verification")
        if live:
            report.update(live_acceptance=True, full_required=False)
        elif report["full_required"]:
            raise SystemExit("Runtime or request changed. Full live acceptance required.")
    finally:
        report["usage"] = meter.totals
        print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
