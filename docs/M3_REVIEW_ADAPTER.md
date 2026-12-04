# M3 Review Phase Adapter

> **Status:** current low-level review-adapter reference. The TUI workflow
> sends an inline judgment contract and records a locally materialized v6 result.

## Boundary

The batch reviewer returns `review-judgment/v2` without a fingerprint. After checking the closed schema and literal evidence against the dispatched snapshot, the root computes each fingerprint as SHA-256 over the compact UTF-8 JSON array below (no ASCII escaping, whitespace separators, or text normalization).

```text
["snapshot-finding/v2", artifact_relative_path, snapshot_hash, category, invariant_id, evidence]
```

An identical tuple in the same result rejects the phase. Explanatory wording, finding order and attempt ID do not enter the digest. A different quote or invariant produces a different key even when a human considers the underlying concerns equivalent. The receipt records the scheme and the digest of the original model response. The accepted review contains the local fingerprints.

The low-level adapter also accepts a pre-materialized v6 result through:

```sh
nlp-refinement review --run-id <run-id> \
  --review-result-file <result.json> --observed-snapshot-hash <sha256> \
  --redaction-status caller-attested-redacted
```

The adapter validates the strict v6 result schema before writing. Every finding
must declare `category` and `evidence_plane`. It records the
submitted JSON as a review artifact, creates structured findings, and
transitions `READY -> REVIEWING -> TRIAGING`. It does not call tools found in
the review result or in the target artifacts.

Each category limits which evidence planes can support the finding. See [the taxonomy](M6_FINDING_TAXONOMY.md).

Those state transitions, the artifact, and all finding changes are one SQLite
transaction. A rejected planned finding rolls the whole review phase back to
its original READY run rather than leaving an intermediate REVIEWING state.

## Deduplication and stopping evidence

The adapter owns IDs and writes. It assigns `F-001`, `F-002`, and so on;
the external reviewer cannot pick them. A matching fingerprint for an **open**
finding increments `repeat_count`, records a new review-artifact reference, and
updates `last_probe`. Severity, gate, invariant, evidence plane,
and category must exactly match the existing finding, otherwise the input is
rejected before any state transition.

The second duplicate with the same probe is reported as a
`NO_MATERIAL_DELTA` candidate. M3 deliberately does not set that terminal
outcome: a later integrity gate must still consider the finding, its evidence,
high-risk assumptions, and acceptance traces.

M3 deduplicates exact fingerprints only. It cannot prove that differently
worded concerns are semantically identical, and treats a directly imported v6
fingerprint as untrusted structured input. A later independent review or
reclassification phase must provide that stronger semantic evidence.

## Evidence boundary

Tests prove local parsing, durable recording, deduplication, conflict rejection,
snapshot safety inherited from M1, and that injection-like text is stored as
data. They do not prove the reviewer was independent, the prompt was followed,
that evidence is true, or that a real Codex host invoked this adapter.
