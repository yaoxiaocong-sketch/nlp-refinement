"""Check claims before admitting findings to the proposal pipeline."""
import re
import time

from . import diagnosis, causal_check, codex_exec, evidence_broker, investigation
from .codex_exec import TurnError, canonical, decode, digest, safe_strings
from .cross_review import CLAIM_KINDS, object_schema
from .state_store import ReusedThread


OPTIONS = {
    "kind": CLAIM_KINDS,
    "reachability": ("reachable", "unreachable", "unknown", "not-applicable"),
    "protection": ("complete", "partial", "absent", "runtime-unknown", "unknown"),
    "consequence": ("supported", "contradicted", "unknown"),
    "verdict": ("supported", "contradicted", "unresolved", "improvement"),
    "target": ("nl", "program", "contract", "none", "unknown"),
}
EXPLANATIONS = ("reason", "chain", "countercheck", "scope")
USES = ("expectation", "trigger", "path", "consequence", "counterevidence")
TEXT = {"type": "string"}
CITATION = object_schema({"document": TEXT, "quote": TEXT, "use": {"type": "string", "enum": list(USES)}})
JUDGMENT = object_schema({
    **{key: {"type": "string", "enum": list(values)} for key, values in OPTIONS.items()},
    **{key: TEXT for key in EXPLANATIONS},
    "citations": {"type": "array", "items": CITATION},
})
REQUEST = object_schema({"kind": {"type": "string", "enum": list(investigation.KINDS)},
                         "symbol": TEXT, "question": TEXT})
PROJECT_JUDGMENT = object_schema({**JUDGMENT["properties"], "requests": {"type": "array", "items": REQUEST}})


def validate(row, documents):
    if (not isinstance(row, dict) or row.keys() != JUDGMENT["properties"].keys()
            or any(row[k] not in values for k, values in OPTIONS.items())
            or not all(isinstance(row[k], str) and row[k].strip() for k in EXPLANATIONS)
            or not isinstance(row["citations"], list) or len(row["citations"]) > 32):
        raise TurnError("invalid-defect-judgment")
    uses = {use: set() for use in USES}
    for ref in row["citations"]:
        if (not isinstance(ref, dict) or ref.keys() != CITATION["properties"].keys()
                or not isinstance(ref["document"], str) or ref["document"] not in documents
                or ref["use"] not in USES or not isinstance(ref["quote"], str) or not ref["quote"].strip()):
            raise TurnError("invalid-defect-citation")
        source = documents[ref["document"]]
        if ref["quote"] not in source["text"]:
            raise TurnError("defect-quote-not-in-snapshot")
        kind = source["kind"]
        if "field" in source:
            kind += "/" + source["field"]
        uses[ref["use"]].add(kind)
    return uses


def conflicting_verdict(row, needs):
    if row["verdict"] == "supported":
        return bool(causal_check.blockers(row))
    return row["verdict"] == "contradicted" and (
        not causal_check.blockers(row) or row["consequence"] == "supported"
        or (not needs["behavior"] and row["reachability"] != "not-applicable"))


