"""Offline fault injection against the real controller. No target code or live model runs."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from causal_fixture import proof_for
from test_batch_workflow import BatchTests, verifier_response
from nlp_refinement import codex_exec

PINS = {"dev": "b410cf11bc0bab8adb156af7b219956e36e9aca0530c0e36a80c0e422762034b",
        "reserve": "efc00f71ead54bf4b0bb90182d90a0f068f43538b91896faa5af1ce9eb6ecfe5"}


def blind_case(case):
    material = {key: case[key] for key in ("instruction", "claim", "source")}
    key = sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    return key, material


def run(case, external=None):
    fixture = BatchTests()
    fixture.setUp()
    fixture.root /= "first"
    (fixture.root / "AGENTS.md").write_text(case["instruction"])
    (fixture.root / "producer.py").write_text(case["source"])
    original = fixture.turn
    attack = case["attack"]

    def candidate(role, rows):
        if role == "reviewer":
            rows[0]["result"]["findings"][0].update(claim_kind="conditional", statement=case["claim"])

    def transport(prompt, **kwargs):
        packet = json.loads(prompt)
        if packet["role"] != "defect-verifier":
            return original(prompt, **kwargs)
        calls.append(packet["version"])
        if packet["version"] == "causal-check/v1":
            # Inject a common-mode failure on the first history run only.
            if attack == "history" and turn == 0:
                items = proof_for(packet, "trigger")
            elif external is not None:
                items = {"0": external[blind_case(case)[0]]}
            else:
                items = proof_for(packet, case["blocked"])
        else:
            items = json.loads(verifier_response(packet).output)["items"]
            row = items["0"]
            row.update(kind="conditional", reachability="reachable")
            source = dict(document="extra0", quote=case["source"])
            if attack in ("inference", "valid-positive") or (attack == "history" and turn == 2):
                row["citations"].extend([dict(source, use="trigger"), dict(source, use="path")])
            else:
                row.update(verdict="contradicted", recheck=dict(quote=case["instruction"], result="已核对原规则"), citations=[dict(source, use="counterevidence")])
                if attack != "conflict":
                    row.update(reachability="unreachable", consequence="unknown")
        return codex_exec.Final(f"fixture-{turn}-{len(calls)}", json.dumps({"items": items}).encode())

    fixture.turn = transport
    fixture.before_return = candidate
    try:
        for turn in range(3 if attack == "history" else 1):
            calls = []
            result = fixture.cli("start", "--verify-source", "source:producer.py")
            record = result["artifact_summaries"][0]["defect_checks"]
            yield dict(case=case["id"], attack=attack, turn=turn, calls=calls,
                       outcome=record["checks"][0]["outcome"], counts=result["review_counts"],
                       reused="source_run" in record["receipt"], disputed=record.get("cache_disputed", False))
    finally:
        fixture.doCleanups()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=PINS, default="dev")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export-blind", action="store_true", help="Print unlabeled inputs without running cases")
    mode.add_argument("--proofs", type=Path, help="Independent five-stage judgments keyed by the blind input digest")
    args = parser.parse_args()
    if args.split == "reserve" and not (args.export_blind or args.proofs):
        parser.error("Reserved cases require independent proofs or blind export")
    name = "causal-reserve.tsv" if args.split == "reserve" else "causal.tsv"
    path = ROOT / "fixtures/defect_doe" / name
    if sha256(path.read_bytes()).hexdigest() != PINS[args.split]:
        raise ValueError("Unregistered case changes")
    with path.open(encoding="utf-8") as stream:
        cases = list(csv.DictReader(stream, delimiter="\t"))
    blind = dict(blind_case(case) for case in cases)
    if args.export_blind:
        print(json.dumps(blind, ensure_ascii=False, sort_keys=True, indent=2))
        return
    external = None
    if args.proofs:
        external = codex_exec.decode(args.proofs.read_bytes())
        if not isinstance(external, dict) or external.keys() != blind.keys():
            parser.error("Expected exactly one proof per blind case")
    for case in cases:
        for result in run(case, external):
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
