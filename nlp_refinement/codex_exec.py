"""Foreground, tool-free Codex CLI transport for one batch phase."""
from collections import Counter
from dataclasses import dataclass, field
from importlib import resources
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from .sensitive_data import likely_secret_kind


class TurnError(ValueError):
    """A content-free diagnostic suitable for retaining in a receipt."""

    def __init__(self, code, **detail):
        super().__init__(code)
        self.detail = detail


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def safe_strings(value):
    if isinstance(value, str):
        if likely_secret_kind(value):
            raise TurnError("redacted-copy-required")
    elif isinstance(value, dict):
        for key, item in value.items():
            safe_strings(key)
            safe_strings(item)
    elif isinstance(value, list):
        for item in value:
            safe_strings(item)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TurnError("duplicate-json-key")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_fields, parse_constant=reject_constant)


def reject_constant(_):
    raise TurnError("invalid-json-number")


@dataclass(frozen=True)
class Final:
    thread: str
    output: bytes
    executable: str = ""
    reconnect_count: int = 0
    transport_notices: dict[str, int] = field(default_factory=dict)

    def transport_summary(self):
        summary = {}
        if self.transport_notices:
            summary["transport_notices"] = dict(self.transport_notices)
        if self.reconnect_count:
            summary["reconnect_count"] = self.reconnect_count
        return summary


# Observed turn/start character limit in Codex CLI 0.174.0.
INPUT_CHAR_LIMIT = 1_048_576
MODEL = "gpt-6.3-astra"


def role_instructions(role):
    """Read only trusted package resources, at dispatch time."""
    if role not in {"reviewer", "defect-verifier", "proposer", "proposal-assessor"}:
        raise ValueError("unknown workflow role")
    try:
        root = resources.files("nlp_refinement.resources")
        guide = root.joinpath(f"{role}.md").read_bytes().decode("utf-8")
        responsibility = root.joinpath("decision-responsibility.md").read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise TurnError(f"{role}-guide-unavailable") from error
    if not guide.strip() or not responsibility.strip():
        raise TurnError(f"{role}-guide-unavailable")
    return guide + "\n" + responsibility


def reviewer_instructions():
    return role_instructions("reviewer")


def _context_limit(event):
    if not isinstance(event, dict) or event.get("type") != "turn.failed":
        return False
    error = event.get("error")
    if not isinstance(error, dict):
        return False
    return (error.get("code") == "context_length_exceeded"
            or error.get("message") == "Codex ran out of room in the model's context window. "
                                       "Start a new thread or clear earlier history before retrying.")


def _input_char_limit(stderr, prompt):
    # The CLI prints this RPC diagnostic on stderr before any model turn.
    # Match its framing and independently check the reported length.
    line = stderr.rstrip(b"\r\n").rsplit(b"\n", 1)[-1]
    match = re.fullmatch(rb"Error: turn/start: turn/start failed: Input exceeds the maximum length of "
                         rb"([0-9]+) characters\. \(code -32602\), data: (\{.*\})", line)
    if not match:
        return None
    try:
        data = decode(match[2])
        if not isinstance(data, dict) or data.get("input_error_code") != "input_too_large":
            return None
        maximum, actual = data.get("max_chars"), data.get("actual_chars")
        if (type(maximum) is int and type(actual) is int and actual > maximum > 0
                and maximum == int(match[1]) and actual == len(prompt.decode("utf-8"))):
            return maximum
    except (ValueError, RecursionError):
        pass
    return None


