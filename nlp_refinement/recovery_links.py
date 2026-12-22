"""A recovered claim has one proof and a separate relationship to each original."""
from .cross_review import object_schema
from .codex_exec import TurnError


RULE = """
对于带 original_statement 的新候选，独立核查它与原主张的关系，不推测初判。先还原两个主张各自涉及的最小执行义务，在 original_question 和 new_question 写出适用条件、义务主体、动作、受约束对象及具体属性。把对规则的评价与规则本身分开：存在性、准确性、一致性、可执行性是评价角度，不是义务。对声称某项内容缺失的主张，仍要还原它期待原文规定哪一项义务。
在 test 对比两项义务。只要在原适用条件下实际约束同一行为的同一属性，就用 same，不要求两个指控同真同假，也不要求修复一个就改变另一个命题的真值。检查整项义务可以发现不同于原指控的真实缺陷。若属性不同但一个是落实另一个不可缺的前置条件，用 necessary。若行为或约束属性不同且彼此不依赖，或必须引入另一个独立故障、变更适用条件才能关联，用 separate。共同上位任务、相同段落或主体均不足以建立关联。依据不足用 uncertain。无论关系如何都须独立复核新候选本身的全部证据。
"""
OPTIONS = ["same", "necessary", "separate", "uncertain"]
TEXT = {"type": "string"}
RELATION = object_schema(dict(original_question=TEXT, new_question=TEXT, test=TEXT,
                              decision={"type": "string", "enum": OPTIONS}))


def bind(candidates, parents, findings):
    for slot, links in parents.items():
        if slot not in candidates:
            continue
        statements = {k: findings[int(k)]["statement"] for k in links}
        if len(links) == 1:
            candidates[slot]["original_statement"] = next(iter(statements.values()))
        else:
            candidates[slot]["original_statements"] = statements


def extend(schema, items):
    rule = ""
    for key, item in items.items():
        if "original_statements" in item:
            field = {"relation_checks": object_schema({k: RELATION for k in item["original_statements"]})}
            rule = RULE + "带 original_statements 时，对每条原主张分别按原键输出 relation_checks，缺陷本身只复核一次。"
        elif "original_statement" in item:
            field = {"relation_check": RELATION}
            rule = rule or RULE
        else:
            continue
        schema["properties"]["items"]["properties"][key] = object_schema({
            **schema["$defs"]["judgment"]["properties"], **field})
    return rule


def take(data, items, rows):
    for key, item in items.items():
        if "original_statements" in item:
            checks = rows[key].pop("relation_checks", None)
            if not isinstance(checks, dict) or checks.keys() != item["original_statements"].keys():
                raise TurnError("invalid-relation")
        elif "original_statement" in item:
            checks = {None: rows[key].pop("relation_check", None)}
        else:
            continue
        for value in checks.values():
            if (not isinstance(value, dict) or value.keys() != RELATION["properties"].keys()
                    or not all(isinstance(v, str) and v.strip() for v in value.values())
                    or value["decision"] not in OPTIONS):
                raise TurnError("invalid-relation")
        data.setdefault("relation_check", {})[key] = checks


def apply(slot, parents, findings, details, checks, gap):
    key = findings[int(slot)]["fingerprint"]
    detail = details[slot]
    if len(parents) == 1:
        detail["relation_check"] = checks[None]
        checks = {next(iter(parents)): checks[None]}
    else:
        detail["relation_checks"] = {
            findings[int(k)]["fingerprint"]: dict(check, relation=parents[k]) for k, check in checks.items()}
        # The summary follows a confirmed edge before a pending or unrelated one.
        primary = min(parents, key=lambda k: (
            checks[k]["decision"] not in ("same", "necessary"),
            checks[k]["decision"] == "separate", int(k)))
        detail["recovered_from"] = findings[int(primary)]["fingerprint"]
        detail["relation"] = parents[primary]
    linked = False
    for parent, check in checks.items():
        decision = check["decision"]
        if decision == "separate":
            details[parent]["related_fingerprints"].remove(key)
        elif decision == "uncertain":
            details[parent].setdefault("pending_relations", []).append(key)
        else:
            linked = True
    if not linked and not gap:
        if any(c["decision"] == "uncertain" for c in checks.values()):
            return "回查关联尚不明确。"
        detail["separate_issue"] = True
    return gap
