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
