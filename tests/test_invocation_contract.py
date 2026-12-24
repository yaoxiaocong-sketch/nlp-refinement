import unittest
from pathlib import Path

from scripts.lint_invocations import check, validate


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
