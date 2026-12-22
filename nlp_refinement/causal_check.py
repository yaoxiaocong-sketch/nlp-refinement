"""Blind reconstruction of a claim from the same snapshots, without the initial decision."""
from .codex_exec import TurnError
from .cross_review import object_schema

STAGES = ("expectation", "trigger", "path", "protection", "consequence")
STATES = ("holds", "blocked", "unknown", "not-applicable")
TEXT = {"type": "string"}
LINK = object_schema({"condition": TEXT, "state": {"type": "string", "enum": list(STATES)},
                      "document": TEXT, "quote": TEXT, "reason": TEXT})
PROOF = object_schema({name: {"$ref": "#/$defs/link"} for name in STAGES})
PRODUCERS = {"source", "owner-observation/observed_input", "verified-branch"}
POLICY = "causal-check/v1"


def requirements(row, finding, claim_kind):
    kinds = {claim_kind, row["kind"]}
    observed = "observed" in kinds or finding["claim_status"] == "observed-runtime"
    behavior = observed or "conditional" in kinds or finding["evidence_plane"] != "static"
    return {"behavior": behavior, "observed": observed, "contract": "contractual" in kinds,
            "textual": kinds == {"textual"} and not behavior and finding["claim_status"] == "direct-static"}


def blockers(row):
    return {stage for stage, field, value in (
        ("trigger", "reachability", "unreachable"), ("protection", "protection", "complete"),
        ("consequence", "consequence", "contradicted")) if row[field] == value}


def admissible(stage, doc, needs, blocked):
    kind = doc["kind"]
    if "field" in doc:
        kind += "/" + doc["field"]
    if stage == "expectation" and needs["contract"]:
        return kind == "contract"
    if not needs["observed"]:
        if (needs.get("basis") == "rule-refuted" and blocked
                and stage == "consequence" and kind == "artifact"):
            return True
        if (needs.get("basis") == "rule-conditional" and not blocked
                and stage == "trigger" and kind in {"artifact", "contract"}):
            return True
    if stage == "trigger":
        if needs["observed"] and not blocked:
            return kind == "owner-observation/observed_input"
        return kind in PRODUCERS and (not blocked or kind != "owner-observation/observed_input")
    if stage == "consequence" and needs["observed"]:
        return kind == "owner-observation/observed_result"
    if blocked and needs["behavior"]:
        return kind in {"source", "verified-branch", "contract", "owner-observation/observed_result"}
    return doc["kind"] not in {"test", "isolated-experiment"}


def reconcile(proof, row, needs, documents):
    if not isinstance(proof, dict) or set(proof) != set(STAGES):
        raise TurnError("invalid-causal-proof")
    observed = set()
    states = {}
    textual = (needs.get("textual") and not needs["behavior"] and not needs["contract"]
               and row["verdict"] == "supported" and row["target"] == "nl")
    for stage, link in proof.items():
        if (not isinstance(link, dict) or link.keys() != LINK["properties"].keys()
                or not all(isinstance(value, str) for value in link.values())
                or link["state"] not in STATES or not link["condition"].strip() or not link["reason"].strip()):
            raise TurnError("invalid-causal-link")
        state = link["state"]
        ref, quote = link["document"], link["quote"]
        if textual and state == "holds":
            if stage == "consequence" and not ref and not quote:
                # The expectation link anchors this independently reasoned consequence.
                states[stage] = state
                continue
        if state in ("unknown", "not-applicable") and not ref and not quote:
            states[stage] = state
            continue
        if ref not in documents or not quote.strip() or quote not in documents[ref]["text"]:
            raise TurnError("invalid-causal-quote")
        doc = documents[ref]
        if "observation_id" in doc:
            observed.add(doc["observation_id"])
        states[stage] = state if admissible(stage, doc, needs, state == "blocked") else "unknown"
    if textual and states["expectation"] == "holds" and proof["expectation"]["document"] != "target":
        return "文本复核需直接引用目标原文。"
    observed.update(documents[c["document"]]["observation_id"] for c in row["citations"]
                    if "observation_id" in documents[c["document"]])
    if len(observed) > 1:
        return "两轮引用了不同运行，需核实同一次运行的输入和结果。"
    if states["consequence"] == "holds" and "blocked" in states.values():
        return "独立复核同时认定必要条件被阻断且后果成立，需复查同一条路径。"
    if row["verdict"] == "contradicted":
        for stage in blockers(row):
            if (states[stage] == "blocked" and any(
                    c["use"] == "counterevidence" and admissible(stage, documents[c["document"]], needs, True)
                    for c in row["citations"])):
                return None
        return "独立复核未证实同一必要条件被排除，请核对反证适用的状态与范围。"
    if row["protection"] == "runtime-unknown" and proof["path"]["document"] != "target":
        return "外部保护未知，独立复核需要定位到目标指令本身的执行分支。"
    for stage in STAGES:
        required = needs["behavior"] or stage in ("expectation", "consequence")
        if states[stage] == "blocked" or (required and states[stage] != "holds"):
            return f"独立复核未证实必要条件「{proof[stage]['condition']}」。{proof[stage]['reason']}"
    return None
