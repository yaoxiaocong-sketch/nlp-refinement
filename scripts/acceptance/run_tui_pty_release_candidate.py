#!/usr/bin/env python3
"""Shared acceptance support plus a raw-PTY diagnostic runner.

Do not use the raw-PTY runner for Codex terminal-TUI release acceptance:
Codex TUI asks the terminal emulator for cursor and color information that a
raw PTY does not supply.  Use ``run_tui_tmux_release_candidate.py`` for a real
terminal-Codex session instead.  This module retains the path, transcript, and
wrapper primitives used by that tmux harness and has a small raw-PTY diagnostic
mode for its own deterministic tests.

The script is deliberately outside ``nlp_refinement``: it is acceptance
infrastructure, not a product runtime capability.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any


DEFAULT_PROMPT = "$nlp-review-propose"


class AcceptanceError(ValueError):
    """The isolated acceptance invocation is not safe or complete."""


class PtyTranscriptError(AcceptanceError):
    """A PTY failure retaining the terminal text needed to diagnose it."""

    def __init__(self, code: str, transcript: str) -> None:
        super().__init__(code)
        self.transcript = transcript


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_digest(root: Path) -> str:
    """Hash regular project files without following symlinks or .git metadata."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if ".git" in relative.parts or not path.is_file() or path.is_symlink():
            continue
        payload = path.read_bytes()
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(payload).digest())
    return digest.hexdigest()


