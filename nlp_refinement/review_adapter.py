"""M3 adapter for accepting an externally produced, structured review result."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path
from typing import Any

from nlp_refinement.state_store import (
    FINDING_GATES as GATES,
    FINDING_SCHEMA_VERSION,
    FINDING_SEVERITIES as SEVERITIES,
    FindingRuleError,
    StateStore,
    validate_finding_assessment,
    validate_finding_classification,
)


FINGERPRINT = re.compile(r"[a-f0-9]{64}")
REQUIRED_RESULT = {"schema_version", "phase_name", "reviewer_id", "summary", "findings"}
REQUIRED_REVIEW_FINDING = {
    "fingerprint", "origin_severity", "effective_gate", "invariant_id", "last_probe",
    "statement", "evidence", "recommendation", "evidence_plane", "category",
    "evidence_confidence", "impact_scope", "claim_status",
}


REVIEW_JUDGMENT_SCHEMA = "review-judgment/v3"
JUDGMENT_FINDING_FIELDS = REQUIRED_REVIEW_FINDING - {"fingerprint"}
FINGERPRINT_SCHEME = "snapshot-finding/v2"
SOURCED_FINGERPRINT_SCHEME = "snapshot-finding-with-sources/v1"


class ReviewInputError(ValueError):
    """Raised when external review data is not valid for the M3 protocol."""


class ReviewRuleError(ReviewInputError):
    """Only schema-owned paths, fixed rules and structural counts enter receipts."""

    def __init__(self, code, field, rule, **observations):
        self.diagnostic_code = code
        self.detail = {"field": field, "rule": rule, **observations}
        super().__init__(rule)


def require_fields(value, required, path):
    if not isinstance(value, dict):
        raise ReviewRuleError("review-object-required", path, "expected JSON object")
    if set(value) != required:
        raise ReviewRuleError("review-fields-mismatch", path, "expected exact field set",
                              missing_fields=sorted(required - value.keys()),
                              unexpected_count=len(value.keys() - required))


def load_review_result(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ReviewInputError(f"review result is not valid JSON: {error.msg}") from error
    if not isinstance(loaded, dict):
        raise ReviewInputError("review result must be a JSON object")
    validate_review_result(loaded)
    return loaded


def _validate_review_fields(result, schema_version, finding_fields):
    require_fields(result, REQUIRED_RESULT, "result")
    for field, expected in (("schema_version", schema_version), ("phase_name", "review")):
        if result[field] != expected:
            raise ReviewRuleError("review-literal-mismatch", f"result.{field}", f"unsupported schema or phase, expected {expected}")
    for field in ("reviewer_id", "summary"):
        if not isinstance(result[field], str) or not result[field].strip():
            raise ReviewRuleError("review-string-required", f"result.{field}", "expected non-empty string")
    if not isinstance(result["findings"], list):
        raise ReviewRuleError("review-array-required", "result.findings", "expected array")
    for index, finding in enumerate(result["findings"]):
        path = f"result.findings[{index}]"
        require_fields(finding, finding_fields, path)
        for field in sorted(finding_fields):
            if not isinstance(finding[field], str) or not finding[field].strip():
                raise ReviewRuleError("review-string-required", f"{path}.{field}", "expected non-empty string")
        for field, allowed in (("origin_severity", SEVERITIES), ("effective_gate", GATES)):
            if finding[field] not in allowed:
                raise ReviewRuleError("review-enum-invalid", f"{path}.{field}", "value outside allowed enumeration",
                                      allowed=sorted(allowed))
        try:
            validate_finding_classification(
                finding["evidence_plane"], finding["category"]
            )
            validate_finding_assessment(
                finding["origin_severity"], finding["effective_gate"], finding["evidence_plane"],
                finding["evidence_confidence"], finding["impact_scope"], finding["claim_status"],
            )
        except FindingRuleError as error:
            raise ReviewRuleError("review-finding-rule", f"{path}.{error.field}", error.rule,
                                  origin_severity=finding["origin_severity"], effective_gate=finding["effective_gate"]) from error


def validate_review_result(result: dict[str, Any]) -> None:
    """Validate the materialized v6 record used by ledger operations."""
    _validate_review_fields(result, "6.0", REQUIRED_REVIEW_FINDING)
    fingerprints: set[str] = set()
    for index, finding in enumerate(result["findings"]):
        path = f"result.findings[{index}]"
        fingerprint = finding["fingerprint"]
        if FINGERPRINT.fullmatch(fingerprint) is None:
            raise ReviewRuleError("review-fingerprint-format", f"{path}.fingerprint",
                                  "expected exactly 64 lowercase hexadecimal characters",
                                  length=len(fingerprint), lowercase_hex=all(c in "abcdef0123456789" for c in fingerprint))
        if fingerprint in fingerprints:
            raise ReviewRuleError("review-duplicate-fingerprint", f"{path}.fingerprint",
                                  "fingerprints must be unique within this result")
        fingerprints.add(finding["fingerprint"])


def finding_fingerprint(handoff, finding, sources):
    identity = [FINGERPRINT_SCHEME, handoff["artifact_relative_path"], handoff["snapshot_hash"],
                finding["category"], finding["invariant_id"], finding["evidence"]]
    if len(sources) > 1:
        identity[0] = SOURCED_FINGERPRINT_SCHEME
        identity.append(sorted((s["relative_path"], s["snapshot_hash"], s["quote"]) for s in sources))
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def materialize_review_judgment(judgment, handoff, *, source_sets=None):
    """Bind verbatim evidence to this snapshot and form the v6 ledger record."""
    _validate_review_fields(judgment, REVIEW_JUDGMENT_SCHEMA, JUDGMENT_FINDING_FIELDS)
    text = handoff["artifact_model_view"]
    findings = []
    locations = {}
    seen = set()
    for index, finding in enumerate(judgment["findings"]):
        path = f"result.findings[{index}]"
        quote = finding["evidence"]
        offset = text.find(quote)
        if offset < 0:
            raise ReviewRuleError("evidence-not-in-snapshot", f"{path}.evidence",
                                  "expected verbatim substring of the dispatched artifact")
        fingerprint = finding_fingerprint(handoff, finding, source_sets[index] if source_sets else ())
        if fingerprint in seen:
            raise ReviewRuleError("review-duplicate-identity", path, "duplicate grounded finding identity")
        seen.add(fingerprint)
        findings.append({**finding, "fingerprint": fingerprint})
        if text.find(quote, offset + 1) < 0:
            locations[fingerprint] = text.count("\n", 0, offset) + 1
    return {**judgment, "schema_version": "6.0", "findings": findings}, locations


def _next_finding_id(findings: list[dict[str, Any]]) -> str:
    highest = max((int(finding["finding_id"].removeprefix("F-")) for finding in findings), default=0)
    return f"F-{highest + 1:03d}"


def _assert_compatible_duplicate(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    for field in ("origin_severity", "effective_gate", "invariant_id"):
        if existing[field] != incoming[field]:
            raise ReviewInputError(f"duplicate fingerprint conflicts with immutable finding fields: {field}")
    for field in (
        "evidence_plane", "category",
        "evidence_confidence", "impact_scope", "claim_status",
    ):
        if existing[field] != incoming[field]:
            raise ReviewInputError(f"duplicate fingerprint conflicts with immutable classification: {field}")
    if existing["status"] != "open":
        raise ReviewInputError("M3 can deduplicate only an open finding")


def ingest_review(
    store: StateStore,
    run_id: str,
    review_result: dict[str, Any],
    observed_snapshot_hash: str,
    redaction_status: str,
    now: int,
    lease_token: str | None = None,
) -> dict[str, Any]:
    """Validate, append, and triage a review result without invoking a model."""
    validate_review_result(review_result)
    run = store.get_run(run_id)
    if run["state"] != "READY":
        raise ReviewInputError(f"M3 review requires READY state, found {run['state']}")

    owned_lease = lease_token is None
    token = lease_token or store.acquire_lease(run_id, f"m3-review-{secrets.token_hex(8)}", now=now)["token"]
    try:
        run = store.get_run(run_id)
        review_body = json.dumps(review_result, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if observed_snapshot_hash != run["current_snapshot_hash"]:
            applied = store.apply_review_phase(
                run_id,
                expected_revision=run["revision"],
                lease_token=token,
                observed_snapshot_hash=observed_snapshot_hash,
                review_body=review_body,
                redaction_status=redaction_status,
                planned_findings=[],
                now=now,
            )
            return {**applied, "no_material_delta_candidates": []}
        existing_findings = store.list_findings(run_id)
        existing_by_fingerprint = {finding["fingerprint"]: finding for finding in existing_findings}
        for incoming in review_result["findings"]:
            existing = existing_by_fingerprint.get(incoming["fingerprint"])
            if existing is not None:
                _assert_compatible_duplicate(existing, incoming)

        planned_findings: list[dict[str, Any]] = []
        no_material_delta_candidates: list[str] = []
        for incoming in review_result["findings"]:
            existing = existing_by_fingerprint.get(incoming["fingerprint"])
            if existing is None:
                finding = {
                    "schema_version": FINDING_SCHEMA_VERSION,
                    "finding_id": _next_finding_id(existing_findings),
                    "run_id": run_id,
                    "fingerprint": incoming["fingerprint"],
                    "origin_severity": incoming["origin_severity"],
                    "effective_gate": incoming["effective_gate"],
                    "status": "open",
                    "invariant_id": incoming["invariant_id"],
                    "evidence_refs": [],
                    "repeat_count": 0,
                    "last_probe": incoming["last_probe"],
                    "accepted_risk_decision_ref": "none",
                    "evidence_plane": incoming["evidence_plane"],
                    "category": incoming["category"],
                    "evidence_confidence": incoming["evidence_confidence"],
                    "impact_scope": incoming["impact_scope"],
                    "claim_status": incoming["claim_status"],
                }
                existing_findings.append(finding)
                existing_by_fingerprint[finding["fingerprint"]] = finding
                planned_findings.append({"action": "new", "finding": finding})
                continue

            same_probe = existing["last_probe"] == incoming["last_probe"]
            duplicate = dict(existing)
            duplicate["repeat_count"] = existing["repeat_count"] + 1
            duplicate["last_probe"] = incoming["last_probe"]
            existing_by_fingerprint[duplicate["fingerprint"]] = duplicate
            planned_findings.append({"action": "duplicate", "finding": duplicate})
            if same_probe and duplicate["repeat_count"] >= 2:
                no_material_delta_candidates.append(duplicate["finding_id"])

        applied = store.apply_review_phase(
            run_id,
            expected_revision=run["revision"],
            lease_token=token,
            observed_snapshot_hash=observed_snapshot_hash,
            review_body=review_body,
            redaction_status=redaction_status,
            planned_findings=planned_findings,
            now=now,
        )
        return {
            **applied,
            "no_material_delta_candidates": no_material_delta_candidates,
        }
    finally:
        if owned_lease:
            store.release_lease(run_id, token, now=now)
