"""Plugin entry-point checks use disposable executable programs and an actual inherited PATH."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from nlp_refinement.version import CLI_VERSION


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/nlp_refinement_runtime_diagnose.py"
CONTROLLER = "nlp-refinement-controller"
CLI = "nlp-refinement"


class RuntimeDiagnosisTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.bin = self.root / "path"
        self.runtime = self.root / "installed programs"
        self.bin.mkdir()
        self.runtime.mkdir()
        self.calls = self.root / "queries"

    def tool(self, name=CONTROLLER, **overrides):
        exe = self.runtime / name
        identity = "nlp_refinement.controller_cli" if name == CONTROLLER else "nlp_refinement.refine"
        exe.write_text(
            f"#!{sys.executable}\nimport json, sys, io\nfrom contextlib import redirect_stdout\n"
            f"sys.path.insert(0, {str(ROOT)!r})\nfrom {identity} import main\n"
            f"with open({str(self.calls)!r}, 'a') as log: print(sys.argv[0], sys.argv[1:], file=log)\n"
            "assert sys.argv[1:] == ['runtime-identity']\n"
            "out = io.StringIO()\nwith redirect_stdout(out): code = main(sys.argv[1:])\n"
            "assert code == 0\nresult = json.loads(out.getvalue())\n"
            f"result.update({overrides!r})\nprint(json.dumps(result))\n"
        )
        exe.chmod(0o700)
        return exe

    def diagnose(self, *args, success=False, script=SCRIPT):
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config"), PATH=str(self.bin), NLP_REFINEMENT_CONTROLLER_STATE_ROOT=str(self.root / "state"))
        run = subprocess.run([sys.executable, "-IB", script, *args], cwd=self.root, env=env,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(run.stderr, "")
        self.assertEqual(run.returncode, 0 if success else 2)
        self.assertFalse((self.root / "state").exists())
        return json.loads(run.stdout)

    def test_path_missing_and_compatible_candidate_do_not_select_an_installation(self):
        self.assertEqual(self.diagnose()["code"], "CONTROLLER_NOT_FOUND")
        exe = self.tool()
        candidate = self.diagnose("--candidate", exe, success=True)
        self.assertIsNone(candidate["path_controller"])
        self.assertEqual((candidate["executable"], candidate["next_action"]), (str(exe), "recheck-in-new-session"))
        self.assertEqual(self.diagnose("--scripts-dir", self.runtime, success=True), candidate)
        self.assertEqual(self.diagnose()["code"], "CONTROLLER_NOT_FOUND")
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)

    def test_candidate_lookup_identifies_a_different_path_file_without_checking_it(self):
        candidate = self.tool()
        other = self.bin / CONTROLLER
        shutil.copy2(candidate, other)
        result = self.diagnose("--candidate", candidate, success=True)
        self.assertEqual(result["path_controller"], str(other))
        self.assertEqual(result["status"], "COMPATIBLE")
        self.assertEqual(result["executable"], str(candidate))
        self.assertEqual(self.calls.read_text().splitlines(), [f"{candidate} ['runtime-identity']"])

    def real_commands(self):
        # Real console entry points; only the enclosing user-directory layout is disposable.
        scripts = {"nlp-refinement": "refine", CONTROLLER: "controller_cli"}
        for name, module in scripts.items():
            exe = self.runtime / name
            exe.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                           f"from nlp_refinement.{module} import main\nraise SystemExit(main())\n")
            exe.chmod(0o700)
        return self.runtime / CONTROLLER

    def test_plugin_selection_survives_fresh_process_and_path_conflict(self):
        controller = self.real_commands()
        config = self.root / "config"
        env = dict(os.environ, PATH=str(self.bin), XDG_CONFIG_HOME=str(config))
        self.diagnose("--scripts-dir", self.runtime, success=True)
        self.assertFalse(config.exists())
        command = [sys.executable, "-IB", ROOT / "scripts/nlp_refinement_runtime_setup.py", "--plugin-root", ROOT,
                   "--select-controller", controller]
        chosen = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(chosen.stdout)["plugin_default_registered"])
        self.assertEqual(self.diagnose("--path-only")["code"], "CONTROLLER_NOT_FOUND")
        visible = self.diagnose(success=True)
        self.assertEqual((visible["source"], visible["path_controller"], visible["executable"]),
                         ("registered", None, str(controller)))
        shadow = self.bin / CONTROLLER
        shadow.write_text("#!/bin/sh\nexit 7\n")
        shadow.chmod(0o700)
        self.assertEqual(self.diagnose(success=True)["executable"], str(controller))
        self.assertEqual(self.diagnose("--controller", shadow)["next_action"], "repair-specified-installation")
        self.assertEqual(self.diagnose(success=True)["executable"], str(controller))
        controller.write_text(controller.read_text() + "# replaced")
        invalid = self.diagnose()
        self.assertEqual((invalid["code"], invalid["next_action"]), ("INVALID_RUNTIME_SELECTION", "repair-selected-installation"))
        self.assertIn(str(controller), invalid["reason"])

    def finalize(self, controller, success=True, plugin=ROOT):
        run = subprocess.run(
            [sys.executable, "-IB", ROOT / "scripts/prepare_runtime_release.py", "--root", ROOT,
             "--finalize-install", controller, "--plugin-root", plugin],
            cwd=self.root, env=dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config"), PATH=str(self.bin)),
            capture_output=True, text=True)
        self.assertEqual(run.returncode, 0 if success else 2, run.stderr or run.stdout)
        return json.loads(run.stdout)

    def test_release_refreshes_stale_registration_and_checks_default_entry(self):
        controller = self.real_commands()
        record = self.root / "config/nlp-refinement-cli/runtime.json"
        self.assertEqual(self.finalize(controller)["status"], "INSTALL_VERIFIED")
        old = dict(json.loads(record.read_text()), version="0.19.2")
        record.write_text(json.dumps(old))
        self.assertEqual(self.diagnose()["code"], "INVALID_RUNTIME_SELECTION")
        self.assertEqual(self.diagnose("--candidate", controller, success=True)["status"], "COMPATIBLE")
        self.assertEqual(self.finalize(controller)["source"], "registered")
        self.assertEqual(json.loads(record.read_text()), dict(old, version=CLI_VERSION))
        self.assertEqual(self.diagnose("--maintenance", success=True)["executable"], str(controller))

    def test_release_leaves_other_installation_selected(self):
        controller = self.real_commands()
        self.finalize(controller)
        shutil.copytree(self.runtime, self.bin, dirs_exist_ok=True)
        result = self.finalize(self.bin / CONTROLLER, success=False)
        self.assertEqual(result["code"], "DIFFERENT_RUNTIME_SELECTED")
        self.assertEqual(self.diagnose(success=True)["executable"], str(controller))

    def test_release_requires_compatible_sibling_before_registration(self):
        controller = self.real_commands()
        (self.runtime / CLI).unlink()
        result = self.finalize(controller, success=False)
        self.assertEqual(result["code"], "INVALID_SELECTED_RUNTIME")
        self.assertFalse((self.root / "config/nlp-refinement-cli/runtime.json").exists())

    def test_release_rejects_path_only_success_after_registration(self):
        controller = self.real_commands()
        plugin = self.root / "plugin"
        for name in ("plugin.json", ".codex-plugin/plugin.json", "runtime-bootstrap-config.json",
                     "nlp_refinement/version.py", "nlp_refinement/__init__.py",
                     "scripts/nlp_refinement_runtime_bootstrap.py", "scripts/nlp_refinement_runtime_setup.py"):
            (plugin / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, plugin / name)
        # Simulate a separate process that only sees the PATH executable.
        (plugin / SCRIPT.relative_to(ROOT)).write_text(
            'import json,sys\nassert sys.argv[1:] == ["--maintenance"]\n'
            'print(json.dumps({"status":"COMPATIBLE","source":"path"}))\n')
        result = self.finalize(controller, success=False, plugin=plugin)
        self.assertEqual(result["code"], "DEFAULT_RUNTIME_CHECK_FAILED")
        self.assertEqual(result["stage"], "default-diagnosis")

    def test_candidate_rejects_wrong_version_interface_and_identity_before_reopening(self):
        for field, value in (("distribution_version", "0.17.1"), ("interface_version", "wrong"),
                             ("executable", str(self.root)), ("commands", []), ("no_target_write_attestation", 1)):
            with self.subTest(field=field):
                exe = self.tool(**{field: value})
                result = self.diagnose("--candidate", exe)
                self.assertEqual(result["code"], "IDENTITY_MISMATCH")
                self.assertEqual((result["field"], result["observed"]), (field, value))
                self.assertIn("expected", result)
                self.assertEqual(result["next_action"], "repair-candidate")
                if field == "distribution_version":
                    self.assertEqual(result["expected"], CLI_VERSION)

    def test_verified_path_and_maintenance_use_the_real_controller_directory(self):
        controller = self.tool()
        alias = self.bin / CONTROLLER
        alias.symlink_to(controller)
        (self.bin / CLI).write_text("unrelated")
        result = self.diagnose(success=True)
        self.assertEqual((result["path_controller"], result["executable"]), (str(alias), str(controller)))
        failed = self.diagnose("--maintenance")
        self.assertEqual((failed["code"], failed["checked_path"]), ("MAINTENANCE_NOT_FOUND", str(self.runtime / CLI)))
        sibling = self.tool(CLI)
        result = self.diagnose("--maintenance", success=True)
        self.assertEqual((result["executable"], result["maintenance_executable"]), (str(controller), str(sibling)))
        self.assertNotIn(str(self.bin / CLI), self.calls.read_text())

    def test_explicit_paths_do_not_fall_back_to_compatible_path_controller(self):
        (self.bin / CONTROLLER).symlink_to(self.tool())
        for flag in ("--candidate", "--controller"):
            with self.subTest(flag=flag):
                self.assertEqual(self.diagnose(flag, self.root / "missing")["code"], "CONTROLLER_NOT_FOUND")
                self.assertEqual(self.diagnose(flag, "relative")["code"], "ABSOLUTE_PATH_REQUIRED")
        self.assertFalse(self.calls.exists())

    def test_candidate_probe_distinguishes_permission_malformed_reply_and_timeout(self):
        exe = self.runtime / CONTROLLER
        exe.write_text(f"#!{sys.executable}\nprint('not JSON')\n")
        self.assertEqual(self.diagnose("--candidate", exe)["code"], "NOT_EXECUTABLE")
        exe.chmod(0o700)
        self.assertEqual(self.diagnose("--candidate", exe)["code"], "IDENTITY_UNAVAILABLE")
        exe.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
        result = self.diagnose("--candidate", exe)
        self.assertEqual((result["code"], result["next_action"]), ("IDENTITY_TIMEOUT", "repair-candidate"))

    def test_copied_plugin_uses_its_own_manifest_and_stops_if_it_is_invalid(self):
        plugin = self.root / "plugin"
        scripts = plugin / "scripts"
        scripts.mkdir(parents=True)
        (plugin / ".codex-plugin").mkdir()
        manifest = plugin / ".codex-plugin/plugin.json"
        manifest.write_bytes(b"\xff")
        for source in (SCRIPT, ROOT / "scripts/nlp_refinement_runtime_bootstrap.py"):
            shutil.copyfile(source, scripts / source.name)
        controller = self.tool()
        result = self.diagnose("--controller", controller, script=scripts / SCRIPT.name)
        self.assertEqual((result["code"], result["checked_path"]), ("PLUGIN_MANIFEST_INVALID", str(manifest)))
        self.assertFalse(self.calls.exists())
        shutil.copyfile(ROOT / ".codex-plugin/plugin.json", manifest)
        result = self.diagnose("--controller", controller, script=scripts / SCRIPT.name, success=True)
        self.assertEqual((result["source"], result["executable"]), ("explicit", str(controller)))
