from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from nlp_refinement.controller import (
    ControllerRunner,
    HostResult,
    HostTransportError,
    resolve_target_root,
)
from nlp_refinement.controller_journal import ControllerJournal
from nlp_refinement.refine import project_identity, project_key
from nlp_refinement.review_adapter import ingest_review
from nlp_refinement.state_store import StateStore
from nlp_refinement.tui_workflow import build_inline_child_handoff, proposal_draft_hash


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


class FakeTransport:
    def __init__(self, *, fail_first: bool = False) -> None:
        self.fail_first = fail_first
        self.calls: list[tuple[str, str]] = []

    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        self.calls.append((role, prompt))
        if self.fail_first and len(self.calls) == 1:
            raise HostTransportError("host-unavailable")
        if role != "reviewer":
            raise AssertionError(f"unexpected role: {role}")
        return HostResult(
            child_thread_id=f"child-{len(self.calls)}",
            final_text='{"schema_version":"5.0","phase_name":"review","reviewer_id":"fake-reviewer","summary":"No findings.","findings":[]}',
        )


class MissingReviewerFieldTransport:
    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        if role != "reviewer":
            raise AssertionError(f"unexpected role: {role}")
        return HostResult(
            child_thread_id="child-invalid-review",
            final_text='{"schema_version":"5.0","phase_name":"review","reviewer_id":"fake-reviewer","findings":[]}',
        )


class InvalidJsonTransport:
    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        if role != "reviewer":
            raise AssertionError(f"unexpected role: {role}")
        return HostResult(child_thread_id="child-invalid-json", final_text="not valid json: target-secret")


class FailIfCalledTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        del prompt, target_root
        self.calls.append(role)
        raise AssertionError("a stale run must not dispatch a dependent child")


class FindingTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    @staticmethod
    def _packet(prompt: str) -> dict[str, object]:
        body = prompt.split("BEGIN-ROOT-INLINE-HANDOFF\n", 1)[1].split("\nEND-ROOT-INLINE-HANDOFF\n", 1)[0]
        return json.loads(body)

    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        self.calls.append(role)
        packet = self._packet(prompt)
        handoff = packet["phase_handoff"]
        if role == "reviewer":
            return HostResult(
                child_thread_id=f"child-{len(self.calls)}",
                final_text=json.dumps({
                    "schema_version": "5.0", "phase_name": "review", "reviewer_id": "reviewer-a",
                    "summary": "One finding.",
                    "findings": [{
                        "fingerprint": "a" * 64, "origin_severity": "P1", "effective_gate": "blocking",
                        "invariant_id": "I-REVIEW", "last_probe": "probe", "statement": "Finding.",
                        "evidence": "Static evidence.", "recommendation": "Propose a human-only change.",
                        "subject_kind": "nl_artifact", "evidence_plane": "static", "category": "semantic_workflow",
                        "evidence_confidence": "E2-direct", "impact_scope": "single-artifact", "claim_status": "direct-static",
                    }],
                }),
            )
        if role == "proposer":
            finding = handoff["validated_findings"][0]
            original = handoff["artifact_model_view"]
            return HostResult(
                child_thread_id=f"child-{len(self.calls)}",
                final_text=json.dumps({
                    "schema_version": "proposal-draft/v2", "phase_name": "proposal-draft", "proposer_id": "proposer-a",
                    "summary": "Human-only proposal.", "base_snapshot_hash": handoff["snapshot_hash"],
                    "review_artifact_id": handoff["review_artifact_id"], "no_target_write_attestation": True,
                    "proposals": [{
                        "finding_id": finding["finding_id"], "target_reference": handoff["artifact_relative_path"],
                        "exact_old_text": original, "replacement_text": original + "# reviewed\n",
                        "rationale": "Fix the finding for human application.",
                        "target_invariants": [finding["invariant_id"]],
                        "causal_claim": "The proposal addresses the finding.",
                        "causal_evidence_refs": [handoff["review_artifact_id"]],
                        "authorization_basis": "review-only-human-application",
                        "verification_plan": "A human can re-review after application.",
                        "regression_plan": "Run relevant checks after human application.",
                        "known_risks": "Runtime behavior remains unverified.",
                        "alternatives_considered": "Leave the finding unresolved.",
                        "claims_not_yet_verified": "The diff was not applied or tested.",
                    }],
                }),
            )
        if role == "proposal-assessor":
            draft = handoff["proposal_draft"]
            finding_id = draft["proposals"][0]["finding_id"]
            scores = {"coverage": 20, "causal": 20, "scope": 15, "verification": 15, "regression": 10, "evidence": 10, "alternatives": 5, "clarity": 5}
            return HostResult(
                child_thread_id=f"child-{len(self.calls)}",
                final_text=json.dumps({
                    "schema_version": "proposal-assessment/v1", "phase_name": "proposal-assessment",
                    "assessor_id": "assessor-a", "draft_sha256": proposal_draft_hash(draft),
                    "base_snapshot_hash": handoff["snapshot_hash"], "review_artifact_id": handoff["review_artifact_id"],
                    "assessments": [{
                        "finding_id": finding_id, "assessor_id": "assessor-a",
                        "evidence_refs": [handoff["review_artifact_id"]], "scores": scores,
                        "total_score": sum(scores.values()), "recommendation": "recommend",
                        "runtime_effectiveness": "unverified",
                    }],
                }),
            )
        raise AssertionError(f"unexpected role: {role}")


