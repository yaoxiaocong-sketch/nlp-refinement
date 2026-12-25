"""Offline behavioral lint for retrieval and evidence continuity across real controller packets."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]

# Explicit IDs prevent deletion or renaming from silently reducing coverage.
REQUIRED = {
    "retrieval": (
        "test_interface_evidence.OptionFlow.test_definitions_and_calls_displace_unrelated_same_name_fields",
        "test_interface_evidence.InterfaceCoverage.test_consumer_survives_noisy_members_and_late_option",
        "test_named_handoff.NamedHandoff.test_alias_is_only_resolved_when_unique_and_index_complete",
        "test_evidence_continuity.OptionLookup.test_named_source_without_flag_or_self_reference",
        "test_batch_workflow.BatchTests.test_named_contract_precedes_candidate_without_shared_field",
        "test_batch_workflow.BatchTests.test_linked_guard_is_visible_and_snapshot_bound_before_b",
        "test_batch_workflow.BatchTests.test_project_fallback_uses_eligible_sources_only_and_bounds_repeated_requests",
        "test_evidence_continuity.OptionLookup.test_named_file_and_caller_outrank_unrelated_identical_symbols",
        "test_evidence_continuity.OptionLookup.test_literal_and_consumer_precede_broad_hits_across_whole_index",
        "test_evidence_continuity.OptionLookup.test_fresh_verifier_leads_precede_deferred_broad_hits",
        "test_evidence_continuity.OptionLookup.test_multi_option_fairness_and_specific_budget_reason",
    ),
    "handoff": (
        "test_proposal_schema.ProposalSchemaTests.test_scoring_depends_on_the_actual_draft_per_member_and_finding",
        "test_batch_workflow.BatchTests.test_proposal_structure_enforced_without_repairing_invalid_json",
        "test_codex_exec.TransportTests.test_decision_rule_is_shared_and_required",
        "test_proposal_independence.ProposalIndependence.test_upstream_suggestion_is_not_an_execution_contract",
        "test_named_handoff.NamedHandoff.test_named_contract_survives_no_shared_symbols",
        "test_v12_workflow.Workflow.test_scope_metadata_survives_pending_and_matches_dispatch",
        "test_defect_verification.DefectAdmissionTests.test_contract_role_must_be_bound_independently_in_b_and_c",
        "test_evidence_continuity.ProofHandoff.test_recovered_claim_passes_independently_quoted_code_to_both_stages",
        "test_evidence_continuity.OptionLookup.test_reject_unbound_proof_before_forwarding",
        "test_batch_workflow.BatchTests.test_authorized_source_staleness_blocks_resume_before_proposal",
        "test_batch_workflow.BatchTests.test_project_counterevidence_rechecks_sources_and_reopens_on_change",
        "test_batch_workflow.BatchTests.test_cross_file_review_uses_both_snapshots_through_final_report",
    ),
}


def check():
    errors = []
    for group, names in REQUIRED.items():
        for name in names:
            suite = unittest.TestLoader().loadTestsFromName(name)
            result = unittest.TestResult()
            suite.run(result)
            if (result.testsRun != 1 or not result.wasSuccessful()
                    or result.skipped or result.expectedFailures):
                errors.append(f"evidence/{group} failed or missing: {name}")
    return errors


if __name__ == "__main__":
    problems = check()
    for issue in problems:
        print(issue, file=sys.stderr)
    if not problems:
        print("Evidence retrieval and handoff checks passed.")
    raise SystemExit(int(bool(problems)))
