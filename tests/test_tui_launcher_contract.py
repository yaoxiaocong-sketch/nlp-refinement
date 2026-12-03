from __future__ import annotations

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = ROOT / ".agents" / "skills" / "nlp-review-propose" / "SKILL.md"
SIDECAR_PATH = ROOT / ".agents" / "skills" / "nlp-review-propose" / "agents" / "openai.yaml"
PLUGIN_PATH = ROOT / ".codex-plugin" / "plugin.json"


class TuiLauncherContractTests(unittest.TestCase):
    """Guard the user-visible TUI launcher contract, not Codex host behavior."""

    def setUp(self) -> None:
        self.skill = SKILL_PATH.read_text(encoding="utf-8")
        self.sidecar = SIDECAR_PATH.read_text(encoding="utf-8")
        self.plugin = json.loads(PLUGIN_PATH.read_text(encoding="utf-8"))

    def test_default_prompts_read_ledger_for_guidance_without_starting_a_workflow(self) -> None:
        self.assertIn('default_prompt: "$nlp-review-propose"', self.sidecar)
        self.assertEqual(
            self.plugin["interface"]["defaultPrompt"],
            ["Use $nlp-review-propose to choose a human-only NLP-refinement action."],
        )
        self.assertRegex(self.skill, r"Bare invocation performs one\s+read-only status query")
        self.assertIn("must not create a Batch", self.skill)
        self.assertIn("`nlp-refinement-controller status`", self.skill)

    def test_supported_tui_intents_map_to_explicit_controller_commands(self) -> None:
        expected = {
            "start / 开始审查": "nlp-refinement-controller start --output tui-final",
            "resume / 继续": "nlp-refinement-controller resume --output tui-final",
            "status / 查看进度": "nlp-refinement-controller status",
        }
        for intent, command in expected.items():
            with self.subTest(intent=intent):
                self.assertIn(f"| `{intent}` | `{command}` |", self.skill)

    def test_supported_intents_require_one_exact_shell_exec_launch(self) -> None:
        self.assertIn("use the host's available **shell/exec\ntool**", self.skill)
        self.assertIn("perform exactly one\nshell/exec-tool invocation", self.skill)
        self.assertIn("`nlp-refinement-controller start --output tui-final`", self.skill)
        self.assertIn("`nlp-refinement-controller resume --output tui-final`", self.skill)
        self.assertIn("`nlp-refinement-controller status`", self.skill)
        self.assertIn("only one terminal JSON object", self.skill)
        self.assertIn("current workspace", self.skill)
        self.assertRegex(
            self.skill,
            r"do\s+not run discovery, a shell alias, `python -m`, or a guessed cache path first",
        )

    def test_ambiguous_input_and_denied_launch_cannot_be_reported_as_success(self) -> None:
        self.assertIn("Do not invoke the controller for an ambiguous intent.", self.skill)
        self.assertIn("CONTROLLER_LAUNCH_UNAVAILABLE", self.skill)
        self.assertRegex(
            self.skill,
            r"No Batch or\s+child was created by this failed launch\.",
        )
        self.assertIn("Run this from the current workspace in a terminal:", self.skill)
        self.assertIn("nlp-refinement-controller <action>", self.skill)

    def test_skill_keeps_controller_and_child_permission_claims_separate(self) -> None:
        self.assertIn("The installed foreground controller owns the actual workflow.", self.skill)
        self.assertIn("not claims of per-child OS sandbox enforcement", self.skill)
        self.assertRegex(
            self.skill,
            r"does not move\s+a process outside that policy\.",
        )


if __name__ == "__main__":
    unittest.main()
