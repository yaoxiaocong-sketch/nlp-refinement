import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from nlp_refinement import codex_exec


class TransportTests(unittest.TestCase):
    def turn(self, events, output=b"{}\n", returncode=0):
        def run(argv, *, cwd, input, **kwargs):
            config = next(arg for arg in argv if arg.startswith("model_instructions_file="))
            path = Path(json.loads(config.split("=", 1)[1]))
            self.assertEqual(path.read_text(), codex_exec.REVIEWER_INSTRUCTIONS)
            self.assertEqual(input, b"packet")
            self.assertEqual(argv[1:3], ["--no-daemon", "exec"])
            self.assertIn("--ignore-user-config", argv)
            self.assertIn("shell_tool", argv)
            self.assertEqual(argv[argv.index("-C") + 1], cwd)
            Path(argv[argv.index("-o") + 1]).write_bytes(output)
            return subprocess.CompletedProcess(argv, returncode, b"\n".join(json.dumps(e).encode() for e in events), b"")
        with patch("shutil.which", return_value="/bin/codex"), patch("subprocess.run", side_effect=run):
            return codex_exec.execute(b"packet", instructions=codex_exec.REVIEWER_INSTRUCTIONS)

    def test_receipt_requires_matching_final_and_rejects_tool_events(self):
        events = [{"type": "thread.started", "thread_id": "abc"}, {"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
                  {"type": "turn.completed"}]
        self.assertEqual(self.turn(events).thread, "abc")
        with self.assertRaisesRegex(codex_exec.TurnError, "final-mismatch"):
            self.turn(events, output=b"wrong")
        with self.assertRaisesRegex(codex_exec.TurnError, "tool-event"):
            self.turn([*events[:2], {"type": "item.started", "item": {"type": "command_execution"}}, *events[2:]])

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

    def test_duplicate_json_key_rejected(self):
        with self.assertRaisesRegex(codex_exec.TurnError, "duplicate-json-key"):
            codex_exec.decode(b'{"items":[],"items":[]}')
