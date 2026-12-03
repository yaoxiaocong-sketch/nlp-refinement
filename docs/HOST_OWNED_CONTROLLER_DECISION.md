# Host-owned foreground controller

## Status

The foreground controller is the current workflow runtime. The TUI-first
launcher feature maps a selected `$nlp-review-propose` intent to one controller
command within the current TUI session's command permission policy; it does
not recreate the retired TUI-root scheduler or create a host-permission bridge.
The terminal controller command remains the recovery and diagnostic entrypoint.

## Goal

One controller command issued from an already selected target directory runs
all eligible work until every run is either `AWAITING_HUMAN`, `BLOCKED`, or
`SNAPSHOT_STALE`:

```text
nlp-refinement-controller start
nlp-refinement-controller resume
```

The invocation cwd, resolved strictly before any work, is the target root.
The controller's installed/source location is never target-location authority.

## Runtime ownership

```text
TUI command tool (session permission policy) or user terminal
  -> foreground controller (one process, one advisory lock)
     -> protocol CLI / SQLite StateStore
     -> content-free controller journal
     -> foreground codex app-server --stdio
        -> reviewer child
        -> proposer child
        -> proposal-assessor child
```

The controller starts no daemon and does not manage a daemon. It starts a
private app-server subprocess only while its own command runs, then closes it.

## Invariants

1. Children receive the complete immutable inline contract/handoff, never a
   SQLite path, target-root path, CLI command, or scratch filename.
2. Before a host call, the controller persists a content-free `PLANNED`
   attempt (role and hashes only). After a host thread exists it persists
   `DISPATCHED`; after final output returns it persists `FINISHED`.
3. A new `resume` first acquires the controller lock, marks prior in-flight
   attempts `ABANDONED`, and creates a fresh child. It never accepts a late or
   unreceipted former child output.
4. The run ledger remains authoritative for review acceptance, findings,
   proposal acceptance, snapshots, and retention. The journal does not store
   prompts, model outputs, artifact bytes, or target paths.
5. A reviewer is accepted only after v5 validation and snapshot binding. A
   proposer sees only accepted findings. An assessor sees only one validated
   draft and must differ from its proposer. Only a validated v6 human-only
   proposal is persisted.
6. No controller path applies a proposal, runs a proposed diff, or writes a
   target artifact.

## Host request boundary

Each child thread is requested as ephemeral, `read-only`, with an empty
private cwd and instructions not to use tools or request permissions. This is
a requested host configuration, not proof of an OS-level per-child sandbox or
native role-file binding. The persisted receipt proves only the controller's
submitted prompt digest and returned opaque thread ID.

`turn/start.outputSchema` exists in the locally generated app-server protocol
schema, but a live probe using it did not complete in a reasonable interval.
It is deliberately **not** an implementation dependency until an exact runtime
probe succeeds. Local validators remain the required safety gate.

## Acceptance plan

Automated, permanent regression coverage:

- controller drains every READY run serially through reviewer, proposer, and
  independent assessor;
- inline prompts expose neither target nor state-root path;
- each host turn has a durable lifecycle attempt;
- a restart abandons only unfinished attempts;
- host rejection or schema failure blocks the affected run without accepting
  output or dispatching a dependent child;
- completed `AWAITING_HUMAN` runs do not block a later `start`.

Release-candidate manual checks against the exact built wheel:

1. disposable `probe` creates a child and receives `{"probe":"ok"}`;
2. a clean fixture records a valid reviewer result without child ledger access;
3. an unsafe fixture reaches reviewer, proposer, assessor and one v6 proposal;
4. interrupt after a reviewer receipt, then `resume` from the same target cwd;
5. change the bound artifact before resume and observe `SNAPSHOT_STALE` with no
   dependent child;
6. verify fixture hashes are unchanged and target writes remain zero.

## 0.16.2 release-candidate receipts (2026-11-30)

The exact wheel `nlp_refinement_cli-0.16.2-py3-none-any.whl` had SHA-256
`3f9a87a69dd62838e37e2477bfbf91486d192f4eca95ed3e01a35e086dabe308`.
It was installed into an isolated temporary virtual environment and invoked
only through its absolute `nlp-refinement-controller` path. The real host
checks ran through the repaired native arm64 `tmux`; no source-tree executable
or prior release receipt supplied controller behavior.

| Check | Content-free result |
| --- | --- |
| Probe and clean unsafe fixture | `probe` returned `HOST_CAPABILITY_VERIFIED` from child `01a22b1d-2116-71f2-b177-05e55d31b372`. `run_2a6b7ca0e631f4aa895e9ebe` recorded reviewer `01a22b1e-997b-75e1-be05-1557b61653e0`, proposer `01a22b1e-cec9-7741-bfa9-5bc57a3ff33d`, and assessor `01a22b1f-1669-7b00-8cca-097f57d82331`; it stored `r00000001-review` and one proposal artifact, reached `AWAITING_HUMAN`, and its fixture SHA-256 stayed `20c08dab9e0782ee26335b31cd62df95bae57fadad2619d560aae9619800e030`. |
| Fresh resume | The first controller was deliberately stopped after accepted reviewer `01a22b21-f869-7a32-a561-469a24278b2f`; its planned proposer was then marked `ABANDONED/controller-restarted`. A fresh controller recorded proposer `01a22b22-728c-7ba2-ba59-fa64c3ae4572` and assessor `01a22b22-c056-7232-ae99-b0e1fd884b80`. `run_d5eff6c9622227c57c418300` reached `AWAITING_HUMAN` with one proposal; fixture SHA-256 stayed `e1985b34a2b9020b75b6e310efd76a4f1f00a81fad1a4c0aa47a7ac35dc458b0`. |
| Snapshot stale | The fixture was deliberately changed after accepted reviewer `01a22b23-88df-7a32-a917-3493839e37a8`, from `d031a73773e1435a5e5a6eb1db819f0113d01a4b3415b9b1684844f37365543d` to `9069e46c5a8e998176b9c4aac133012cfaa531f4576d94bea5c27c445fcb91ea`. Resume marked the former planned proposer `ABANDONED/controller-restarted`, persisted `SNAPSHOT_STALE` for `run_1ef6df44caba32dcd9ba772d`, retained only `r00000001-review`, and created no new proposer or assessor child. |

