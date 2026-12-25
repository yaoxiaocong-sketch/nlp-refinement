"""Generate closed batch output shapes from the same contracts used at handoff."""
from .cross_review import object_schema
from .tui_workflow import is_no_draft

TEXT = {"type": "string"}


def choice(values):
    return {"type": "string", "enum": list(values)}


def array(item):
    return {"type": "array", "items": item}


def proposal(contract):
    edit = {k: TEXT for k in contract["collection_item_fields"]["proposals"]}
    edit["additional_target_invariants"] = array(TEXT)
    alternative = contract["alternative_item"]
    missing = {k: TEXT for k in alternative["exact_fields"]}
    missing["outcome"] = choice([alternative["outcome"]])
    return {"anyOf": [object_schema(edit), object_schema(missing)]}


def assessment(contract, *, followup=False, drafts=None):
    no_draft = contract["assessment_for_no_draft"]
    limits = contract["score_limits"]
    scores = object_schema({k: {"type": "integer", "minimum": 0, "maximum": limit}
                            for k, limit in limits.items()})
    variants = []
    for premise, fields in contract["additional_required_fields_by_premise"].items():
        common = {"finding_id": TEXT, "premise_status": choice([premise])}
        scored = dict(common, scores=scores, **{k: TEXT for k in fields})
        if "recommendation" in fields:
            scored["recommendation"] = choice(contract["supported_recommendation_choices"])
        undrafted = dict(common, drafting_reason=TEXT,
                         drafting_status=choice(no_draft["drafting_status_by_premise"][premise]))
        undrafted[no_draft["required_evidence_field"][premise]] = TEXT
        for missing, row in enumerate((scored, undrafted)):
            if drafts is not None:
                if not drafts[missing]:
                    continue
                row["finding_id"] = choice(drafts[missing])
            variants.append(object_schema(row))
            if premise == "unresolved" and not followup:
                variants.append(object_schema(dict(row, fact_check={"anyOf": [
                    object_schema({"kind": choice(["json-key"]), "key": TEXT}),
                    object_schema({"kind": choice(["setup-preview-order", "review-groups"])})
                ]})))
    return {"anyOf": variants}


def output(packet):
    contract = packet["contract"]
    if packet["role"] == "premise-reassessment":
        refs = {}
        variants = {}
        for key, body in packet["items"].items():
            draft = body["draft"]
            mode = "missing" if is_no_draft(draft) else "scored"
            refs[key] = {"$ref": "#/$defs/" + mode}
            if mode not in variants:
                forms = assessment(contract, followup=True)["anyOf"]
                variants[mode] = {"anyOf": [v for v in forms
                                             if ("scores" in v["properties"]) == (mode == "scored")]}
        schema = object_schema({"items": object_schema(refs)})
        schema["$defs"] = variants
        return schema
    fields = {k: TEXT for k in contract["top_level_fields"]}
    for k, literal in contract["top_level_literal_fields"].items():
        fields[k] = {"type": "boolean" if isinstance(literal, bool) else "string", "enum": [literal]}
    if packet["role"] == "proposer":
        fields["proposals"] = array(proposal(contract))
    elif packet["role"] == "proposal-assessor":
        # IDs can recur across members. Bind each ID to its own draft status.
        groups = {}
        for member in packet["items"]:
            rows = member["proposal_draft"]["proposals"]
            modes = tuple(tuple(sorted(p["finding_id"] for p in rows if is_no_draft(p) == missing))
                          for missing in (False, True))
            groups.setdefault(modes, []).append(member["member_ref"])
        if groups:
            variants = []
            for modes, refs in groups.items():
                result = dict(fields, assessments=array(assessment(contract, drafts=modes)))
                variants.append(object_schema({"member_ref": choice(refs), "result": object_schema(result)}))
            return object_schema({"items": array({"anyOf": variants})})
        fields["assessments"] = array(assessment(contract))
    else:
        raise ValueError("unknown proposal role")
    # The root checks exact member and finding coverage and validates every edit.
    item = object_schema({"member_ref": TEXT, "result": object_schema(fields)})
    return object_schema({"items": array(item)})
