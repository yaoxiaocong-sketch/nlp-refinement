"""Independent evidence requests and grounded textual findings, before blind review."""
from .codex_exec import TurnError, canonical, digest
from .cross_review import object_schema
from .review_adapter import materialize_review_judgment, REVIEW_JUDGMENT_SCHEMA

TEXT = {"type": "string"}
TYPES = {"policy": "签发版本、生效日期、适用条款及例外", "binding": "适用版本的生产者与消费调用点及中间转换",
         "contract": "有效接口定义、字段含义和合法取值", "incident": "同一次运行的输入、分支和最终输出",
         "source": "对应版本的实现及相关返回分支"}
QUALITY = ("accurate", "ambiguous", "inaccurate", "incomplete", "mixed")
ISSUES = ("contradiction", "ambiguity", "missing-instruction")
def choice(values):
    return dict(type="string", enum=list(values))

GAP = object_schema(dict(basis_document=TEXT, basis_quote=TEXT, type=choice(TYPES), owner=TEXT, need=TEXT, impact=TEXT,
                         limitation_document=TEXT, limitation_quote=TEXT))
NEW = object_schema(dict(relation=TEXT, type=choice(ISSUES), statement=TEXT, quote=TEXT, consequence=TEXT,
                         countercheck=TEXT, recommendation=TEXT, severity=choice(("P0","P1","P2","P3"))))
RECHECK = object_schema(dict(quote=TEXT, result=TEXT))
FIELDS = dict(recheck=RECHECK, quality=choice(QUALITY), clarification=TEXT,
              gaps=dict(type="array", items=GAP, maxItems=3),
              discoveries=dict(type="array", items=NEW, maxItems=2))

def schema(base):
    conditional = object_schema({**NEW["properties"], "type": choice(["conditional"]),
                                 "protection": base["properties"]["protection"],
                                 "citations": base["properties"]["citations"]})
    discoveries = dict(FIELDS["discoveries"], items={"anyOf": [NEW, conditional]})
    return object_schema({**base["properties"], **FIELDS, "discoveries": discoveries})


def direct(row):
    return row.get("quality") == "accurate" and row.get("verdict") == "supported" and row.get("target") == "nl"

def require(ok):
    if not ok:
        raise TurnError("invalid-candidate-diagnosis")

def check_fields(item, spec, optional=()):
    require(isinstance(item, dict) and item.keys() == spec["properties"].keys())
    for key, value in item.items():
        require(isinstance(value, str) and (key in optional or value.strip()))
        if "enum" in spec["properties"][key]:
            require(value in spec["properties"][key]["enum"])

def split(row, candidate, docs):
    require(isinstance(row, dict) and FIELDS.keys() <= row.keys())
    detail = {k: row[k] for k in FIELDS}
    require(detail["quality"] in QUALITY and isinstance(detail["clarification"], str))
    if detail["quality"] != "accurate":
        require(detail["clarification"].strip())
    for key in ("gaps","discoveries"):
        require(isinstance(detail[key],list) and len(detail[key]) <= FIELDS[key]["maxItems"])
    review = detail["recheck"]
    check_fields(review, RECHECK, ("quote", "result"))
    if not direct(row):
        require(review["quote"].strip() and review["quote"] in docs["target"]["text"]
                and review["result"].strip())
    else:
        require(not detail["discoveries"] and not review["quote"] and not review["result"])
    for gap in detail["gaps"]:
        check_fields(gap, GAP, ("limitation_document","limitation_quote"))
        basis = gap["basis_document"]
        require(basis in docs and gap["basis_quote"] in docs[basis]["text"])
        ref, quote = gap["limitation_document"], gap["limitation_quote"]
        if ref or quote:
            require(ref in docs and docs[ref]["kind"] in ("contract","source","owner-observation")
                    and quote.strip() and quote in docs[ref]["text"])
    for new in detail["discoveries"]:
        require(isinstance(new, dict))
        if new.get("type") == "conditional":
            require(new.keys() == NEW["properties"].keys() | {"protection", "citations"})
            check_fields({k: new[k] for k in NEW["properties"]},
                         object_schema({**NEW["properties"], "type": choice(["conditional"])}))
        else:
            check_fields(new, NEW)
        require(new["quote"] in docs["target"]["text"])
    return {k:v for k,v in row.items() if k not in FIELDS and k != "requests"}, detail

def materialize(new, data):
    severity = new["severity"]
    gate = {"P0":"blocking","P1":"blocking","P2":"needs-user-decision","P3":"recordable-risk"}[severity]
    label = digest(canonical([new["type"],new["statement"].strip()]).encode())[:24]
    finding = dict(statement=new["statement"], evidence=new["quote"], category="semantic_workflow",
                   evidence_plane="static", claim_status="direct-static", impact_scope="single-artifact",
                   origin_severity=severity, effective_gate=gate, evidence_confidence="E2-direct",
                   last_probe=new["countercheck"], recommendation=new["recommendation"], invariant_id="NL-"+label)
    review, locations = materialize_review_judgment(dict(phase_name="review",schema_version=REVIEW_JUDGMENT_SCHEMA,
        reviewer_id="defect-verifier",summary="原文回查",findings=[finding]), data)
    answer = dict(kind="textual", reachability="not-applicable", protection="unknown",
                  consequence="supported", verdict="supported", target="nl", scope="目标原文",
                  reason=new["statement"], chain=new["consequence"], countercheck=new["countercheck"],
                  citations=[dict(document="target",quote=new["quote"],use="expectation")])
    if new["type"] == "conditional":
        answer.update(kind="conditional", reachability="reachable", protection=new["protection"],
                      citations=new["citations"], scope="所引生产者和目标规则")
    return review["findings"][0], locations, answer


def request_text(gap):
    parts = ["依据（" + gap["basis_document"] + "）" + gap["basis_quote"], gap["owner"] + "请提供" + TYPES[gap["type"]], gap["need"], gap["impact"]]
    if gap["limitation_document"]:
        parts.extend(["取证限制依据",gap["limitation_quote"],
            "程序改进建议：允许维护者导入经授权、标注版本和来源的只读证据快照，校验适用范围后重新核验。"])
    return "\n".join(parts)


def finish_rechecks(checks):
    """Project only completed local checks, without rewriting the candidate verdict."""
    by_id = {c["candidate_fingerprint"]: c for c in checks}
    for c in checks:
        if not c.get("recheck", {}).get("quote"):
            continue
        related = [by_id[key] for key in c["related_fingerprints"]]
        if c.get("pending_relations"):
            status = "verification-pending"
        elif any(d["outcome"] == "supported" for d in related):
            status = "confirmed"
        elif c["gaps"]:
            status = "evidence-needed"
        elif (any(d["outcome"] == "unresolved" for d in related)
              or (c["outcome"] == "unresolved" and
                  (c["quality"] == "accurate" or c["judgment"]["verdict"] != "unresolved"
                   or c.get("proof_scope") == "observed"))):
            status = "verification-pending"
        else:
            status = "no-related-finding"
        c["recheck_status"] = status


LABELS = {"confirmed":"本项已确认缺陷", "evidence-needed":"本项需要补充证据",
          "verification-pending":"本项核验未通过，暂未确认",
          "no-related-finding":"本项回查结束，未发现相关缺陷"}
