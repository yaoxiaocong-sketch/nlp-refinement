"""Check claims before admitting findings to the proposal pipeline."""
import re
import time

from . import anchors, proof_scope, recovery_links, span
from . import diagnosis, causal_check, codex_exec, evidence_broker, investigation
from .codex_exec import TurnError, canonical, decode, digest, safe_strings
from .cross_review import CLAIM_KINDS, object_schema
from .state_store import ReusedThread


VERIFICATION_POLICY = "V12"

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
                         "symbol": {"type": "string", "pattern": "^" + investigation.IDENTIFIER_BODY + "$"},
                         "question": TEXT})
PROJECT_JUDGMENT = object_schema({**JUDGMENT["properties"], "requests": {"type": "array", "items": REQUEST, "maxItems": 4}})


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


def decide(row, finding, documents, claim_kind, mode="standard"):
    uses = validate(row, documents)
    observations = {documents[ref["document"]]["observation_id"] for ref in row["citations"]
                    if "observation_id" in documents[ref["document"]]}
    if len(observations) > 1:
        return "unresolved", "需用同一次运行的输入、接口结果、持久化和最终输出核对因果链。"
    needs = causal_check.requirements(row, finding, claim_kind)
    if proof_scope.eligible(finding, claim_kind, row) and proof_scope.route(row, documents, mode):
        needs["basis"] = mode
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
        producers = causal_check.PRODUCERS
        if needs.get("basis") == "rule-conditional":
            producers = producers | {"artifact", "contract"}
        if (row["reachability"] != "reachable" or not uses["trigger"] & producers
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
    return guide + (span.RULE if version == causal_check.POLICY else anchors.RULE)


def verify(store, batch_id, attempt, data, packet, limit, progress):
    instructions = verification_guide(packet["version"]) + proof_scope.guidance(packet["items"])
    if packet["version"] != causal_check.POLICY and any(
            doc.get("discovered") and investigation.OPTION.search(doc["text"])
            for doc in packet["documents"].values()) and any(
            investigation.options(item["statement"] + " " + item["evidence"]) for item in packet["items"].values()):
        instructions += ("\n核对命令选项时，区分选择输入时的信息与执行后的拒绝。只有阻止主张所指后果的保护才标为 complete。"
                         "接口要求与原文直接相反才是契约冲突。原文没有说明一项必要选择时，单独回查信息缺失，"
                         "核对参数声明、处理分支和反证。引用须绑定当前版本，不以相似副本代替。")
    if data.get("adjudication"):
        instructions += proof_scope.ADJUDICATION
    schema = object_schema({"items": object_schema({key: {"$ref": "#/$defs/judgment"} for key in packet["items"]})})
    project = "investigation" in packet
    schema["$defs"] = {"judgment": diagnosis.schema(PROJECT_JUDGMENT if project else JUDGMENT)}
    blind = packet["version"] == causal_check.POLICY
    if blind:
        original_documents = packet["documents"]
        schema["$defs"] = {"judgment": causal_check.PROOF, "link": span.LINK}
        packet = span.numbered(packet)
    else:
        packet, schema, table = anchors.prepare(packet, schema)
    proof_scope.extend(schema)
    if blind:
        instructions += recovery_links.extend(schema, packet["items"])
    safe_strings(packet)
    wire = canonical(packet)
    if len(wire) > limit:
        raise TurnError("defect-input-too-large", prompt_chars=len(wire), max_chars=limit)
    receipt = {"run_id": data["run_id"], "parent_attempt": attempt, "model": codex_exec.MODEL,
               "prompt_sha256": digest(wire.encode()), "prompt_chars": len(wire), "prompt_bytes": len(wire.encode()),
               "instructions_sha256": digest(instructions.encode()),
               "output_schema_sha256": digest(canonical(schema).encode())}
    identity = digest(canonical([VERIFICATION_POLICY, causal_check.POLICY, packet["version"], data["claim_kinds"], receipt["model"], receipt["prompt_sha256"],
                                 receipt["instructions_sha256"], receipt["output_schema_sha256"]]).encode())
    reusable = not blind and not data.get("adjudication") and not any(doc["kind"] in ("owner-observation", "isolated-experiment", "cross-receipt")
                       for doc in packet["documents"].values())
    # Only cache a project turn after searching again. A new producer can appear even
    # when the NL snapshot is unchanged. The fresh packet binds every matched excerpt.
    if project and (packet["investigation"].get("incomplete") or packet["investigation"].get("reconsider")):
        reusable = False
    cached = store.retained_premise_result(data["run_id"], identity) if reusable else None
    if cached and cached[1].get("audit") and proof_scope.cache_matches(cached[1], packet["items"]):
        data.setdefault("basis", {}).update(cached[1]["basis"])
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
    receipt.update(thread=final.thread, output_sha256=digest(final.output), codex_executable=final.executable,
                   **final.transport_summary())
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
    rows = result["items"]
    if not isinstance(rows, dict) or rows.keys() != packet["items"].keys():
        raise TurnError("incomplete-causal-coverage" if blind else "incomplete-defect-coverage")
    proof_scope.take(rows, blind, data)
    if not blind:
        anchors.restore(rows, table)
    else:
        recovery_links.take(data, packet["items"], rows)
        result["items"] = span.restore(result["items"], original_documents)
    return result["items"], receipt, identity if reusable else None


def investigation_key(data, finding):
    """A lead for fresh searches, never authority to reuse a verdict."""
    anchor = [data["artifact_relative_path"], finding["invariant_id"], finding["category"],
              data["claim_kinds"][finding["fingerprint"]], finding["evidence"]]
    return digest(canonical(["investigation-leads/v1", anchor]).encode())


def check_sources(root, data, documents):
    data["investigation_sources"] = [doc for doc in documents.values() if doc.get("discovered")]
    for doc in data["investigation_sources"]:
        current = evidence_broker.read_source(root, doc["relative_path"])
        if current["snapshot_hash"] != doc["snapshot_hash"]:
            raise TurnError("verification-source-changed")


def rechecked_without_gap(answer, detail, requests, candidate, documents):
    """A mixed claim stays unresolved. Its replacement still needs an independent proof."""
    if (answer["verdict"] != "unresolved" or detail["quality"] != "mixed"
            or not detail["discoveries"] or detail["gaps"] or requests):
        return False
    citations = answer["citations"]
    external = {c["use"] for c in citations if documents[c["document"]]["kind"] in ("source", "contract")}
    return ({"trigger", "path", "consequence", "counterevidence"} <= external
            and any(c["document"] == "target" and c["use"] == "expectation" for c in citations)
            and not investigation.version_gap(candidate["evidence"], citations, documents))


def investigate(store, root, batch_id, attempt, data, packet, findings, limit, progress):
    """Collect project evidence before B. Only unresolved claims need follow-up turns."""
    documents = packet["documents"]
    active = packet["items"]
    results = {}
    history = []
    excluded = {doc.get("relative_path") for doc in documents.values()}
    search = investigation.ProjectEvidence(root, excluded)
    initial = []
    search.collect_initial(investigation.initial_queries(active.values(), documents, search),
                           documents, initial)
    check_sources(root, data, documents)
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
        context["incomplete"] = bool(search.limited or search.skipped or search.deferred)
        context["initial_lookup"] = step == 0
        turn = dict(packet, version="defect/v2", items=active, investigation=context)
        if len(canonical(turn)) > limit and step:
            history[-1]["stop"] = "input-limit"
            break
        rows, receipt, identity = verify(store, batch_id, attempt, data, turn, limit, progress)
        if not isinstance(rows, dict) or rows.keys() != active.keys():
            raise TurnError("incomplete-defect-coverage")
        record = {"round": step, "receipt": receipt, "judgments": rows, "searches": initial if step == 0 else [],
                  "skipped": search.skipped, "limited": search.limited or bool(search.deferred),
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
            outcome, reason = decide(answer, finding, documents, claim_kind, data["basis"][key])
            for new in detail["discoveries"]:
                if new["type"] == "conditional":
                    validate(diagnosis.materialize(new, data)[2], documents)
            results[key] = {**answer, **detail}
            if outcome == "unresolved":
                if not leads[key] and rechecked_without_gap(answer, detail, requests, candidate, documents):
                    record.setdefault("stopped", {})[key] = "rechecked"
                    previous.pop(key, None)
                    continue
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
                reusable_turns[identity] = {"items": rows, "receipt": receipt,
                                            "basis": {k: data["basis"][k] for k in rows}}
            record["stop"] = "rechecked" if record.get("stopped") else "resolved"
            break
        if step == investigation.MAX_ROUNDS:
            record["stop"] = "round-limit"
            break
        before = len(documents)
        fallback = []
        for candidate in pending.values():
            fallback.extend(investigation.fallback(candidate, documents, search.definitions))
        for requests in (planned, search.deferred, fallback):
            search.collect(requests, documents, record["searches"])
            if requests is search.deferred:
                search.deferred.clear()
            if len(documents) > before:
                break
        record.update(skipped=search.skipped, limited=search.limited or bool(search.deferred))
        reconsider = conflicts
        if len(documents) == before:
            stop = "no-more-matches" if search.tried else "no-identifier"
            if search.limits == {"per-query"}:
                stop = "ranked-subset"
            elif search.limited:
                stop = "search-limit"
            if conflicts and not retried:
                # Spend one of the remaining investigation turns, never a separate dispatch budget.
                retried = True
                record.setdefault("stopped", {}).update({k: stop for k in pending if k not in conflicts})
                pending = {k: pending[k] for k in conflicts}
                previous = {k: previous[k] for k in conflicts}
            else:
                record["stop"] = "reasoning-conflict" if conflicts else stop
                record.setdefault("stopped", {}).update(
                    {k: "reasoning-conflict" if k in conflicts else stop for k in pending})
                break
        check_sources(root, data, documents)
        active = pending
    history[-1]["coverage"] = dict(indexed_files=len(search.files), queries=len(search.tried),
                                   excerpts=len(search.seen), characters=search.chars,
                                   limits=sorted(search.limits))
    data["investigation"] = history
    for key, queries in searches.items():
        if queries:
            reusable_turns[anchors[key]] = {"queries": queries}
    data["investigation_cache"] = reusable_turns
    return results, history[-1]["receipt"], None


def proof_gap(proof, row, candidate, documents, finding, verdict, mode, other):
    # A sufficient standard proof does not need agreement on an auxiliary label.
    gap = causal_check.reconcile(proof, row, candidate, documents)
    kind = candidate.get("claim_kind")
    if (proof_scope.eligible(finding, kind, row) and proof_scope.route(row, documents, mode)
            and (gap or decide(row, finding, documents, kind)[0] != verdict)):
        return (causal_check.reconcile(proof, row, dict(candidate, basis=mode), documents)
                or proof_scope.check(row, proof, documents, mode, other))
    return gap


def scope_dispute(proof, row, candidate, documents, finding, mode, other):
    """A complete static rule proof with conflicting scopes merits one fresh pair, never acceptance."""
    rule = "rule-conditional"
    if ({mode, other} != {"standard", rule} or candidate["observed"]
            or not proof_scope.eligible(finding, candidate["claim_kind"], row)
            or not proof_scope.route(row, documents, rule)
            or any(link["state"] != "holds" for link in proof.values())):
        return False
    return (not causal_check.reconcile(proof, row, dict(candidate, basis=rule), documents)
            and not proof_scope.evidence_gap(row, proof, documents, rule))


def adjudicate(store, batch_id, attempt, data, packet, slot, finding, limit, progress):
    """One fresh pair on the same documents. Never permit recursive retry or cache reuse."""
    item = packet["items"][slot]
    documents = packet["documents"]
    context = dict(run_id=data["run_id"], claim_kinds=data["claim_kinds"], adjudication=True)
    turn = dict(packet, items={slot: item})
    if data.get("verification_scope", {}).get("project"):
        turn.update(version="defect/v2", investigation=dict(round=0, remaining=0, previous={},
                    initial_lookup=False, incomplete=any(h["limited"] or h["skipped"] for h in data["investigation"])))
    rows, receipt, _ = verify(store, batch_id, attempt, context, turn, limit, progress)
    raw = rows[slot]
    if "investigation" in turn:
        investigation.requests_for(raw, item, documents)
    elif "requests" in raw:
        raise TurnError("invalid-defect-judgment")
    row, detail = diagnosis.split(raw, item, documents)
    for new in detail["discoveries"]:
        validate(diagnosis.materialize(new, data)[2], documents)
    mode = context["basis"][slot]
    kind = item["claim_kind"]
    decision = decide(row, finding, documents, kind, mode)
    record = dict(receipt=receipt, judgment=raw, basis=mode, accepted=False)
    candidate = dict(item, **causal_check.requirements(row, finding, kind))
    if (not candidate["behavior"] or candidate["observed"] or detail["gaps"] or detail["discoveries"]
            or decision[0] not in ("supported", "contradicted")
            or (decision[0] == "supported" and not diagnosis.direct(raw))):
        return record, None
    blind = dict(packet, items={slot: candidate}, version=causal_check.POLICY)
    proofs, audit, _ = verify(store, batch_id, attempt, context, blind, limit, progress)
    proof = proofs[slot]
    other = context["blind_basis"][slot]
    gap = proof_gap(proof, row, candidate, documents, finding, decision[0], mode, other)
    record.update(causal_receipt=audit, causal_proof=proof, blind_basis=other, accepted=not gap)
    if gap:
        record["reason"] = gap
        return record, None
    return record, (row, detail, decision, proof)


def evidence_for_handoff(row, proof, documents, related=()):
    """Carry verified external citations forward without exposing the blind verdict."""
    refs = {c["document"] for c in row["citations"]}
    citations, context = [], []
    seen = {(c["document"], c["quote"]) for c in row["citations"]}
    for stage, link in proof.items():
        ref = link["document"]
        if not ref or not link["quote"] or documents[ref]["kind"] not in ("source", "contract", "test"):
            continue
        if link["quote"] not in documents[ref]["text"]:
            raise TurnError("invalid-causal-quote")
        refs.add(ref)
        if (ref, link["quote"]) not in seen:
            citations.append(dict(document=ref, quote=link["quote"], stage=stage))
            seen.add((ref, link["quote"]))
    for original in related:
        for citation in original["citations"]:
            ref, quote = citation["document"], citation["quote"]
            if (ref, quote) in seen or documents[ref]["kind"] not in ("source", "contract", "test"):
                continue
            if not quote.strip() or quote not in documents[ref]["text"]:
                raise TurnError("defect-quote-not-in-snapshot")
            refs.add(ref)
            seen.add((ref, quote))
            context.append(dict(document=ref, quote=quote))
    sources = {k: {f: v for f, v in documents[k].items() if f != "text"} for k in sorted(refs)}
    result = dict(judgment=row, sources=sources)
    if citations:
        result["independent_citations"] = citations
    if context:
        result["related_source_context"] = context
    return result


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
        items[str(index)]["claim_kind"] = data["claim_kinds"][finding["fingerprint"]]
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
    parents = {}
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
                index, prior = seen[key]
                if any(new[k] != prior[k] for k in new if k != "relation"):
                    raise TurnError("conflicting-recheck-finding")
                parents[index][slot] = new["relation"]
                continue
            if key in data["claim_kinds"]:
                raise TurnError("duplicate-recheck-identity")
            index = str(len(findings))
            seen[key] = (index, new)
            parents[index] = {slot: new["relation"]}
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
        decisions[slot] = decide(rows[slot], finding, documents, kind, data["basis"].get(slot, "standard"))
        # A retired positive claim must not compete with its replacement in blind review.
        if slot in raw_rows and rows[slot]["verdict"] == "supported" and not diagnosis.direct(raw_rows[slot]):
            continue
        if decisions[slot][0] in ("supported", "contradicted", "other-target"):
            candidates[slot] = dict(items[slot], **causal_check.requirements(rows[slot], finding, kind))
    recovery_links.bind(candidates, parents, findings)
    proofs = {}
    audit = None
    initial = decisions.copy()
    if candidates:
        blind = dict(packet, version=causal_check.POLICY, items=candidates)
        proofs, audit, _ = verify(store, batch_id, attempt, data, blind, limit, progress)
        for slot, candidate in candidates.items():
            finding = findings[int(slot)]
            gap = proof_gap(proofs[slot], rows[slot], candidate, documents, finding, initial[slot][0],
                            data["basis"].get(slot, "standard"), data["blind_basis"][slot])
            if slot in parents:
                gap = recovery_links.apply(slot, parents[slot], findings, details, data["relation_check"][slot], gap)
            if gap:
                decisions[slot] = "unresolved", gap
    # Validate *all* first-pass proofs before any further dispatch. A recovered
    # claim never competes in a second round against its own originating claim.
    disputed = {}
    for slot in raw_rows:
        if slot not in candidates or decisions[slot][0] != "unresolved":
            continue
        if not proof_scope.conflicts(initial[slot][0], candidates[slot], proofs[slot]):
            if initial[slot][0] != "supported" or details[slot]["gaps"] or not scope_dispute(
                    proofs[slot], rows[slot], candidates[slot], documents, findings[int(slot)],
                    data["basis"][slot], data["blind_basis"][slot]):
                continue
            decisions[slot] = "unresolved", "两轮对证明范围的要求不一致，需区分规则本身的约束和实际运行时输入。"
        record, replacement = adjudicate(store, batch_id, attempt, data, packet, slot,
                                         findings[int(slot)], limit, progress)
        disputed[slot] = record
        if replacement:
            record["previous"] = dict(judgment=raw_rows[slot], proof=proofs[slot], reason=decisions[slot][1])
            rows[slot], details[slot], decisions[slot], proofs[slot] = replacement
            initial[slot] = decisions[slot]
            if decisions[slot][0] == "contradicted":
                details[slot]["related_fingerprints"] = []
            for child, links in parents.items():
                if slot in links and all(disputed.get(k, {}).get("accepted") for k in links):
                    details[child]["superseded"] = True
    checks = []
    for index, finding in enumerate(findings):
        row = rows[str(index)]
        key = finding["fingerprint"]
        claim_kind = data["claim_kinds"][key]
        verdict, reason = decisions[str(index)]
        checks.append({"candidate_fingerprint": key, "claim_kind": claim_kind, "statement": finding["statement"],
                       "claim_status": finding["claim_status"], "evidence_plane": finding["evidence_plane"],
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
        if (checks[-1].get("separate_issue") or checks[-1].get("superseded") or verdict != "supported"
                or (original and not diagnosis.direct({**row, **details[str(index)]}))):
            if original:
                checks[-1]["history_only"] = True
            review["findings"].remove(finding)
            origins.pop(key, None)
            locations.pop(key, None)
        else:
            related = (rows[k] for k in parents.get(str(index), {})
                       if key in details[k].get("related_fingerprints", ())
                       and key not in details[k].get("pending_relations", ()))
            origins.setdefault(key, {})["defect_verification"] = evidence_for_handoff(
                row, proofs[str(index)], documents, related)
            if needs["behavior"]:
                origins[key]["defect_verification"]["proof_scope"] = checks[-1]["proof_scope"]
    diagnosis.finish_rechecks(checks)
    if len(checks) != len(review["findings"]):
        review["summary"] = f"前置核验后保留 {len(review['findings'])} 项发现。"
    data["defect_checks"] = {"verification_policy": VERIFICATION_POLICY, "checks": checks, "receipt": receipt,
                             "sources": {k: {f: v for f, v in doc.items() if f != "text"}
                                         for k, doc in documents.items()}}
    data["defect_checks"]["proof_basis"] = {"verification": data["basis"], "blind": data.get("blind_basis", {})}
    if disputed:
        data["defect_checks"]["adjudications"] = disputed
    if audit:
        data["defect_checks"]["causal_receipt"] = audit
    for cache_key, slots in data.get("cached_refutations", {}).items():
        if any(k in disputed or decisions[k][0] != "contradicted" for k in slots):
            # Shadow the old decision without changing the historical batch.
            data.setdefault("investigation_cache", {})[cache_key] = {"disputed": True}
            data["defect_checks"]["cache_disputed"] = True
    # Staged cache entries remain private until all their claims pass the blind check.
    for cache_key, entry in list(data.get("investigation_cache", {}).items()):
        if "items" in entry:
            if not all(k not in disputed and decisions[k][0] == "contradicted" for k in entry["items"]):
                del data["investigation_cache"][cache_key]
            else:
                entry["audit"] = audit
    if "investigation" in data:
        data["defect_checks"]["investigation"] = data["investigation"]
    if scope and "history" in scope:
        data["defect_checks"]["history_lookup"] = {
            "version": scope["history_version"], "runtime_sha256": scope["runtime_hash"],
            "matched": len(scope["history"])}
    if identity and not disputed and "source_run" not in receipt and all(
            c["outcome"] == "contradicted" and not c.get("gaps") and not c.get("discoveries") for c in checks):
        data["defect_cache"] = (identity, {"receipt": receipt, "items": raw_rows, "audit": audit,
                                        "basis": dict(data["basis"])})
