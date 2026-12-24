"""Process-isolated fixed regression. Only the parent accepts and persists pair receipts."""
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import os
import time
from unittest.mock import patch


def evaluate(dest, job, fingerprint):
    import verify_v12 as gate
    if gate.runtime_id() != fingerprint:
        raise RuntimeError("test runtime changed")
    meter = gate.Meter()
    calls = []
    start = time.monotonic()
    result = dict(stage=job[0], key=job[1], calls=calls, runtime=fingerprint)
    with patch.object(gate.cli, "subprocess", meter):
        try:
            result['scores'] = gate.run_cases(dest, True, jobs=[job], receipts=calls)
        except RuntimeError as exc:
            if exc.args[:1] != ('Live transport failed',):
                raise
            result['transport'] = dict(repetition=exc.args[3], code=exc.args[4], routing_reason=exc.args[5])
    result.update(seconds=time.monotonic()-start, usage=dict(meter.totals))
    return result


def save(folder, name, record):
    temp = folder / (name + '.part')
    with temp.open('x') as stream:
        json.dump(record, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(folder / (name + '.json'))


def aggregate(records, expected, fingerprint):
    observed = set()
    threads = set()
    summary = dict(correct=0, stable_pairs=0, attempted=0, affected=[], transport_failures=[])
    for row in records:
        identity = row['stage'], row['key']
        if row['runtime'] != fingerprint or identity in observed or identity not in expected:
            raise ValueError('unexpected or repeated fixed case')
        observed.add(identity)
        for call in row['calls']:
            if not call['thread'] or call['thread'] in threads:
                raise ValueError('duplicate model thread')
            threads.add(call['thread'])
        if 'transport' in row:
            summary['transport_failures'].append([*identity, row['transport']])
            summary['affected'].append([*identity, 'transport'])
            continue
        scores = row['scores']
        if (scores['attempted'] != 2 or scores['threads'] != len(row['calls'])
                or {c['repetition'] for c in row['calls']} != {0, 1}):
            raise ValueError('incomplete pair')
        for k in ('correct', 'stable_pairs', 'attempted'):
            summary[k] += scores[k]
        summary['affected'].extend(scores['affected'])
    if observed != expected:
        raise ValueError('missing cases')
    return dict(summary, threads=len(threads))


def run_fixed(dest, folder, jobs):
    import verify_v12 as gate
    fingerprint = gate.runtime_id()
    expected = {(j[0], j[1]) for j in jobs}
    if len(expected) != 44 or len(jobs) != 44:
        raise ValueError('invalid fixed suite')
    folder.mkdir(mode=0o700)
    records = []
    with ProcessPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(evaluate, dest, job, fingerprint): i for i, job in enumerate(jobs)}
        for future in as_completed(futures):
            index = futures[future]
            row = future.result()
            save(folder, f"pair-{index:02}", row)
            records.append(row)
            for label, usage in row['usage'].items():
                gate.cli.subprocess.totals[label].update(usage)
            print(f"Fixed regression {len(records)}/44, pair {index+1}, "
                  f"correct={row.get('scores', {}).get('correct', 'blocked')}", flush=True)
    summary = aggregate(records, expected, fingerprint)
    save(folder, 'summary', summary)
    return summary


def interrupted_jobs(records, jobs, fingerprint):
    """Only restart pairs that have no verdict due to host transport. Never replace a score."""
    aggregate(records, {(j[0], j[1]) for j in jobs}, fingerprint)
    retry = []
    for i, (row, job) in enumerate(zip(records, jobs, strict=True)):
        if (row['stage'], row['key']) != job[:2]:
            raise ValueError('changed case order')
        if 'transport' in row:
            if ('scores' in row or row['transport']['code'] not in
                    ('codex-process-timeout', 'codex-workspace-routing-failed')):
                raise ValueError('not a recoverable host interruption')
            retry.append(i)
    return retry
