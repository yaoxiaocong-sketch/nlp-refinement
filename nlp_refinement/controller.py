"""Deterministic, foreground orchestration for the human-only workflow.

The controller owns scheduling and ledger transitions.  A host transport owns
only one child turn at a time; children receive complete inline packets and
never receive a state-root or target path.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import threading
import time
from typing import Callable, Protocol

from nlp_refinement.patch_proposal_adapter import ingest_patch_proposal
from nlp_refinement.review_adapter import ingest_review
from nlp_refinement.controller_journal import ControllerJournal
from nlp_refinement.state_store import StateStore
from nlp_refinement.tui_workflow import (
    WorkflowStateError,
    build_child_dispatch_receipt,
    build_inline_child_handoff,
    classify_child_output_failure,
    compose_assessed_v6_proposal,
    observe_current_artifact_snapshot,
    SnapshotStaleError,
    validate_proposal_assessment,
    validate_proposal_draft,
    workflow_disposition,
)


class ControllerInputError(ValueError):
    """The controller cannot bind an invocation to one safe target root."""


class HostTransportError(RuntimeError):
    """A bounded host-side failure suitable for a dispatch failure receipt."""


@dataclass(frozen=True)
class HostResult:
    child_thread_id: str
    final_text: str


class HostTransport(Protocol):
    """One foreground child turn; implementations must never expose a ledger."""

    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        """Create one child, wait for its final text, or raise HostTransportError."""


def resolve_target_root(cwd: Path | None = None) -> Path:
    """Freeze the invocation cwd as the target root before any controller work."""
    candidate = cwd if cwd is not None else Path.cwd()
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise ControllerInputError("TARGET_ROOT_UNAVAILABLE") from error
    if not resolved.is_dir():
        raise ControllerInputError("TARGET_ROOT_NOT_DIRECTORY")
    return resolved


class ControllerRunner:
    """Drain one persisted Batch in deterministic relative-path order."""

    def __init__(
        self,
        store: StateStore,
        transport: HostTransport,
        *,
        target_root: Path,
        journal: ControllerJournal | None = None,
        session_id: str | None = None,
        progress: Callable[[dict[str, object]], None] | None = None,
        heartbeat_interval_seconds: float = 10.0,
    ) -> None:
        self.store = store
        self.transport = transport
        self.target_root = resolve_target_root(target_root)
        if (journal is None) != (session_id is None):
            raise ControllerInputError("controller journal and session must be provided together")
        self.journal = journal
        self.session_id = session_id
        if heartbeat_interval_seconds <= 0:
            raise ControllerInputError("controller heartbeat interval must be positive")
        self.progress = progress
        self.heartbeat_interval_seconds = heartbeat_interval_seconds

    def disposition(self, run_id: str) -> str:
        run = self.store.get_run(run_id)
        return workflow_disposition(
            run, self.store.list_findings(run_id), self.store.list_artifacts(run_id),
        )

    def run_batch(self, batch_id: str) -> dict[str, object]:
        batch = self.store.get_batch(batch_id)
        ordered = sorted(batch["items"], key=lambda item: str(item["relative_path"]))
        run_results: list[dict[str, str]] = []
        for item in ordered:
            run_id = str(item["child_run_id"])
            run_results.append({
                "relative_path": str(item["relative_path"]),
                "run_id": run_id,
                "disposition": self._drain_run(run_id),
            })
        actionable = [
            item for item in run_results
            if item["disposition"] in {"NEEDS_REVIEW", "NEEDS_PROPOSAL"}
        ]
        blocked = [item for item in run_results if item["disposition"] == "BLOCKED"]
        controller_status = "COMPLETE" if not blocked and not actionable else "PARTIAL"
        if self.journal is not None and self.session_id is not None:
            self.journal.finish_session(self.session_id, state=controller_status, now=self._now())
        return {
            "batch_id": batch_id,
            "controller_status": controller_status,
            "actionable_run_count": len(actionable),
            "runs": run_results,
            "no_target_write_attestation": True,
        }

    def _drain_run(self, run_id: str) -> str:
        while True:
            disposition = self.disposition(run_id)
            if disposition in {"NEEDS_REVIEW", "NEEDS_PROPOSAL"} and self._mark_snapshot_stale_if_changed(run_id):
                return self.disposition(run_id)
            if disposition == "NEEDS_REVIEW":
                review = self._dispatch(run_id, "reviewer")
                if review is None:
                    return self.disposition(run_id)
                try:
                    inline = build_inline_child_handoff(
                        role="reviewer", store=self.store, project_root=self.target_root, run_id=run_id,
                    )
                    ingest_review(
                        self.store,
                        run_id,
                        review,
                        str(inline["phase_handoff"]["snapshot_hash"]),
                        "caller-attested-redacted",
                        now=self._now(),
                    )
                except (ValueError, WorkflowStateError):
                    self._record_output_failure(
                        run_id, "reviewer", review, "schema-invalid", stage="review-contract",
                    )
                    return self.disposition(run_id)
                continue
            if disposition == "NEEDS_PROPOSAL":
                if not self._run_proposal_chain(run_id):
                    return self.disposition(run_id)
                continue
            return disposition

    def _mark_snapshot_stale_if_changed(self, run_id: str) -> bool:
        """Persist drift before any child can receive a phase handoff."""
        run = self.store.get_run(run_id)
        item = self._batch_item(run_id)
        try:
            observed = observe_current_artifact_snapshot(
                self.target_root, str(item["relative_path"]),
            )
        except SnapshotStaleError:
            lease = self.store.acquire_lease(
                run_id, f"controller-preflight-{run_id}", now=self._now(),
            )
            try:
                self.store.block_for_controller_preflight(
                    run_id, int(run["revision"]), str(lease["token"]), "artifact-unavailable", self._now(),
                )
            finally:
                self.store.release_lease(run_id, str(lease["token"]), now=self._now())
            return True
        if observed == run["current_snapshot_hash"]:
            return False
        lease = self.store.acquire_lease(
            run_id, f"controller-snapshot-{run_id}", now=self._now(),
        )
        try:
            self.store.mark_snapshot_stale(
                run_id,
                expected_revision=int(run["revision"]),
                lease_token=str(lease["token"]),
                observed_snapshot_hash=observed,
                now=self._now(),
            )
        finally:
            self.store.release_lease(run_id, str(lease["token"]), now=self._now())
        return True

    def _batch_item(self, run_id: str) -> dict[str, object]:
        matches = [
            item
            for batch in self.store.list_batches_for_project(str(self.store.get_run(run_id)["project_key"]))
            for item in batch["items"]
            if item["member_status"] == "ACTIVE" and item["child_run_id"] == run_id
        ]
        if len(matches) != 1:
            raise ControllerInputError("RUN_BATCH_MEMBERSHIP_INVALID")
        return dict(matches[0])

    def _run_proposal_chain(self, run_id: str) -> bool:
        draft = self._dispatch(run_id, "proposer")
        if draft is None:
            return False
        try:
            proposer = build_inline_child_handoff(
                role="proposer", store=self.store, project_root=self.target_root, run_id=run_id,
            )
            handoff = dict(proposer["phase_handoff"])
            draft = validate_proposal_draft(draft, handoff)
        except (ValueError, WorkflowStateError) as error:
            self._record_output_failure(
                run_id, "proposer", draft, "schema-invalid", stage="proposal-draft-contract",
                validation_error=error,
            )
            return False
        assessment = self._dispatch(run_id, "proposal-assessor", proposal_draft=draft)
        if assessment is None:
            return False
        try:
            validate_proposal_assessment(assessment, draft, handoff)
        except (ValueError, WorkflowStateError):
            self._record_output_failure(
                run_id, "proposal-assessor", assessment, "schema-invalid", stage="assessment-contract",
            )
            return False
        try:
            proposal = compose_assessed_v6_proposal(draft, assessment, handoff)
            ingest_patch_proposal(
                self.store,
                run_id,
                proposal,
                str(handoff["snapshot_hash"]),
                "caller-attested-redacted",
                now=self._now(),
            )
        except (ValueError, WorkflowStateError):
            self._record_output_failure(
                run_id, "proposal-assessor", assessment, "ledger-rejected", stage="final-proposal-ingest",
            )
            return False
        return True

    def _dispatch(
        self, run_id: str, role: str, *, proposal_draft: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        try:
            inline = build_inline_child_handoff(
                role=role,
                store=self.store,
                project_root=self.target_root,
                run_id=run_id,
                proposal_draft=proposal_draft,
            )
        except WorkflowStateError:
            return None
        prompt = str(inline["prompt"])
        attempt_id: str | None = None
        if self.journal is not None and self.session_id is not None:
            attempt_id = self.journal.plan_attempt(
                session_id=self.session_id,
                run_id=run_id,
                role=role,
                inline_handoff=inline,
                now=self._now(),
            )
        self._emit_progress("child-dispatch-started", run_id=run_id, role=role)
        heartbeat_stop = threading.Event()
        heartbeat = threading.Thread(
            target=self._emit_heartbeats,
            args=(heartbeat_stop, run_id, role),
            daemon=True,
        )
        heartbeat.start()
        try:
            result = self.transport.complete(role=role, prompt=prompt, target_root=self.target_root)
        except HostTransportError as error:
            if attempt_id is not None and self.journal is not None:
                self.journal.finish_attempt(attempt_id, outcome="host-failure", now=self._now())
            reason = str(error)
            reason_code = reason if reason in {"host-rejected", "host-unavailable", "permission-denied"} else "host-unavailable"
            self.store.record_tui_child_dispatch_failure(
                run_id,
                {
                    "receipt_schema": "tui-child-dispatch-failure/v1",
                    "role": role,
                    "contract_sha256": inline["contract_sha256"],
                    "handoff_sha256": inline["handoff_sha256"],
                    "prompt_sha256": inline["prompt_sha256"],
                    "prompt_utf8_bytes": inline["prompt_utf8_bytes"],
                    "reason_code": reason_code,
                },
                now=self._now(),
            )
            return None
        finally:
            heartbeat_stop.set()
            heartbeat.join()
        self._emit_progress("child-final-received", run_id=run_id, role=role)
        receipt = build_child_dispatch_receipt(
            inline,
            submitted_prompt=prompt,
            child_thread_id=result.child_thread_id,
        )
        if attempt_id is not None and self.journal is not None:
            self.journal.mark_dispatched(
                attempt_id, child_thread_id=result.child_thread_id, now=self._now(),
            )
        try:
            self.store.record_tui_child_dispatch_receipt(run_id, receipt, now=self._now())
        except Exception:
            # Leave DISPATCHED durable for a later resume to abandon explicitly.
            raise
        if attempt_id is not None and self.journal is not None:
            self.journal.finish_attempt(attempt_id, outcome="host-final", now=self._now())
        try:
            decoded = json.loads(result.final_text)
        except json.JSONDecodeError:
            self._record_output_failure(run_id, role, result.final_text, "schema-invalid", stage="json-decode")
            return None
        if not isinstance(decoded, dict):
            self._record_output_failure(run_id, role, result.final_text, "schema-invalid", stage="top-level")
            return None
        return decoded

    def _record_output_failure(
        self, run_id: str, role: str, output: object, reason_code: str, *, stage: str,
        validation_error: Exception | None = None,
    ) -> None:
        rendered = output if isinstance(output, str) else json.dumps(
            output, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        self.store.record_tui_child_output_failure(
            run_id,
            {
                "receipt_schema": "tui-child-output-failure/v1",
                "role": role,
                "output_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
                "reason_code": reason_code,
            },
            now=self._now(),
            diagnostic={
                "receipt_schema": "tui-child-output-diagnostic/v1",
                "role": role,
                "output_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
                **(
                    {"stage": "json-decode", "code": "invalid-json", "missing_required_fields": [], "unexpected_field_count": 0}
                    if stage == "json-decode" else classify_child_output_failure(
                        role, output, stage=stage, validation_error=validation_error,
                    )
                ),
            },
        )

    def _emit_progress(self, event: str, *, run_id: str, role: str) -> None:
        if self.progress is not None:
            self.progress({
                "schema_version": "nlp-refinement-controller-progress/v1",
                "event": event,
                "run_id": run_id,
                "role": role,
            })

    def _emit_heartbeats(self, stop: threading.Event, run_id: str, role: str) -> None:
        while not stop.wait(self.heartbeat_interval_seconds):
            self._emit_progress("child-dispatch-heartbeat", run_id=run_id, role=role)

    @staticmethod
    def _now() -> int:
        return int(time.time())
