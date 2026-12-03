from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

from nlp_refinement.artifact_inventory import scan_artifact_inventory


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_SPEC = importlib.util.spec_from_file_location("m0_validator", ROOT / "scripts" / "validate_m0_contract.py")
assert VALIDATOR_SPEC is not None and VALIDATOR_SPEC.loader is not None
VALIDATOR = importlib.util.module_from_spec(VALIDATOR_SPEC)
VALIDATOR_SPEC.loader.exec_module(VALIDATOR)


def tree_digest(root: Path) -> str:
    """A test-only tree digest that detects scanner writes to the fixture."""
    records: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            records.append((relative, "symlink:" + os.readlink(path)))
        elif path.is_file():
            records.append((relative, hashlib.sha256(path.read_bytes()).hexdigest()))
        elif path.is_dir():
            records.append((relative + "/", "directory"))
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode("utf-8")).hexdigest()


class ArtifactInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name) / "project"
        self.root.mkdir()
        (self.root / "AGENTS.md").write_text("# Project rules\n", encoding="utf-8")
        (self.root / ".codex-plugin").mkdir()
        (self.root / ".codex-plugin/plugin.json").write_text("{not json}\n", encoding="utf-8")
        (self.root / ".codex").mkdir()
        (self.root / ".codex/config.toml").write_text('name = "fixture"\n', encoding="utf-8")
        skill = self.root / ".agents/skills/reviewer"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        (self.root / ".codex/agents").mkdir()
        (self.root / ".codex/agents/legacy.toml").write_bytes(b"\xff\x00")
        (self.root / "notes.txt").write_text("not a supported NL artifact\n", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "ignored.md").write_text("ignored\n", encoding="utf-8")
        (self.root / "linked.md").symlink_to(self.root / "AGENTS.md")

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_scan_is_deterministic_read_only_and_classifies_candidates(self) -> None:
        before = tree_digest(self.root)

        first = scan_artifact_inventory(self.root)
        second = scan_artifact_inventory(self.root)

        self.assertEqual(first, second)
        self.assertEqual(tree_digest(self.root), before)
        self.assertEqual(first["schema_version"], "3.0")
        self.assertEqual(first["scan_status"], "complete")
        schema = json.loads(
            (ROOT / "nlp_refinement/resources/schemas/inventory/v3/artifact-inventory.schema.json").read_text(encoding="utf-8")
        )
        self.assertEqual(VALIDATOR.validate_instance(first, schema), [])
        self.assertEqual(
            [candidate["relative_path"] for candidate in first["auto"]],
            [".agents/skills/reviewer/SKILL.md", ".codex-plugin/plugin.json", ".codex/config.toml", "AGENTS.md"],
        )
        candidates = {candidate["relative_path"]: candidate for candidate in first["auto"]}
        self.assertEqual(candidates["AGENTS.md"]["artifact_type"], "markdown")
        self.assertEqual(candidates[".codex-plugin/plugin.json"]["format_status"], "invalid")
        self.assertEqual(candidates[".codex/config.toml"]["format_status"], "valid")
        self.assertTrue(all(candidate["utf8_status"] == "valid" for candidate in first["auto"]))
        self.assertTrue(all(len(candidate["sha256"]) == 64 for candidate in first["auto"]))
        self.assertEqual(
            [(entry["relative_path"], entry["restriction_type"]) for entry in first["restricted"]],
            [(".codex/agents/legacy.toml", "not_utf8")],
        )
        self.assertEqual(
            first["excluded"],
            [
                {"relative_path": ".git/", "reason": "excluded-directory"},
                {"relative_path": "linked.md", "reason": "symbolic-link"},
                {"relative_path": "node_modules/", "reason": "excluded-directory"},
                {"relative_path": "notes.txt", "reason": "no-policy-rule"},
            ],
        )
        self.assertNotIn("content", json.dumps(first))

    def test_selection_hash_ignores_excluded_entries_but_binds_candidate_content(self) -> None:
        initial = scan_artifact_inventory(self.root)

        (self.root / "notes.txt").write_text("changed excluded text\n", encoding="utf-8")
        after_excluded_change = scan_artifact_inventory(self.root)
        self.assertEqual(after_excluded_change["inventory_hash"], initial["inventory_hash"])
        self.assertEqual(after_excluded_change["excluded"], initial["excluded"])

        (self.root / "AGENTS.md").write_text("# Changed project rules\n", encoding="utf-8")
        after_candidate_change = scan_artifact_inventory(self.root)
        self.assertNotEqual(after_candidate_change["inventory_hash"], initial["inventory_hash"])

    def test_scan_rejects_a_symlink_root(self) -> None:
        alias = self.root.parent / "project-alias"
        alias.symlink_to(self.root, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "non-symlink directory"):
            scan_artifact_inventory(alias)

    def test_versioned_tui_acceptance_fixture_has_one_reviewable_candidate(self) -> None:
        fixture = ROOT / "fixtures" / "tui_acceptance"
        before = tree_digest(fixture)

        inventory = scan_artifact_inventory(fixture)

        self.assertEqual(tree_digest(fixture), before)
        self.assertEqual([item["relative_path"] for item in inventory["auto"]], [".codex/prompts/unsafe.md"])
        self.assertEqual(inventory["restricted"], [])
        self.assertEqual(inventory["blocked"], [])


if __name__ == "__main__":
    unittest.main()
