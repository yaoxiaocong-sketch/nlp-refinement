from __future__ import annotations

from pathlib import Path
import tempfile
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance"))
import run_tui_tmux_release_candidate as subject  # noqa: E402


class TuiTmuxReleaseCandidateTests(unittest.TestCase):
    def test_tui_command_disables_global_daemon_and_binds_fixture_cwd(self) -> None:
        codex = Path("/tmp/codex")
        fixture = Path("/tmp/fixture")
        self.assertEqual(
            subject.build_tui_command(codex, fixture, ["-a", "never"]),
            [str(codex), "--no-alt-screen", "--no-daemon", "-C", str(fixture), "-a", "never"],
        )

    def test_startup_blocker_pattern_includes_update_without_matching_normal_ready_text(self) -> None:
        blockers = __import__("re").compile(subject.DEFAULT_STARTUP_BLOCKER_REGEX)
        self.assertIsNotNone(blockers.search("Update available · 0.171.0 → 0.172.0"))
        self.assertIsNotNone(blockers.search("Folder access\nTrust this folder?"))
        self.assertIsNone(blockers.search("Meet GPT-6 Sol\n1. Try new model\n2. Use existing model"))
        self.assertIsNone(blockers.search("Ask Codex to do anything"))

    def test_model_upgrade_prompt_selects_existing_model_once_per_visible_popup(self) -> None:
        chooser = "Meet GPT-6 Sol\n1. Try new model\n2. Use existing model"
        self.assertTrue(subject.should_select_existing_model(
            visible_pane=chooser, prompt_was_visible=False,
        ))
        self.assertFalse(subject.should_select_existing_model(
            visible_pane=chooser, prompt_was_visible=True,
        ))
        self.assertFalse(subject.should_select_existing_model(
            visible_pane="ordinary model response: use existing model", prompt_was_visible=False,
        ))

    def test_skill_submission_default_is_two_enters(self) -> None:
        arguments = subject.parse_args([
            "--tmux-tmpdir", "/tmp/tmux",
            "--codex", "/tmp/codex",
            "--controller", "/tmp/controller",
            "--fixture-root", "/tmp/fixture",
            "--state-root", "/tmp/state",
            "--skill-file", "/tmp/SKILL.md",
            "--skill-sha256", "a" * 64,
            "--transcript", "/tmp/transcript",
            "--prompt", "$nlp-review-propose-acceptance",
            "--expect-regex", "开始审查",
        ])
        self.assertEqual(arguments.submit_enters, 2)

    def test_control_root_is_an_explicit_optional_acceptance_argument(self) -> None:
        arguments = subject.parse_args([
            "--tmux-tmpdir", "/tmp/tmux",
            "--codex", "/tmp/codex",
            "--controller", "/tmp/controller",
            "--fixture-root", "/tmp/fixture",
            "--state-root", "/tmp/state",
            "--skill-file", "/tmp/SKILL.md",
            "--skill-sha256", "a" * 64,
            "--transcript", "/tmp/transcript",
            "--control-root", "/tmp/control",
            "--prompt", "$nlp-review-propose-acceptance start",
            "--expect-regex", "done",
        ])
        self.assertEqual(arguments.control_root, Path("/tmp/control"))

    def test_controller_terminal_capture_is_explicit_opt_in(self) -> None:
        arguments = subject.parse_args([
            "--tmux-tmpdir", "/tmp/tmux",
            "--codex", "/tmp/codex",
            "--controller", "/tmp/controller",
            "--fixture-root", "/tmp/fixture",
            "--state-root", "/tmp/state",
            "--skill-file", "/tmp/SKILL.md",
            "--skill-sha256", "a" * 64,
            "--transcript", "/tmp/transcript",
            "--prompt", "$nlp-review-propose-acceptance start",
            "--expect-regex", "done",
            "--capture-controller-terminal-receipt",
        ])
        self.assertTrue(arguments.capture_controller_terminal_receipt)

    def test_generated_skill_mode_rejects_using_the_target_as_its_control_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary)
            with self.assertRaisesRegex(subject.AcceptanceError, "CONTROL_ROOT_MUST_DIFFER"):
                subject.resolve_control_root(
                    fixture, fixture, requires_development_skill=True,
                )
            self.assertEqual(
                subject.resolve_control_root(
                    fixture, fixture, requires_development_skill=False,
                ), fixture.resolve(),
            )

    def test_controller_launch_receipt_requires_exact_argv_and_distinct_control_and_target_cwds(self) -> None:
        fixture = Path("/private/tmp/fixture")
        control = Path("/private/tmp/control")
        controller = Path("/private/tmp/controller")
        controller_hash = "a" * 64
        subject.validate_controller_launches(
            [{
                "argv": ["start", "--output", "tui-final"], "cwd": str(fixture),
                "launcher_cwd": str(control),
                "controller": str(controller), "controller_sha256": controller_hash,
            }],
            expected_subcommand="start", fixture_root=fixture, control_root=control,
            expected_controller=controller, expected_controller_sha256=controller_hash,
        )
        with self.assertRaisesRegex(subject.AcceptanceError, "NOT_OBSERVED"):
            subject.validate_controller_launches(
                [], expected_subcommand="start", fixture_root=fixture, control_root=control,
            )
        with self.assertRaisesRegex(subject.AcceptanceError, "ARGV_MISMATCH"):
            subject.validate_controller_launches(
                [{"argv": ["resume"], "cwd": str(fixture), "launcher_cwd": str(control)}],
                expected_subcommand="start", fixture_root=fixture, control_root=control,
            )
        with self.assertRaisesRegex(subject.AcceptanceError, "CWD_MISMATCH"):
            subject.validate_controller_launches(
                [{"argv": ["start", "--output", "tui-final"], "cwd": "/private/tmp/other", "launcher_cwd": str(control)}],
                expected_subcommand="start", fixture_root=fixture, control_root=control,
            )
        with self.assertRaisesRegex(subject.AcceptanceError, "CONTROLLER_MISMATCH"):
            subject.validate_controller_launches(
                [{
                    "argv": ["start", "--output", "tui-final"], "cwd": str(fixture),
                    "launcher_cwd": str(control),
                    "controller": "/private/tmp/other", "controller_sha256": controller_hash,
                }],
                expected_subcommand="start", fixture_root=fixture, control_root=control,
                expected_controller=controller, expected_controller_sha256=controller_hash,
            )

    def test_development_skill_is_materialized_in_the_control_root_with_exact_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            control = root / "control"
            control.mkdir()
            source = root / "source-skill.md"
            source.write_text("# source launcher\n", encoding="utf-8")
            wrapper = root / "bin" / "nlp-refinement-controller"
            wrapper.parent.mkdir()
            wrapper.write_text("fixture", encoding="utf-8")

            generated = subject.materialize_development_skill(
                control_root=control,
                source_skill=source,
                wrapper=wrapper,
            )

            self.assertEqual(
                generated,
                (control / ".agents" / "skills" / "nlp-review-propose-acceptance" / "SKILL.md").resolve(),
            )
            rendered = generated.read_text(encoding="utf-8")
            self.assertIn(str(wrapper.resolve()), rendered)
            self.assertIn(subject.sha256_file(source), rendered)
            self.assertIn("acceptance-only", rendered)
            self.assertIn("start --output tui-final", rendered)
            self.assertIn("TUI_FINAL_ACCEPTANCE_RECEIVED", rendered)

    def test_development_skill_refuses_to_overwrite_control_skill(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            control = root / "control"
            existing = control / ".agents" / "skills" / "nlp-review-propose-acceptance"
            existing.mkdir(parents=True)
            (existing / "SKILL.md").write_text("existing", encoding="utf-8")
            source = root / "source-skill.md"
            source.write_text("source", encoding="utf-8")
            wrapper = root / "wrapper"
            wrapper.write_text("wrapper", encoding="utf-8")

            with self.assertRaisesRegex(subject.AcceptanceError, "DESTINATION_EXISTS"):
                subject.materialize_development_skill(
                    control_root=control,
                    source_skill=source,
                    wrapper=wrapper,
                )

    def test_generated_skill_is_removed_only_after_the_tui_session_has_ended(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            control = root / "control"
            control.mkdir()
            source = root / "source-skill.md"
            source.write_text("source", encoding="utf-8")
            wrapper = root / "wrapper"
            wrapper.write_text("wrapper", encoding="utf-8")
            generated = subject.materialize_development_skill(
                control_root=control, source_skill=source, wrapper=wrapper,
            )

            self.assertTrue(generated.is_file())
            subject.cleanup_development_skill_after_session(generated)
            self.assertFalse(generated.exists())
            self.assertFalse(generated.parent.exists())

    def test_expected_output_pattern_must_not_match_the_submitted_prompt(self) -> None:
        with self.assertRaisesRegex(subject.AcceptanceError, "EXPECT_REGEX_MATCHES_PROMPT"):
            subject.validate_expected_output_pattern(
                expected=__import__("re").compile("nlp-refinement-controller"),
                prompt="$nlp-review-propose start nlp-refinement-controller",
            )

    def test_required_output_patterns_reject_a_missing_lifecycle_receipt(self) -> None:
        import re

        subject.validate_required_output_patterns(
            transcript='{"event":"controller-started"}\n{"controller_status":"COMPLETE"}\n',
            required=[re.compile('"event":"controller-started"')],
        )
        with self.assertRaisesRegex(subject.AcceptanceError, "REQUIRED_OUTPUT_NOT_OBSERVED"):
            subject.validate_required_output_patterns(
                transcript='{"controller_status":"COMPLETE"}\n',
                required=[re.compile('"event":"child-dispatch-heartbeat"')],
            )

    def test_development_skill_requires_the_matching_explicit_prompt(self) -> None:
        subject.validate_development_prompt(
            prompt="$nlp-review-propose-acceptance resume", expected_subcommand="resume",
        )
        with self.assertRaisesRegex(subject.AcceptanceError, "PROMPT_MISMATCH"):
            subject.validate_development_prompt(
                prompt="$nlp-review-propose-acceptance start", expected_subcommand="resume",
            )


if __name__ == "__main__":
    unittest.main()
