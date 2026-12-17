#!/usr/bin/env python3
"""Explicit, hash-pinned bootstrap for the separately distributed local CLI.

This script is intentionally independent from the Python package it installs.
It performs no installation until the caller supplies the confirmed plan digest on apply.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import site
import stat
import subprocess
import sys
import sysconfig
import tempfile
from typing import Any, Callable, Mapping
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile


RELEASE_SCHEMA = "nlp-refinement-runtime-release/v4"
PACKAGE_NAME = "nlp-refinement-cli"
REQUIRED_COMMANDS = (
    "nlp-refinement",
    "nlp-refinement-controller",
)
MAX_RELEASE_MANIFEST_BYTES = 64 * 1024
TUI_NATIVE_INTERFACE = "nlp-refinement-batch-protocol/v1"
TUI_NATIVE_SUBCOMMANDS = (
    "runtime-identity",
    "runtime-resolve",
    "scan",
    "policy-observe",
    "capability-review",
    "batch-create",
    "batch-status",
    "batch-events",
    "status",
    "resume",
    "retention-preview",
    "retention-sweep",
)
CONTROLLER_INTERFACE = "nlp-refinement-batch-codex-exec/v1"
CONTROLLER_SUBCOMMANDS = ("runtime-identity", "start", "resume", "status", "reports")


def _blocked(code: str, *, completed: list[str] | None = None) -> dict[str, object]:
    return {
        "status": "BLOCKED",
        "code": code,
        "completed_stages": completed or [],
        "next_action": "Correct the reported release or environment boundary, then start a fresh bootstrap plan.",
    }


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _is_https(url: object) -> bool:
    if not isinstance(url, str) or any(char.isspace() for char in url):
        return False
    try:
        parsed = urlparse(url)
        # Accessing port validates its syntax and range in urllib.
        _ = parsed.port
        return parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


def _download(url: str, max_bytes: int) -> bytes:
    class _HttpsOnlyRedirect(HTTPRedirectHandler):
        def redirect_request(self, request: Request, fp: object, code: int, message: str, headers: object, newurl: str) -> Request | None:
            if not _is_https(newurl):
                raise OSError("redirect left HTTPS")
            return super().redirect_request(request, fp, code, message, headers, newurl)

    received = bytearray()
    with build_opener(_HttpsOnlyRedirect()).open(url, timeout=30) as response:
        while chunk := response.read(min(64 * 1024, max_bytes + 1 - len(received))):
            received.extend(chunk)
            if len(received) > max_bytes:
                raise ValueError("download exceeded declared limit")
    return bytes(received)


def read_json_object(path: Path) -> dict:
    """Read a Plugin-owned input and give a file-specific error without echoing its contents."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ValueError(f"Cannot read {path}: {error.strerror}.") from error
    except UnicodeDecodeError as error:
        raise ValueError(f"{path} contains invalid UTF-8.") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} contains invalid JSON at line {error.lineno}, column {error.colno}.") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a JSON object.")
    return payload


def _read_plugin(plugin_manifest: Path) -> tuple[str, str] | None:
    try:
        payload = read_json_object(plugin_manifest)
    except ValueError:
        return None
    name, version = payload.get("name"), payload.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        return None
    return name, version


def _parse_release(raw: bytes) -> dict[str, object] | None:
    try:
        release = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(release, dict):
        return None
    return release


def _wheel_metadata_matches(raw: bytes, *, expected_version: str) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            metadata_names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
            if len(metadata_names) != 1:
                return False
            metadata = archive.read(metadata_names[0]).decode("utf-8")
    except (OSError, UnicodeDecodeError, zipfile.BadZipFile):
        return False
    fields: dict[str, str] = {}
    for line in metadata.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields[key] = value.strip()
    return fields.get("Name") == PACKAGE_NAME and fields.get("Version") == expected_version


def _wheel_filename(url: str, *, expected_version: str) -> str | None:
    """Return the one published filename accepted for this pure-Python wheel."""
    name = Path(urlparse(url).path).name
    expected = f"{PACKAGE_NAME.replace('-', '_')}-{expected_version}-py3-none-any.whl"
    return name if name == expected else None


def _commands_for_release_schema(schema_version: object) -> tuple[str, ...] | None:
    if schema_version == RELEASE_SCHEMA:
        return REQUIRED_COMMANDS
    return None


