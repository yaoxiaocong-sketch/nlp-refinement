from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from nlp_refinement import controller_cli
from nlp_refinement.controller import HostResult


class NoFindingTransport:
    instances: list["NoFindingTransport"] = []

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Path]] = []
        self.closed = False
        type(self).instances.append(self)

    def connect(self) -> dict[str, object]:
        return {"connected": True}

    def close(self) -> None:
        self.closed = True

    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        self.calls.append((role, prompt, target_root))
        self.assert_child_boundary(prompt, target_root)
        if role != "reviewer":
            raise AssertionError(f"unexpected child role: {role}")
        return HostResult(
            child_thread_id=f"child-{len(self.calls)}",
            final_text=(
                '{"schema_version":"5.0","phase_name":"review","reviewer_id":"controller-test",'
                '"summary":"No findings.","findings":[]}'
            ),
        )

    @staticmethod
    def assert_child_boundary(prompt: str, target_root: Path) -> None:
        if str(target_root) in prompt:
            raise AssertionError("controller exposed target root to a child")
        if "state.db" in prompt or "controller.db" in prompt:
            raise AssertionError("controller exposed ledger details to a child")


class ControllerCliTests(unittest.TestCase):
    def setUp(self) -> None:
        NoFindingTransport.instances.clear()
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.target = self.base / "target"
        self.target.mkdir()
        (self.target / "AGENTS.md").write_text("# target\n", encoding="utf-8")
        skill = self.target / ".agents" / "skills" / "sample"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        self.state_root = self.base / "state"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_start_uses_invocation_root_creates_a_batch_and_drains_it(self) -> None:
        output = io.StringIO()
        with (
            patch.object(controller_cli, "resolve_target_root", return_value=self.target.resolve()),
            patch.object(controller_cli, "CodexAppServerTransport", NoFindingTransport),
            redirect_stdout(output),
        ):
            code = controller_cli.main(["--state-root", str(self.state_root), "start"])

        result = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result["controller_status"], "COMPLETE")
        self.assertEqual(result["actionable_run_count"], 0)
        self.assertTrue(result["no_target_write_attestation"])
        self.assertEqual({call[0] for call in NoFindingTransport.instances[0].calls}, {"reviewer"})
        self.assertTrue(NoFindingTransport.instances[0].closed)

    def test_runtime_identity_reports_the_controller_contract_without_creating_state(self) -> None:
        executable = self.base / "bin" / "nlp-refinement-controller"
        executable.parent.mkdir()
        executable.write_text("fixture", encoding="utf-8")
        output = io.StringIO()

        with patch.object(sys, "argv", [str(executable)]), redirect_stdout(output):
            self.assertEqual(controller_cli.main(["runtime-identity"]), 0)

        identity = json.loads(output.getvalue())
        self.assertEqual(identity["command"], "runtime-identity")
        self.assertEqual(identity["interface_version"], "nlp-refinement-foreground-controller/v1")
        self.assertEqual(identity["commands"], ["runtime-identity", "start", "resume", "status", "probe"])
        self.assertEqual(identity["executable"], str(executable.resolve()))
        self.assertFalse(self.state_root.exists())

    def test_start_requires_resume_instead_of_creating_a_second_active_batch(self) -> None:
        with (
            patch.object(controller_cli, "resolve_target_root", return_value=self.target.resolve()),
            patch.object(controller_cli, "CodexAppServerTransport", NoFindingTransport),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(controller_cli.main(["--state-root", str(self.state_root), "start"]), 0)

        # The first run is terminal, so a second start is allowed.  Add one
        # explicit ready Batch to exercise the durable ambiguity guard instead.
        store = controller_cli.StateStore(self.state_root / "state.db")
        prepared = controller_cli._create_batch(store, self.target)
        self.assertEqual(prepared["disposition"], "BATCH_CREATED")
        output = io.StringIO()
        with (
            patch.object(controller_cli, "resolve_target_root", return_value=self.target.resolve()),
            redirect_stdout(output),
        ):
            code = controller_cli.main(["--state-root", str(self.state_root), "start"])

        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue())["disposition"], "RESUME_REQUIRED")