def decide(row, finding, documents, claim_kind):
    uses = validate(row, documents)
    observations = {documents[ref["document"]]["observation_id"] for ref in row["citations"]
                    if "observation_id" in documents[ref["document"]]}
    if len(observations) > 1:
        return "unresolved", "需用同一次运行的输入、接口结果、持久化和最终输出核对因果链。"
    needs = causal_check.requirements(row, finding, claim_kind)
    if needs["behavior"] and row["verdict"] in ("supported", "contradicted"):
        gap = investigation.version_gap(finding.get("evidence", ""), row["citations"], documents)
        if gap:
            return "unresolved", gap
    textual = needs["textual"]
    if (textual or needs["behavior"]) and row["verdict"] in ("supported", "contradicted"):
        # The original finding already anchors the target for source-only counterevidence.
        anchored = (row["verdict"] == "contradicted" and finding.get("evidence", "").strip()
                    and finding["evidence"] in documents["target"]["text"])
        if not anchored and not any(c["document"] == "target" for c in row["citations"]):
            return "unresolved", "需引用当前目标原文，不能仅依据外部材料裁决。"
    if row["verdict"] == "contradicted":
        if not uses["counterevidence"]:
            return "unresolved", "缺少可定位的反证。"
        if conflicting_verdict(row, needs):
            return "unresolved", "反驳裁决与可达性、保护或后果矛盾，需指出被推翻的必要条件。"
        if not any(causal_check.admissible(stage, documents[c["document"]], needs, True)
                   for stage in causal_check.blockers(row) for c in row["citations"]
                   if c["use"] == "counterevidence"):
            return "unresolved", "缺少适用于被推翻条件的反证来源。"
        return "contradicted", row["reason"]
    if row["verdict"] != "supported":
        return row["verdict"], row["reason"]
    if conflicting_verdict(row, needs):
        return "unresolved", "支持裁决与必要条件被阻断的判断矛盾，需核对保护后的实际路径。"
    if textual and row["target"] == "nl":
        # The semantic consequence is derived in chain, not an observed event.
        if not any(c["document"] == "target" and c["use"] == "expectation" for c in row["citations"]):
            return "unresolved", "文本缺陷须引用目标原文中的要求。"
        if row["reachability"] != "not-applicable" or row["consequence"] != "supported":
            return "unresolved", "需从原文推导文本后果，不得依赖未核实的行为。"
        return "supported", row["reason"]
    if row["protection"] == "runtime-unknown":
        local = {c["use"] for c in row["citations"] if c["document"] == "target"}
        if (needs["observed"] or not needs["behavior"] or row["target"] != "nl"
                or not {"expectation", "path", "consequence"} <= local):
            return "unresolved", "外部保护未知时，仅能依据目标规则的预期、分支与后果确认条件性指令风险。"
    elif row["protection"] == "unknown":
        return "unresolved", "尚未核清适用范围内的保护或恢复规则是否阻断该后果。"
    if (row["target"] in ("none", "unknown")
            or row["consequence"] != "supported" or not uses["expectation"] or not uses["consequence"]):
        return "unresolved", "需核对预期、现有保护、最终后果及当前文件的修改责任。"
    if needs["contract"] and "contract" not in uses["expectation"]:
        return "unresolved", "缺少对应接口契约的直接依据。"
    if needs["behavior"]:
        if (row["reachability"] != "reachable" or not uses["trigger"] & causal_check.PRODUCERS
                or not uses["path"]):
            return "unresolved", "需核实真实生产者能否产生该输入，并追踪执行路径。"
        if needs["observed"]:
            if ("owner-observation/observed_result" not in uses["consequence"]
                    or "owner-observation/observed_input" not in uses["trigger"] or len(observations) != 1):
                return "unresolved", "实际事故需要同一维护者回执中的运行输入和最终结果。"
    elif row["reachability"] != "not-applicable":
        return "unresolved", "需区分直接文本问题与依赖外部状态的风险。"
    if row["target"] != "nl":
        return "other-target", row["reason"]
    return "supported", row["reason"]


def verification_guide(version):
    guide = codex_exec.role_instructions("defect-verifier")
    if version == causal_check.POLICY:
        guide += ("\n独立复核文本缺陷时，区分执行者缺少必要条件与核验者缺少外部资料。"
                  "按原文说明哪项选择属于执行者职责、有哪些得到支持的解释、它们怎样改变执行。"
                  "若推导依赖假设存在额外版本、实现、调用关系或业务规则，主动核对其依据。"
                  "检索不可见不能证明执行者也无法取得规则。仅条件性的行为风险不能当作原文自身矛盾。"
                  "在现有 expectation 和 consequence 中说明依据及不确定之处。")
    return guide


