from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance"))
import run_tui_pty_release_candidate as subject  # noqa: E402


class TuiPtyReleaseCandidateTests(unittest.TestCase):
    def test_tree_digest_ignores_git_metadata_and_detects_target_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "AGENTS.md").write_text("one", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text("ignored", encoding="utf-8")
            original = subject.tree_digest(root)
            (root / ".git" / "config").write_text("also ignored", encoding="utf-8")
            self.assertEqual(original, subject.tree_digest(root))
            (root / "AGENTS.md").write_text("two", encoding="utf-8")
            self.assertNotEqual(original, subject.tree_digest(root))

    def test_controller_wrapper_records_cwd_then_execs_exact_controller(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = root / "launch.jsonl"
            controller = root / "controller"
            controller.write_text("#!/bin/sh\nprintf '%s' \"$PWD:$*\"\n", encoding="utf-8")
            controller.chmod(0o700)
            wrapper = subject.write_controller_wrapper(root, controller, log)
            workdir = root / "work"
            workdir.mkdir()
            completed = __import__("subprocess").run(
                [str(wrapper), "start"], cwd=workdir, check=True, capture_output=True, text=True,
            )
            printed_cwd, printed_argument = completed.stdout.rsplit(":", 1)
            self.assertEqual(printed_argument, "start")
            self.assertEqual(Path(printed_cwd).resolve(), workdir.resolve())
            records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["argv"], ["start"])
            self.assertEqual(Path(records[0]["cwd"]).resolve(), workdir.resolve())

    def test_controller_wrapper_can_switch_to_a_separate_target_after_recording_launcher_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = root / "launch.jsonl"
            controller = root / "controller"
            controller.write_text("#!/bin/sh\nprintf '%s' \"$PWD:$*\"\n", encoding="utf-8")
            controller.chmod(0o700)
            target = root / "target"
            target.mkdir()
            wrapper = subject.write_controller_wrapper(
                root, controller, log, controller_cwd=target,
            )
            control = root / "control"
            control.mkdir()

            completed = __import__("subprocess").run(
                [str(wrapper), "start"], cwd=control, check=True, capture_output=True, text=True,
            )

            printed_cwd, printed_argument = completed.stdout.rsplit(":", 1)
            self.assertEqual(printed_argument, "start")
            self.assertEqual(Path(printed_cwd).resolve(), target.resolve())
            records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(Path(records[0]["launcher_cwd"]).resolve(), control.resolve())
            self.assertEqual(Path(records[0]["cwd"]).resolve(), target.resolve())

    def test_diagnostic_wrapper_forwards_stdout_and_records_only_its_digest_and_size(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = root / "launch.jsonl"
            controller = root / "controller"
            controller.write_text("#!/bin/sh\nprintf 'terminal-result'\n", encoding="utf-8")
            controller.chmod(0o700)
            wrapper = subject.write_controller_wrapper(
                root, controller, log, capture_terminal_output=True,
            )

            completed = __import__("subprocess").run(
                [str(wrapper), "start"], check=True, capture_output=True, text=True,
            )

            self.assertEqual(completed.stdout, "terminal-result")
            record = json.loads(log.read_text(encoding="utf-8"))
            self.assertEqual(record["controller_exit_code"], 0)
            self.assertEqual(record["controller_stdout_utf8_bytes"], len("terminal-result"))
            self.assertEqual(record["controller_stdout_sha256"], hashlib.sha256(b"terminal-result").hexdigest())
            self.assertNotIn("terminal-result", json.dumps(record, sort_keys=True))

    def test_pty_runner_sends_prompt_only_after_ready_and_captures_result(self) -> None:
        program = (
            "import sys; print('READY', flush=True); "
            "line=sys.stdin.readline().strip(); print('RESULT:'+line, flush=True)"
        )
        transcript = subject.run_pty(
            command=[sys.executable, "-c", program],
            cwd=Path.cwd(), environment=dict(os.environ), prompt="go",
            ready_pattern=__import__("re").compile("READY"),
            expected_pattern=__import__("re").compile("RESULT:go"), timeout_seconds=5,
        )
        self.assertIn("READY", transcript)
        self.assertIn("RESULT:go", transcript)

    def test_pty_runner_preserves_terminal_text_when_expected_output_is_missing(self) -> None:
        program = "import sys; print('READY', flush=True); sys.stdin.readline(); print('NOT-RESULT', flush=True)"
        with self.assertRaises(subject.PtyTranscriptError) as raised:
            subject.run_pty(
                command=[sys.executable, "-c", program],
                cwd=Path.cwd(), environment=dict(os.environ), prompt="go",
                ready_pattern=__import__("re").compile("READY"),
                expected_pattern=__import__("re").compile("RESULT:go"), timeout_seconds=5,
            )
        self.assertIn("READY", raised.exception.transcript)
        self.assertIn("NOT-RESULT", raised.exception.transcript)

    def test_empty_state_root_rejects_existing_contents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "state"
            root.mkdir()
            (root / "state.db").write_text("not acceptance state", encoding="utf-8")
            with self.assertRaisesRegex(subject.AcceptanceError, "nonexistent or empty"):
                subject.require_empty_state_root(root)

    def test_main_runs_a_pty_fixture_and_records_real_wrapper_launch(self) -> None:
        """A fake Codex proves harness plumbing, not Codex host behavior."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "fixture"
            fixture.mkdir()
            skill = fixture / "SKILL.md"
            skill.write_text("fixture skill", encoding="utf-8")
            controller = root / "nlp-refinement-controller"
            controller.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "if sys.argv[-1] == 'runtime-identity':\n"
                " print(json.dumps({'executable': str(pathlib.Path(sys.argv[0]).resolve())}))\n"
                "else: print(json.dumps({'command': sys.argv[-1]}))\n",
                encoding="utf-8",
            )
            controller.chmod(0o700)
            codex = root / "codex"
            codex.write_text(
                "#!/usr/bin/env python3\n"
                "import subprocess, sys\n"
                "if '--no-daemon' not in sys.argv: raise SystemExit(7)\n"
                "print('READY', flush=True)\n"
                "line = sys.stdin.readline().strip()\n"
                "subprocess.run(['nlp-refinement-controller', 'start'], check=True)\n"
                "print('DONE:' + line, flush=True)\n",
                encoding="utf-8",
            )
            codex.chmod(0o700)
            transcript = root / "transcript.txt"
            state_root = root / "state"
            output = StringIO()
            with redirect_stdout(output):
                result = subject.main([
                    "--codex", str(codex),
                    "--controller", str(controller),
                    "--fixture-root", str(fixture),
                    "--state-root", str(state_root),
                    "--skill-file", str(skill),
                    "--skill-sha256", hashlib.sha256(skill.read_bytes()).hexdigest(),
                    "--transcript", str(transcript),
                    "--ready-regex", "READY",
                    "--expect-regex", "DONE:fixture-prompt",
                    "--prompt", "fixture-prompt",
                ])
            receipt = json.loads(output.getvalue())
            self.assertEqual(result, 0)
            self.assertEqual(len(receipt["controller_launches"]), 1)
            self.assertEqual(receipt["controller_launches"][0]["argv"], ["start"])
            self.assertEqual(Path(receipt["controller_launches"][0]["cwd"]).resolve(), fixture.resolve())
            self.assertIsInstance(receipt["controller_launches"][0]["pid"], int)
            self.assertTrue(receipt["no_target_write_observed"])
            self.assertFalse(receipt["approval_ui_observed"])
            self.assertIn("DONE:fixture-prompt", transcript.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