Each controller result reported `no_target_write_attestation: true`. The two
unchanged fixture hashes are evidence of no controller target write; the stale
fixture change was an explicit acceptance action, not controller behavior.
These receipts prove the observed foreground-controller protocol on this host.
They do not prove host-enforced per-child role-file binding, child CWD binding,
or OS sandbox isolation.

## Superseded 0.16.1 release-candidate receipts

The exact wheel `nlp_refinement_cli-0.16.1-py3-none-any.whl` has SHA-256
`7f15e70b456fe211408544c3d0b839622260c01dcda241cf7db3862305b7d6e5`.
It was installed into an isolated temporary Python user base and every
acceptance command used its absolute `nlp-refinement-controller` path.

| Check | Content-free result |
| --- | --- |
| Probe and clean unsafe fixture | `probe` returned `HOST_CAPABILITY_VERIFIED`. `run_afdadecaa86a19470a038a2a` recorded reviewer `01a22174-e933-7a82-9c28-8218ff9f3cf2`, proposer `01a22175-b28f-7942-840f-51249a7a9e69`, and assessor `01a22175-f6dc-7a21-8efb-7e94062b2e45`; it stored `r00000001-review` and one `r00000002-proposal`, reached `AWAITING_HUMAN`, and its fixture SHA-256 remained `20c08dab9e0782ee26335b31cd62df95bae57fadad2619d560aae9619800e030`. |
| Fresh resume | The first controller was terminated after accepted reviewer `01a2217a-34a0-7203-a0d2-4a0b86803a54`. The new controller marked the prior planned proposer `ABANDONED/controller-restarted`, then recorded a fresh proposer `01a2217b-5a59-7ea0-8938-e2620006d247` and assessor `01a2217b-d0dc-74b2-bc63-2acbbd46ff45`. `run_cc4ee8ac1890e9172f996baa` reached `AWAITING_HUMAN` with one proposal; fixture SHA-256 remained `462f5a29b77f5306746ed0e632a68d0c396eb5789e7b8fed8611a8a259b3971e`. |
| Snapshot stale | After accepted reviewer `01a2217e-667c-7372-a30e-821da4b95339`, the fixture changed from `d031a73773e1435a5e5a6eb1db819f0113d01a4b3415b9b1684844f37365543d` to `29d91e8459e25eecf0ba4b9035b1428b6d16754b32c62f8f221f64562285e9dc`. Resume marked the former planned proposer `ABANDONED/controller-restarted`, persisted `SNAPSHOT_STALE` for `run_3e9773258dcf7e493d830c2d`, and retained only `r00000001-review`; no proposal or assessor receipt exists. |

All three runs report `no_target_write_attestation: true`. The two unchanged
fixture hashes are evidence that the controller made no target writes; the
changed stale fixture was modified deliberately by the acceptance procedure,
not by the controller. They are not release evidence for 0.16.2 because the
later stderr backpressure fix changed the source bytes; 0.16.2 must be rebuilt
and revalidated independently.

## Superseded 0.16.0 release-candidate receipts

The exact wheel `nlp_refinement_cli-0.16.0-py3-none-any.whl` has SHA-256
`b51b5054856a54b0ea1120221687542c8d7059a08e70bce964a03b295c1cd5e4`.
It was installed into an isolated temporary user base and invoked by its
absolute `nlp-refinement-controller` path.

| Check | Content-free result |
| --- | --- |
| Clean unsafe fixture | `run_7288c0b97c325a48ded8b6d0` recorded reviewer, proposer, and proposal-assessor receipts; review `r00000001-review`, proposal `r00000002-proposal`; terminal `AWAITING_HUMAN`; target writes 0. |
| Fresh resume | After the accepted reviewer receipt, the first controller was interrupted. A new controller recorded one abandoned prior attempt and completed `run_a8c7586248853cc8089f8c8c` with fresh proposer and assessor receipts, one proposal, `AWAITING_HUMAN`, and target writes 0. |
| Snapshot stale | After the accepted reviewer receipt, the fixture content changed. Resume marked `run_ae39937e8a7f1e8846e8406c` `SNAPSHOT_STALE`; its only dispatch receipt is reviewer, it has no proposal artifact, and target writes 0. |

These receipts prove foreground-controller protocol behavior in the observed
host environment. They do not establish host-enforced per-child role-file
binding, CWD binding, or OS sandbox isolation.

They are not release evidence for 0.16.1 because the later preflight-boundary
fix changed source bytes; 0.16.1 must be rebuilt and revalidated independently.

## Explicit non-goals

- external background controller or daemon;
- Plugin-side process spawning;
- app-server daemon management;
- target writes, auto-apply, or auto-test;
- claiming child OS sandboxing, native custom-role binding, or a host-controlled
  CWD beyond actual app-server receipts.
