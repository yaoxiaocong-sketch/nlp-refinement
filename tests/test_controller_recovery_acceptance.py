from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance"))
import run_controller_fresh_resume_fixture as subject  # noqa: E402


class ControllerRecoveryAcceptanceTests(unittest.TestCase):
    def test_generated_deterministic_codex_answers_initialize(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            executable = subject.write_deterministic_codex(Path(temporary))
            process = subprocess.Popen(
                [str(executable), "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            assert process.stdin is not None
            assert process.stdout is not None
            process.stdin.write(json.dumps({"id": 1, "method": "initialize", "params": {}}) + "\n")
            process.stdin.flush()
            response = json.loads(process.stdout.readline())
            process.stdin.close()
            process.wait(timeout=5)
            process.stdout.close()

        self.assertEqual(response["id"], 1)
        self.assertEqual(response["result"]["platformOs"], "acceptance")

    def test_final_controller_result_accepts_jsonl_progress_then_a_terminal_result(self) -> None:
        stdout = "\n".join((
            json.dumps({"schema_version": "nlp-refinement-controller-progress/v1", "event": "controller-started"}),
            json.dumps({"controller_status": "COMPLETE", "no_target_write_attestation": True}),
        )) + "\n"

        self.assertEqual(subject.final_controller_result(stdout)["controller_status"], "COMPLETE")


if __name__ == "__main__":
    unittest.main()
