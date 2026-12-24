"""Complete interrupted fixed pairs in a separate receipt directory. Keep initial failures visible."""
import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import tempfile

import verify_v12 as gate
from fixed_journal import aggregate, evaluate, interrupted_jobs, save


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('original', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--live', action='store_true', required=True)
    args = parser.parse_args()
    if not __debug__ or gate.cli.MODEL != "gpt-6.3-astra" or Path.cwd().resolve() != gate.ROOT:
        raise SystemExit("require project root, assertions and pinned model")
    fingerprint = gate.runtime_id()
    baseline = gate.baseline
    with tempfile.TemporaryDirectory() as tmp, baseline.archive(
            "results.zip", baseline.RESULTS) as results, baseline.archive(
            "v12-support.zip", baseline.SUPPORT) as support:
        dest = Path(tmp)
        baseline.materialize(dest, results, support)
        baseline.verify_scores(results.read("v12/scores-trial.tsv").decode())
        jobs = gate.case_order(dest, False)
        files = [args.original / f'pair-{i:02}.json' for i in range(len(jobs))]
        raw = [path.read_bytes() for path in files]
        rows = [json.loads(data) for data in raw]
        retry = interrupted_jobs(rows, jobs, fingerprint)
        if not retry:
            raise SystemExit('No transport failures')
        expected = {(j[0], j[1]) for j in jobs}
        old = aggregate(rows, expected, fingerprint)
        previous = json.loads((args.original / 'summary.json').read_text())
        for field in ('affected', 'transport_failures'):
            previous[field].sort()
            old[field].sort()
        if previous != old:
            raise SystemExit('inconsistent previous summary')
        args.destination.mkdir(mode=0o700)
        save(args.destination, 'recovery', dict(runtime=fingerprint, interrupted=retry,
             previous=[hashlib.sha256(r).hexdigest() for r in raw]))
        previous_threads = {call['thread'] for row in rows for call in row['calls']}
        with ProcessPoolExecutor(max_workers=3) as pool:
            futures = {pool.submit(evaluate, dest, jobs[i], fingerprint): i for i in retry}
            for future in as_completed(futures):
                i = futures[future]
                record = future.result()
                if any(c['thread'] in previous_threads for c in record['calls']):
                    raise ValueError('reused thread')
                rows[i] = record
                print(i+1, record.get('scores', record.get('transport')), flush=True)
                save(args.destination, f'pair-{i:02}', record)
        if gate.runtime_id() != fingerprint or raw != [p.read_bytes() for p in files]:
            raise ValueError('changed runtime or receipts')
        summary = aggregate(rows, expected, fingerprint)
        save(args.destination, 'summary', summary)
        print(json.dumps(summary), flush=True)
        return int(summary['correct'] != 88 or summary['attempted'] != 88 or
                   summary['stable_pairs'] != 44 or summary['threads'] < 88 or bool(summary['affected']))


if __name__ == '__main__':
    raise SystemExit(main())