def _release_is_compatible(release: dict[str, object], plugin: tuple[str, str]) -> bool:
    plugin_record = release.get("plugin")
    wheel = release.get("wheel")
    commands = release.get("commands")
    capability = release.get("tui_native_capability")
    controller_capability = release.get("foreground_controller_capability")
    if (
        not isinstance(plugin_record, dict)
        or not isinstance(wheel, dict)
        or not isinstance(commands, list)
        or not isinstance(capability, dict)
        or not isinstance(controller_capability, dict)
    ):
        return False
    expected_commands = _commands_for_release_schema(release.get("schema_version"))
    return (
        expected_commands is not None
        and release.get("package_name") == PACKAGE_NAME
        and isinstance(release.get("version"), str)
        and release.get("requires_python") == ">=3.11"
        and plugin_record.get("name") == plugin[0]
        and plugin_record.get("version") == plugin[1]
        and release.get("version") == plugin[1]
        and _is_https(wheel.get("url"))
        and _is_sha256(wheel.get("sha256"))
        and isinstance(wheel.get("size_bytes"), int)
        and 0 < wheel["size_bytes"] <= 64 * 1024 * 1024
        and tuple(commands) == expected_commands
        and set(capability) == {"interface_version", "required_subcommands"}
        and capability.get("interface_version") == TUI_NATIVE_INTERFACE
        and isinstance(capability.get("required_subcommands"), list)
        and tuple(capability["required_subcommands"]) == TUI_NATIVE_SUBCOMMANDS
        and set(controller_capability) == {"interface_version", "required_subcommands"}
        and controller_capability.get("interface_version") == CONTROLLER_INTERFACE
        and isinstance(controller_capability.get("required_subcommands"), list)
        and tuple(controller_capability["required_subcommands"]) == CONTROLLER_SUBCOMMANDS
    )


def _run_command(command: list[str]) -> None:
    # Keep pip's destination on the user scheme displayed in the confirmed plan.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PIP_")}
    env.update(PIP_CONFIG_FILE=os.devnull, PYTHONUSERBASE=str(Path(site.getuserbase()).resolve()))
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)


