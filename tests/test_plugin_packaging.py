from __future__ import annotations

import json
from pathlib import Path
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PluginPackagingTests(unittest.TestCase):
    def test_setup_skill_passes_the_host_root_for_each_operation(self) -> None:
        skill = (ROOT / ".agents/skills/nlp-refine-setup/SKILL.md").read_text(encoding="utf-8")
        self.assertIn('scripts/nlp_refinement_runtime_setup.py --plugin-root "<absolute Plugin root>"', skill)
        for operation in ("--select-controller", "--apply"):
            with self.subTest(operation=operation):
                self.assertTrue(any(operation in paragraph and "--plugin-root" in paragraph
                                    for paragraph in skill.split("\n\n")))

    def test_review_skill_distinguishes_new_batch_and_recheck_receipts(self) -> None:
        skill = (ROOT / ".agents/skills/nlp-review-propose/SKILL.md").read_text(encoding="utf-8")
        self.assertRegex(skill, r"--verify-receipt ABSOLUTE_FILE[^.]*defect-observation/v1 or v2")
        self.assertRegex(skill, r"--evidence ABSOLUTE_FILE[^.]*cross-observation/v1")

    def test_portable_and_codex_compatibility_manifests_share_one_skill_package(self) -> None:
        portable = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        compatibility = json.loads((ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        with (ROOT / "pyproject.toml").open("rb") as handle:
            distribution = tomllib.load(handle)

        self.assertEqual(portable["name"], "nlp-refinement-cli")
        self.assertEqual(portable["version"], compatibility["version"])
        self.assertEqual(portable["version"], distribution["project"]["version"])
        self.assertEqual(portable["description"], compatibility["description"])
        self.assertEqual(portable["$schema"], "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json")
        self.assertTrue(portable["extensions"]["com.openai"]["requires_local_executor"])
        self.assertTrue(compatibility["requires_local_executor"])
        self.assertEqual(
            portable["extensions"]["com.openai"]["interface"],
            compatibility["interface"],
        )
        self.assertEqual(compatibility["skills"], "./.agents/skills/")
        self.assertTrue((ROOT / ".agents" / "skills" / "nlp-review-propose" / "SKILL.md").is_file())
        self.assertFalse((ROOT / "skills" / "nlp-refine" / "SKILL.md").exists())
        self.assertEqual(
            portable["extensions"]["com.openai"]["onboardingSkill"],
            "./.agents/skills/nlp-refine-setup/SKILL.md",
        )
        self.assertEqual(compatibility["onboardingSkill"], "./.agents/skills/nlp-refine-setup/SKILL.md")
        self.assertTrue((ROOT / ".agents" / "skills" / "nlp-refine-setup" / "SKILL.md").is_file())
        self.assertTrue((ROOT / "runtime-bootstrap-config.json").is_file())
        self.assertTrue((ROOT / "scripts" / "nlp_refinement_runtime_setup.py").is_file())
        self.assertIn("$nlp-review-propose", compatibility["interface"]["defaultPrompt"][0])
        self.assertIn(
            "nlp_refinement_runtime_setup.py",
            (ROOT / ".agents" / "skills" / "nlp-refine-setup" / "SKILL.md").read_text(encoding="utf-8"),
        )
        self.assertFalse((ROOT / ".agents" / "skills" / "nlp-refine" / "SKILL.md").exists())

    def test_review_skill_uses_the_controller_display_fields_and_offers_path_diagnosis(self) -> None:
        skill = (ROOT / ".agents/skills/nlp-review-propose/SKILL.md").read_text(encoding="utf-8")
        for field in ("heading_prefix", "assessment_premise_status", "cross_file_coverage.notice"):
            self.assertIn(f"`{field}`", skill)
        self.assertIn("帮我检查这个窗口能否找到审查程序", skill)
        self.assertIn("scripts/nlp_refinement_runtime_diagnose.py", skill)
        self.assertIn("--candidate", skill)
        self.assertTrue((ROOT / "scripts/nlp_refinement_runtime_diagnose.py").is_file())

    def test_review_skill_binds_diagnostics_and_links_to_the_checked_record(self) -> None:
        skill = (ROOT / ".agents/skills/nlp-review-propose/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("answer both questions", skill)
        self.assertIn("`path_controller`", skill)
        self.assertIn("different file, say its compatibility is unknown", skill)
        self.assertIn("`report_roles` and `reports` together", skill)
        self.assertIn("latest successful controller record for this batch", skill)
        self.assertIn("After any `status BATCH_ID` lookup, use its matching entry for both fields", skill)
        self.assertIn("Replace the earlier report data entirely", skill)
        self.assertIn("When all listed paths are present, skip export", skill)

    def test_authoritative_documents_describe_the_foreground_controller_boundary(self) -> None:
        for path in [ROOT / "AGENTS.md", ROOT / "README.md"]:
            text = path.read_text(encoding="utf-8")
            self.assertIn("human-only", text, path)
            self.assertTrue("no target write" in text or "no_target_write" in text, path)
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertNotIn("host-execution-request", agents)
        self.assertIn("foreground-controller", agents)


if __name__ == "__main__":
    unittest.main()
