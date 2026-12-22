"""One packet-local namespace for B's document and line, with no fallback or fuzzy matching."""
from copy import deepcopy

from .cross_review import object_schema
from .codex_exec import TurnError

from .span import MAX_LINES, excerpt

RULE = """
B 的 citations（包括新候选内）以 anchor、count、use 取代 document、quote、use。文档的 lines 每行带唯一锚点，例如 d0L2 只对应第一个文档的第 2 行。复制证据起始行的锚点，count 是连续行数 1 至 12，通常只需 1。不得跨文档，不得把文件自身行号当成锚点。控制器据此精确还原来源与原文。其他字段中需要逐字引用的地方（原文回查、新候选、缺口）仍只复制连续原文，不包括锚点和结构标记。引用须证明给出的理由，不能以关联话题代替证据。
"""


def prepare(packet, schema):
    docs = {}
    table = {}
    for i, (key, doc) in enumerate(packet["documents"].items()):
        lines = doc["text"].split("\n")
        numbered = {}
        for j, line in enumerate(lines):
            anchor = f"d{i}L{j+1}"
            numbered[anchor] = line
            if line.strip():
                table[anchor] = (key, lines, j)
        docs[key] = {**{k: v for k, v in doc.items() if k != "text"}, "lines": numbered}
    schema = deepcopy(schema)
    props = schema["$defs"]["judgment"]["properties"]
    old = props["citations"]["items"]
    new = object_schema(dict(use=old["properties"]["use"],
                             anchor={"type": "string", "pattern": "^d[0-9]+L[1-9][0-9]*$"},
                             count={"type": "integer", "enum": list(range(1, MAX_LINES + 1))}))
    props["citations"]["items"] = new
    for opt in props["discoveries"]["items"]["anyOf"]:
        if "citations" in opt["properties"]:
            opt["properties"]["citations"]["items"] = new
    return dict(packet, documents=docs), schema, table


def restore(rows, table):
    for row in rows.values():
        if not isinstance(row.get("discoveries"), list):
            raise TurnError("invalid-candidate-diagnosis")
        for item in [row, *row["discoveries"]]:
            if not isinstance(item, dict) or not isinstance(item.get("citations", []), list):
                raise TurnError("invalid-defect-citation")
            refs = []
            for c in item.get("citations", []):
                if (not isinstance(c, dict) or set(c) != {"anchor", "count", "use"}
                        or not isinstance(c["anchor"], str) or c["anchor"] not in table
                        or type(c["count"]) is not int or not 1 <= c["count"] <= MAX_LINES):
                    raise TurnError("invalid-citation-anchor")
                key, lines, start = table[c["anchor"]]
                quote = excerpt(lines, start + 1, c["count"], "invalid-citation-range")
                refs.append(dict(document=key, use=c["use"], quote=quote))
            if "citations" in item:
                item["citations"] = refs