def execute(prompt, *, instructions=None, output_schema=None):
    if instructions is None:
        instructions = role_instructions("proposer")
    exe = shutil.which("codex")
    if not exe:
        raise TurnError("codex-unavailable")
    with tempfile.TemporaryDirectory(prefix="nl-review-turn-") as tmp:
        instructions_file = Path(tmp, "instructions.txt")
        instructions_file.write_bytes(instructions.encode("utf-8"))
        output = Path(tmp, "result")
        command = [os.path.realpath(exe), "--no-daemon", "exec", "--ignore-user-config",
                   "--ephemeral", "--skip-git-repo-check", "-C", tmp, "-s", "read-only", "-m", MODEL]
        for setting in ('model_reasoning_effort="medium"', 'service_tier="priority"',
                        'analytics.enabled=false', 'project_doc_max_bytes=0',
                        'skills.include_instructions=false', 'skills.bundled.enabled=false',
                        'agents.enabled=false', 'web_search="disabled"', 'mcp_servers={}',
                        'model_instructions_file=' + json.dumps(str(instructions_file))):
            command.extend(["-c", setting])
        for feature in ("shell_tool", "unified_exec", "apps", "plugins", "memories",
                        "hooks", "computer_use", "multi_agent_v2"):
            command.extend(["--disable", feature])
        if output_schema is not None:
            schema_file = Path(tmp, "output-schema.json")
            schema_file.write_text(canonical(output_schema), encoding="utf-8")
            command.extend(["--output-schema", str(schema_file)])
        command.extend(["--json", "-o", str(output), "-"])
        try:
            proc = subprocess.run(command, input=prompt, cwd=tmp, capture_output=True, timeout=600)
        except OSError as error:
            raise TurnError("codex-launch-failed", errno=error.errno) from error
        except subprocess.TimeoutExpired as error:
            detail, _, _ = _failure_events(error.stdout or b"")
            raise TurnError("codex-process-timeout", timeout_seconds=error.timeout, **detail) from error
        if proc.returncode:
            detail, last, context_limit = _failure_events(proc.stdout)
            if context_limit:
                raise TurnError("model-context-limit", **detail)
            if detail["observed_events"].keys() <= {"thread.started"}:
                maximum = _input_char_limit(proc.stderr, prompt)
                if maximum is not None:
                    raise TurnError("model-input-too-large", max_chars=maximum)
            reason = _routing_failure(last)
            if reason:
                raise TurnError("codex-workspace-routing-failed", routing_reason=reason, **detail)
            raise TurnError("codex-exit-" + str(proc.returncode), **detail)
        notices = Counter()
        try:
            return _read_final(proc.stdout, output, command[0], notices)
        except TurnError as error:
            if notices:
                error.detail["transport_notices"] = dict(notices)
            raise


def _notice_kind(event):
    if event.keys() == {"type", "message"} and event["type"] == "error" and isinstance(event["message"], str):
        return "error"
    if event.keys() == {"type", "item"} and event["type"] == "item.completed":
        item = event["item"]
        if (isinstance(item, dict) and item.get("type") == "error"
                and isinstance(item.get("id"), str) and item["id"]
                and isinstance(item.get("message"), str)):
            if item.keys() == {"id", "type", "message"}:
                return "item.error"
            if item.keys() == {"id", "type", "message", "severity"} and item["severity"] == "warning":
                return "item.warning"
    return None


def _failure_events(stdout):
    # Keep bounded, content-free evidence even when the process timed out mid-record.
    observed = Counter()
    notices = Counter()
    last = None
    context_limit = False
    for line in stdout.splitlines():
        try:
            last = decode(line)
        except (ValueError, RecursionError):
            last = None
        kind = last.get("type") if isinstance(last, dict) else None
        if kind not in ("thread.started", "turn.started", "turn.completed", "turn.failed",
                        "item.started", "item.updated", "item.completed", "error"):
            observed["unrecognized"] += 1
            continue
        observed[kind] += 1
        context_limit = context_limit or _context_limit(last)
        notice = _notice_kind(last)
        if notice:
            notices[notice] += 1
    detail = {"observed_events": dict(observed)}
    if notices:
        detail["transport_notices"] = dict(notices)
    return detail, last, context_limit


def _routing_failure(event):
    if isinstance(event, dict) and event.get("type") == "turn.failed":
        error = event.get("error")
        if isinstance(error, dict):
            if error.get("message") == "workspace routing discovery failed":
                return "failed"
            if error.get("message") == "workspace routing discovery timed out":
                return "timeout"
    return None


# Diagnostic vocabulary only. Never use these labels to authorize an event.
_EVENT_LABELS = ("thread.started", "turn.started", "turn.completed", "turn.failed",
                 "item.started", "item.updated", "item.completed", "error")
_ITEM_LABELS = ("reasoning", "agent_message", "error", "command_execution", "file_change",
                "mcp_tool_call", "collab_tool_call", "web_search", "todo_list", "plan",
                "tool_call", "dynamic_tool_call", "image_generation", "context_compaction",
                "user_message", "entered_review_mode", "exited_review_mode")


def _shape(value, labels, fields):
    # Unknown keys and type strings can themselves contain private data.
    if not isinstance(value, dict):
        return {"shape": type(value).__name__}
    kind = value.get("type")
    known = {key: type(value[key]).__name__ for key in fields if key in value}
    return {"shape": "dict", "type": kind if kind in labels else "unknown",
            "fields": known, "unknown_fields": len(value) - len(known)}


