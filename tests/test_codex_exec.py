import json
from importlib import resources
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from nlp_refinement import codex_exec


class TransportTests(unittest.TestCase):
    def test_decision_rule_is_shared_and_required(self):
        from tempfile import TemporaryDirectory
        root = resources.files("nlp_refinement.resources")
        policy = root.joinpath("decision-responsibility.md").read_text()
        for role in ("reviewer", "defect-verifier", "proposer", "proposal-assessor"):
            self.assertEqual(codex_exec.role_instructions(role),
                             root.joinpath(role + ".md").read_text() + "\n" + policy)
        with TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "reviewer.md").write_text("role")
            with patch.object(codex_exec.resources, "files", return_value=path):
                for data in (None, b" ", b"\xff"):
                    if data is not None:
                        (path / "decision-responsibility.md").write_bytes(data)
                    with self.assertRaisesRegex(codex_exec.TurnError, "reviewer-guide-unavailable"):
                        codex_exec.reviewer_instructions()

    def turn(self, events, output=b"{}\n", returncode=0, stderr=b""):
        def run(argv, *, cwd, input, **kwargs):
            config = next(arg for arg in argv if arg.startswith("model_instructions_file="))
            path = Path(json.loads(config.split("=", 1)[1]))
            self.assertEqual(path.read_bytes(), codex_exec.reviewer_instructions().encode())
            self.assertEqual(input, b"packet")
            self.assertEqual(argv[1:3], ["--no-daemon", "exec"])
            self.assertIn("--ignore-user-config", argv)
            self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.3-astra")
            self.assertIn('model_reasoning_effort="medium"', argv)
            self.assertIn('service_tier="priority"', argv)
            self.assertIn("analytics.enabled=false", argv)
            self.assertIn("shell_tool", argv)
            self.assertEqual(argv[argv.index("-C") + 1], cwd)
            Path(argv[argv.index("-o") + 1]).write_bytes(output)
            return subprocess.CompletedProcess(argv, returncode, b"\n".join(json.dumps(e).encode() for e in events), stderr)
        with patch("shutil.which", return_value="/bin/codex"), patch("subprocess.run", side_effect=run):
            return codex_exec.execute(b"packet", instructions=codex_exec.reviewer_instructions())

    def test_receipt_requires_matching_final_and_rejects_tool_events(self):
        events = [{"type": "thread.started", "thread_id": "abc"}, {"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
                  {"type": "turn.completed"}]
        self.assertEqual(self.turn(events).thread, "abc")
        with self.assertRaisesRegex(codex_exec.TurnError, "final-mismatch"):
            self.turn(events, output=b"wrong")
        with self.assertRaisesRegex(codex_exec.TurnError, "final-mismatch"):
            self.turn(events, output=b"{}\n\n")
        with self.assertRaisesRegex(codex_exec.TurnError, "tool-event"):
            self.turn([*events[:2], {"type": "item.started", "item": {"type": "command_execution"}}, *events[2:]])

    def test_rejected_event_records_only_bounded_structure(self):
        start = [{"type": "thread.started", "thread_id": "private-id"}, {"type": "turn.started"},
                 {"type": "error", "message": "Reconnecting... private-reason"}]
        for lifecycle in ("item.started", "item.updated", "item.completed"):
            for item, expected in (
                ({"type": "command_execution", "command": "private-command"}, "command_execution"),
                ({"type": "error", "message": "private-text", "id": "private-id", "private-key": 1}, "error"),
                ({"type": "private-type", "arguments": {"private-key": "private-value"}}, "unknown"),
                ({"type": ["private-type"]}, "unknown"),
                (["private-text"], None),
            ):
                with self.subTest(lifecycle=lifecycle, expected=expected):
                    with self.assertRaisesRegex(codex_exec.TurnError, "^unexpected-codex-tool-event$") as caught:
                        self.turn([*start, {"type": lifecycle, "item": item}])
                    info = caught.exception.detail["rejected_event"]
                    self.assertEqual(info["event"]["type"], lifecycle)
                    self.assertEqual(info["item"].get("type"), expected)
                    self.assertEqual((info["index"], info["reconnect_count"]), (4, 1))
                    self.assertNotIn("private", json.dumps(caught.exception.detail))
                    if expected == "error":
                        self.assertEqual(info["item"]["unknown_fields"], 1)
                        self.assertEqual(info["item"]["fields"]["message"], "str")
        with self.assertRaisesRegex(codex_exec.TurnError, "^unexpected-codex-event$") as caught:
            self.turn([*start, {"type": "private-kind", "private-key": "private-value"}])
        self.assertNotIn("private", json.dumps(caught.exception.detail))

    def test_rejected_event_tail_is_diagnostic_only(self):
        start = [{"type": "thread.started", "thread_id": "abc"}, {"type": "turn.started"}]
        bad = {"type": "item.completed", "item": {"id": "x", "type": "error", "message": "private",
                                                 "severity": "warning", "private-key": 1}}
        final = {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}
        end = {"type": "turn.completed"}
        tool = {"type": "item.started", "item": {"type": "command_execution", "command": "private"}}
        for tail, output, count, complete, failed, tools, matches in (
            ([final, end], b"{}\n", 1, True, False, False, True),
            ([final, end], b"private", 1, True, False, False, False),
            ([tool, {"type": "turn.failed"}], b"", 0, False, True, True, None),
            ([final, final, end], b"{}", 2, True, False, False, None),
        ):
            with self.subTest(tail=tail), self.assertRaisesRegex(codex_exec.TurnError, "tool-event") as ctx:
                self.turn([*start, bad, *tail], output)
            data = ctx.exception.detail
            self.assertNotIn("private", json.dumps(data))
            item = data["rejected_event"]["item"]
            self.assertEqual((item["severity"], item["unknown_fields"]), ("warning", 1))
            self.assertEqual(data["exit_code"], 0)
            self.assertEqual(data["tail"], dict(records=len(tail), malformed=0, finals=count,
                             completed=complete, failed=failed, tool_seen=tools,
                             output_exists=True, final_matches=matches))

    def test_broken_tail_does_not_mask_rejection(self):
        event = {"type": "item.completed", "item": {"type": "error", "severity": "private"}}
        raw = json.dumps(event).encode() + b'\n{bad\n{"type":"turn.failed"}'
        with self.assertRaisesRegex(codex_exec.TurnError, "unexpected-codex-event") as ctx:
            codex_exec._read_final(raw, Path("no-output"), "", {})
        data = ctx.exception.detail
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(data["rejected_event"]["item"]["severity"], "unknown")
        self.assertEqual(data["tail"]["malformed"], 1)
        self.assertTrue(data["tail"]["failed"])
        self.assertFalse(data["tail"]["output_exists"])

    def test_context_limit_is_classified_only_from_host_failure(self):
        message = ("Codex ran out of room in the model's context window. "
                   "Start a new thread or clear earlier history before retrying.")
        for error in ({"message": message}, {"code": "context_length_exceeded"}):
            for code in (0, 1):
                with self.subTest(error=error, code=code), self.assertRaisesRegex(
                    codex_exec.TurnError, "^model-context-limit$"
                ):
                    self.turn([{"type": "turn.failed", "error": error}], returncode=code)
        for event in (
            {"type": "item.completed", "item": {"type": "agent_message", "text": message}},
            {"type": "turn.failed", "error": {"message": "401 unauthorized"}},
        ):
            with self.subTest(event=event), self.assertRaisesRegex(codex_exec.TurnError, "^codex-exit-1$"):
                self.turn([event], returncode=1)

    def test_reconnect_notice_needs_an_active_turn_and_a_verified_final(self):
        start = [{"type": "thread.started", "thread_id": "abc"}, {"type": "turn.started"}]
        notice = {"type": "error", "message": "Reconnecting... 2/5 (workspace routing discovery timed out)"}
        second = {"type": "error", "message": "Reconnecting... 3/5 (request timed out)"}
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}
        end = {"type": "turn.completed"}
        events = [*start, notice, second, message, end]
        self.assertEqual(self.turn(events).reconnect_count, 2)
        discovery_retry = dict(notice, message="Reconnecting... 2/5 (workspace routing discovery failed)")
        self.assertEqual(self.turn([*start, discovery_retry, message, end]).reconnect_count, 1)
        self.assertEqual(self.turn([*start, message, end]).reconnect_count, 0)
        switched = {"type": "item.completed", "item": {"type": "error", "id": "w1", "message": "new wording"}}
        recovered = self.turn([*start, dict(notice, message="a future CLI diagnostic"), switched, message, end])
        self.assertEqual(recovered.transport_notices, {"error": 1, "item.error": 1})
        self.assertEqual(self.turn([*start, message, switched, end]).transport_notices, {"item.error": 1})
        for invalid in (
            [notice, *start, message, end], [start[0], notice, start[1], message, end],
            [*start, message, end, notice], [switched, *start, message, end],
            [*start, notice, end, message], [*start, notice, end], [*start, notice, message],
            [*start, notice, message, message, end], [*start, notice, {"type": "turn.failed"}],
            [*start, notice, {"type": "item.started", "item": {"type": "command_execution"}}, message, end],
            [*start, dict(notice, detail="unexpected"), message, end],
            [*start, dict(notice, message=42), message, end],
            [*start, dict(switched, type="item.started"), message, end],
            [*start, dict(switched, item={**switched["item"], "command": "hidden"}), message, end],
            [*start, switched, {"type": "future-event"}, message, end],
            [*start, switched, {"type": "turn.failed"}, message, end],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(codex_exec.TurnError):
                self.turn(invalid)
        with self.assertRaisesRegex(codex_exec.TurnError, "codex-exit-1"):
            self.turn(events, returncode=1)
        with self.assertRaisesRegex(codex_exec.TurnError, "final-mismatch"):
            self.turn(events, output=b"wrong")

    def test_warning_requires_an_active_turn_and_verified_final(self):
        start = [{"type": "thread.started", "thread_id": "abc"}, {"type": "turn.started"}]
        reconnect = {"type": "error", "message": "Reconnecting... 1"}
        item = {"type": "error", "id": "n", "message": "private", "severity": "warning"}
        warning = {"type": "item.completed", "item": item}
        final = {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}
        end = {"type": "turn.completed"}
        for n in (1, 3):
            receipt = self.turn([*start, *([reconnect] * 4), *([warning] * n), final, end])
            self.assertEqual(receipt.transport_notices, {"error": 4, "item.warning": n})
            self.assertEqual(receipt.reconnect_count, 4)
        for invalid in (
            [warning, *start, final, end], [*start, final, end, warning],
            [*start, warning, {"type": "turn.failed"}], [*start, warning, end],
            [*start, warning, {"type": "item.started", "item": {"type": "file_change"}}, final, end],
            [*start, dict(warning, item=dict(item, severity="fatal")), final, end],
            [*start, dict(warning, item=dict(item, severity=None)), final, end],
            [*start, dict(warning, item=dict(item, extra=True)), final, end],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(codex_exec.TurnError):
                self.turn(invalid)
        with self.assertRaisesRegex(codex_exec.TurnError, "final-mismatch"):
            self.turn([*start, warning, final, end], output=b"wrong")

    def test_warning_cannot_override_terminal_routing_timeout(self):
        warning = {"type": "item.completed", "item": {"id": "x", "type": "error",
                                                      "message": "private", "severity": "warning"}}
        retry = {"type": "error", "message": "Reconnecting... private"}
        failure = {"type": "turn.failed", "error": {"message": "workspace routing discovery timed out"}}
        events = [{"type": "thread.started", "thread_id": "abc"}, {"type": "turn.started"},
                  *([retry] * 4), warning, *([retry] * 6), failure]
        with self.assertRaisesRegex(codex_exec.TurnError, "codex-workspace-routing-failed") as ctx:
            self.turn(events, returncode=1)
        self.assertEqual(ctx.exception.detail["routing_reason"], "timeout")
        self.assertEqual(ctx.exception.detail["transport_notices"], {"error": 10, "item.warning": 1})
        self.assertNotIn("private", json.dumps(ctx.exception.detail))

    def test_character_limit_requires_pre_turn_rpc_error_and_matching_counts(self):
        rpc = (b'Error: turn/start: turn/start failed: Input exceeds the maximum length of 5 characters. '
               b'(code -32602), data: {"input_error_code":"input_too_large","max_chars":5,"actual_chars":6}')
        thread = {"type": "thread.started", "thread_id": "abc"}
        with self.assertRaisesRegex(codex_exec.TurnError, "^model-input-too-large$") as cm:
            self.turn([thread], returncode=1, stderr=rpc)
        self.assertEqual(cm.exception.detail, {"max_chars": 5})
        for events, stderr in (([thread, {"type": "turn.started"}], rpc),
                               ([{"type": "item.completed", "item": {"text": rpc.decode()}}], b""),
                               ([thread], rpc.replace(b":6", b":7")),
                               ([thread], rpc.replace(b":5", b":true")),
                               ([thread], rpc.replace(b"-32602", b"-32603"))):
            with self.subTest(events=events, stderr=stderr), self.assertRaisesRegex(
                    codex_exec.TurnError, "^codex-exit-1$"):
                self.turn(events, returncode=1, stderr=stderr)

    def test_duplicate_json_key_rejected(self):
        with self.assertRaisesRegex(codex_exec.TurnError, "duplicate-json-key"):
            codex_exec.decode(b'{"items":[],"items":[]}')

    def test_route_diagnostic_requires_terminal_host_failure(self):
        reason = "workspace routing discovery timed out"
        with self.assertRaisesRegex(codex_exec.TurnError, "^codex-workspace-routing-failed$") as cm:
            self.turn([{"type": "turn.failed", "error": {"message": reason}}], returncode=1)
        self.assertEqual(cm.exception.detail["routing_reason"], "timeout")
        for event in ({"type": "error", "message": reason},
                      {"type": "item.completed", "item": {"type": "agent_message", "text": reason}}):
            with self.subTest(event=event), self.assertRaisesRegex(codex_exec.TurnError, "^codex-exit-1$"):
                self.turn([event], returncode=1)
