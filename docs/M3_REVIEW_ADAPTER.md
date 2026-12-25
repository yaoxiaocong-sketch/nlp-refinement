# M3 Review Phase Adapter

> **Status:** current low-level review-adapter reference. The TUI workflow
> sends an inline judgment contract and records a locally materialized v6 result.

## Boundary

The controller materializes each review from `review-judgment/v3`. It checks
the fields and literal quotes against the dispatched snapshots. The reviewer
does not assign fingerprints. For a single source, [the adapter](../nlp_refinement/review_adapter.py)
hashes the following compact UTF-8 JSON array with SHA-256.

```text
["snapshot-finding/v2", artifact_relative_path, snapshot_hash, category, invariant_id, evidence]
```

With multiple sources the scheme becomes `snapshot-finding-with-sources/v1`.
The adapter appends a sorted list of triples containing each relative path,
snapshot hash and quote. Changing a supporting quote can therefore change
the fingerprint. An identical fingerprint repeated in one result is rejected.

[Batch acceptance](../nlp_refinement/batch_workflow.py) calls `ingest_review`
internally after verification. The public entry point is
`nlp-refinement-controller start`. There is no public result import command.
The adapter validates the v6 result, including the permitted combinations of
[category and evidence plane](M6_FINDING_TAXONOMY.md). It records the artifact,
findings and transitions from `READY` through `REVIEWING` to `TRIAGING` in
one transaction. A rejected finding rolls back the phase.

## Deduplication and stopping evidence

The adapter assigns file-local IDs such as `F-001`. A matching fingerprint
for an open finding increments `repeat_count` and updates `last_probe`.
Severity, gate, invariant, evidence plane, category, evidence confidence,
impact scope and claim status must match. A closed finding or a conflicting
classification blocks the write.

If the probe matches the previous probe and the updated repeat count is
at least two, the adapter reports a `NO_MATERIAL_DELTA` candidate. It leaves
the terminal decision open. Fingerprint equality alone cannot establish
semantic equivalence between differently worded concerns.

## Evidence boundary

Tests prove local parsing, durable recording, deduplication, conflict rejection,
snapshot safety inherited from M1, and that injection-like text is stored as
data. They do not prove the reviewer was independent, the prompt was followed,
that evidence is true, or that a real Codex host invoked this adapter.