def require_directory(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise AcceptanceError(f"{label} must be an existing directory")
    return resolved


def require_file(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve(strict=True)
    if not resolved.is_file() or resolved.is_symlink():
        raise AcceptanceError(f"{label} must be an existing non-symlink file")
    return resolved


def require_empty_state_root(path: Path) -> Path:
    candidate = path.expanduser()
    if not candidate.is_absolute():
        raise AcceptanceError("--state-root must be absolute")
    if candidate.exists():
        if not candidate.is_dir() or any(candidate.iterdir()):
            raise AcceptanceError("--state-root must be a nonexistent or empty directory")
    candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
    candidate.chmod(0o700)
    return candidate.resolve(strict=True)


def controller_identity(controller: Path, state_root: Path) -> dict[str, Any]:
    completed = subprocess.run(
        [str(controller), "--state-root", str(state_root), "runtime-identity"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise AcceptanceError("staged controller runtime-identity failed")
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise AcceptanceError("staged controller returned non-JSON identity") from error
    if not isinstance(result, dict) or result.get("executable") != str(controller):
        raise AcceptanceError("staged controller identity does not bind the requested executable")
    return result


def write_controller_wrapper(
    directory: Path, controller: Path, log: Path, *, controller_cwd: Path | None = None,
    capture_terminal_output: bool = False,
) -> Path:
    """Bind a staged executable and, optionally, its target-worktree cwd.

    ``directory`` is acceptance harness storage; it is never the controller
    target.  When a separate ``controller_cwd`` is supplied, retain both the
    caller's launcher cwd and the controller's target cwd in the receipt.

    ``capture_terminal_output`` is an explicit diagnostic-only mode.  It
    records terminal output byte counts and digests, then forwards the original
    bytes unchanged.  It never retains the controller's stdout or stderr.
    """
    wrapper = directory / "nlp-refinement-controller"
    resolved_controller = controller.resolve(strict=True)
    resolved_controller_cwd = (
        None if controller_cwd is None
        else require_directory(controller_cwd, "controller target cwd")
    )
    expected_hash = sha256_file(resolved_controller)
    payload = f'''#!{sys.executable}
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

log = Path({str(log)!r})
controller = Path({str(resolved_controller)!r})
expected_hash = {expected_hash!r}
controller_cwd = {None if resolved_controller_cwd is None else str(resolved_controller_cwd)!r}
capture_terminal_output = {capture_terminal_output!r}
actual_hash = hashlib.sha256(controller.read_bytes()).hexdigest()
launcher_cwd = os.getcwd()
if controller_cwd is not None:
    os.chdir(controller_cwd)
record = {{
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "launcher_cwd": launcher_cwd,
    "pid": os.getpid(),
    "controller": str(controller),
    "controller_sha256": actual_hash,
}}
if actual_hash != expected_hash:
    raise SystemExit("CONTROLLER_FILE_CHANGED")
if capture_terminal_output:
    completed = subprocess.run(
        [str(controller), *sys.argv[1:]],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    record.update({{
        "controller_exit_code": completed.returncode,
        "controller_stdout_utf8_bytes": len(completed.stdout),
        "controller_stdout_sha256": hashlib.sha256(completed.stdout).hexdigest(),
        "controller_stderr_utf8_bytes": len(completed.stderr),
        "controller_stderr_sha256": hashlib.sha256(completed.stderr).hexdigest(),
    }})
with log.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record, sort_keys=True) + "\\n")
if capture_terminal_output:
    sys.stdout.buffer.write(completed.stdout)
    sys.stdout.buffer.flush()
    raise SystemExit(completed.returncode)
os.execv(str(controller), [str(controller), *sys.argv[1:]])
'''
    wrapper.write_text(payload, encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


def run_pty(
    *, command: list[str], cwd: Path, environment: dict[str, str], prompt: str,
    ready_pattern: re.Pattern[str], expected_pattern: re.Pattern[str], timeout_seconds: float,
) -> str:
    master, slave = pty.openpty()
    process = subprocess.Popen(
        command,
        cwd=str(cwd),
        env=environment,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave)
    chunks: list[bytes] = []
    prompt_sent = False
    deadline = time.monotonic() + timeout_seconds
    try:
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master], [], [], 0.25)
            if readable:
                try:
                    chunk = os.read(master, 8192)
                except OSError:
                    chunk = b""
                if chunk:
                    chunks.append(chunk)
            transcript = b"".join(chunks).decode("utf-8", errors="replace")
            if not prompt_sent and ready_pattern.search(transcript):
                os.write(master, prompt.encode("utf-8") + b"\n")
                prompt_sent = True
            if prompt_sent and expected_pattern.search(transcript):
                return transcript
            if process.poll() is not None:
                break
        transcript = b"".join(chunks).decode("utf-8", errors="replace")
        if not prompt_sent:
            raise PtyTranscriptError("TUI_READY_TIMEOUT", transcript)
        raise PtyTranscriptError("TUI_EXPECTED_OUTPUT_TIMEOUT", transcript)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        os.close(master)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path, required=True, help="exact terminal Codex executable")
    parser.add_argument("--controller", type=Path, required=True, help="exact staged controller executable")
    parser.add_argument("--fixture-root", type=Path, required=True, help="isolated target fixture")
    parser.add_argument("--state-root", type=Path, required=True, help="new empty owner-local acceptance state")
    parser.add_argument("--skill-file", type=Path, required=True, help="exact Skill file discoverable by the TUI")
    parser.add_argument("--skill-sha256", required=True, help="expected SHA-256 of --skill-file")
    parser.add_argument("--transcript", type=Path, required=True, help="new PTY transcript output path")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--ready-regex", required=True, help="terminal text proving the TUI accepts input")
    parser.add_argument("--expect-regex", required=True, help="terminal text expected after the prompt")
    parser.add_argument("--timeout-seconds", type=float, default=90.0)
    parser.add_argument("--codex-arg", action="append", default=[], help="one additional Codex argument; repeat as needed")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.timeout_seconds <= 0:
        raise AcceptanceError("--timeout-seconds must be positive")
    codex = require_file(args.codex, "--codex")
    controller = require_file(args.controller, "--controller")
    fixture_root = require_directory(args.fixture_root, "--fixture-root")
    skill_file = require_file(args.skill_file, "--skill-file")
    transcript_path = args.transcript.expanduser()
    if not transcript_path.is_absolute() or transcript_path.exists():
        raise AcceptanceError("--transcript must be a new absolute path")
    if sha256_file(skill_file) != args.skill_sha256.lower():
        raise AcceptanceError("SKILL_HASH_MISMATCH")
    state_root = require_empty_state_root(args.state_root)
    identity = controller_identity(controller, state_root)
    before = tree_digest(fixture_root)

    with tempfile.TemporaryDirectory(prefix="nlp-refinement-tui-pty-") as temporary:
        temporary_root = Path(temporary)
        log = temporary_root / "controller-launch.jsonl"
        wrapper_bin = temporary_root / "bin"
        wrapper_bin.mkdir(mode=0o700)
        write_controller_wrapper(wrapper_bin, controller, log)
        environment = dict(os.environ)
        environment["PATH"] = str(wrapper_bin) + os.pathsep + environment.get("PATH", "")
        environment["NLP_REFINEMENT_CONTROLLER_STATE_ROOT"] = str(state_root)
        # A release-candidate harness must not touch the user's global Codex
        # app-server daemon or its owner-local lock.  The workflow controller
        # starts its own short-lived app-server only after an explicit start.
        command = [str(codex), "--no-alt-screen", "--no-daemon", "-C", str(fixture_root), *args.codex_arg]
        try:
            transcript = run_pty(
                command=command,
                cwd=fixture_root,
                environment=environment,
                prompt=args.prompt,
                ready_pattern=re.compile(args.ready_regex),
                expected_pattern=re.compile(args.expect_regex),
                timeout_seconds=args.timeout_seconds,
            )
        except PtyTranscriptError as error:
            transcript_path.parent.mkdir(parents=True, exist_ok=True)
            transcript_path.write_text(error.transcript, encoding="utf-8")
            raise
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        transcript_path.write_text(transcript, encoding="utf-8")
        launches = [] if not log.exists() else [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    after = tree_digest(fixture_root)
    result = {
        "receipt_schema": "tui-pty-launcher-acceptance/v1",
        "codex": str(codex),
        "controller_identity": identity,
        "fixture_root": str(fixture_root),
        "state_root": str(state_root),
        "skill_sha256": args.skill_sha256.lower(),
        "prompt": args.prompt,
        "controller_launches": launches,
        "target_before_sha256": before,
        "target_after_sha256": after,
        "no_target_write_observed": before == after,
        "approval_ui_observed": False,
        "limitation": "PTY evidence does not prove a graphical or human-visible approval flow.",
        "transcript": str(transcript_path),
    }
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if before == after else 3


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AcceptanceError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        raise SystemExit(2)
