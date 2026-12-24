"""Bind conditional proof requirements to independently selected evidence."""
from .codex_exec import TurnError
from .cross_review import object_schema

MODES = ["standard", "rule-refuted", "rule-conditional"]


def extend(schema):
    fields = schema["$defs"]["judgment"]["properties"]
    schema["$defs"]["judgment"] = object_schema({**fields, "basis": {"type": "string", "enum": MODES}})


def cache_matches(record, items):
    modes = record.get("basis")
    return (isinstance(modes, dict) and modes.keys() == items.keys()
            and all(mode in MODES for mode in modes.values()))


def take(items, blind, data):
    for key, row in items.items():
        if not isinstance(row, dict) or row.get("basis") not in MODES:
            raise TurnError("invalid-basis")
        data.setdefault("blind_basis" if blind else "basis", {})[key] = row.pop("basis")


def allows_rule_basis(finding, kind):
    return (kind == "conditional" and finding.get("claim_status") == "direct-static"
            and finding.get("evidence_plane") == "static")


def eligible(finding, kind, row):
    return allows_rule_basis(finding, kind) and row["kind"] in ("conditional", "textual")


def guidance(items):
    # Derive eligibility solely from A's original metadata. Never disclose B's decision to C.
    standard = [key for key, item in items.items() if item.get("claim_kind") == "conditional"
                and not allows_rule_basis(item, item["claim_kind"])]
    if not standard:
        return ""
    return ("\n控制器限定以下候选仅可使用 standard 证明范围：" + "、".join(standard)
            + "。行为主张的触发条件须核对实际生产者，不能仅凭目标指令或假设确认可达。"
              "无法证明时保留未知，不得改变主张。")


def route(row, docs, mode):
    citations = row["citations"]
    if mode == "rule-refuted" and row["verdict"] == "contradicted":
        return (row["consequence"] == "contradicted" and
                any(c["document"] == "target" and c["use"] == "counterevidence" for c in citations))
    if mode == "rule-conditional" and row["verdict"] == "supported" and row["target"] == "nl":
        return (any(c["document"] == "target" and c["use"] == "path" for c in citations)
                and any(docs[c["document"]]["kind"] == "source" and c["use"] in ("trigger", "path", "consequence")
                        for c in citations))
    return False


def check(row, proof, docs, mode, other):
    if mode != other:
        return "两轮证明范围不一致。"
    return evidence_gap(row, proof, docs, mode)


def evidence_gap(row, proof, docs, mode):
    if mode == "rule-refuted":
        link = proof["consequence"]
        if (link["document"] != "target" or link["state"] != "blocked" or not any(
                c["document"] == "target" and c["use"] == "counterevidence" and c["quote"] in link["quote"]
                for c in row["citations"])):
            return "未独立定位同一处反证。"
    if mode == "rule-conditional":
        if proof["path"]["document"] != "target" or not any(
                docs.get(proof[s]["document"], {}).get("kind") == "source" and proof[s]["state"] == "holds"
                for s in ("trigger", "path", "consequence")):
            return "缺少规则分支或适用实现。"
    return None


ADJUDICATION = """
独立裁决协议。不得假定哪一方正确。仅看原主张与快照，分别检验最强的成立见证和推翻它的最强反证，明确每一方需要哪些额外假设。把初始事实、外部输入、操作实际建立的保证、后续读取的状态分开写在既有推理字段。一次操作只检查当时的条件，与建立后续仍读取的独立保障，在证据上有何区别？比较仅改变主张所指因素后的结果。若另需独立故障才能复现，不得以此确认；若操作本身未建立继续满足目标的保证，也不得自行增加环境恒定的条件。严格按原陈述的可能性或必然性判断。证据不足则保留未知。
"""
def conflicts(initial, needs, proof):
    """Unknown links and rejected turns are never grounds for a second opinion."""
    if not needs["behavior"] or needs["observed"]:
        return False
    if initial == "contradicted":
        return all(link["state"] == "holds" and link["quote"].strip() for link in proof.values())
    if initial == "supported":
        return any(proof[k]["state"] == "blocked" and proof[k]["quote"].strip()
                   for k in ("trigger", "protection", "consequence"))
    return False
