# M6 Finding Taxonomy

> **Status:** current review-result/v6 taxonomy reference; it is not a
> separate workflow entrypoint or an older-version compatibility layer.

## Scope

The current v6 review protocol covers natural-language-programming artifacts:
manifests, rules, Skills, Agents, Commands, and their fixtures. It does not
review Python, JavaScript, Swift, Shell, database, operating-system, or host
implementation defects as NL findings.

Each finding records its concern family in `category` and the evidence used in `evidence_plane`. The root and reviewer share the category-to-evidence rules.

| Categories | Allowed evidence |
|---|---|
| `format_and_encoding`, `schema_contract`, `layout_and_discovery`, `reference_integrity` | `static` |
| `semantic_workflow`, `safety_and_governance`, `verification_design` | `static`, `hybrid` |
| `load_and_discovery`, `instruction_adherence`, `state_behavior`, `outcome_verification`, `safety_behavior` | `runtime`, `hybrid` |

For example, an unresolved Skill reference uses `reference_integrity` with static evidence. An observation that the host ignored a declared stop rule uses `instruction_adherence` and requires runtime or hybrid evidence.

## Integrity rules

The Coordinator validates the label combination before leasing or writing a
review result. A duplicate fingerprint must retain the original severity,
gate, invariant, evidence plane, and category. A changed label
is rejected rather than treated as a new, lower-priority concern. This keeps
the taxonomy from being used for priority laundering.

The current v6 review protocol has no earlier-version compatibility reader.
Development state is reset rather than migrated or silently reinterpreted.
