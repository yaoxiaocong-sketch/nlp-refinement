"""Independent proof transport with exact, packet-local line references."""
from .codex_exec import TurnError
from .cross_review import object_schema
from . import causal_check as cc

MAX_LINES = 12
LINK = object_schema({**{k: v for k, v in cc.LINK["properties"].items() if k != "quote"},
                      "first": {"type": "integer"},
                      "count": {"type": "integer", "enum": list(range(MAX_LINES + 1))}})

RULE = """
本次独立复核用行号引用替代抄录，不输出 quote。每个文档的 lines 是从 1 起编号的本片段原文行，编号仅在当前 document 内有效，不使用文件绝对行号。每个环节提供 document 及连续非空依据所在的 first（起始行号）、count（行数整数，1至12，不是结束行号）。定位实际支持该环节的最短充分范围，reason 解释该处如何支持结论。原规则允许无引用时使用空 document 和两个 0。不要虚构行号。"""

def numbered(packet):
    docs = {}
    for key, doc in packet["documents"].items():
        meta = {k: v for k, v in doc.items() if k != "text"}
        lines = {str(i): line for i, line in enumerate(doc["text"].split("\n"), 1)}
        docs[key] = dict(meta, lines=lines)
    return dict(packet, documents=docs)


def excerpt(lines, first, count, error):
    end = first - 1 + count
    if first < 1 or not 1 <= count <= MAX_LINES or end > len(lines):
        raise TurnError(error)
    quote = "\n".join(lines[first - 1:end])
    if not quote.strip():
        raise TurnError(error)
    return quote


def restore(rows, documents):
    error = "invalid-causal-range"
    result = {}
    lines = {}
    for key, proof in rows.items():
        if not isinstance(proof, dict) or set(proof) != set(cc.STAGES):
            raise TurnError(error)
        result[key] = {}
        for stage, link in proof.items():
            if not isinstance(link, dict) or link.keys() != LINK["properties"].keys():
                raise TurnError(error)
            ref, first, count = link["document"], link["first"], link["count"]
            if not isinstance(ref, str) or type(first) is not int or type(count) is not int:
                raise TurnError(error)
            if ref == "" and first == count == 0:
                quote = ""
            else:
                if ref not in documents:
                    raise TurnError(error)
                if ref not in lines:
                    lines[ref] = documents[ref]["text"].split("\n")
                quote = excerpt(lines[ref], first, count, error)
            result[key][stage] = {k: v for k, v in link.items() if k not in ("first", "count")}
            result[key][stage]["quote"] = quote
    return result
