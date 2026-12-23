"""Owner-local projections of accepted records; all file operations use one verified directory."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
from . import diagnosis
from .tui_workflow import is_no_draft

TITLES = {"review": "完整审查发现", "proposal": "完整建议改动", "assessment": "完整独立评估"}


@contextmanager
def directory(state, *, create=False):
    path = state / "reports"
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield None
        return
    try:
        yield fd
    finally:
        os.close(fd)


def filename(batch, role):
    if not re.fullmatch(r"batch_[a-z0-9]{12,64}", batch) or role not in TITLES:
        raise ValueError("invalid-report-reference")
    return f"{batch}.{role}.md"


def purge_reports(fd, batch):
    if fd is None:
        return False
    removed = False
    for role in TITLES:
        try:
            os.unlink(filename(batch, role), dir_fd=fd)
            removed = True
        except FileNotFoundError:
            pass
    return removed


def block(value, language="text"):
    fence = "`" * max(3, 1 + max((len(s) for s in re.findall(r"`+", value)), default=0))
    return f"{fence}{language}\n{value}\n{fence}"


def render(batch, role, summaries):
    sections = ["# " + TITLES[role], f"批次 `{batch}`"]
    for item in summaries:
        sections.extend(["## 文件", block(item["relative_path"]), "快照 " + item["snapshot_hash"],
                         "状态 " + item["disposition"]])
        record = item["records"][role]
        checks = item.get("premise_verification", {})
        withheld = {key for key, check in checks.items() if check["outcome"] in {"unresolved", "contradicted"}}
        visible = {f["finding_id"] for f in item["findings"]}
        for key, check in checks.items():
            labels = {"unresolved": "待核实", "supported": "前提已证实", "contradicted": "本批问题清单已排除"}
            method = "独立初评" if check["method"] == "initial-assessment" else "自动核实"
            sections.append(f"{key} · {method} · {labels[check['outcome']]}")
            if role == "assessment":
                if "fact_to_verify" in check:
                    sections.extend(["需要核对的事实", block(check["fact_to_verify"])])
                if "contradicting_evidence" in check:
                    sections.extend(["排除依据", block(check["contradicting_evidence"])])
                if check.get("source_run"):
                    sections.extend(["沿用同项目已有的核实记录", block(check["source_run"])])
                if check["method"] == "source-changed":
                    sections.append("核实时所用的脚本已变化，本次保留为待核实。")
                if check.get("judgment") and check["method"] != "source-changed":
                    sections.extend(["复评结论", block(record["reasons"][key])])
                sections.extend(["核实回执", block(json.dumps(check, ensure_ascii=False, indent=2), "json")])
        for finding in item["findings"] if record else ():
            if finding.get("edit_assumption"):
                sections.extend([finding["finding_id"] + " · 跨文件发现", block(finding["cross_file_reason"]),
                                 "修改采用的假设（供人工决定）", block(finding["edit_assumption"])])
            for source in finding.get("evidence_sources", []):
                label = source["relative_path"] + (f" 第 {source['line']} 行" if source["line"] else "")
                sections.extend([block(label), "快照 " + source["snapshot_hash"], block(source["quote"])])
        if role == "review":
            if item.get("defect_checks"):
                verification = item["defect_checks"]
                if verification.get("verification_policy"):
                    sections.append("候选核验流程 · " + verification["verification_policy"])
                rounds = verification.get("investigation", [])
                if rounds:
                    stops = {"resolved": "本轮已得出结论", "no-more-matches": "授权范围内未找到更多匹配",
                             "reasoning-conflict": "重新推理后裁决仍有矛盾",
                             "no-identifier": "缺少可定位的标识符", "round-limit": "达到补证轮次上限",
                             "rechecked": "原候选含多个主张，回查发现单独复核",
                             "ranked-subset": "部分查询仅取排名靠前的片段，未获得新证据",
                             "input-limit": "达到模型输入上限", "search-limit": "达到检索上限"}
                    sections.append("项目调查 · " + stops.get(rounds[-1]["stop"], rounds[-1]["stop"]))
                    coverage = rounds[-1].get("coverage")
                    if coverage:
                        sections.append(f"已索引 {coverage['indexed_files']} 个文件，查询 {coverage['queries']} 次，"
                                        f"取用 {coverage['excerpts']} 个片段，共 {coverage['characters']} 字符。")
                        labels = {"files": "扫描文件数", "bytes": "扫描字节数", "queries": "查询数",
                                  "excerpt-size": "单片段长度", "scan-hits": "单次匹配数",
                                  "per-query": "单次取用片段数", "excerpts": "片段总数", "characters": "片段总长度"}
                        if coverage["limits"]:
                            sections.append("检索受限项 · " + "、".join(labels.get(k, k) for k in coverage["limits"]))
                    for turn in rounds:
                        if turn.get("reconsider"):
                            sections.append(f"调查第 {turn['round']} 轮 · 对矛盾裁决重新推理")
                        for request in turn["searches"]:
                            locations = []
                            for ref in request["documents"]:
                                doc = verification["sources"][ref]
                                locations.append(f'{doc["relative_path"]} L{doc["first_line"]}–{doc["last_line"]}')
                            sections.append(block(f'{request["symbol"]} · {request["question"]}\n' +
                                                  ("\n".join(locations) or "无新增片段")))
                if verification.get("cache_disputed"):
                    sections.append("独立复核未确认历史反证。该缓存已停用，后续审查将重新判断。")
                labels = {"supported": "通过前置核验", "unresolved": "待核实", "contradicted": "已排除",
                          "improvement": "可选改进", "other-target": "其他模块负责"}
                for index, candidate in enumerate(verification["checks"]):
                    extra = verification.get("adjudications", {}).get(str(index))
                    if extra:
                        sections.append("独立裁决已确认" if extra["accepted"] else "独立裁决未能消解分歧")
                    if candidate.get("superseded"):
                        sections.extend(["裁决前的回查记录（仅留档）", block(candidate["statement"])])
                        continue
                    relations = candidate.get("relation_checks", {})
                    if candidate.get("relation_check"):
                        relations = {candidate["recovered_from"]: candidate["relation_check"]}
                    for parent, link in relations.items():
                        label = {"same": "同一义务", "necessary": "必要前提", "separate": "独立事项",
                                 "uncertain": "关联待核实"}[link["decision"]]
                        sections.extend(["回查关联 · " + label, block(parent), block(link["test"])])
                    if candidate.get("separate_issue"):
                        sections.extend(["独立事项（不计入本项发现或提案）", block(candidate["statement"]),
                                         block(candidate["reason"])])
                        continue
                    recovered = "recovered_from" in candidate
                    if candidate.get("recheck_status"):
                        sections.extend([diagnosis.LABELS[candidate["recheck_status"]],
                                         block(candidate["recheck"]["quote"]), block(candidate["recheck"]["result"])])
                    if recovered:
                        if candidate.get("relation"):
                            sections.extend(["与原候选的关系", block(candidate["relation"])])
                        sections.extend(["### 原文回查发现" if candidate["outcome"] == "supported" else
                                         "### 原文回查候选（未通过复核）", block(candidate["judgment"]["chain"])])
                        if candidate["outcome"] == "supported":
                            sections.extend(["建议澄清", block(candidate["recommendation"])])
                    if candidate.get("quality") not in (None, "accurate"):
                        sections.extend(["候选表述核对（审查记录）", block(candidate["clarification"])])
                    for gap in candidate.get("gaps", []):
                        sections.extend(["需要补充证据", block(diagnosis.request_text(gap))])
                    label = labels[candidate["outcome"]]
                    if candidate["outcome"] == "unresolved":
                        if candidate.get("gaps"):
                            label = "原主张需要外部证据"
                        elif candidate.get("quality") in ("ambiguous", "mixed", "incomplete", "inaccurate"):
                            label = "原候选未确认（内部记录）"
                    if candidate.get("history_only"):
                        label = "原候选仅留档" if candidate["outcome"] == "supported" else "原候选仅留档 · " + label
                    sections.extend([label, block(candidate["statement"])])
                    if candidate["reason"] != candidate["statement"]:
                        sections.append(block(candidate["reason"]))
                    if candidate.get("proof_scope"):
                        scope = "实际事故主张" if candidate["proof_scope"] == "observed" else "条件性指令风险（未确认实际事故）"
                        protection = {"complete": "完全阻断", "partial": "部分阻断", "absent": "范围内无保护",
                                      "runtime-unknown": "指令内未阻断，外部运行保护未知", "unknown": "保护效果待核实"}
                        sections.append(scope + " · " + protection[candidate["judgment"]["protection"]])
                    if "causal_proof" in candidate:
                        sections.append("独立复核的必要条件")
                        for stage, title in (("expectation", "预期"), ("trigger", "触发"), ("path", "路径"),
                                             ("protection", "保护后仍可触发"), ("consequence", "后果")):
                            link = candidate["causal_proof"][stage]
                            state = {"holds": "成立", "blocked": "被排除", "unknown": "未知",
                                     "not-applicable": "不适用"}[link["state"]]
                            sections.append(block(f'{title} · {state} · {link["condition"]}\n{link["reason"]}'))
                    if (candidate["outcome"] == "unresolved" and not recovered and not candidate.get("gaps")
                            and not candidate.get("clarification")):
                        judgment = candidate["judgment"]
                        sections.extend(["隔离验证建议（由维护者决定是否执行）",
                                         block("在一次性副本中固定版本和输入条件，记录一次正常对照和一次触发条件。\n"
                                               + "条件范围 " + judgment["scope"] + "\n"
                                               + "待验证路径 " + judgment["chain"] + "\n"
                                               + "反证检查 " + judgment["countercheck"] + "\n"
                                               + "分别记录接口输出、持久化结果和用户最终所见。回执绑定快照 "
                                               + item["snapshot_hash"])])
                sections.extend(["独立核验与证据来源", block(json.dumps(verification, ensure_ascii=False, indent=2), "json")])
            for check in item.get("cross_file_checks", []):
                if check.get("original_batch"):
                    sections.append("原批次 " + check["original_batch"])
                if check.get("initial_verdict"):
                    sections.extend(["跨文件复核记录", block(check["candidate_fingerprint"]),
                                     "初判时缺少的事实", block(check["initial_verdict"]["gap"]["question"]),
                                     "支持条件", block(check["initial_verdict"]["gap"]["supports"]),
                                     "排除条件", block(check["initial_verdict"]["gap"]["rules_out"])])
                if check.get("observation"):
                    sections.extend(["补充证据及适用范围", block(json.dumps(check["observation"], ensure_ascii=False), "json"),
                                     "补证后的判断", block(check["verdict"] + " · " + check["reason"])])
                if check["verdict"] == "insufficient":
                    sections.extend(["跨文件候选 · 证据不足，未计入发现", block(check["reason"])])
            visible_fingerprints = {f.get("fingerprint") for f in item["findings"]}
            for finding in (record or {}).get("findings", []):
                if withheld and finding["fingerprint"] not in visible_fingerprints:
                    continue
                line = item["evidence_lines"].get(finding["fingerprint"])
                label = f"原文证据（第 {line} 行）" if line else "原文证据"
                sections.extend([label, block(finding["evidence"]), "问题与影响", block(finding["statement"])])
        elif role == "proposal":
            impact = {f["finding_id"]: f["rule_impact"] for f in item["findings"] if "rule_impact" in f}
            for edit in (record or {}).get("proposals", []):
                if is_no_draft(edit):
                    sections.extend([edit["finding_id"] + " · 现有证据不足以起草", "所缺证据", block(edit["missing_evidence"]),
                                     "对起草的影响", block(edit["drafting_impact"])])
                    continue
                if withheld and edit["finding_id"] not in visible:
                    continue
                delta = impact.get(edit["finding_id"])
                if delta:
                    before, after = delta["before"], delta["after"]
                    sections.extend([edit["finding_id"] + " · 措辞复杂度（按标记统计）",
                                     f"语句增加 {delta['added_clauses']}，删除 {delta['removed_clauses']}。"
                                     f"条件标记 {before['conditions']} → {after['conditions']}，"
                                     f"例外标记 {before['exceptions']} → {after['exceptions']}。",
                                     "新增外部引用线索", block("、".join(delta["added_references"]) or "无"),
                                     "备选方案", block(edit["alternatives_considered"])])
                sections.extend(["修改前", block(edit["exact_old_text"]), "修改后",
                                 block(edit["replacement_text"] or "（删除）"), "建议理由", block(edit["rationale"]),
                                 "供人工查看的差异", block(edit["unified_diff"], "diff")])
        elif record:
            for entry in record["assessment"]["assessments"]:
                if "drafting_status" in entry:
                    label = {"draftable": "现有证据可以起草，本次没有草稿", "insufficient-evidence": "证据不足以起草",
                             "not-applicable": "原发现已排除，无需起草"}[entry["drafting_status"]]
                    sections.extend([entry["finding_id"] + " · " + label, "对原发现的判断依据",
                                     block(record["reasons"][entry["finding_id"]]), "对起草可行性的判断依据", block(entry["drafting_reason"])])
                    continue
                if entry["finding_id"] in withheld:
                    continue
                sections.extend([entry["finding_id"] + " · " + entry["recommendation"],
                                 "独立评估理由", block(record["reasons"][entry["finding_id"]])])
        if record is None:
            sections.append("本阶段尚无已接受记录。")
        else:
            if role == "proposal" and withheld:
                sections.append("未列入本批最终建议的草稿仅保存在审计账本中。")
                record = {**record, "proposals": [p for p in record["proposals"] if p["finding_id"] not in withheld]}
                record.pop("summary", None)
                sections.append("列入本批结果的建议记录")
            else:
                sections.append("原始阶段记录（含待核实或已排除项，供审计）" if withheld else "完整入账记录")
            sections.append(block(json.dumps(record, ensure_ascii=False, indent=2), "json"))
    return "\n\n".join(sections) + "\n"


def report_roles(summaries):
    return [role for role in TITLES if any(item["records"][role] is not None for item in summaries)]


def reports(state, batch, summaries, roles, *, write):
    links = {}
    if not roles:
        return links
    with directory(state, create=write) as fd:
        if fd is None:
            return links
        for role in roles:
            name = filename(batch, role)
            content = render(batch, role, summaries).encode()
            if write:
                temp = "." + secrets.token_hex(16)
                handle = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
                try:
                    with os.fdopen(handle, "wb") as stream:
                        stream.write(content)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                finally:
                    try:
                        os.unlink(temp, dir_fd=fd)
                    except FileNotFoundError:
                        pass
            else:
                try:
                    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                except FileNotFoundError:
                    continue
                with os.fdopen(handle, "rb") as stream:
                    if stream.read(len(content) + 1) != content:
                        continue
            path = (state / "reports" / name).absolute()
            links[role] = {"path": str(path), "url": path.as_uri()}
    return links
