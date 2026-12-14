from __future__ import annotations

import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "nlp_refinement_runtime_bootstrap.py"


def load_module() -> object:
    spec = importlib.util.spec_from_file_location("nlp_refinement_runtime_bootstrap", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class RuntimeBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=config))
        self.module = load_module()
        self.wheel_bytes = self.make_wheel("0.9.0")
        self.wheel_sha256 = hashlib.sha256(self.wheel_bytes).hexdigest()
        self.release = {
            "schema_version": "nlp-refinement-runtime-release/v4",
            "package_name": "nlp-refinement-cli",
            "version": "0.9.0",
            "requires_python": ">=3.11",
            "plugin": {"name": "nlp-refinement-cli", "version": "0.9.0"},
            "wheel": {
                "url": "https://downloads.example.invalid/nlp_refinement_cli-0.9.0-py3-none-any.whl",
                "sha256": self.wheel_sha256,
                "size_bytes": len(self.wheel_bytes),
            },
            "commands": ["nlp-refinement", "nlp-refinement-controller"],
            "tui_native_capability": {
                "interface_version": "nlp-refinement-batch-protocol/v1",
                "required_subcommands": list(self.module.TUI_NATIVE_SUBCOMMANDS),
            },
            "foreground_controller_capability": {
                "interface_version": "nlp-refinement-batch-codex-exec/v1",
                "required_subcommands": list(self.module.CONTROLLER_SUBCOMMANDS),
            },
        }

    @staticmethod
    def make_wheel(version: str) -> bytes:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr(
                f"nlp_refinement_cli-{version}.dist-info/METADATA",
                f"Metadata-Version: 2.1\nName: nlp-refinement-cli\nVersion: {version}\n",
            )
        return output.getvalue()

    def write_plugin_manifest(self, root: Path, *, version: str = "0.9.0") -> Path:
        manifest = root / "plugin.json"
        manifest.write_text(json.dumps({"name": "nlp-refinement-cli", "version": version}), encoding="utf-8")
        return manifest

    @staticmethod
    def write_script_dir(root: Path) -> Path:
        script_dir = root / "scripts"
        script_dir.mkdir()
        for command in ("nlp-refinement", "nlp-refinement-controller"):
            (script_dir / command).write_text("fixture", encoding="utf-8")
        return script_dir

    def compatible_identity(self, executable: Path) -> dict[str, object]:
        if executable.name == "nlp-refinement-controller":
            return {
                "schema_version": "nlp-refinement-controller-runtime-identity/v1",
                "distribution_name": "nlp-refinement-cli",
                "distribution_version": "0.9.0",
                "interface_version": "nlp-refinement-batch-codex-exec/v1",
                "commands": list(self.module.CONTROLLER_SUBCOMMANDS),
                "executable": str(executable),
                "no_target_write_attestation": True,
            }
        return {
            "schema_version": "nlp-refinement-runtime-identity/v1",
            "distribution_name": "nlp-refinement-cli",
            "distribution_version": "0.9.0",
            "interface_version": "nlp-refinement-batch-protocol/v1",
            "commands": list(self.module.TUI_NATIVE_SUBCOMMANDS),
            "executable": str(executable),
            "no_model_call_attestation": True,
            "no_target_write_attestation": True,
        }

    def test_plan_verifies_pinned_manifest_and_never_invokes_pip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")
            commands: list[list[str]] = []

            result = self.module.run(
                release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                plugin_manifest=manifest,
                apply=False,
                download=lambda url, limit: release_bytes,
                run_command=lambda command: commands.append(command),
                script_dir=script_dir,
            )

        self.assertEqual(result["status"], "PLAN_READY")
        self.assertEqual(result["cli_version"], "0.9.0")
        self.assertEqual(commands, [])

    def test_plan_rejects_a_manifest_without_the_tui_native_interface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            legacy_release = dict(self.release)
            legacy_release["schema_version"] = "nlp-refinement-runtime-release/v1"
            legacy_release.pop("tui_native_capability")
            release_bytes = json.dumps(legacy_release, sort_keys=True).encode("utf-8")

            result = self.module.run(
                release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                plugin_manifest=manifest,
                apply=False,
                download=lambda url, limit: release_bytes,
            )

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["code"], "RELEASE_MANIFEST_INCOMPATIBLE")

    def test_legacy_v2_manifest_is_rejected(self) -> None:
        legacy = dict(self.release)
        legacy["schema_version"] = "nlp-refinement-runtime-release/v2"
        legacy["commands"] = ["nlp-refinement", "nlp-refinement-host", "nlp-refinement-doe-prune"]

        self.assertFalse(self.module._release_is_compatible(legacy, ("nlp-refinement-cli", "0.9.0")))

    def test_apply_requires_matching_plan_before_fetching_wheel(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release_bytes = json.dumps(self.release).encode()
            requests = []
            def download(url, limit):
                requests.append(url)
                return release_bytes
            args = dict(plugin_manifest=self.write_plugin_manifest(root),
                        release_manifest_url="https://publisher.example.invalid/release.json",
                        release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                        download=download, run_command=lambda _: self.fail("unexpected install"))
            plan = self.module.run(apply=False, **args)
            token = plan["plan_sha256"]
            self.assertRegex(token, r"^[a-f0-9]{64}$")
            self.assertEqual(self.module.run(apply=False, **args)["plan_sha256"], token)
            for change in ({"script_dir": root / "moved"},
                           {"release_manifest_url": "https://other.example.invalid/release.json"}):
                blocked = self.module.run(apply=True, confirmed_plan_sha256=token, **(args | change))
                self.assertEqual(blocked["code"], "INSTALL_PLAN_CHANGED")
            with patch.object(sys, "executable", str(root / "another-python")):
                blocked = self.module.run(apply=True, confirmed_plan_sha256=token, **args)
                self.assertEqual(blocked["code"], "INSTALL_PLAN_CHANGED")
            with patch.object(self.module.site, "getusersitepackages", return_value=str(root / "another-site")):
                blocked = self.module.run(apply=True, confirmed_plan_sha256=token, **args)
                self.assertEqual(blocked["code"], "INSTALL_PLAN_CHANGED")
            self.release["wheel"]["sha256"] = "b" * 64
            release_bytes = json.dumps(self.release).encode()
            blocked = self.module.run(apply=True, confirmed_plan_sha256=token,
                                      **(args | {"release_manifest_sha256": hashlib.sha256(release_bytes).hexdigest()}))
            self.assertEqual(blocked["code"], "INSTALL_PLAN_CHANGED")
            self.assertTrue(all(url.endswith("release.json") for url in requests))
            requests.clear()
            for value in (None, "invalid"):
                blocked = self.module.run(apply=True, confirmed_plan_sha256=value, **args)
                self.assertEqual(blocked["code"], "INSTALL_PLAN_CONFIRMATION_REQUIRED")
            self.assertEqual(requests, [])

    def test_pip_ignores_external_install_destinations(self) -> None:
        with patch.dict(self.module.os.environ, {"PIP_TARGET": "/other", "PIP_PREFIX": "/elsewhere",
                                                 "PIP_CONFIG_FILE": "/other.conf"}), patch.object(
            self.module.subprocess, "run"
        ) as launch:
            self.module._run_command(["python", "-m", "pip"])
        env = launch.call_args.kwargs["env"]
        self.assertNotIn("PIP_TARGET", env)
        self.assertNotIn("PIP_PREFIX", env)
        self.assertEqual(env["PIP_CONFIG_FILE"], self.module.os.devnull)
        self.assertEqual(env["PYTHONUSERBASE"], str(Path(self.module.site.getuserbase()).resolve()))

    def apply_confirmed_plan(self, **kwargs):
        plan = self.module.run(apply=False, **kwargs)
        self.assertEqual(plan["status"], "PLAN_READY")
        return self.module.run(apply=True, confirmed_plan_sha256=plan["plan_sha256"], **kwargs)

    def test_apply_refuses_a_release_manifest_with_the_wrong_pinned_hash(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            commands: list[list[str]] = []

            result = self.module.run(
                release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                release_manifest_sha256="0" * 64,
                plugin_manifest=manifest,
                apply=True,
                confirmed_plan_sha256="a" * 64,
                download=lambda url, limit: json.dumps(self.release).encode("utf-8"),
                run_command=lambda command: commands.append(command),
                script_dir=script_dir,
            )

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["code"], "RELEASE_MANIFEST_HASH_MISMATCH")
        self.assertEqual(commands, [])

    def test_staging_errors_stop_before_pip_and_preserve_verified_stages(self):
        release = json.dumps(self.release).encode()
        with tempfile.TemporaryDirectory() as directory:
            args = dict(plugin_manifest=self.write_plugin_manifest(Path(directory)),
                        release_manifest_url="https://example.invalid/release.json",
                        release_manifest_sha256=hashlib.sha256(release).hexdigest(),
                        download=lambda url, limit: release if url.endswith(".json") else self.wheel_bytes,
                        run_command=lambda command: self.fail(f"unexpected installer: {command}"))
            for target, attribute in ((self.module.tempfile, "TemporaryDirectory"), (Path, "write_bytes")):
                with self.subTest(attribute=attribute), patch.object(
                    target, attribute, side_effect=OSError(errno.ENOSPC, "No space left")
                ):
                    result = self.apply_confirmed_plan(**args)
                    self.assertEqual((result["status"], result["code"]), ("BLOCKED", "WHEEL_STAGING_FAILED"))
                    self.assertEqual(result["completed_stages"], ["release-manifest-verified", "wheel-verified"])
                    self.assertIn("pip", result["next_action"])

    def test_apply_installs_only_a_verified_matching_release_then_checks_commands(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")
            commands: list[list[str]] = []

            def download(url: str, limit: int) -> bytes:
                return release_bytes if url.endswith(".json") else self.wheel_bytes

            with patch.object(self.module.shutil, "which", side_effect=lambda name: str(script_dir / name)):
                result = self.apply_confirmed_plan(
                    release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                    release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                    plugin_manifest=manifest,
                    download=download,
                    run_command=lambda command: commands.append(command),
                    read_runtime_identity=self.compatible_identity,
                    script_dir=script_dir,
                )

        self.assertEqual(result["status"], "INSTALLED")
        self.assertEqual(len(commands), 1)
        self.assertEqual(
            commands[0][:8],
            [sys.executable, "-m", "pip", "install", "--user", "--no-deps", "--no-index", "--disable-pip-version-check"],
        )
        self.assertEqual(result["commands"], self.release["commands"])

    def test_apply_preserves_the_valid_published_wheel_filename_for_pip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")
            commands: list[list[str]] = []

            with patch.object(self.module.shutil, "which", side_effect=lambda name: str(script_dir / name)):
                result = self.apply_confirmed_plan(
                    release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                    release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                    plugin_manifest=manifest,
                    download=lambda url, limit: release_bytes if url.endswith(".json") else self.wheel_bytes,
                    run_command=lambda command: commands.append(command),
                    read_runtime_identity=self.compatible_identity,
                    script_dir=script_dir,
                )

        self.assertEqual(result["status"], "INSTALLED")
        self.assertEqual(Path(commands[0][-1]).name, "nlp_refinement_cli-0.9.0-py3-none-any.whl")

    def test_apply_rejects_an_installed_cli_without_the_required_interface(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")

            with patch.object(self.module.shutil, "which", side_effect=lambda name: str(script_dir / name)):
                result = self.apply_confirmed_plan(
                    release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                    release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                    plugin_manifest=manifest,
                    download=lambda url, limit: release_bytes if url.endswith(".json") else self.wheel_bytes,
                    run_command=lambda command: None,
                    read_runtime_identity=lambda executable: {"schema_version": "nlp-refinement-runtime-identity/v1"},
                    script_dir=script_dir,
                )

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["code"], "CLI_INTERFACE_MISMATCH")

    def test_apply_stops_after_wheel_hash_mismatch_before_pip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")
            commands: list[list[str]] = []

            def download(url: str, limit: int) -> bytes:
                return release_bytes if url.endswith(".json") else (b"x" * len(self.wheel_bytes))

            result = self.apply_confirmed_plan(
                release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                plugin_manifest=manifest,
                download=download,
                run_command=lambda command: commands.append(command),
                script_dir=script_dir,
            )

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["code"], "WHEEL_HASH_MISMATCH")
        self.assertEqual(commands, [])

    def test_apply_checks_wheel_metadata_before_pip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            wrong_wheel = self.make_wheel("9.9.9")
            self.release["wheel"] = {
                "url": "https://downloads.example.invalid/nlp_refinement_cli-0.9.0-py3-none-any.whl",
                "sha256": hashlib.sha256(wrong_wheel).hexdigest(),
                "size_bytes": len(wrong_wheel),
            }
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")
            commands: list[list[str]] = []

            result = self.apply_confirmed_plan(
                release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                plugin_manifest=manifest,
                download=lambda url, limit: release_bytes if url.endswith(".json") else wrong_wheel,
                run_command=lambda command: commands.append(command),
                script_dir=script_dir,
            )

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["code"], "WHEEL_METADATA_INCOMPATIBLE")
        self.assertEqual(commands, [])

    def test_apply_rejects_an_invalid_published_wheel_filename_before_pip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            self.release["wheel"]["url"] = "https://downloads.example.invalid/runtime.whl"
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")
            commands: list[list[str]] = []

            result = self.apply_confirmed_plan(
                release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                plugin_manifest=manifest,
                download=lambda url, limit: release_bytes if url.endswith(".json") else self.wheel_bytes,
                run_command=lambda command: commands.append(command),
                script_dir=script_dir,
            )

        self.assertEqual(result["code"], "WHEEL_FILENAME_INCOMPATIBLE")
        self.assertEqual(commands, [])

    def test_rejects_non_https_release_urls_before_downloading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.write_plugin_manifest(Path(directory))
            script_dir = self.write_script_dir(Path(directory))
            called = False

            def download(_: str, limit: int) -> bytes:
                nonlocal called
                called = True
                return b""

            result = self.module.run(
                release_manifest_url="file:///tmp/release.json",
                release_manifest_sha256="0" * 64,
                plugin_manifest=manifest,
                apply=False,
                download=download,
                run_command=lambda command: None,
                script_dir=script_dir,
            )

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["code"], "RELEASE_URL_NOT_HTTPS")
        self.assertFalse(called)

    def test_installed_pair_uses_sibling_even_if_path_selects_another_protocol_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            scripts = self.write_script_dir(root)
            other = root / "other-cli"
            other.touch()
            release_bytes = json.dumps(self.release).encode()
            with patch.object(self.module.shutil, "which", side_effect=lambda name: str(
                scripts / name if name == "nlp-refinement-controller" else other
            )), patch.object(self, "compatible_identity", wraps=self.compatible_identity) as identity:
                result = self.apply_confirmed_plan(
                    release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                    release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                    plugin_manifest=manifest, script_dir=scripts,
                    download=lambda url, limit: release_bytes if url.endswith(".json") else self.wheel_bytes,
                    run_command=lambda command: None, read_runtime_identity=identity,
                )
            self.assertEqual(result["status"], "INSTALLED")
            self.assertCountEqual([c.args[0] for c in identity.call_args_list],
                                  [scripts.resolve() / name for name in self.release["commands"]])

    def test_apply_registers_the_confirmed_pair_even_if_path_selects_a_stale_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = self.write_plugin_manifest(root)
            script_dir = self.write_script_dir(root)
            stale_dir = root / "stale"
            stale_dir.mkdir()
            for command in self.release["commands"]:
                (stale_dir / command).write_text("old", encoding="utf-8")
            release_bytes = json.dumps(self.release, sort_keys=True).encode("utf-8")

            with patch.object(self.module.shutil, "which", side_effect=lambda name: str(stale_dir / name)):
                result = self.apply_confirmed_plan(
                    release_manifest_url="https://publisher.example.invalid/releases/0.9.0.json",
                    release_manifest_sha256=hashlib.sha256(release_bytes).hexdigest(),
                    plugin_manifest=manifest,
                    download=lambda url, limit: release_bytes if url.endswith(".json") else self.wheel_bytes,
                    run_command=lambda command: None,
                    script_dir=script_dir, read_runtime_identity=self.compatible_identity,
                )

            self.assertEqual(result["status"], "INSTALLED")
            self.assertEqual(self.module.selected_controller("0.9.0"), script_dir.resolve() / "nlp-refinement-controller")


if __name__ == "__main__":
    unittest.main()
