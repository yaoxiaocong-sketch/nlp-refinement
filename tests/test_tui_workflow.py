from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest

from nlp_refinement import codex_exec
from nlp_refinement.refine import project_identity, project_key
from nlp_refinement.review_adapter import ingest_review
from nlp_refinement.patch_proposal_adapter import (
    PatchProposalInputError,
    ingest_patch_proposal,
    validate_patch_proposal,
)
from nlp_refinement.state_store import FindingRuleError, StateStore, validate_finding_assessment
from nlp_refinement.tui_workflow import (
    SnapshotStaleError,
    WorkflowStateError,
    WorkflowValidationError,
    _generate_unified_diff,
    build_child_contract,
    build_proposal_handoff,
    build_proposal_assessment_handoff,
    build_reviewer_handoff,
    compose_assessed_v6_proposal,
    find_resumable_locators,
    find_resumable_batches,
    proposal_draft_hash,
    validate_proposal_assessment,
    validate_proposal_draft,
    workflow_disposition,
)


ROOT = Path(__file__).resolve().parents[1]


def _run(run_id: str, key: str, snapshot: str) -> dict[str, object]:
    return {
        "schema_version": "tui-ledger/v1",
        "run_id": run_id,
        "project_key": key,
        "target_snapshot_hash": snapshot,
        "current_snapshot_hash": snapshot,
        "state": "DRAFT",
        "outcome": "IN_PROGRESS",
        "revision": 0,
        "retention_policy_version": "tui-ledger/v1",
    }


class TuiWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name) / "project"
        self.root.mkdir()
        self.artifact = self.root / "AGENTS.md"
        self.artifact.write_text("# fixture artifact\n", encoding="utf-8")
        self.snapshot = hashlib.sha256(self.artifact.read_bytes()).hexdigest()
        self.store = StateStore(Path(self.temporary_directory.name) / "state.db")
        self.store.initialize()
        identity, _ = project_identity(self.root, None)
        self.project_key = project_key(identity)
        self.run_id = "run_aaaaaaaaaaaa"
        self.batch_id = "batch_aaaaaaaaaaaa"
        self.store.create_batch_with_ready_children(
            {"batch_id": self.batch_id, "project_key": self.project_key, "inventory_hash": "b" * 64},
            [
                (
                    _run(self.run_id, self.project_key, self.snapshot),
                    {
                        "batch_id": self.batch_id,
                        "relative_path": "AGENTS.md",
                        "project_identity": identity,
                        "identity_mode": "resolved-path",
                        "review_intent": "system-default-nl-artifact-review",
                    },
                    "AGENTS.md",
                )
            ],
            now=1_000,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _accept_review(self) -> dict[str, object]:
        review = json.loads((ROOT / "fixtures/v6/review-result.json").read_text(encoding="utf-8"))
        return ingest_review(
            self.store,
            self.run_id,
            review,
            self.snapshot,
            "caller-attested-redacted",
            now=1_001,
        )

    @staticmethod
    def _as_v2_edit_intent(draft: dict[str, object], handoff: dict[str, object]) -> dict[str, object]:
        proposal = draft["proposals"][0]
        proposal.pop("unified_diff", None)
        proposal["target_reference"] = handoff["artifact_relative_path"]
        proposal["exact_old_text"] = handoff["artifact_model_view"]
        proposal["replacement_text"] = handoff["artifact_model_view"] + "# replacement\n"
        draft["schema_version"] = "proposal-draft/v2"
        return draft

    def test_child_contracts_are_closed_and_derived_from_the_phase_validators(self) -> None:
        proposer = build_child_contract("proposer")
        self.assertEqual(proposer["output_schema"], "proposal-intent/v2")
        self.assertEqual(set(proposer["top_level_fields"]),
                         {"schema_version", "summary", "no_target_write_attestation", "proposals"})
        fields = set(proposer["collection_item_fields"]["proposals"])
        self.assertTrue({"finding_id", "exact_old_text", "replacement_text", "additional_target_invariants"} <= fields)
        self.assertFalse(fields & {"target_reference", "causal_evidence_refs", "unified_diff", "authorization_basis"})
        assessor = build_child_contract("proposal-assessor")
        self.assertEqual(assessor["output_schema"], "assessment-judgment/v4")
        self.assertEqual(set(assessor["top_level_fields"]), {"schema_version", "assessments"})
        self.assertEqual(set(assessor["common_assessment_fields"]), {"finding_id", "scores", "premise_status"})
        self.assertEqual(assessor["additional_required_fields_by_premise"], {
            "supported": ["reason", "recommendation"], "unresolved": ["fact_to_verify"],
            "contradicted": ["contradicting_evidence"],
        })
        reviewer = build_child_contract("reviewer")
        self.assertEqual(reviewer["contract_version"], "tui-child-contract/v14")
        guidance = " ".join(reviewer["semantic_requirements"])
        for boundary in ("delegates a check", "action the reader must take", "preserves behavior"):
            self.assertIn(boundary, guidance)
        self.assertEqual(reviewer["output_schema"], "review-judgment/v3")
        self.assertIn("findings", reviewer["collection_item_fields"])
        review_schema = json.loads(
            (ROOT / "nlp_refinement/resources/schemas/v6/review-result.schema.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(reviewer["top_level_fields"]), set(review_schema["properties"]))
        self.assertEqual(
            set(reviewer["collection_item_fields"]["findings"]),
            set(review_schema["properties"]["findings"]["items"]["properties"]) - {"fingerprint"} | {"supporting_quotes", "claim_kind"},
        )
        self.assertEqual(
            reviewer["top_level_literal_fields"],
            {"schema_version": "review-judgment/v3", "phase_name": "review"},
        )
        constraints = reviewer["field_constraints"]["findings"]
        self.assertNotIn("fingerprint", constraints["nonempty_string_fields"])
        self.assertEqual(
            set(constraints["enum_fields"]),
            {
                "origin_severity", "effective_gate", "evidence_plane",
                "category", "evidence_confidence", "impact_scope", "claim_status",
            },
        )
        allowed = constraints["allowed_evidence_by_category"]
        self.assertEqual(len(allowed), 12)
        self.assertEqual(allowed["reference_integrity"], ["static"])
        self.assertEqual(allowed["semantic_workflow"], ["static", "hybrid"])
        self.assertEqual(allowed["instruction_adherence"], ["runtime", "hybrid"])
        self.assertIn("P0 requires direct or corroborated evidence", guidance)
        with self.assertRaisesRegex(WorkflowStateError, "unsupported child role"):
            build_child_contract("repairer")

    def test_reviewer_gate_table_matches_root_for_every_severity_and_gate(self):
        contract = build_child_contract("reviewer")
        findings = contract["field_constraints"]["findings"]
        expected = {
            "P0": ["blocking"],
            "P1": ["blocking", "needs-user-decision"],
            "P2": ["needs-user-decision", "recordable-risk"],
            "P3": ["recordable-risk"],
        }
        self.assertEqual(findings["allowed_gates_by_severity"], expected)
        for severity in findings["enum_fields"]["origin_severity"]:
            for gate in findings["enum_fields"]["effective_gate"]:
                with self.subTest(severity=severity, gate=gate):
                    args = (severity, gate, "static", "E2-direct", "single-artifact", "direct-static")
                    if gate in expected[severity]:
                        validate_finding_assessment(*args)
                    else:
                        with self.assertRaises(FindingRuleError) as rejected:
                            validate_finding_assessment(*args)
                        self.assertEqual(rejected.exception.field, "effective_gate")
        for method in ("产生它的上一步", "缺失时指出",
                       "校验对象与实际对象"):
            self.assertIn(method, codex_exec.reviewer_instructions())
            self.assertNotIn(method, codex_exec.role_instructions("proposer"))
            self.assertNotIn(method, " ".join(contract["semantic_requirements"]))
            for role in ("proposer", "proposal-assessor"):
                self.assertNotIn(method, " ".join(build_child_contract(role)["semantic_requirements"]))

    def test_patch_proposal_rejects_retired_v5_schema(self) -> None:
        proposal = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        proposal["schema_version"] = "5.0"
        del proposal["review_artifact_id"]
        with self.assertRaises(PatchProposalInputError):
            validate_patch_proposal(proposal)

    def test_ready_run_needs_review(self) -> None:
        run = self.store.get_run(self.run_id)
        self.assertEqual(workflow_disposition(run, [], []), "NEEDS_REVIEW")

    def test_accepted_review_builds_a_draft_and_final_proposal_handoff_from_open_findings(self) -> None:
        accepted = self._accept_review()

        handoff = build_proposal_handoff(self.store, self.root, self.run_id)

        self.assertEqual(handoff["run_id"], self.run_id)
        self.assertEqual(handoff["snapshot_hash"], self.snapshot)
        self.assertEqual(handoff["artifact_relative_path"], "AGENTS.md")
        self.assertEqual(handoff["review_artifact_id"], accepted["artifact_id"])
        self.assertEqual(handoff["open_finding_ids"], ["F-001"])
        self.assertEqual(handoff["proposal_draft_schema"], "proposal-draft/v3")
        self.assertEqual(handoff["final_proposal_schema"], "patch-proposal-result/v6")
        self.assertEqual(handoff["artifact_model_view"], "# fixture artifact\n")
        self.assertEqual([finding["finding_id"] for finding in handoff["validated_findings"]], ["F-001"])
        self.assertEqual(
            handoff["required_target_invariant_by_finding"],
            {"F-001": handoff["validated_findings"][0]["invariant_id"]},
        )

    def test_handoff_stops_when_artifact_snapshot_has_changed(self) -> None:
        self._accept_review()
        self.artifact.write_text("# changed artifact\n", encoding="utf-8")

        with self.assertRaises(SnapshotStaleError):
            build_proposal_handoff(self.store, self.root, self.run_id)

    def test_v6_proposal_requires_exact_review_artifact_binding(self) -> None:
        proposal = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        validate_patch_proposal(proposal)
        proposal["proposals"][0]["causal_evidence_refs"] = ["r99999999-review"]
        with self.assertRaises(PatchProposalInputError):
            validate_patch_proposal(proposal)

    def test_independent_assessment_composes_a_valid_v6_proposal(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        fixture = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        draft = {
            "schema_version": "proposal-draft/v2",
            "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer",
            "summary": fixture["summary"],
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [{key: value for key, value in fixture["proposals"][0].items() if key != "assessment"}],
        }
        draft["proposals"][0]["finding_id"] = handoff["open_finding_ids"][0]
        draft["proposals"][0]["causal_evidence_refs"] = [handoff["review_artifact_id"]]
        source_draft = self._as_v2_edit_intent(draft, handoff)
        array_risks = json.loads(json.dumps(source_draft))
        array_risks["proposals"][0]["known_risks"] = ["runtime remains unverified"]
        with self.assertRaisesRegex(WorkflowStateError, "known_risks must be a non-empty string"):
            validate_proposal_draft(array_risks, handoff)
        duplicate_evidence = json.loads(json.dumps(source_draft))
        duplicate_evidence["proposals"][0]["causal_evidence_refs"] = [
            handoff["review_artifact_id"], handoff["review_artifact_id"],
        ]
        with self.assertRaisesRegex(WorkflowStateError, "evidence must bind exactly"):
            validate_proposal_draft(duplicate_evidence, handoff)
        draft = validate_proposal_draft(source_draft, handoff)
        assessment = {
            "schema_version": "proposal-assessment/v1",
            "phase_name": "proposal-assessment",
            "assessor_id": "tui-native-proposal-assessor",
            "draft_sha256": proposal_draft_hash(draft),
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "assessments": [{
                "finding_id": handoff["open_finding_ids"][0],
                **fixture["proposals"][0]["assessment"],
            }],
        }
        assessment["assessments"][0]["assessor_id"] = "tui-native-proposal-assessor"
        assessment["assessments"][0]["evidence_refs"] = [handoff["review_artifact_id"]]
        validate_proposal_assessment(assessment, draft, handoff)

        final = compose_assessed_v6_proposal(draft, assessment, handoff)

        self.assertEqual(final["schema_version"], "6.0")
        self.assertEqual(final["proposer_id"], "tui-native-proposer")
        self.assertEqual(final["proposals"][0]["assessment"]["assessor_id"], "tui-native-proposal-assessor")
        self.assertIn("unified_diff", final["proposals"][0])
        self.assertNotIn("exact_old_text", final["proposals"][0])
        self.assertNotIn("replacement_text", final["proposals"][0])
        validate_patch_proposal(final)

    def test_assessment_rejects_self_assessment_or_a_different_draft(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        draft = {
            "schema_version": "proposal-draft/v2",
            "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer",
            "summary": "fixture draft",
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [{
                "finding_id": handoff["open_finding_ids"][0],
                "target_reference": "AGENTS.md",
                "exact_old_text": handoff["artifact_model_view"],
                "replacement_text": handoff["artifact_model_view"] + "# replacement\n",
                "rationale": "fixture rationale",
                "target_invariants": [handoff["validated_findings"][0]["invariant_id"]],
                "causal_claim": "fixture causal claim",
                "causal_evidence_refs": [handoff["review_artifact_id"]],
                "authorization_basis": "review-only-human-application",
                "verification_plan": "human checks the proposal",
                "regression_plan": "re-run the fixture",
                "known_risks": "runtime remains unverified",
                "alternatives_considered": "leave the finding open",
                "claims_not_yet_verified": "the diff is not applied",
            }],
        }
        draft = validate_proposal_draft(draft, handoff)
        assessment = {
            "schema_version": "proposal-assessment/v1",
            "phase_name": "proposal-assessment",
            "assessor_id": "tui-native-proposer",
            "draft_sha256": proposal_draft_hash(draft),
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "assessments": [{
                "finding_id": handoff["open_finding_ids"][0],
                "assessor_id": "tui-native-proposer",
                "evidence_refs": [handoff["review_artifact_id"]],
                "scores": {"coverage": 20, "causal": 20, "scope": 15, "verification": 15, "regression": 10, "evidence": 10, "alternatives": 5, "clarity": 5},
                "total_score": 100,
                "recommendation": "recommend",
                "runtime_effectiveness": "unverified",
            }],
        }
        with self.assertRaisesRegex(WorkflowStateError, "distinct from proposer"):
            validate_proposal_assessment(assessment, draft, handoff)
        assessment["assessor_id"] = "tui-native-proposal-assessor"
        assessment["assessments"][0]["assessor_id"] = "tui-native-proposal-assessor"
        assessment["draft_sha256"] = "0" * 64
        with self.assertRaisesRegex(WorkflowStateError, "draft"):
            validate_proposal_assessment(assessment, draft, handoff)
        assessment["draft_sha256"] = proposal_draft_hash(draft)
        assessment["assessments"][0]["evidence_refs"] = [
            handoff["review_artifact_id"], handoff["review_artifact_id"],
        ]
        with self.assertRaisesRegex(WorkflowStateError, "evidence must bind exactly"):
            validate_proposal_assessment(assessment, draft, handoff)

    def test_draft_rejects_edit_text_absent_from_the_snapshot_before_assessment(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        draft = {
            "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer", "summary": "fixture draft",
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [{
                "finding_id": handoff["open_finding_ids"][0], "target_reference": "AGENTS.md",
                "exact_old_text": "absent source text\n",
                "replacement_text": "replacement\n",
                "rationale": "fixture rationale", "target_invariants": ["I-REVIEW"],
                "causal_claim": "fixture causal claim",
                "causal_evidence_refs": [handoff["review_artifact_id"]],
                "authorization_basis": "review-only-human-application",
                "verification_plan": "human checks the proposal",
                "regression_plan": "re-run the fixture", "known_risks": "runtime remains unverified",
                "alternatives_considered": "leave the finding open",
                "claims_not_yet_verified": "the diff is not applied",
            }],
        }
        with self.assertRaises(WorkflowValidationError) as raised:
            validate_proposal_draft(draft, handoff)
        self.assertEqual(raised.exception.diagnostic_code, "edit-old-text-not-found")

    def test_diff_round_trips_end_of_file_bytes(self) -> None:
        cases = (
            ("keep LF", "旧句\n", "新句\n"),
            ("keep missing LF", "旧句", "新句"),
            ("add LF only", "旧句", "旧句\n"),
            ("remove LF only", "旧句\n", "旧句"),
            ("unchanged last line", "旧句\n末行", "新句\n末行"),
            ("CRLF before last line", "标题\r\n旧句", "标题\r\n新句"),
        )
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "AGENTS.md"
            for label, original, expected in cases:
                with self.subTest(label=label):
                    diff = _generate_unified_diff(
                        artifact=original, relative_path=copy.name,
                        old_text=original, replacement_text=expected,
                    ).encode("utf-8")
                    # Apply only to this disposable copy, in both directions so the
                    # original and proposed EOF states each have a byte-level oracle.
                    copy.write_bytes(original.encode("utf-8"))
                    for flags, content in (([], expected), (["--reverse"], original)):
                        applied = subprocess.run(
                            ["git", "apply", "--no-index", "--whitespace=nowarn", *flags, "-"],
                            cwd=directory, input=diff, capture_output=True,
                        )
                        self.assertEqual(applied.returncode, 0, applied.stderr)
                        self.assertEqual(copy.read_bytes(), content.encode("utf-8"))

    def test_draft_rejects_an_ambiguous_or_noop_edit_before_diff_generation(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        fixture = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        draft = {
            "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer", "summary": fixture["summary"],
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [{key: value for key, value in fixture["proposals"][0].items() if key != "assessment"}],
        }
        draft["proposals"][0]["finding_id"] = handoff["open_finding_ids"][0]
        draft["proposals"][0]["causal_evidence_refs"] = [handoff["review_artifact_id"]]
        draft = self._as_v2_edit_intent(draft, handoff)
        draft["proposals"][0]["replacement_text"] = draft["proposals"][0]["exact_old_text"]
        with self.assertRaises(WorkflowValidationError) as raised:
            validate_proposal_draft(draft, handoff)
        self.assertEqual(raised.exception.diagnostic_code, "edit-noop")

        ambiguous = json.loads(json.dumps(draft))
        ambiguous["proposals"][0]["replacement_text"] = "replacement\n"
        ambiguous["proposals"][0]["exact_old_text"] = "repeat\n"
        ambiguous_handoff = json.loads(json.dumps(handoff))
        ambiguous_handoff["artifact_model_view"] = "repeat\nrepeat\n"
        with self.assertRaises(WorkflowValidationError) as raised:
            validate_proposal_draft(ambiguous, ambiguous_handoff)
        self.assertEqual(raised.exception.diagnostic_code, "edit-old-text-ambiguous")

        overlapping_occurrences = json.loads(json.dumps(ambiguous))
        overlapping_occurrences["proposals"][0]["exact_old_text"] = "aaa"
        overlapping_handoff = json.loads(json.dumps(handoff))
        overlapping_handoff["artifact_model_view"] = "aaaa"
        with self.assertRaises(WorkflowValidationError) as raised:
            validate_proposal_draft(overlapping_occurrences, overlapping_handoff)
        self.assertEqual(raised.exception.diagnostic_code, "edit-old-text-ambiguous")

    def test_draft_rejects_overlapping_edit_intents(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        second_finding = dict(handoff["validated_findings"][0])
        second_finding["finding_id"] = "F-SECOND"
        overlapping_handoff = json.loads(json.dumps(handoff))
        overlapping_handoff["validated_findings"].append(second_finding)
        overlapping_handoff["open_finding_ids"].append("F-SECOND")
        overlapping_handoff["required_target_invariant_by_finding"]["F-SECOND"] = second_finding["invariant_id"]
        fixture = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        first = {key: value for key, value in fixture["proposals"][0].items() if key != "assessment"}
        first.pop("unified_diff")
        second = json.loads(json.dumps(first))
        first.update({
            "finding_id": handoff["open_finding_ids"][0],
            "target_reference": handoff["artifact_relative_path"],
            "exact_old_text": "# fixture",
            "replacement_text": "# reviewed",
            "causal_evidence_refs": [handoff["review_artifact_id"]],
        })
        second.update({
            "finding_id": "F-SECOND",
            "target_reference": handoff["artifact_relative_path"],
            "exact_old_text": "# fixture artifact",
            "replacement_text": "# reviewed artifact",
            "causal_evidence_refs": [handoff["review_artifact_id"]],
        })
        draft = {
            "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer", "summary": fixture["summary"],
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [first, second],
        }
        with self.assertRaises(WorkflowValidationError) as raised:
            validate_proposal_draft(draft, overlapping_handoff)
        self.assertEqual(raised.exception.diagnostic_code, "edit-overlap")

    def test_draft_materializes_an_explicit_deletion_without_writing_the_snapshot(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        fixture = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        source_draft = {
            "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer", "summary": fixture["summary"],
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [{key: value for key, value in fixture["proposals"][0].items() if key != "assessment"}],
        }
        source_draft["proposals"][0]["finding_id"] = handoff["open_finding_ids"][0]
        source_draft["proposals"][0]["causal_evidence_refs"] = [handoff["review_artifact_id"]]
        source_draft = self._as_v2_edit_intent(source_draft, handoff)
        source_draft["proposals"][0]["replacement_text"] = ""
        materialized = validate_proposal_draft(source_draft, handoff)
        self.assertIn("--- a/AGENTS.md\n", materialized["proposals"][0]["unified_diff"])
        self.assertEqual(self.artifact.read_text(encoding="utf-8"), handoff["artifact_model_view"])

    def test_draft_rejects_an_invariant_not_linked_to_its_finding_before_assessment(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        draft = {
            "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer", "summary": "fixture draft",
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [{
                "finding_id": handoff["open_finding_ids"][0], "target_reference": "AGENTS.md",
                "exact_old_text": handoff["artifact_model_view"],
                "replacement_text": handoff["artifact_model_view"] + "# replacement\n",
                "rationale": "fixture rationale", "target_invariants": ["I-NOT-LINKED"],
                "causal_claim": "fixture causal claim",
                "causal_evidence_refs": [handoff["review_artifact_id"]],
                "authorization_basis": "review-only-human-application",
                "verification_plan": "human checks the proposal",
                "regression_plan": "re-run the fixture", "known_risks": "runtime remains unverified",
                "alternatives_considered": "leave the finding open",
                "claims_not_yet_verified": "the diff is not applied",
            }],
        }

        with self.assertRaisesRegex(WorkflowStateError, "linked finding invariant"):
            build_proposal_assessment_handoff(draft, handoff)

    def test_draft_requires_the_human_only_authorization_constant(self) -> None:
        self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        fixture = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        draft = {
            "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft",
            "proposer_id": "tui-native-proposer", "summary": fixture["summary"],
            "base_snapshot_hash": handoff["snapshot_hash"],
            "review_artifact_id": handoff["review_artifact_id"],
            "no_target_write_attestation": True,
            "proposals": [{key: value for key, value in fixture["proposals"][0].items() if key != "assessment"}],
        }
        draft["proposals"][0]["finding_id"] = handoff["open_finding_ids"][0]
        draft["proposals"][0]["causal_evidence_refs"] = [handoff["review_artifact_id"]]
        draft = self._as_v2_edit_intent(draft, handoff)
        draft["proposals"][0]["authorization_basis"] = "human-only-but-not-protocol-value"
        with self.assertRaisesRegex(WorkflowStateError, "authorization_basis"):
            validate_proposal_draft(draft, handoff)

    def test_v6_proposal_records_only_when_its_handoff_review_is_finding_evidence(self) -> None:
        accepted = self._accept_review()
        handoff = build_proposal_handoff(self.store, self.root, self.run_id)
        proposal = json.loads((ROOT / "fixtures/v6/patch-proposal-result.json").read_text(encoding="utf-8"))
        proposal["base_snapshot_hash"] = self.snapshot
        proposal["review_artifact_id"] = handoff["review_artifact_id"]
        proposal["proposals"][0]["causal_evidence_refs"] = [handoff["review_artifact_id"]]
        proposal["proposals"][0]["assessment"]["evidence_refs"] = [handoff["review_artifact_id"]]

        forged = json.loads(json.dumps(proposal))
        forged["review_artifact_id"] = "r99999999-review"
        forged["proposals"][0]["causal_evidence_refs"] = ["r99999999-review"]
        forged["proposals"][0]["assessment"]["evidence_refs"] = ["r99999999-review"]
        with self.assertRaises(PatchProposalInputError):
            ingest_patch_proposal(
                self.store,
                self.run_id,
                forged,
                self.snapshot,
                "caller-attested-redacted",
                now=1_002,
            )
        self.assertEqual(
            [artifact["artifact_id"] for artifact in self.store.list_artifacts(self.run_id)],
            [accepted["artifact_id"]],
        )

        recorded = ingest_patch_proposal(
            self.store,
            self.run_id,
            proposal,
            self.snapshot,
            "caller-attested-redacted",
            now=1_003,
        )
        self.assertIsNotNone(recorded["artifact_id"])
        self.assertEqual(workflow_disposition(
            self.store.get_run(self.run_id),
            self.store.list_findings(self.run_id),
            self.store.list_artifacts(self.run_id),
        ), "AWAITING_HUMAN")

    def test_resumable_lookup_is_project_scoped_and_requires_a_choice_when_ambiguous(self) -> None:
        self.assertEqual(find_resumable_batches(self.store, self.root), [self.batch_id])
        other_root = Path(self.temporary_directory.name) / "other-project"
        other_root.mkdir()
        other_identity, _ = project_identity(other_root, None)
        other_key = project_key(other_identity)
        self.store.create_batch_with_ready_children(
            {"batch_id": "batch_bbbbbbbbbbbb", "project_key": other_key, "inventory_hash": "c" * 64},
            [
                (
                    _run("run_bbbbbbbbbbbb", other_key, "d" * 64),
                    {
                        "batch_id": "batch_bbbbbbbbbbbb",
                        "relative_path": "OTHER.md",
                        "project_identity": other_identity,
                        "identity_mode": "resolved-path",
                        "review_intent": "system-default-nl-artifact-review",
                    },
                    "OTHER.md",
                )
            ],
            now=1_002,
        )
        self.assertEqual(find_resumable_batches(self.store, self.root), [self.batch_id])

    def test_resume_locators_recover_the_target_root_without_using_the_host_root(self) -> None:
        located = find_resumable_locators(self.store)

        self.assertEqual(located["unavailable"], [])
        self.assertEqual(len(located["locators"]), 1)
        locator = located["locators"][0]
        self.assertEqual(locator["batch_id"], self.batch_id)
        self.assertEqual(locator["project_key"], self.project_key)
        self.assertEqual(locator["target_project_root"], str(self.root.resolve()))
        self.assertEqual(locator["status"], "READY")
        self.assertEqual(locator["summary"], {
            "selected_count": 1,
            "active_child_count": 1,
            "purged_child_count": 0,
            "by_state": {"READY": 1},
        })

    def test_resume_locators_return_multiple_targets_without_choosing_one(self) -> None:
        other_root = Path(self.temporary_directory.name) / "other-project"
        other_root.mkdir()
        other_identity, _ = project_identity(other_root, None)
        other_key = project_key(other_identity)
        self.store.create_batch_with_ready_children(
            {"batch_id": "batch_bbbbbbbbbbbb", "project_key": other_key, "inventory_hash": "c" * 64},
            [
                (
                    _run("run_bbbbbbbbbbbb", other_key, "d" * 64),
                    {
                        "batch_id": "batch_bbbbbbbbbbbb",
                        "relative_path": "OTHER.md",
                        "project_identity": other_identity,
                        "identity_mode": "resolved-path",
                        "review_intent": "system-default-nl-artifact-review",
                    },
                    "OTHER.md",
                )
            ],
            now=1_002,
        )

        located = find_resumable_locators(self.store)

        self.assertEqual([item["batch_id"] for item in located["locators"]], [
            "batch_bbbbbbbbbbbb", self.batch_id,
        ])
        self.assertEqual({item["target_project_root"] for item in located["locators"]}, {
            str(self.root.resolve()), str(other_root.resolve()),
        })
        self.assertEqual(located["unavailable"], [])

    def test_resume_locator_rejects_a_missing_target_path(self) -> None:
        missing_root = Path(self.temporary_directory.name) / "missing-project"
        missing_identity = f"path:{missing_root}"
        missing_key = project_key(missing_identity)
        self.store.create_batch_with_ready_children(
            {"batch_id": "batch_cccccccccccc", "project_key": missing_key, "inventory_hash": "c" * 64},
            [
                (
                    _run("run_cccccccccccc", missing_key, "d" * 64),
                    {
                        "batch_id": "batch_cccccccccccc",
                        "relative_path": "MISSING.md",
                        "project_identity": missing_identity,
                        "identity_mode": "resolved-path",
                        "review_intent": "system-default-nl-artifact-review",
                    },
                    "MISSING.md",
                )
            ],
            now=1_002,
        )

        located = find_resumable_locators(self.store)

        self.assertEqual([item["batch_id"] for item in located["locators"]], [self.batch_id])
        self.assertEqual(located["unavailable"], [{
            "batch_id": "batch_cccccccccccc",
            "reason": "TARGET_ROOT_UNAVAILABLE",
        }])

    def test_resume_locator_rejects_an_anchor_whose_identity_disagrees_with_the_batch_key(self) -> None:
        other_root = Path(self.temporary_directory.name) / "other-project"
        other_root.mkdir()
        other_identity, _ = project_identity(other_root, None)
        self.store.create_batch_with_ready_children(
            {"batch_id": "batch_dddddddddddd", "project_key": self.project_key, "inventory_hash": "c" * 64},
            [
                (
                    _run("run_dddddddddddd", self.project_key, "d" * 64),
                    {
                        "batch_id": "batch_dddddddddddd",
                        "relative_path": "OTHER.md",
                        "project_identity": other_identity,
                        "identity_mode": "resolved-path",
                        "review_intent": "system-default-nl-artifact-review",
                    },
                    "OTHER.md",
                )
            ],
            now=1_002,
        )

        located = find_resumable_locators(self.store)

        self.assertEqual([item["batch_id"] for item in located["locators"]], [self.batch_id])
        self.assertEqual(located["unavailable"], [{
            "batch_id": "batch_dddddddddddd",
            "reason": "PROJECT_KEY_MISMATCH",
        }])


if __name__ == "__main__":
    unittest.main()
