"""Root-owned read-only observations for unresolved findings."""
import ast
import re

from . import codex_exec, proposal_schema
from .codex_exec import TurnError, canonical, decode, digest, safe_strings
from .refine import now_epoch
from .state_store import ReusedThread
from .tui_workflow import read_current_artifact_bytes, build_child_contract, is_no_draft, SnapshotStaleError


SETUP_SKILL = ".agents/skills/nlp-refine-setup/SKILL.md"
SETUP = "scripts/nlp_refinement_runtime_setup.py"
BOOTSTRAP = "scripts/nlp_refinement_runtime_bootstrap.py"
REGISTERED_BOOTSTRAPS = {
    "ee53278d53816963b01084795a714274d252567dcfd668f96dfa7026bb7747eb",
    "91e3a07acf98382c9719a16ead8f43d1e9a2dff2af452599b4ca52641f255c0a",  # Same checks with owner-only record reading factored out.
}


def preview_order(root):
    """Describe a recognized short-circuit expression. Do not import target code or send its bodies."""
    # Bind the interpretation to vetted source. A matching fragment in a new
    # branch, a replaced helper or a redefined function cannot rule a defect out.
    # Ignore formatting and allow the four known operands to change order.
    legacy = {SETUP: "043cf6f4c3491cc279e3ff6851cb78bd084af188b642c0767883e18080cced97",
              BOOTSTRAP: "c6dd542db1518f2f53449f7a505364abc71276794a89743c98248a51ff2d872f"}
    registered_setup = "7340b4ab914968317fc5f117a75c668d203d2a6d94613fde4e136ae42b2a904e"
    snapshots, signatures, ordered = {}, {}, []
    for path in (SETUP, BOOTSTRAP):
        _, raw = read_current_artifact_bytes(root, path)
        tree = ast.parse(raw.decode("utf-8"))
        if path == SETUP:
            functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_runtime_matches"]
            if len(functions) != 1:
                return None
            returns = [n.value for n in ast.walk(functions[0]) if isinstance(n, ast.Return)
                       and isinstance(n.value, ast.BoolOp) and isinstance(n.value.op, ast.And)]
            if len(returns) != 1:
                return None
            original = list(returns[0].values)
            returns[0].values.sort(key=ast.unparse)
        signatures[path] = digest(ast.unparse(tree).encode())
        snapshots[path] = digest(raw)
        if path == SETUP:
            for operand in original:
                calls = [n for n in ast.walk(operand) if isinstance(n, ast.Call)
                         and ast.unparse(n.func) in {"_command_version", "bootstrap._read_runtime_identity"}]
                if len(calls) != 1 or not calls[0].args or not isinstance(calls[0].args[0], ast.Name):
                    return None
                call, = calls
                flag = "--version" if isinstance(call.func, ast.Name) else "runtime-identity"
                ordered.append({"program": call.args[0].id, "check": flag, "line": operand.lineno})
    if signatures != legacy and (signatures[SETUP] != registered_setup or signatures[BOOTSTRAP] not in REGISTERED_BOOTSTRAPS):
        return None
    selection = ("controller resolved from inherited PATH" if signatures == legacy else
                 "registered controller, otherwise inherited PATH")
    return {"kind": "setup-preview-order", "scope": "static definitions, not an execution or trust policy",
            "selection": selection + "; maintenance CLI is its resolved sibling",
            "preview": "after pinned Plugin configuration checks, run calls _runtime_matches before the installation plan",
            "ordered_short_circuit_checks": ordered, "source_snapshots": snapshots}


DIAGNOSTIC = "scripts/nlp_refinement_runtime_diagnose.py"
LEGACY_DIAGNOSIS = "086669d450f003d5b4075676fc10d8254c18c9dcecbbe46ebd40d1685fd8cb90"
REGISTERED_DIAGNOSIS = "2b8bd2c9ad02c6e53ec72d2aeefae3c5a48720470f3f038296200249a95c0fd7"


