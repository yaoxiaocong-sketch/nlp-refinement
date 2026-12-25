import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.lint_invocations import check, check_documents, validate


class InvocationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1] / ".agents/skills"
        cls.setup = (root / "nlp-refine-setup/SKILL.md").read_text()
        cls.review = (root / "nlp-review-propose/SKILL.md").read_text()

    def test_current_instructions(self):
        self.assertEqual(check(), [])

    def test_working_directory_does_not_supply_an_option(self):
        self.assertTrue(validate(self.setup.replace('--plugin-root "<absolute Plugin root>"', ''), self.review))

    def test_wrong_receipt_even_if_correct_type_mentioned_elsewhere(self):
        wrong = self.review.replace('cross-observation/v1', 'defect-observation/v2')
        self.assertTrue(validate(self.setup, wrong + '\n\ncross-observation/v1'))

    def test_new_batch_cannot_omit_an_accepted_version(self):
        self.assertTrue(validate(self.setup, self.review.replace('defect-observation/v1 or v2', 'defect-observation/v1')))


class DocumentationContractTests(unittest.TestCase):
    def lint(self, example):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "README.md").write_text((Path(__file__).resolve().parents[1] / "README.md").read_text())
            (root / "docs/example.md").write_text("# Example\n\n" + example)
            return check_documents(root)

    def test_removed_commands_in_inline_and_multiline_examples(self):
        errors = self.lint("Use `nlp-refinement review --run-id ID`.\n"
                           "```sh\nnlp-refinement patch-proposal \\\n  --run-id ID\n```")
        self.assertEqual(len(errors), 2)
        self.assertIn("docs/example.md:3:", errors[0])
        self.assertIn("docs/example.md:5:", errors[1])

    def test_argument_and_combination_errors(self):
        for argv in ("reports", "status --unknown", "start --output invalid",
                     "start --candidate F", "start --verify-history V",
                     "start --recheck B --verify-receipt /receipt"):
            with self.subTest(argv=argv):
                self.assertTrue(self.lint("nlp-refinement-controller " + argv))

    def test_valid_examples_do_not_execute_or_read_example_paths(self):
        with patch("nlp_refinement.controller_cli.StateStore", side_effect=AssertionError):
            self.assertEqual([], self.lint(
                '/bin/nlp-refinement-controller --state-root "/example with spaces" start \\\n'
                '  --recheck B --candidate F --evidence /nonexistent\n'
                'Use `nlp-refinement capability-review status`.'))

    def test_release_and_schema_drift(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("nlp-refinement-controller status\n--ref v0.0.0")
            (root / "M3_REVIEW_ADAPTER.md").write_text("review-judgment/v0")
            (root / "CROSS_FILE_REVIEW_ACCEPTANCE.md").write_text("`--evidence` uses defect-observation/v1")
            failures = "\n".join(check_documents(root))
            self.assertIn("--evidence receipt types differ", failures)
            self.assertIn("--ref v", failures)
            self.assertIn("schema differs", failures)
            self.assertIn("missing valid example", failures)