def _read_runtime_identity(executable: Path, *, timeout: float | None = None) -> Mapping[str, Any]:
    completed = subprocess.run(
        [str(executable), "runtime-identity"],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    decoded = json.loads(completed.stdout)
    if not isinstance(decoded, dict):
        raise ValueError("runtime identity must be an object")
    return decoded


def identity_mismatch(identity: Mapping[str, Any], *, executable: Path, version: str,
                      controller: bool) -> dict[str, object] | None:
    """Return the first failed identity requirement shared by setup, diagnosis and post-install."""
    expected = {
        "schema_version": ("nlp-refinement-controller-runtime-identity/v1" if controller
                           else "nlp-refinement-runtime-identity/v1"),
        "distribution_name": PACKAGE_NAME,
        "distribution_version": version,
        "interface_version": CONTROLLER_INTERFACE if controller else TUI_NATIVE_INTERFACE,
        "commands": list(CONTROLLER_SUBCOMMANDS if controller else TUI_NATIVE_SUBCOMMANDS),
        "no_target_write_attestation": True,
    }
    if not controller:
        expected["no_model_call_attestation"] = True
    for field, required in expected.items():
        observed = identity.get(field)
        if type(observed) is not type(required) or observed != required:
            return {"field": field, "expected": required, "observed": observed}

    reported = identity.get("executable")
    if isinstance(reported, str) and Path(reported).is_absolute():
        try:
            if Path(reported).resolve(strict=True) == executable.resolve(strict=True):
                return None
        except (OSError, RuntimeError, ValueError):
            pass
    return {"field": "executable", "expected": str(executable), "observed": reported}


def resolved_runtime_paths(selected: str | Path) -> dict[str, Path]:
    controller = Path(selected).resolve(strict=True)
    return {"nlp-refinement-controller": controller, "nlp-refinement": controller.parent / "nlp-refinement"}


def selection_file() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not base.is_absolute():
        base = Path.home() / ".config"
    return base / PACKAGE_NAME / "runtime.json"


def read_selection_record() -> dict | None:
    """Read owner-only metadata. Never use this alone to authorize execution."""
    path = selection_file()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError(f"Expected an owner-only selection file: {path}")
            raw = stream.read(32_769)
            if len(raw) > 32_768:
                raise ValueError(f"Invalid runtime selection in {path}")
    except FileNotFoundError:
        return None
    record = json.loads(raw)
    if not isinstance(record, dict) or record.get("schema") != 1:
        raise ValueError(f"Invalid runtime selection in {path}")
    selected = record.get("controller")
    if not isinstance(selected, str) or not Path(selected).is_absolute() or "\x00" in selected:
        raise ValueError(f"Invalid controller path in {path}")
    return record


def selected_controller(version: str) -> Path | None:
    record = read_selection_record()
    if record is None:
        return None
    selected = record["controller"]
    if record.get("version") != version:
        raise ValueError(f"Selected runtime {selected} was registered for {record.get('version')}, expected {version}")
    controller = Path(selected)
    if controller.resolve() != controller or command_hash(controller) != record.get("controller_sha256"):
        raise ValueError(f"Selected controller has changed: {controller}")
    return controller


def command_hash(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Expected a regular controller executable: {path}")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def remember_controller(controller: Path, version: str) -> None:
    path = selection_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = path.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o022:
        raise PermissionError(f"Unsafe selection directory: {path.parent}")
    checksum = command_hash(controller)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump({"schema": 1, "controller": str(controller), "version": version,
                       "controller_sha256": checksum}, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def runtime_paths() -> dict[str, Path]:
    """Select the controller on inherited PATH and its maintenance CLI by absolute path."""
    selected = shutil.which("nlp-refinement-controller")
    if selected is None:
        return {}
    try:
        return resolved_runtime_paths(selected)
    except (OSError, RuntimeError, ValueError):
        return {}


def _user_scripts_dir() -> Path:
    return Path(sysconfig.get_path("scripts", scheme=sysconfig.get_preferred_scheme("user")))


def run(
    *,
    release_manifest_url: str,
    release_manifest_sha256: str,
    plugin_manifest: Path,
    apply: bool,
    confirmed_plan_sha256: str | None = None,
    download: Callable[[str, int], bytes] = _download,
    run_command: Callable[[list[str]], None] = _run_command,
    read_runtime_identity: Callable[[Path], Mapping[str, Any]] = _read_runtime_identity,
    script_dir: Path | None = None,
) -> dict[str, object]:
    """Prepare or apply an installation without accepting unpinned sources."""
    if apply and not _is_sha256(confirmed_plan_sha256):
        return _blocked("INSTALL_PLAN_CONFIRMATION_REQUIRED")
    if sys.version_info < (3, 11):
        return _blocked("PYTHON_TOO_OLD")
    if not _is_https(release_manifest_url):
        return _blocked("RELEASE_URL_NOT_HTTPS")
    if not _is_sha256(release_manifest_sha256):
        return _blocked("RELEASE_MANIFEST_HASH_INVALID")

    plugin = _read_plugin(plugin_manifest)
    if plugin is None:
        return _blocked("PLUGIN_MANIFEST_INVALID")

    try:
        release_bytes = download(release_manifest_url, MAX_RELEASE_MANIFEST_BYTES)
    except Exception:
        return _blocked("RELEASE_MANIFEST_DOWNLOAD_FAILED")
    if len(release_bytes) > MAX_RELEASE_MANIFEST_BYTES:
        return _blocked("RELEASE_MANIFEST_TOO_LARGE")
    if hashlib.sha256(release_bytes).hexdigest() != release_manifest_sha256:
        return _blocked("RELEASE_MANIFEST_HASH_MISMATCH")

    release = _parse_release(release_bytes)
    if release is None or not _release_is_compatible(release, plugin):
        return _blocked("RELEASE_MANIFEST_INCOMPATIBLE")

    version = release["version"]
    wheel = release["wheel"]
    assert isinstance(version, str) and isinstance(wheel, dict)
    release_commands = _commands_for_release_schema(release.get("schema_version"))
    assert release_commands is not None
    wheel_url = wheel["url"]
    wheel_sha256 = wheel["sha256"]
    wheel_size = wheel["size_bytes"]
    assert isinstance(wheel_url, str) and isinstance(wheel_sha256, str) and isinstance(wheel_size, int)
    expected_dir = (script_dir or _user_scripts_dir()).resolve()
    executable = os.path.abspath(sys.executable)
    plan = {
        "schema_version": "nlp-refinement-install-plan/v1",
        "plugin_manifest": str(plugin_manifest.resolve()),
        "release_manifest_url": release_manifest_url,
        "release_manifest_sha256": release_manifest_sha256,
        "wheel_url": wheel_url,
        "wheel_size": wheel_size,
        "requires_python": release["requires_python"],
        "python_executable": executable,
        "python_realpath": os.path.realpath(executable),
        "python_version": sys.version.split()[0],
        "python_prefix": str(Path(sys.prefix).resolve()),
        "user_base": str(Path(site.getuserbase()).resolve()),
        "user_site": str(Path(site.getusersitepackages()).resolve()),
        "scripts_dir": str(expected_dir),
        "plugin_default_controller": str(expected_dir / "nlp-refinement-controller"),
        "cli_version": version,
        "plugin_version": plugin[1],
        "package_name": PACKAGE_NAME,
        "commands": list(release_commands),
        "wheel_sha256": wheel_sha256,
    }
    encoded = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("utf-8")
    plan_sha256 = hashlib.sha256(encoded).hexdigest()
    if not apply:
        return {**plan, "status": "PLAN_READY", "requires_confirmation": True, "plan_sha256": plan_sha256,
                "next_action": "After confirmation, rerun with --apply --confirmed-plan-sha256 <plan_sha256>."}
    if confirmed_plan_sha256 != plan_sha256:
        return _blocked("INSTALL_PLAN_CHANGED", completed=["release-manifest-verified"])

    try:
        wheel_bytes = download(wheel_url, wheel_size)
    except Exception:
        return _blocked("WHEEL_DOWNLOAD_FAILED", completed=["release-manifest-verified"])
    if len(wheel_bytes) != wheel_size:
        return _blocked("WHEEL_SIZE_MISMATCH", completed=["release-manifest-verified"])
    if hashlib.sha256(wheel_bytes).hexdigest() != wheel_sha256:
        return _blocked("WHEEL_HASH_MISMATCH", completed=["release-manifest-verified"])
    if not _wheel_metadata_matches(wheel_bytes, expected_version=version):
        return _blocked("WHEEL_METADATA_INCOMPATIBLE", completed=["release-manifest-verified", "wheel-verified"])
    wheel_filename = _wheel_filename(wheel_url, expected_version=version)
    if wheel_filename is None:
        return _blocked("WHEEL_FILENAME_INCOMPATIBLE", completed=["release-manifest-verified", "wheel-verified"])

    with ExitStack() as staging:
        try:
            directory = staging.enter_context(tempfile.TemporaryDirectory(prefix="nlp-refinement-bootstrap-"))
            wheel_path = Path(directory) / wheel_filename
            wheel_path.write_bytes(wheel_bytes)
        except OSError:
            return {
                **_blocked("WHEEL_STAGING_FAILED", completed=["release-manifest-verified", "wheel-verified"]),
                "next_action": "pip has not started. Check free space and write access in the temporary directory, then preview again.",
            }
        try:
            run_command([
                executable,
                "-m",
                "pip",
                "install",
                "--user",
                "--no-deps",
                "--no-index",
                "--disable-pip-version-check",
                str(wheel_path),
            ])
        except Exception:
            return _blocked("PIP_INSTALL_FAILED", completed=["release-manifest-verified", "wheel-verified"])

    missing_scripts = [command for command in release_commands if not (expected_dir / command).is_file()]
    if missing_scripts:
        return {
            **_blocked("CLI_SCRIPT_MISSING", completed=["release-manifest-verified", "wheel-verified", "pip-installed"]),
            "missing_commands": missing_scripts,
            "next_action": "pip completed, but the expected user-site commands are absent. Inspect the Python user-site installation before retrying.",
        }
    try:
        paths = resolved_runtime_paths(expected_dir / "nlp-refinement-controller")
        controller_path = paths["nlp-refinement-controller"]
        cli_path = paths["nlp-refinement"]
        if not cli_path.samefile(expected_dir / "nlp-refinement"):
            return _blocked("CLI_INSTALL_PAIR_MISMATCH", completed=["pip-installed"])
        identity = read_runtime_identity(cli_path)
        controller_identity = read_runtime_identity(controller_path)
    except Exception:
        return _blocked(
            "CLI_INTERFACE_MISMATCH",
            completed=["release-manifest-verified", "wheel-verified", "pip-installed", "installed-commands-present"],
        )
    if (identity_mismatch(identity, executable=cli_path, version=version, controller=False)
            or identity_mismatch(controller_identity, executable=controller_path, version=version, controller=True)):
        return _blocked(
            "CLI_INTERFACE_MISMATCH",
            completed=["release-manifest-verified", "wheel-verified", "pip-installed", "installed-commands-present"],
        )
    try:
        remember_controller(controller_path, version)
    except OSError as error:
        return {**_blocked("RUNTIME_SELECTION_NOT_SAVED", completed=["pip-installed", "runtime-interface-verified"]),
                "executable": str(controller_path), "selection_file": str(selection_file()),
                "next_action": f"Save the verified installation with --select-controller after correcting {error.strerror}."}
    return {
        "status": "INSTALLED",
        "executable": str(controller_path),
        "plan_sha256": plan_sha256,
        "cli_version": version,
        "plugin_version": plugin[1],
        "commands": list(release_commands),
        "interface_versions": [TUI_NATIVE_INTERFACE, CONTROLLER_INTERFACE],
        "completed_stages": ["release-manifest-verified", "wheel-verified", "pip-installed", "installed-commands-present", "runtime-interface-verified"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan or explicitly apply a pinned NLP-refinement CLI installation.")
    parser.add_argument("--release-manifest-url", required=True)
    parser.add_argument("--release-manifest-sha256", required=True)
    parser.add_argument("--plugin-manifest", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Install only after an explicit user confirmation.")
    parser.add_argument("--confirmed-plan-sha256", help="Digest of the plan explicitly confirmed by the user.")
    args = parser.parse_args(argv)
    result = run(
        release_manifest_url=args.release_manifest_url,
        release_manifest_sha256=args.release_manifest_sha256,
        plugin_manifest=args.plugin_manifest,
        apply=args.apply,
        confirmed_plan_sha256=args.confirmed_plan_sha256,
    )
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"PLAN_READY", "INSTALLED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