def verify(store, batch_id, attempt, data, packet, limit, progress):
    instructions = verification_guide(packet["version"])
    schema = object_schema({"items": object_schema({key: {"$ref": "#/$defs/judgment"} for key in packet["items"]})})
    project = "investigation" in packet
    schema["$defs"] = {"judgment": diagnosis.schema(PROJECT_JUDGMENT if project else JUDGMENT)}
    blind = packet["version"] == causal_check.POLICY
    if blind:
        schema["$defs"] = {"judgment": causal_check.PROOF, "link": causal_check.LINK}
    safe_strings(packet)
    wire = canonical(packet)
    if len(wire) > limit:
        raise TurnError("defect-input-too-large", prompt_chars=len(wire), max_chars=limit)
    receipt = {"run_id": data["run_id"], "parent_attempt": attempt, "model": codex_exec.MODEL,
               "prompt_sha256": digest(wire.encode()), "prompt_chars": len(wire), "prompt_bytes": len(wire.encode()),
               "instructions_sha256": digest(instructions.encode()),
               "output_schema_sha256": digest(canonical(schema).encode())}
    identity = digest(canonical([causal_check.POLICY, packet["version"], data["claim_kinds"], receipt["model"], receipt["prompt_sha256"],
                                 receipt["instructions_sha256"], receipt["output_schema_sha256"]]).encode())
    reusable = not blind and not any(doc["kind"] in ("owner-observation", "isolated-experiment", "cross-receipt")
                       for doc in packet["documents"].values())
    # Only cache a project turn after searching again. A new producer can appear even
    # when the NL snapshot is unchanged. The fresh packet binds every matched excerpt.
    if project and (packet["investigation"].get("incomplete") or packet["investigation"].get("reconsider") or
                    not any(doc.get("discovered") for doc in packet["documents"].values())):
        reusable = False
    cached = store.retained_premise_result(data["run_id"], identity) if reusable else None
    if cached and cached[1].get("audit"):
        source_run, prior = cached
        data.setdefault("cached_refutations", {})[identity] = list(packet["items"])
        return prior["items"], dict(prior["receipt"], source_run=source_run), identity
    store.phase_event(batch_id, "defect-dispatch", receipt, int(time.time()))
    progress("defect-verifier")
    try:
        final = codex_exec.execute(wire.encode(), instructions=instructions, output_schema=schema)
    except TurnError as error:
        if str(error) in ("model-input-too-large", "model-context-limit"):
            raise TurnError("defect-input-too-large", prompt_chars=len(wire), cause=str(error)) from error
        raise
    receipt.update(thread=final.thread, output_sha256=digest(final.output), codex_executable=final.executable)
    if not isinstance(final.thread, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", final.thread):
        raise TurnError("invalid-thread-id")
    try:
        with store.phase_transaction():
            store.claim_thread(batch_id, final.thread)
            store.phase_event(batch_id, "defect-final", receipt, int(time.time()))
    except ReusedThread as error:
        raise TurnError("thread-reused") from error
    result = decode(final.output)
    safe_strings(result)
    if not isinstance(result, dict) or result.keys() != {"items"}:
        raise TurnError("invalid-defect-response")
    return result["items"], receipt, identity if reusable else None


def investigation_key(data, finding):
    """A lead for fresh searches, never authority to reuse a verdict."""
    anchor = [data["artifact_relative_path"], finding["invariant_id"], finding["category"],
              data["claim_kinds"][finding["fingerprint"]], finding["evidence"]]
    return digest(canonical(["investigation-leads/v1", anchor]).encode())


def investigate(store, root, batch_id, attempt, data, packet, findings, limit, progress):
    """Only unresolved claims advance. Validate a complete turn before searching or dispatching."""
    documents = packet["documents"]
    active = packet["items"]
    results = {}
    history = []
    search = None
    tried = set()
    previous = {}
    reconsider = []
    retried = False
    anchors = {str(i): investigation_key(data, f) for i, f in enumerate(findings)}
    leads = {k: store.retained_premise_result(data["run_id"], identity) for k, identity in anchors.items()}
    searches = {k: [] for k in anchors}
    reusable_turns = {}
    for step in range(investigation.MAX_ROUNDS + 1):
        context = {"round": step, "remaining": investigation.MAX_ROUNDS - step, "previous": previous}
        if reconsider:
            context["reconsider"] = reconsider
        if search is not None:
            context["incomplete"] = bool(search.limited or search.skipped)
        turn = dict(packet, version="defect/v2", items=active, investigation=context)
        if len(canonical(turn)) > limit and step:
            history[-1]["stop"] = "input-limit"
            break
        rows, receipt, identity = verify(store, batch_id, attempt, data, turn, limit, progress)
        if not isinstance(rows, dict) or rows.keys() != active.keys():
            raise TurnError("incomplete-defect-coverage")
        record = {"round": step, "receipt": receipt, "judgments": rows, "searches": [],
                  "anchors": {k: anchors[k] for k in active}}
        history.append(record)
        if reconsider:
            record["reconsider"] = reconsider
        conflicts = []
        pending = {}
        planned = []
        for key, candidate in active.items():
            row = rows[key]
            if not isinstance(row, dict):
                raise TurnError("invalid-defect-judgment")
            requests = investigation.requests_for(row, candidate, documents)
            answer, detail = diagnosis.split(row, candidate, documents)
            finding = findings[int(key)]
            claim_kind = data["claim_kinds"][finding["fingerprint"]]
            outcome, reason = decide(answer, finding, documents, claim_kind)
            for new in detail["discoveries"]:
                if new["type"] == "conditional":
                    validate(diagnosis.materialize(new, data)[2], documents)
            results[key] = {**answer, **detail}
            if outcome == "unresolved":
                pending[key] = candidate
                needs = causal_check.requirements(answer, finding, claim_kind)
                mixed_version = (needs["behavior"] and answer["verdict"] in ("supported", "contradicted")
                                 and investigation.version_gap(candidate["evidence"], answer["citations"], documents))
                has_facts = any(not needs["behavior"] or documents[c["document"]]["kind"] in
                                ("source", "verified-branch", "owner-observation") for c in answer["citations"])
                if mixed_version or (conflicting_verdict(answer, needs) and has_facts):
                    conflicts.append(key)
                planned.extend(requests)
                if leads[key]:
                    source_run, prior = leads[key]
                    available = investigation.symbols(candidate["statement"] + " " + candidate["evidence"])
                    for doc in documents.values():
                        available.update(investigation.symbols(doc["text"]))
                    for hint in prior["queries"]:
                        if hint["symbol"] in available and hint["kind"] in investigation.KINDS:
                            planned.append(dict(hint, question="重新核对历史调查线索。", source_run=source_run))
                searches[key].extend({"symbol": req["symbol"], "kind": req["kind"]} for req in requests)
                previous[key] = reason
            else:
                previous.pop(key, None)
        if not pending:
            if identity and "source_run" not in receipt and all(r["verdict"] == "contradicted" and not r["discoveries"] and not r["gaps"] for r in rows.values()):
                reusable_turns[identity] = {"items": rows, "receipt": receipt}
            record["stop"] = "resolved"
            break
        if step == investigation.MAX_ROUNDS:
            record["stop"] = "round-limit"
            break
        if search is None:
            excluded = {doc.get("relative_path") for doc in documents.values()}
            search = investigation.ProjectEvidence(root, excluded)
        before = len(documents)
        fallback = []
        for candidate in pending.values():
            fallback.extend(investigation.fallback(candidate, documents, search.definitions))
        for requests in (planned, fallback):
            for request in requests:
                key = (request["kind"], request["symbol"])
                if key in tried:
                    continue
                if len(tried) >= 16:
                    search.limited = True
                    break
                tried.add(key)
                refs = []
                for doc in search.search(request):
                    ref = f"project{len(documents)}"
                    documents[ref] = doc
                    refs.append(ref)
                record["searches"].append(dict(request, documents=refs))
            if len(documents) > before:
                break
        record.update(skipped=search.skipped, limited=search.limited)
        reconsider = conflicts
        if len(documents) == before:
            stop = "no-more-matches" if tried else "no-identifier"
            if search.limited:
                stop = "search-limit"
            if conflicts and not retried:
                # Spend one of the remaining investigation turns, never a separate dispatch budget.
                retried = True
                record["stopped"] = {k: stop for k in pending if k not in conflicts}
                pending = {k: pending[k] for k in conflicts}
                previous = {k: previous[k] for k in conflicts}
            else:
                record["stop"] = "reasoning-conflict" if conflicts else stop
                record["stopped"] = {k: "reasoning-conflict" if k in conflicts else stop for k in pending}
                break
        data["investigation_sources"] = [doc for doc in documents.values() if doc.get("discovered")]
        for doc in data["investigation_sources"]:
            current = evidence_broker.read_source(root, doc["relative_path"])
            if current["snapshot_hash"] != doc["snapshot_hash"]:
                raise TurnError("verification-source-changed")
        active = pending
    data["investigation"] = history
    for key, queries in searches.items():
        if queries:
            reusable_turns[anchors[key]] = {"queries": queries}
    data["investigation_cache"] = reusable_turns
    return results, history[-1]["receipt"], None


def screen(store, root, batch_id, attempt, data, prepared, inputs, limit, progress):
    review, locations, origins = prepared
    if not review["findings"]:
        return
    documents = {"target": {"kind": "artifact", "relative_path": data["artifact_relative_path"],
                            "snapshot_hash": data["snapshot_hash"], "text": data["artifact_model_view"]}}
    peers = {d["artifact_relative_path"]: d for d in inputs.values()}
    paths = {data["artifact_relative_path"]}
    items = {}
    for index, finding in enumerate(review["findings"]):
        origin = origins.get(finding["fingerprint"], {})
        for source in origin.get("evidence_sources", []):
            path = source["relative_path"]
            if path not in paths:
                paths.add(path)
                documents[f"peer{len(paths)}"] = {"kind": "artifact", "relative_path": path,
                    "snapshot_hash": source["snapshot_hash"], "text": peers[path]["artifact_model_view"]}
        items[str(index)] = {k: finding[k] for k in ("statement", "evidence", "category", "evidence_plane", "claim_status")}
        observation = origin.get("verification_observation")
        if observation:
            ref = f"observation{index}"
            text = canonical(observation)
            kind = "cross-receipt" if "observed" in observation else "verified-branch"
            documents[ref] = {"kind": kind, "text": text, "snapshot_hash": digest(text.encode())}
            items[str(index)]["observation_ref"] = ref
    scope = data.get("verification_scope")
    if scope:
        for i, source in enumerate(evidence_broker.documents(root, scope)):
            documents[f"extra{i}"] = source
    packet = {"role": "defect-verifier", "version": "defect/v1", "items": items, "documents": documents}
    if scope and scope.get("project"):
        rows, receipt, identity = investigate(store, root, batch_id, attempt, data, packet,
                                              review["findings"], limit, progress)
    else:
        rows, receipt, identity = verify(store, batch_id, attempt, data, packet, limit, progress)
    if not isinstance(rows, dict) or rows.keys() != items.keys():
        raise TurnError("incomplete-defect-coverage")
    # Validate the whole primary response before dispatching another context.
    raw_rows = rows
    rows = {}
    details = {}
    findings = list(review["findings"])
    seen = {}
    for slot, candidate in list(items.items()):
        if not (scope and scope.get("project")) and isinstance(raw_rows[slot], dict) and "requests" in raw_rows[slot]:
            raise TurnError("invalid-defect-judgment")
        answer, detail = diagnosis.split(raw_rows[slot], candidate, documents)
        rows[slot] = answer
        details[slot] = detail
        if diagnosis.direct(raw_rows[slot]):
            continue
        detail["related_fingerprints"] = links = []
        for new in detail["discoveries"]:
            finding, lines, judgment = diagnosis.materialize(new, data)
            validate(judgment, documents)
            key = finding["fingerprint"]
            if key not in links:
                links.append(key)
            if key in seen:
                if new != seen[key]:
                    raise TurnError("conflicting-recheck-finding")
                continue
            if key in data["claim_kinds"]:
                raise TurnError("duplicate-recheck-identity")
            seen[key] = new
            index = str(len(findings))
            details[index] = {"recovered_from": findings[int(slot)]["fingerprint"],
                              "issue_type": new["type"], "relation": new["relation"],
                              "recommendation": new["recommendation"]}
            data["claim_kinds"][key] = judgment["kind"]
            findings.append(finding)
            review["findings"].append(finding)
            locations.update(lines)
            rows[index] = judgment
            items[index] = {k: finding[k] for k in ("statement","evidence","category","evidence_plane","claim_status")}
    if len(findings) > len(raw_rows):
        review["summary"] = "包含原文回查发现，逐项核对。"

    decisions = {}
    candidates = {}
    for index, finding in enumerate(findings):
        slot = str(index)
        kind = data["claim_kinds"][finding["fingerprint"]]
        decisions[slot] = decide(rows[slot], finding, documents, kind)
        # A retired positive claim must not compete with its replacement in blind review.
        if slot in raw_rows and rows[slot]["verdict"] == "supported" and not diagnosis.direct(raw_rows[slot]):
            continue
        if decisions[slot][0] in ("supported", "contradicted", "other-target"):
            candidates[slot] = dict(items[slot], **causal_check.requirements(rows[slot], finding, kind))
    audit = None
    initial = decisions.copy()
    if candidates:
        blind = dict(packet, version=causal_check.POLICY, items=candidates)
        proofs, audit, _ = verify(store, batch_id, attempt, data, blind, limit, progress)
        if not isinstance(proofs, dict) or proofs.keys() != candidates.keys():
            raise TurnError("incomplete-causal-coverage")
        for slot, candidate in candidates.items():
            gap = causal_check.reconcile(proofs[slot], rows[slot], candidate, documents)
            if gap:
                decisions[slot] = "unresolved", gap
    checks = []
    for index, finding in enumerate(findings):
        row = rows[str(index)]
        key = finding["fingerprint"]
        claim_kind = data["claim_kinds"][key]
        verdict, reason = decisions[str(index)]
        checks.append({"candidate_fingerprint": key, "claim_kind": claim_kind, "statement": finding["statement"],
                       "before_audit": initial[str(index)][0],
                       "outcome": verdict, "reason": reason, "judgment": row})
        checks[-1].update(details[str(index)])
        needs = causal_check.requirements(row, finding, claim_kind)
        if needs["behavior"]:
            checks[-1]["proof_scope"] = "observed" if needs["observed"] else "conditional"
        for turn in data.get("investigation", []):
            if str(index) in turn.get("stopped", {}):
                checks[-1]["investigation_stop"] = turn["stopped"][str(index)]
        if str(index) in candidates:
            checks[-1]["causal_proof"] = proofs[str(index)]
        original = str(index) in raw_rows
        if verdict != "supported" or (original and not diagnosis.direct(raw_rows[str(index)])):
            if original:
                checks[-1]["history_only"] = True
            review["findings"].remove(finding)
            origins.pop(key, None)
            locations.pop(key, None)
        else:
            cited = {ref["document"] for ref in row["citations"]}
            sources = {k: {f: v for f, v in documents[k].items() if f != "text"} for k in sorted(cited)}
            origins.setdefault(key, {})["defect_verification"] = {"judgment": row, "sources": sources}
            if needs["behavior"]:
                origins[key]["defect_verification"]["proof_scope"] = checks[-1]["proof_scope"]
    diagnosis.finish_rechecks(checks)
    if len(checks) != len(review["findings"]):
        review["summary"] = f"前置核验后保留 {len(review['findings'])} 项发现。"
    data["defect_checks"] = {"checks": checks, "receipt": receipt,
                             "sources": {k: {f: v for f, v in doc.items() if f != "text"}
                                         for k, doc in documents.items()}}
    if audit:
        data["defect_checks"]["causal_receipt"] = audit
    for cache_key, slots in data.get("cached_refutations", {}).items():
        if any(decisions[k][0] != "contradicted" for k in slots):
            # Shadow the old decision without changing the historical batch.
            data.setdefault("investigation_cache", {})[cache_key] = {"disputed": True}
            data["defect_checks"]["cache_disputed"] = True
    # Staged cache entries remain private until all their claims pass the blind check.
    for cache_key, entry in list(data.get("investigation_cache", {}).items()):
        if "items" in entry:
            if not all(decisions[k][0] == "contradicted" for k in entry["items"]):
                del data["investigation_cache"][cache_key]
            else:
                entry["audit"] = audit
    if "investigation" in data:
        data["defect_checks"]["investigation"] = data["investigation"]
    if scope and "history" in scope:
        data["defect_checks"]["history_lookup"] = {
            "version": scope["history_version"], "runtime_sha256": scope["runtime_hash"],
            "matched": len(scope["history"])}
    if identity and "source_run" not in receipt and all(
            c["outcome"] == "contradicted" and not c.get("gaps") and not c.get("discoveries") for c in checks):
        data["defect_cache"] = (identity, {"receipt": receipt, "items": raw_rows, "audit": audit})
