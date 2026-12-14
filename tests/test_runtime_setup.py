from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from nlp_refinement.version import CLI_VERSION


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "nlp_refinement_runtime_setup.py"


def load_module() -> object:
    spec = importlib.util.spec_from_file_location("nlp_refinement_runtime_setup", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class RuntimeSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=config))
        self.module = load_module()

    @staticmethod
    def write_plugin_root(root: Path) -> Path:
        root.mkdir()
        (root / "plugin.json").write_text(
            json.dumps({"name": "nlp-refinement-cli", "version": CLI_VERSION}), encoding="utf-8"
        )
        (root / "runtime-bootstrap-config.json").write_text(
            json.dumps({
                "schema_version": "nlp-refinement-runtime-bootstrap/v1",
                "plugin_name": "nlp-refinement-cli",
                "plugin_version": CLI_VERSION,
                "release_manifest": {
                    "url": f"https://github.com/example/nlp-refinement/releases/download/v{CLI_VERSION}/release.json",
                    "sha256": "a" * 64,
                },
            }),
            encoding="utf-8",
        )
        return root

    def test_matching_path_commands_finish_without_download_or_install(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            plugin_root = self.write_plugin_root(Path(directory) / "plugin")
            executable = Path(directory) / "nlp-refinement"
            executable.write_text("fixture", encoding="utf-8")
            controller_executable = Path(directory) / "nlp-refinement-controller"
            controller_executable.write_text("fixture", encoding="utf-8")
            identity = {
                "schema_version": "nlp-refinement-runtime-identity/v1",
                "distribution_name": "nlp-refinement-cli",
                "distribution_version": CLI_VERSION,
                "interface_version": "nlp-refinement-batch-protocol/v1",
                "commands": list(self.module.bootstrap.TUI_NATIVE_SUBCOMMANDS),
                "executable": str(executable),
                "no_model_call_attestation": True,
                "no_target_write_attestation": True,
            }
            controller_identity = {
                "schema_version": "nlp-refinement-controller-runtime-identity/v1",
                "distribution_name": "nlp-refinement-cli",
                "distribution_version": CLI_VERSION,
                "interface_version": "nlp-refinement-batch-codex-exec/v1",
                "commands": ["runtime-identity", "start", "resume", "status", "reports"],
                "executable": str(controller_executable),
                "no_target_write_attestation": True,
            }
            with patch.object(self.module, "_command_version", return_value=CLI_VERSION), \
                 patch.object(self.module.bootstrap.shutil, "which", side_effect=lambda command: str(
                     executable if command == "nlp-refinement" else controller_executable
                 )), \
                 patch.object(self.module.bootstrap, "_read_runtime_identity", side_effect=lambda path: (
                     identity if path.name == "nlp-refinement" else controller_identity
                 )), \
                 patch.object(self.module.bootstrap, "run") as bootstrap_run:
                result = self.module.run(plugin_root=plugin_root, apply=False)

        self.assertEqual(result["status"], "ALREADY_INSTALLED")
        bootstrap_run.assert_not_called()

    def test_preflight_binds_versions_and_identities_to_the_controller_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            plugin = self.write_plugin_root(root / "plugin")
            runtime = root / "runtime"
            path_dir = root / "path"
            runtime.mkdir()
            path_dir.mkdir()
            controller = runtime / "nlp-refinement-controller"
            sibling = runtime / "nlp-refinement"
            other_cli = path_dir / "nlp-refinement"
            log = root / "calls"
            # A PATH alias points at the selected runtime, alongside an unrelated CLI.
            (path_dir / controller.name).symlink_to(controller)
            for exe, interface, schema, commands in [
                (controller, self.module.bootstrap.CONTROLLER_INTERFACE,
                 "nlp-refinement-controller-runtime-identity/v1", self.module.bootstrap.CONTROLLER_SUBCOMMANDS),
                (sibling, self.module.bootstrap.TUI_NATIVE_INTERFACE,
                 "nlp-refinement-runtime-identity/v1", self.module.bootstrap.TUI_NATIVE_SUBCOMMANDS),
                (other_cli, self.module.bootstrap.TUI_NATIVE_INTERFACE,
                 "nlp-refinement-runtime-identity/v1", self.module.bootstrap.TUI_NATIVE_SUBCOMMANDS),
            ]:
                identity = dict(schema_version=schema, distribution_name="nlp-refinement-cli",
                                distribution_version=CLI_VERSION, interface_version=interface, commands=commands,
                                executable=str(exe), no_model_call_attestation=True, no_target_write_attestation=True)
                exe.write_text(f"#!{sys.executable}\nimport sys\n"
                               f"with open({str(log)!r}, 'a') as f: print({str(exe)!r}, sys.argv[1], file=f)\n"
                               f"print({CLI_VERSION!r} if sys.argv[1] == '--version' else {json.dumps(identity)!r})\n")
                exe.chmod(0o700)
            with patch.dict(os.environ, PATH=str(path_dir)), patch.object(
                self.module.bootstrap, "run", return_value={"status": "PLAN_READY"}
            ) as prepare:
                self.assertEqual(self.module.run(plugin_root=plugin, apply=False)["status"], "ALREADY_INSTALLED")
                prepare.assert_not_called()
                self.assertCountEqual(log.read_text().splitlines(),
                                      [f"{exe} {arg}" for exe in (controller, sibling)
                                       for arg in ("--version", "runtime-identity")])
                log.unlink()
                sibling.unlink()
                self.assertEqual(self.module.run(plugin_root=plugin, apply=False)["status"], "PLAN_READY")
                self.assertNotIn(str(other_cli), log.read_text())
                self.assertFalse(prepare.call_args.kwargs["apply"])

    def test_matching_versions_without_tui_identity_delegate_to_the_pinned_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            plugin_root = self.write_plugin_root(Path(directory) / "plugin")
            executable = Path(directory) / "nlp-refinement"
            executable.write_text("fixture", encoding="utf-8")
            bootstrap_result = {"status": "PLAN_READY", "requires_confirmation": True}
            with patch.object(self.module, "_command_version", return_value=CLI_VERSION), \
                 patch.object(self.module.bootstrap.shutil, "which", return_value=str(executable)), \
                 patch.object(self.module.bootstrap, "_read_runtime_identity", return_value={}), \
                 patch.object(self.module.bootstrap, "run", return_value=bootstrap_result) as bootstrap_run:
                result = self.module.run(plugin_root=plugin_root, apply=False)

        self.assertEqual(result["status"], "PLAN_READY")
        bootstrap_run.assert_called_once()

    def test_old_or_missing_commands_delegate_only_to_the_pinned_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            plugin_root = self.write_plugin_root(Path(directory) / "plugin")
            bootstrap_result = {"status": "PLAN_READY", "requires_confirmation": True}
            with patch.object(self.module, "_command_version", side_effect=["0.8.2", None, None]), \
                 patch.object(self.module.bootstrap, "run", return_value=bootstrap_result) as bootstrap_run:
                result = self.module.run(plugin_root=plugin_root, apply=False)

        self.assertEqual(result, bootstrap_result)
        self.assertEqual(bootstrap_run.call_args.kwargs["release_manifest_url"], f"https://github.com/example/nlp-refinement/releases/download/v{CLI_VERSION}/release.json")
        self.assertEqual(bootstrap_run.call_args.kwargs["release_manifest_sha256"], "a" * 64)
        self.assertEqual(bootstrap_run.call_args.kwargs["plugin_manifest"], plugin_root / "plugin.json")
        self.assertFalse(bootstrap_run.call_args.kwargs["apply"])

    def test_missing_or_wrong_controller_only_previews_when_protocol_cli_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            plugin = self.write_plugin_root(Path(directory) / "plugin")
            controller_path = Path(directory) / "nlp-refinement-controller"
            controller_path.touch()
            for selected in (None, str(controller_path)):
                with self.subTest(selected=selected), patch.object(
                    self.module.bootstrap.shutil, "which", return_value=selected
                ), patch.object(self.module, "_command_version", side_effect=lambda path: (
                    "wrong-version" if path.name == controller_path.name else CLI_VERSION
                )), patch.object(self.module.bootstrap, "run", return_value={"status": "PLAN_READY"}) as bootstrap:
                    self.assertEqual(self.module.run(plugin_root=plugin, apply=False)["status"], "PLAN_READY")
                    self.assertIs(bootstrap.call_args.kwargs["apply"], False)

    def test_setup_apply_forwards_exact_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            plugin_root = self.write_plugin_root(Path(directory) / "plugin")
            with patch.object(self.module.bootstrap.shutil, "which", return_value=None), patch.object(
                self.module.bootstrap, "run", return_value={"status": "BLOCKED"}
            ) as bootstrap_run:
                self.module.run(plugin_root=plugin_root, apply=True, confirmed_plan_sha256="c" * 64)
            self.assertEqual(bootstrap_run.call_args.kwargs["confirmed_plan_sha256"], "c" * 64)
            self.assertTrue(bootstrap_run.call_args.kwargs["apply"])

    def test_relative_or_incomplete_plugin_configuration_stops_without_bootstrap(self) -> None:
        result = self.module.run(plugin_root=Path("relative-plugin-root"), apply=False)
        self.assertEqual(result["code"], "BOOTSTRAP_ROOT_OR_RELEASE_UNAVAILABLE")

    def test_damaged_plugin_inputs_explain_what_to_repair_at_the_setup_entry(self):
        for filename, bad_url in (("plugin.json", False), ("runtime-bootstrap-config.json", False),
                                  ("runtime-bootstrap-config.json", True)):
            with self.subTest(filename=filename, bad_url=bad_url), tempfile.TemporaryDirectory() as directory:
                plugin = self.write_plugin_root(Path(directory) / "plugin")
                file = plugin / filename
                if bad_url:
                    config = json.loads(file.read_text())
                    config["release_manifest"]["url"] = "https://[missing-bracket"
                    file.write_text(json.dumps(config))
                else:
                    file.write_bytes(b"\xff")
                run = subprocess.run([sys.executable, SCRIPT, "--plugin-root", plugin],
                                     capture_output=True, text=True)
                self.assertEqual((run.returncode, run.stderr), (2, ""))
                result = json.loads(run.stdout)
                self.assertEqual((result["status"], result["code"], result["completed_stages"]),
                                 ("BLOCKED", "BOOTSTRAP_ROOT_OR_RELEASE_UNAVAILABLE", []))
                self.assertIn(str(file), result["next_action"])
                self.assertIn("release_manifest.url" if bad_url else "invalid UTF-8", result["next_action"])


if __name__ == "__main__":
    unittest.main()