def cross_observation(root, gap, sources):
    """Static facts from the two verified Plugin diagnostic implementations; never execute target code."""
    if gap["kind"] != "diagnostic-lookup" or not {SETUP_SKILL, ".agents/skills/nlp-review-propose/SKILL.md"}.issubset(
            {source["relative_path"] for source in sources}):
        return None
    try:
        _, raw = read_current_artifact_bytes(root, DIAGNOSTIC)
        signature = digest(ast.unparse(ast.parse(raw.decode("utf-8"))).encode())
        snapshots = {DIAGNOSTIC: digest(raw)}
        if signature == REGISTERED_DIAGNOSIS:
            _, helper = read_current_artifact_bytes(root, BOOTSTRAP)
            if digest(ast.unparse(ast.parse(helper.decode("utf-8"))).encode()) not in REGISTERED_BOOTSTRAPS:
                return None
            snapshots[BOOTSTRAP] = digest(helper)
    except (OSError, ValueError, SyntaxError, RecursionError):
        return None
    if signature not in {LEGACY_DIAGNOSIS, REGISTERED_DIAGNOSIS}:
        return None
    return {"kind": gap["kind"], "scope": "static branches with a valid Plugin manifest and no explicit location",
            "no_path_match": "CONTROLLER_NOT_FOUND / ask-for-installation-path",
            "condition": ("no registered selection, or an explicit PATH-only diagnostic" if signature == REGISTERED_DIAGNOSIS
                          else "no registration mechanism in this diagnostic"),
            "registered_selection": ("the selected file is checked even when PATH has no match"
                                     if signature == REGISTERED_DIAGNOSIS else "not supported"),
            "compatible_candidate_without_path_match": "COMPATIBLE / recheck-in-new-session",
            "source_snapshots": snapshots}


def observe(request, root, store, batch_id, data, finding):
    kind = request.get("kind")
    if kind == "json-key" and data["artifact_relative_path"].endswith(".json"):
        try:
            obj = decode(data["artifact_model_view"])
        except (ValueError, RecursionError):
            return None
        if isinstance(obj, dict):
            return {"kind": kind, "key": request["key"], "present": request["key"] in obj,
                    "snapshot": data["snapshot_hash"], "relative_path": data["artifact_relative_path"]}
    if kind == "review-groups":
        groups = [event["payload"]["member_bindings"] for event in store.list_batch_events(batch_id)
                  if event["event_type"] == "phase-accepted" and event["payload"].get("packet_version") in ("batch-exec/v4", "batch-exec/v5")]
        sizes = [len(group) for group in groups if any(m["run_id"] == data["run_id"] for m in group.values())]
        if len(sizes) == 1:
            return {"kind": kind, "scope": "this batch only", "group_sizes": [len(g) for g in groups],
                    "owner_group_size": sizes[0]}
    paths = {data["artifact_relative_path"]} | {s["relative_path"] for s in finding.get("evidence_sources", [])}
    if kind != "setup-preview-order" or SETUP_SKILL not in paths:
        return None
    try:
        return preview_order(root)
    except (OSError, ValueError, SyntaxError, RecursionError):
        return None


def sources_current(root, observation):
    for path, snapshot in observation.get("source_snapshots", {}).items():
        try:
            _, raw = read_current_artifact_bytes(root, path)
        except (OSError, SnapshotStaleError):
            return False
        if digest(raw) != snapshot:
            return False
    return True


def prepare(store, root, batch_id, inputs, rows, attempt, assessor_instructions):
    """Collect observations only after the caller has validated every preliminary assessment."""
    contract = build_child_contract("proposal-assessor")
    guide_sha256 = digest(assessor_instructions.encode())
    checks = {}
    for run_id, data in inputs.items():
        findings = {f["finding_id"]: f for f in data["validated_findings"]}
        drafts = {p["finding_id"]: p for p in data["proposal_draft"]["proposals"]}
        for item in rows[run_id]["assessments"]:
            if item["premise_status"] != "unresolved":
                continue
            key = item["finding_id"]
            check = {"outcome": "unresolved", "fact_to_verify": item["fact_to_verify"],
                     "request": item.get("fact_check", {}), "initial_judgment": item}
            data.setdefault("premise_checks", {})[key] = check
            observation = observe(check["request"], root, store, batch_id, data, findings[key])
            if observation is None:
                check["method"] = "no-applicable-evidence"
                continue
            body = {
                "relative_path": data["artifact_relative_path"], "snapshot": data["snapshot_hash"],
                "finding": {k: v for k, v in findings[key].items() if k != "evidence_refs"},
                "draft": {k: v for k, v in drafts[key].items() if k != "causal_evidence_refs"},
                "fact_to_verify": item["fact_to_verify"], "observation": observation,
            }
            # Local finding numbers and draft wording do not identify a disproved premise.
            # A score or endorsement of an edit is reusable only for the exact same edit.
            claim = {k: v for k, v in body["finding"].items() if k not in {"finding_id", "recommendation"}}
            scope = batch_id if observation["kind"] == "review-groups" else data["artifact_relative_path"]
            premise_id = digest(canonical([guide_sha256, codex_exec.MODEL, contract,
                                           scope, data["snapshot_hash"], claim, observation]).encode())
            edit = {k: v for k, v in body["draft"].items() if k != "finding_id"}
            identity = digest(canonical([premise_id, edit, body["finding"]["recommendation"]]).encode())
            if is_no_draft(drafts[key]):
                # Draftability also evaluates this particular explanation of the missing evidence.
                premise_id = identity
            check.update(observation=observation, identity=identity, premise_id=premise_id,
                         evidence_sha256=digest(canonical(observation).encode()))
            cached = store.retained_premise_result(run_id, premise_id) or store.retained_premise_result(run_id, identity)
            if cached:
                source_run, prior = cached
                check.update(method="reused", source_run=source_run, **prior)
            else:
                ref = digest(canonical([attempt, run_id, key]).encode())[:16]
                if ref in checks:
                    raise TurnError("member-reference-collision")
                checks[ref] = (body, check)
    return checks


