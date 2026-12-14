"""Owner-local projections of accepted records; all file operations use one verified directory."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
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
            for edit in (record or {}).get("proposals", []):
                if is_no_draft(edit):
                    sections.extend([edit["finding_id"] + " · 现有证据不足以起草", "所缺证据", block(edit["missing_evidence"]),
                                     "对起草的影响", block(edit["drafting_impact"])])
                    continue
                if withheld and edit["finding_id"] not in visible:
                    continue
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
