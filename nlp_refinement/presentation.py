"""Compact foreground view. Never reread a historical batch or reconstruct a verdict."""

ACTIONS = {"recommend": "建议采纳", "not-recommended": "不建议采纳",
           "needs-user-decision": "需要用户决定"}


def finding_view(finding):
    result = {key: finding[key] for key in (
        "heading_prefix", "finding_id", "fingerprint", "statement", "evidence_line",
        "assessment_reason", "assessment_premise_status", "cross_file_reason", "no_draft"
    ) if key in finding}
    proposal = finding.get("proposal")
    if proposal:
        result["proposal"] = {key: proposal.get(key) for key in (
            "assessment_recommendation", "rationale", "claims_not_yet_verified", "runtime_effectiveness")}
        premise = finding.get("assessment_premise_status")
        verdict = proposal.get("assessment_recommendation")
        result["action"] = ("暂缓采纳" if premise == "unresolved" else
                            ACTIONS.get(verdict, "评估未完成"))
    elif finding.get("no_draft"):
        result["action"] = "本次未生成修改建议"
    elif finding.get("suggested_edit"):
        result["action"] = "草稿，等待独立评估"
    else:
        result["action"] = "尚无修改建议"
    return result


def compact(view):
    """Project a verified controller record. Keep diagnostics and gaps even at zero findings."""
    if "artifact_summaries" not in view:
        return view
    result = {k: v for k, v in view.items()
              if k not in {"artifact_summaries", "last_event", "runs", "reports"}}
    roles = view["report_roles"]
    result["reports"] = {k: view["reports"][k] for k in roles if k in view["reports"]}
    result["missing_report_roles"] = [k for k in roles if k not in result["reports"]]
    counts = view["review_counts"]
    result["summary"] = (f"已审查 {counts['reviewed_files']} 个文件，发现 {counts['findings']} 个问题，"
                         f"生成 {counts['proposals']} 条修改建议。")
    members = []
    for member in view["artifact_summaries"]:
        item = {key: member[key] for key in ("relative_path", "disposition", "changed_evidence_source")
                if key in member}
        item["findings"] = [finding_view(f) for f in member["findings"]]
        others = [dict(statement=check["statement"], reason=check["reason"],
                       responsible_layer=check["judgment"]["target"])
                  for check in member.get("defect_checks", {}).get("checks", [])
                  if check["outcome"] == "other-target" and not check.get("superseded") and not check.get("separate_issue")]
        if others:
            item["other_targets"] = others
        members.append(item)
    result["artifact_summaries"] = members
    return result
