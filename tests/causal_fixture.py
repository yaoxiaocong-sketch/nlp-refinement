"""Controlled second-reader responses for offline tests. Never imported by the controller."""


def proof_for(packet, blocked="none"):
    documents = packet["documents"]
    result = {}
    for key, item in packet["items"].items():
        links = {}
        for stage in ("expectation", "trigger", "path", "protection", "consequence"):
            ref = "target"
            if stage in ("trigger", "protection"):
                ref = next((k for k, doc in documents.items() if doc["kind"] == "source"
                            or doc.get("field") == "observed_input"), ref)
            if stage == "consequence" and item["observed"]:
                ref = next(k for k, doc in documents.items() if doc.get("field") == "observed_result")
            state = "blocked" if blocked == stage else "holds"
            if blocked in ("trigger", "protection") and stage == "consequence":
                state = "unknown"
            if not item["behavior"] and stage not in ("expectation", "consequence"):
                state = "not-applicable"
            links[stage] = dict(state=state, condition=stage, reason="controlled " + state,
                                document=ref, quote=documents[ref]["text"].strip()[:180])
        result[key] = links
    return result


def scope_fixture(packet, key, behavior=False):
    frozen = packet.get("frozen", {}).get(key)
    spec = dict(object="function" if behavior else "text", quantifier="exists" if behavior else "direct",
                subject="fixture", predicate=packet["items"][key]["statement"], conditions="normal",
                assumptions="none", ambiguity="none")
    ref = next((k for k, d in packet["documents"].items() if d["kind"]=="source"), "target")
    evidence = dict(document=ref, quote=packet["documents"][ref]["text"][:180], use="coverage")
    return dict(coverage="all", binding="unknown", premise="none", conflict=False, links=[evidence],
                local_fact="none", gap="none", **({"scope_ref": frozen["id"]} if frozen else {"spec": spec}))
def wire_fixture(turn):
    """Encode existing semantic test doubles with the real line-reference protocol."""
    import json
    from dataclasses import replace

    def call(prompt, **kwargs):
        packet = json.loads(prompt)
        if packet["role"] != "defect-verifier":
            return turn(prompt, **kwargs)
        docs = packet["documents"]
        blind = packet["version"] == "causal-check/v1"
        anchors = {}
        for key, doc in docs.items():
            numbered = doc.pop("lines")
            ordered = sorted(numbered, key=lambda n: int(n.split("L")[-1]))
            doc["text"] = "\n".join(numbered[n] for n in ordered)
            anchors[key] = ordered
        final = turn(json.dumps(packet).encode(), **kwargs)
        obj = json.loads(final.output)

        def locate(link):
            key = link.pop("document")
            quote = link.pop("quote")
            text = docs.get(key, {}).get("text", "")
            pos = text.find(quote)
            if not key and not quote:
                return "", 0, 0
            if pos < 0 or not quote.strip():
                return key, -1, 1
            return key, text.count("\n", 0, pos) + 1, quote.rstrip("\n").count("\n") + 1

        for slot, row in obj["items"].items():
            if "basis" in row:
                continue
            if blind:
                for link in row.values():
                    key, first, count = locate(link)
                    link.update(document=key, first=first, count=count)
                if "original_statement" in packet["items"][slot]:
                    row["relation_check"] = dict(decision="same", original_question="原", new_question="新", test="关联")
            else:
                for item in [row, *row.get("discoveries", [])]:
                    for link in item.get("citations", []):
                        key, first, count = locate(link)
                        link.update(anchor=anchors[key][first-1] if first > 0 else "missing", count=count)
            row["basis"] = "standard"
        return replace(final, output=json.dumps(obj).encode())
    return call