def _tail_summary(lines, output, prior_final):
    """Observe remaining records after rejection. Never authorize or retain payloads."""
    result = dict(records=0, malformed=0, finals=0, completed=False, failed=False,
                  tool_seen=False, output_exists=output.is_file(), final_matches=None)
    final = prior_final
    for line in lines:
        result["records"] += 1
        try:
            event = decode(line)
            if not isinstance(event, dict):
                raise ValueError
            kind = event.get("type")
            if kind == "turn.completed":
                result["completed"] = True
            elif kind == "turn.failed":
                result["failed"] = True
            elif kind in ("item.started", "item.updated", "item.completed"):
                item = event.get("item")
                if not isinstance(item, dict):
                    raise ValueError
                name = item.get("type")
                if name in ("command_execution", "file_change", "mcp_tool_call", "collab_tool_call",
                            "web_search", "tool_call", "dynamic_tool_call", "image_generation"):
                    result["tool_seen"] = True
                if name == "agent_message" and kind == "item.completed":
                    result["finals"] += 1
                    if not isinstance(item.get("text"), str):
                        raise ValueError
                    final = item["text"].encode()
        except (ValueError, RecursionError):
            result["malformed"] += 1
    if final is not None and result["finals"] + int(prior_final is not None) == 1 and result["output_exists"]:
        try:
            result["final_matches"] = output.read_bytes() in (final, final + b"\n")
        except OSError:
            pass
    return result


def _read_final(stdout, output, executable, notices):
    thread = final = None
    started = completed = False
    reconnect_count = 0

    def unexpected(code="unexpected-codex-event"):
        detail = {"index": index, "reconnect_count": reconnect_count,
                  "turn_started": started, "turn_completed": completed, "final_seen": final is not None,
                  "event": _shape(event, _EVENT_LABELS, ("type", "item", "message", "thread_id", "error"))}
        if isinstance(event, dict) and "item" in event:
            detail["item"] = _shape(event["item"], _ITEM_LABELS, (
                "type", "id", "message", "text", "status", "command", "exit_code", "aggregated_output",
                "changes", "server", "tool", "arguments", "result", "error", "query", "items", "phase",
                "severity"))
            item = event["item"]
            if isinstance(item, dict) and "severity" in item:
                detail["item"]["severity"] = "warning" if item["severity"] == "warning" else "unknown"
        return TurnError(code, rejected_event=detail, exit_code=0, tail=_tail_summary(lines, output, final))

    lines = iter(stdout.splitlines())
    for index, line in enumerate(lines, 1):
        try:
            event = decode(line)
        except TurnError:
            raise
        except (ValueError, RecursionError) as error:
            raise TurnError("invalid-codex-event") from error
        if not isinstance(event, dict):
            raise unexpected()
        if _context_limit(event):
            raise TurnError("model-context-limit")
        kind = event.get("type")
        notice = _notice_kind(event)
        if notice:
            if not started or completed:
                raise unexpected()
            notices[notice] += 1
            # Retain the existing reconnect metric. Wording never decides acceptance.
            if notice == "error" and event["message"].startswith("Reconnecting... "):
                reconnect_count += 1
        elif kind == "thread.started":
            if thread is not None or not isinstance(event.get("thread_id"), str) or not event["thread_id"]:
                raise unexpected()
            thread = event["thread_id"]
        elif kind == "turn.started":
            if thread is None or started:
                raise unexpected()
            started = True
        elif kind == "turn.failed":
            reason = _routing_failure(event)
            if reason:
                raise TurnError("codex-workspace-routing-failed", routing_reason=reason)
            raise TurnError("codex-turn-failed")
        elif kind == "turn.completed":
            if not started or completed or final is None:
                raise TurnError("incomplete-codex-turn")
            completed = True
        elif kind in ("item.started", "item.updated", "item.completed"):
            if not started or completed:
                raise unexpected()
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in ("reasoning", "agent_message"):
                raise unexpected("unexpected-codex-tool-event")
            if kind == "item.completed" and item["type"] == "agent_message":
                if final is not None or not isinstance(item.get("text"), str):
                    raise TurnError("incomplete-codex-turn")
                final = item["text"].encode()
        else:
            raise unexpected()
    if not completed or not output.is_file():
        raise TurnError("incomplete-codex-turn")
    raw = output.read_bytes()
    if raw != final and raw != final + b"\n":
        raise TurnError("codex-final-mismatch")
    return Final(thread, raw, executable, reconnect_count, dict(notices))