def reassess(store, batch_id, attempt, checks, char_limit, progress, assessor_instructions):
    packet = {"role": "premise-reassessment", "contract": build_child_contract("proposal-assessor"), "items": {}}
    empty_size = len(canonical(packet))

    def dispatch():
        wire = canonical(packet)
        safe_strings(packet)
        receipt = {"parent_attempt": attempt, "prompt_sha256": digest(wire.encode()), "prompt_chars": len(wire),
                   "instructions_sha256": digest(assessor_instructions.encode()), "model": codex_exec.MODEL,
                   "bindings": {r: checks[r][1]["identity"] for r in packet["items"]}}
        schema = proposal_schema.output(packet)
        receipt["output_schema_sha256"] = digest(canonical(schema).encode())
        store.phase_event(batch_id, "premise-check-dispatch", receipt, now_epoch())
        progress("premise-reassessment")
        try:
            final = codex_exec.execute(wire.encode(), instructions=assessor_instructions, output_schema=schema)
        except TurnError as error:
            store.phase_event(batch_id, "premise-check-failed",
                              dict(receipt, diagnostic=str(error), diagnostic_detail=error.detail), now_epoch())
            if str(error) in {"model-input-too-large", "model-context-limit"}:
                for ref in packet["items"]:
                    checks[ref][1]["method"] = "evidence-exceeds-input-limit"
                return
            raise
        receipt.update(output_sha256=digest(final.output), codex_executable=final.executable,
                       transport_notices=final.transport_notices)
        if not isinstance(final.thread, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", final.thread):
            store.phase_event(batch_id, "premise-check-failed", dict(receipt, diagnostic="invalid-thread-id"), now_epoch())
            raise TurnError("invalid-thread-id")
        receipt["thread"] = final.thread
        try:
            with store.phase_transaction():
                store.claim_thread(batch_id, final.thread)
                store.phase_event(batch_id, "premise-check-final", receipt, now_epoch())
        except ReusedThread as error:
            store.phase_event(batch_id, "premise-check-failed", dict(receipt, diagnostic="thread-reused"), now_epoch())
            raise TurnError("thread-reused") from error
        result = decode(final.output)
        safe_strings(result)
        if not isinstance(result, dict) or set(result) != {"items"} or not isinstance(result["items"], dict) or (
                result["items"].keys() != packet["items"].keys()):
            raise TurnError("verification-coverage-invalid")
        for ref, row in result["items"].items():
            body, check = checks[ref]
            if (not isinstance(row, dict) or row.get("finding_id") != body["draft"]["finding_id"] or "fact_check" in row):
                raise TurnError("verification-binding-invalid")
            check.update(method="reassessed", thread=final.thread, judgment=row)

    size = empty_size
    for ref, (body, check) in checks.items():
        extra = len(canonical({ref: body})) - 2
        if empty_size + extra > char_limit:
            check["method"] = "evidence-exceeds-input-limit"
            continue
        if packet["items"] and (size + extra + 1 > char_limit or len(packet["items"]) >= 500):
            dispatch()
            packet["items"].clear()
            size = empty_size
        size += extra + bool(packet["items"])
        packet["items"][ref] = body
    if packet["items"]:
        dispatch()
