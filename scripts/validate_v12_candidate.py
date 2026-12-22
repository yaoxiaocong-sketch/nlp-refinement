"""Verify the V12 B/C integration candidate locally, without a live model or installation."""
import argparse
import shutil
import csv
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "variants/astra-isolated-20261221"
RELEASE = "95109f776ece198685788e4cf1d226ce606bf5ed"
RESULTS = "9290f35a29ae8a854dc360fb2d73237fbd90c22ce9e8812677fd20ef8a83103f"
SUPPORT = "2ae92f3b341041ddec78eb3af4fa61a534046841fbab3499548aef2c15735917"
GROUPS = {"development": 12, "holdout": 16, "bench": 16, "boundary": 8}


def checked(data, digest, name):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Baseline digest mismatch: {name}")
    return data


def archive(name, digest):
    return ZipFile(io.BytesIO(checked((BASE / name).read_bytes(), digest, name)))


def materialize(dest, results, support):
    # Only load the pinned V12 snapshot. Never import from the active controller.
    for line in results.read("shared.sha256").decode().splitlines():
        digest, rel = line.split("  ")
        name = "nlp_refinement/" + rel
        if "v12/" + name in results.namelist():
            continue
        if name in support.namelist():
            data = support.read(name)
        else:
            source = ROOT / name
            data = source.read_bytes() if source.is_file() and not source.is_symlink() else b""
            if hashlib.sha256(data).hexdigest() != digest:
                data = subprocess.check_output(["git", "show", f"{RELEASE}:{name}"], cwd=ROOT)
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(checked(data, digest, name))

    for name in results.namelist():
        prefix, _, rel = name.partition("/")
        if prefix == "common" and (rel in {"audit.py", "replay.py"} or
                                   rel.endswith((".view.json", ".oracle.json"))):
            (dest / rel).write_bytes(results.read(name))
        elif prefix == "v12" and rel != "matched.py":
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(results.read(name))
    for manifest in ("obligation.sha256", "input.sha256"):
        for line in (dest / manifest).read_text().splitlines():
            digest, name = line.split("  ")
            checked((dest / name).read_bytes(), digest, name)


def verify_scores(tsv):
    seen = {group: {} for group in GROUPS}
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t"):
        group, key, ref = row["group"], row["sample"], row["reference"]
        if (group not in seen or not key or key in seen[group] or ref in {"", "XX", "--"}
                or row["run1"] != ref or row["run2"] != ref):
            raise ValueError(f"Rejected baseline row: {group}/{key}")
        seen[group][key] = ref
    if {g: len(rows) for g, rows in seen.items()} != GROUPS or not (
            seen["boundary"].items() <= seen["holdout"].items()):
        raise ValueError("Incorrect baseline coverage")
    return sum(len(rows) for group, rows in seen.items() if group != "boundary")


def run(dest, *args):
    # Isolated interpreter, assertions enabled even under PYTHONOPTIMIZE.
    bootstrap = ("import runpy,sys; sys.path.insert(0,'.'); sys.argv=sys.argv[1:]; "
                 "runpy.run_path(sys.argv[0],run_name='__main__')")
    return subprocess.check_output([sys.executable, "-I", "-B", "-c", bootstrap, *args],
                                   cwd=dest, text=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current", action="store_true", help="Replay the same inputs through the working controller")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="v12-candidate-") as tmp, archive(
            "results.zip", RESULTS) as results, archive("v12-support.zip", SUPPORT) as support:
        dest = Path(tmp)
        materialize(dest, results, support)
        if args.current:
            # Replace the entire frozen module tree, never blend the two versions.
            shutil.rmtree(dest / "nlp_refinement")
            shutil.copytree(ROOT / "nlp_refinement", dest / "nlp_refinement",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        scores = results.read("v12/scores-trial.tsv")
        if (BASE / "v12.tsv").read_bytes() != scores:
            raise ValueError("Published V12 scores differ from the frozen receipts")
        for variant, count in (("trial", 88), ("matched", 5)):
            if run(dest, "replay.py", variant).strip() != f"verified {variant} {count}":
                raise ValueError(f"Incomplete replay: {variant}")
        summary = run(dest, "audit.py", "trial")
        if (dest / "scores-trial.tsv").read_bytes() != scores or "threads 166" not in summary.splitlines():
            raise ValueError("Replay results or thread coverage changed")
        pairs = verify_scores(scores.decode())
        links = []
        for path in dest.glob("*-matched/*.json"):
            record = json.loads(path.read_text())
            decision = record["checks"][1]["relation_check"]["decision"]
            links.append((decision, record["kept"]))
        if sorted(links) != [("same", 1)] * 4 + [("separate", 0)]:
            raise ValueError("Recovery controls changed")
        if not args.current:
            for test in sorted(dest.glob("*_tests.py")):
                run(dest, test.name)
        print(json.dumps({"candidate": "V12", "current": args.current, "offline": True, "scope": "single-original B/C",
                          "correct": pairs * 2, "stable_pairs": pairs, "matched": len(links),
                          "threads": int(summary.splitlines()[-1].split()[1])}))


if __name__ == "__main__":
    main()