class InvalidEditTransport(FindingTransport):
    """Return a closed-shape draft whose exact source text is deliberately invalid."""

    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        result = super().complete(role=role, prompt=prompt, target_root=target_root)
        if role != "proposer":
            return result
        draft = json.loads(result.final_text)
        draft["proposals"][0]["exact_old_text"] = "absent fixture text\n"
        return HostResult(child_thread_id=result.child_thread_id, final_text=json.dumps(draft))


class SlowNoFindingTransport(FakeTransport):
    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        time.sleep(0.03)
        return super().complete(role=role, prompt=prompt, target_root=target_root)


class ControllerRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.target = self.base / "target"
        self.target.mkdir()
        (self.target / "AGENTS.md").write_text("# fixture\n", encoding="utf-8")
        agents = self.target / ".agents" / "skills" / "example"
        agents.mkdir(parents=True)
        (agents / "SKILL.md").write_text("# fixture skill\n", encoding="utf-8")
        self.store = StateStore(self.base / "state" / "state.db")
        self.store.initialize()
        identity, _ = project_identity(self.target, None)
        self.project_key = project_key(identity)
        children = []
        for index, relative_path in enumerate((".agents/skills/example/SKILL.md", "AGENTS.md"), start=1):
            snapshot = hashlib.sha256((self.target / relative_path).read_bytes()).hexdigest()
            children.append((
                _run(f"run_{index:012d}", self.project_key, snapshot),
                {
                    "batch_id": "batch_controller01",
                    "relative_path": relative_path,
                    "project_identity": identity,
                    "identity_mode": "resolved-path",
                    "review_intent": "system-default-nl-artifact-review",
                },
                relative_path,
            ))
        self.store.create_batch_with_ready_children(
            {"batch_id": "batch_controller01", "project_key": self.project_key, "inventory_hash": "a" * 64},
            children,
            now=1_000,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_resolve_target_root_uses_the_invocation_directory_not_the_controller_path(self) -> None:
        self.assertEqual(resolve_target_root(self.target), self.target.resolve())

    def test_runner_drains_all_ready_runs_without_exposing_state_paths_to_children(self) -> None:
        transport = FakeTransport()
        result = ControllerRunner(self.store, transport, target_root=self.target).run_batch("batch_controller01")

        self.assertEqual(result["controller_status"], "COMPLETE")
        self.assertEqual(result["actionable_run_count"], 0)
        self.assertEqual([role for role, _ in transport.calls], ["reviewer", "reviewer"])
        for _, prompt in transport.calls:
            self.assertNotIn("state-root", prompt)
            self.assertNotIn(str(self.store.database_path.parent), prompt)
        for item in self.store.get_batch("batch_controller01")["items"]:
            self.assertEqual(
                ControllerRunner(self.store, transport, target_root=self.target).disposition(str(item["child_run_id"])),
                "AWAITING_HUMAN",
            )

    def test_runner_emits_a_non_sensitive_heartbeat_while_a_child_turn_is_pending(self) -> None:
        progress: list[dict[str, object]] = []
        result = ControllerRunner(
            self.store,
            SlowNoFindingTransport(),
            target_root=self.target,
            progress=progress.append,
            heartbeat_interval_seconds=0.005,
        ).run_batch("batch_controller01")

        self.assertEqual(result["controller_status"], "COMPLETE")
        self.assertTrue(any(event["event"] == "child-dispatch-started" for event in progress))
        self.assertTrue(any(event["event"] == "child-dispatch-heartbeat" for event in progress))
        self.assertTrue(any(event["event"] == "child-final-received" for event in progress))
        rendered = json.dumps(progress, sort_keys=True)
        self.assertNotIn("fixture skill", rendered)
        self.assertNotIn(str(self.target), rendered)
        self.assertNotIn("state.db", rendered)

    def test_invalid_edit_intent_records_a_specific_content_free_diagnostic(self) -> None:
        result = ControllerRunner(
            self.store, InvalidEditTransport(), target_root=self.target,
        ).run_batch("batch_controller01")

        self.assertEqual(result["controller_status"], "PARTIAL")
        run_id = str(self.store.get_batch("batch_controller01")["items"][0]["child_run_id"])
        diagnostic = next(
            event["payload"] for event in self.store.list_events(run_id)
            if event["event_type"] == "tui-child-output-diagnostic"
        )
        self.assertEqual(diagnostic["stage"], "proposal-draft-contract")
        self.assertEqual(diagnostic["code"], "edit-old-text-not-found")
        self.assertNotIn("absent fixture text", json.dumps(diagnostic, sort_keys=True))

    def test_dispatch_failure_blocks_only_the_failed_run_and_continues_independent_runs(self) -> None:
        transport = FakeTransport(fail_first=True)
        result = ControllerRunner(self.store, transport, target_root=self.target).run_batch("batch_controller01")

        self.assertEqual(result["controller_status"], "PARTIAL")
        self.assertEqual(result["actionable_run_count"], 0)
        items = self.store.get_batch("batch_controller01")["items"]
        self.assertEqual(items[0]["state"], "BLOCKED")
        self.assertEqual(
            ControllerRunner(self.store, transport, target_root=self.target).disposition(str(items[1]["child_run_id"])),
            "AWAITING_HUMAN",
        )

    def test_rejected_reviewer_output_records_a_content_free_structural_diagnostic(self) -> None:
        result = ControllerRunner(
            self.store, MissingReviewerFieldTransport(), target_root=self.target,
        ).run_batch("batch_controller01")

        self.assertEqual(result["controller_status"], "PARTIAL")
        run_id = str(self.store.get_batch("batch_controller01")["items"][0]["child_run_id"])
        events = self.store.list_events(run_id)
        diagnostic = next(event["payload"] for event in events if event["event_type"] == "tui-child-output-diagnostic")
        self.assertEqual(diagnostic["receipt_schema"], "tui-child-output-diagnostic/v1")
        self.assertEqual(diagnostic["role"], "reviewer")
        self.assertEqual(diagnostic["stage"], "review-contract")
        self.assertEqual(diagnostic["code"], "missing-fields")
        self.assertEqual(diagnostic["missing_required_fields"], ["summary"])
        self.assertEqual(diagnostic["unexpected_field_count"], 0)
        self.assertNotIn("raw_output", diagnostic)
        self.assertNotIn("error", diagnostic)

    def test_invalid_json_records_no_child_content_in_its_diagnostic(self) -> None:
        ControllerRunner(self.store, InvalidJsonTransport(), target_root=self.target).run_batch("batch_controller01")

        run_id = str(self.store.get_batch("batch_controller01")["items"][0]["child_run_id"])
        events = self.store.list_events(run_id)
        diagnostic = next(event["payload"] for event in events if event["event_type"] == "tui-child-output-diagnostic")
        self.assertEqual((diagnostic["stage"], diagnostic["code"]), ("json-decode", "invalid-json"))
        self.assertEqual(diagnostic["missing_required_fields"], [])
        self.assertEqual(diagnostic["unexpected_field_count"], 0)
        self.assertNotIn("target-secret", json.dumps(diagnostic, sort_keys=True))

    def test_final_proposal_ingest_failure_is_not_mislabeled_as_an_assessment_failure(self) -> None:
        with patch("nlp_refinement.controller.ingest_patch_proposal", side_effect=ValueError("rejected")):
            ControllerRunner(self.store, FindingTransport(), target_root=self.target).run_batch("batch_controller01")

        run_id = str(self.store.get_batch("batch_controller01")["items"][0]["child_run_id"])
        events = self.store.list_events(run_id)
        diagnostic = next(event["payload"] for event in events if event["event_type"] == "tui-child-output-diagnostic")
        self.assertEqual((diagnostic["stage"], diagnostic["code"]), ("final-proposal-ingest", "contract-rejected"))

    def test_runner_completes_reviewer_proposer_assessor_chain_before_advancing(self) -> None:
        transport = FindingTransport()
        result = ControllerRunner(self.store, transport, target_root=self.target).run_batch("batch_controller01")

        self.assertEqual(result["controller_status"], "COMPLETE")
        self.assertEqual(result["actionable_run_count"], 0)
        self.assertEqual(
            transport.calls,
            ["reviewer", "proposer", "proposal-assessor", "reviewer", "proposer", "proposal-assessor"],
        )
        for item in self.store.get_batch("batch_controller01")["items"]:
            self.assertEqual(
                ControllerRunner(self.store, transport, target_root=self.target).disposition(str(item["child_run_id"])),
                "AWAITING_HUMAN",
            )

    def test_resume_marks_changed_artifact_snapshot_stale_before_proposer_dispatch(self) -> None:
        run_id = str(self.store.get_batch("batch_controller01")["items"][0]["child_run_id"])
        reviewer_transport = FindingTransport()
        reviewer_packet = build_inline_child_handoff(
            role="reviewer", store=self.store, project_root=self.target, run_id=run_id,
        )
        review = json.loads(reviewer_transport.complete(
            role="reviewer", prompt=str(reviewer_packet["prompt"]), target_root=self.target,
        ).final_text)
        ingest_review(
            self.store,
            run_id,
            review,
            str(reviewer_packet["phase_handoff"]["snapshot_hash"]),
            "caller-attested-redacted",
            now=2_000,
        )
        artifact = self.target / ".agents" / "skills" / "example" / "SKILL.md"
        artifact.write_text("# changed after review\n", encoding="utf-8")

        transport = FailIfCalledTransport()
        result = ControllerRunner(self.store, transport, target_root=self.target)._drain_run(run_id)

        self.assertEqual(result, "SNAPSHOT_STALE")
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.store.get_run(run_id)["state"], "SNAPSHOT_STALE")
        self.assertEqual(
            ControllerRunner(self.store, transport, target_root=self.target).disposition(run_id),
            "SNAPSHOT_STALE",
        )
        self.assertTrue(any(
            event["event_type"] == "snapshot-stale" for event in self.store.list_events(run_id)
        ))

    def test_resume_blocks_a_removed_artifact_before_any_child_dispatch(self) -> None:
        run_id = str(self.store.get_batch("batch_controller01")["items"][0]["child_run_id"])
        (self.target / ".agents" / "skills" / "example" / "SKILL.md").unlink()

        transport = FailIfCalledTransport()
        result = ControllerRunner(self.store, transport, target_root=self.target)._drain_run(run_id)

        self.assertEqual(result, "BLOCKED")
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.store.get_run(run_id)["state"], "BLOCKED")
        event = next(
            item for item in self.store.list_events(run_id)
            if item["event_type"] == "controller-preflight-failure"
        )
        self.assertEqual(event["event_type"], "controller-preflight-failure")
        self.assertEqual(event["payload"], {"reason_code": "artifact-unavailable"})

    def test_runner_writes_a_durable_attempt_before_each_host_turn(self) -> None:
        journal = ControllerJournal(self.base / "state" / "controller.db")
        with journal.exclusive():
            session_id = journal.start_session(
                batch_id="batch_controller01", project_key=self.project_key, now=2_000,
            )
            transport = FindingTransport()
            ControllerRunner(
                self.store,
                transport,
                target_root=self.target,
                journal=journal,
                session_id=session_id,
            ).run_batch("batch_controller01")
            attempts = journal.list_attempts(session_id)

        self.assertEqual([attempt["role"] for attempt in attempts], [
            "reviewer", "proposer", "proposal-assessor",
            "reviewer", "proposer", "proposal-assessor",
        ])
        self.assertTrue(all(attempt["state"] == "FINISHED" for attempt in attempts))
        self.assertTrue(all(attempt["outcome"] == "host-final" for attempt in attempts))
