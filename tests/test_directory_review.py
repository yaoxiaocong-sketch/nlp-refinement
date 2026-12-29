import io
import json
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from nlp_refinement import controller_cli as cli


class DirectoryReview(TestCase):
    def setUp(self):
        box = TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.root = Path(box.name) / "any directory"
        self.root.mkdir()
        self.state = self.root.parent / "state"

    def invoke(self, *args, code=0, explicit=True):
        target = ["--target", str(self.root)] if explicit else []
        out = io.StringIO()
        with redirect_stdout(out):
            try:
                result = cli.main(["--state-root", str(self.state), *target, *args])
            except SystemExit as error:
                self.fail(f"directory command rejected: {error}")
        self.assertEqual(result, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_preview(self):
        wanted = ["SKILL.md", "agents/openai.yaml", ".codex/skills/b/SKILL.md",
                  "nested/.codex/agents/a.toml", "Prompts/a.txt", "custom.md", "a.prompt.md"]
        for name in wanted + ["README.md", "tests/SKILL.md", "random.toml"]:
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("hello")
        (self.root / "alias").symlink_to(self.root)
        inv = self.invoke("preview", "--include", "custom.md")["inventory"]
        self.assertEqual([x["relative_path"] for x in inv["auto"]], sorted(wanted))
        self.assertFalse(self.state.exists())
        self.invoke("preview", "--include", "../outside.md", code=2)
        self.invoke("preview", "--include", "alias/custom.md", code=2)

    def test_start_resume(self):
        (self.root / "custom.txt").write_text("Always check inputs")
        (self.root / "SKILL.md").write_text("Review")
        from nlp_refinement.artifact_inventory import scan_artifact_inventory
        with patch.object(cli, "run_batch", return_value={}) as run:
            self.invoke("start", "--include", "custom.txt")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[1], self.root.resolve())
            batch = run.call_args.args[2]
            self.assertIn(batch, str(self.invoke("status")))
            self.invoke("resume", batch)
            self.assertEqual(run.call_args.args[2], batch)
            self.assertEqual(run.call_count, 2)
        self.assertEqual(scan_artifact_inventory(self.root)["auto"], [])

    def test_limits_and_boundary(self):
        (self.root / "bad.prompt").write_bytes(b"\xff")
        (self.root / "big.prompt").write_bytes(b"x" * 1000001)
        inv = self.invoke("preview")["inventory"]
        self.assertEqual(len(inv["restricted"]), 2)
        self.assertFalse(inv["auto"])
        self.state = self.root / "state"
        self.invoke("start", code=2)
        self.assertFalse(self.state.exists())

    def test_default_directory_matches_explicit_target(self):
        for name in ("SKILL.md", "agents/openai.yaml", "second/SKILL.md",
                     "AGENTS.md", "Prompts/example.txt"):
            file = self.root / name
            file.parent.mkdir(exist_ok=True)
            file.write_text("Review")
        expected = self.invoke("preview")
        self.assertEqual(len(expected["inventory"]["auto"]), 5)
        with chdir(self.root):
            self.assertEqual(self.invoke("preview", explicit=False), expected)

    def test_default_start_can_resume_with_explicit_target(self):
        (self.root / "SKILL.md").write_text("Review")
        with patch.object(cli, "run_batch", return_value={}) as run:
            with chdir(self.root):
                self.invoke("start", explicit=False)
            run.assert_called_once()
            batch = run.call_args.args[2]
            self.invoke("resume", batch)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[2], batch)
