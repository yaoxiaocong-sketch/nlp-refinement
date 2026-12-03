#!/usr/bin/env python3
"""Run a bounded terminal-Codex acceptance check in an isolated tmux server.

This is maintainer-only release-candidate infrastructure.  tmux, unlike a raw
PTY, provides the terminal-emulation responses Codex TUI needs.  It never
answers startup/update/sign-in, trust, or permission prompts: such a prompt is
a recorded, safe stop.  Under the explicitly selected acceptance policy it
does choose Codex's non-security "Use existing model" option when the
model-upgrade chooser is unambiguously visible.  The harness creates and kills
only its own tmux socket server under a caller-provided temporary directory.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

from run_tui_pty_release_candidate import (
    AcceptanceError,
    controller_identity,
    require_directory,
    require_empty_state_root,
    require_file,
    sha256_file,
    tree_digest,
    write_controller_wrapper,
)


DEFAULT_STARTUP_BLOCKER_REGEX = (
    r"Update available|Updating Codex|Sign in|Log in|phone verification|"
    r"Folder access|Trust this folder"
)
_FOLDER_TRUST_REGEX = re.compile(r"Folder access|Trust this folder")
_MODEL_SELECTION_REGEX = re.compile(
    r"Meet GPT-[0-9][\s\S]{0,800}Use existing model",
)
_DEVELOPMENT_SKILL_NAME = "nlp-review-propose-acceptance"
_DEVELOPMENT_SKILL_RELATIVE_PATH = Path(".agents/skills") / _DEVELOPMENT_SKILL_NAME / "SKILL.md"


def require_empty_tmux_tmpdir(path: Path) -> Path:
    candidate = path.expanduser()
    if not candidate.is_absolute():
        raise AcceptanceError("--tmux-tmpdir must be absolute")
    if candidate.exists():
        if not candidate.is_dir() or any(candidate.iterdir()):
            raise AcceptanceError("--tmux-tmpdir must be a nonexistent or empty directory")
    candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
    candidate.chmod(0o700)
    return candidate.resolve(strict=True)


def resolve_control_root(
    control_root: Path | None, fixture_root: Path, *, requires_development_skill: bool,
) -> Path:
    """Keep Skill discovery separate from the controller's scanned target."""
    control = require_directory(
        control_root if control_root is not None else fixture_root,
        "--control-root",
    )
    if requires_development_skill and control == fixture_root.resolve():
        raise AcceptanceError("CONTROL_ROOT_MUST_DIFFER_FROM_FIXTURE_ROOT")
    return control


def tmux_environment(tmux_tmpdir: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment["TMUX_TMPDIR"] = str(tmux_tmpdir)
    return environment


def build_tui_command(codex: Path, control_root: Path, codex_args: list[str]) -> list[str]:
    """Never use Codex's global daemon in a disposable acceptance run."""
    return [str(codex), "--no-alt-screen", "--no-daemon", "-C", str(control_root), *codex_args]


def run_tmux(
    arguments: list[str], *, environment: dict[str, str], check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        arguments,
        check=check,
        capture_output=True,
        text=True,
        env=environment,
    )


def capture_pane(tmux: Path, socket_name: str, session: str, environment: dict[str, str]) -> str:
    completed = run_tmux(
        [str(tmux), "-L", socket_name, "capture-pane", "-pJS", "-200", "-t", f"{session}:0.0"],
        environment=environment,
        check=False,
    )
    if completed.returncode != 0:
        raise AcceptanceError("TMUX_CAPTURE_FAILED")
    return completed.stdout


def capture_visible_pane(tmux: Path, socket_name: str, session: str, environment: dict[str, str]) -> str:
    completed = run_tmux(
        [str(tmux), "-L", socket_name, "capture-pane", "-p", "-t", f"{session}:0.0"],
        environment=environment,
        check=False,
    )
    if completed.returncode != 0:
        raise AcceptanceError("TMUX_CAPTURE_FAILED")
    return completed.stdout


def should_select_existing_model(*, visible_pane: str, prompt_was_visible: bool) -> bool:
    """Select only the documented non-security existing-model choice once per popup."""
    return not prompt_was_visible and _MODEL_SELECTION_REGEX.search(visible_pane) is not None


def select_existing_model(
    *, tmux: Path, socket_name: str, session: str, environment: dict[str, str],
) -> None:
    """Choose option 2 from the unambiguous Codex model-upgrade chooser."""
    run_tmux(
        [str(tmux), "-L", socket_name, "send-keys", "-t", f"{session}:0.0", "2"],
        environment=environment,
    )
    run_tmux(
        [str(tmux), "-L", socket_name, "send-keys", "-t", f"{session}:0.0", "Enter"],
        environment=environment,
    )


def wait_for_pane(
    *, tmux: Path, socket_name: str, session: str, environment: dict[str, str],
    expected: re.Pattern[str], blockers: re.Pattern[str], timeout_seconds: float,
) -> str:
    deadline = time.monotonic() + timeout_seconds
    final = ""
    model_prompt_visible = False
    while time.monotonic() < deadline:
        final = capture_visible_pane(tmux, socket_name, session, environment)
        if should_select_existing_model(
            visible_pane=final, prompt_was_visible=model_prompt_visible,
        ):
            select_existing_model(
                tmux=tmux, socket_name=socket_name, session=session, environment=environment,
            )
            model_prompt_visible = True
            continue
        model_prompt_visible = _MODEL_SELECTION_REGEX.search(final) is not None
        if blockers.search(final):
            raise AcceptanceError("TUI_STARTUP_INTERACTION_REQUIRED")
        if expected.search(final):
            return final
        time.sleep(0.25)
    raise AcceptanceError("TUI_EXPECTED_OUTPUT_TIMEOUT")


def wait_for_startup(
    *, tmux: Path, socket_name: str, session: str, environment: dict[str, str],
    ready: re.Pattern[str], blockers: re.Pattern[str], timeout_seconds: float,
) -> str:
    """Wait for visible readiness without treating scrollback as current UI state."""
    deadline = time.monotonic() + timeout_seconds
    final = ""
    model_prompt_visible = False
    while time.monotonic() < deadline:
        final = capture_visible_pane(tmux, socket_name, session, environment)
        if should_select_existing_model(
            visible_pane=final, prompt_was_visible=model_prompt_visible,
        ):
            select_existing_model(
                tmux=tmux, socket_name=socket_name, session=session, environment=environment,
            )
            model_prompt_visible = True
            continue
        model_prompt_visible = _MODEL_SELECTION_REGEX.search(final) is not None
        if _FOLDER_TRUST_REGEX.search(final):
            raise AcceptanceError("TUI_STARTUP_INTERACTION_REQUIRED")
        if blockers.search(final):
            raise AcceptanceError("TUI_STARTUP_INTERACTION_REQUIRED")
        if ready.search(final):
            return final
        time.sleep(0.25)
    raise AcceptanceError("TUI_READY_TIMEOUT")


def validate_controller_launches(
    launches: list[dict[str, Any]], *, expected_subcommand: str | None, fixture_root: Path,
    control_root: Path,
    expected_controller: Path | None = None, expected_controller_sha256: str | None = None,
) -> None:
    """Make staged-controller evidence an explicit T2/T4 acceptance gate."""
    if expected_subcommand is None:
        return
    if len(launches) != 1:
        raise AcceptanceError("CONTROLLER_WRAPPER_NOT_OBSERVED")
    launch = launches[0]
    expected_argv = [expected_subcommand]
    if expected_subcommand in {"start", "resume"}:
        expected_argv.extend(["--output", "tui-final"])
    if launch.get("argv") != expected_argv:
        raise AcceptanceError("CONTROLLER_WRAPPER_ARGV_MISMATCH")
    observed = launch.get("cwd")
    if not isinstance(observed, str) or Path(observed).resolve() != fixture_root.resolve():
        raise AcceptanceError("CONTROLLER_WRAPPER_CWD_MISMATCH")
    launcher_cwd = launch.get("launcher_cwd")
    if not isinstance(launcher_cwd, str) or Path(launcher_cwd).resolve() != control_root.resolve():
        raise AcceptanceError("CONTROLLER_WRAPPER_LAUNCHER_CWD_MISMATCH")
    if expected_controller is not None:
        if launch.get("controller") != str(expected_controller.resolve()):
            raise AcceptanceError("CONTROLLER_WRAPPER_CONTROLLER_MISMATCH")
        if launch.get("controller_sha256") != expected_controller_sha256:
            raise AcceptanceError("CONTROLLER_WRAPPER_CONTROLLER_HASH_MISMATCH")


def validate_expected_output_pattern(*, expected: re.Pattern[str], prompt: str) -> None:
    """Prevent a prompt echo from satisfying the completion condition."""
    if expected.search(prompt):
        raise AcceptanceError("EXPECT_REGEX_MATCHES_PROMPT")


def validate_required_output_patterns(*, transcript: str, required: list[re.Pattern[str]]) -> None:
    """Require lifecycle evidence in addition to the terminal completion match."""
    if any(pattern.search(transcript) is None for pattern in required):
        raise AcceptanceError("TUI_REQUIRED_OUTPUT_NOT_OBSERVED")


def validate_development_prompt(*, prompt: str, expected_subcommand: str | None) -> None:
    """Keep the injected action and the user-visible action in one-to-one correspondence."""
    if expected_subcommand is not None and prompt.strip() != f"${_DEVELOPMENT_SKILL_NAME} {expected_subcommand}":
        raise AcceptanceError("DEVELOPMENT_SKILL_PROMPT_MISMATCH")


def materialize_development_skill(
    *, control_root: Path, source_skill: Path, wrapper: Path, subcommand: str = "start",
) -> Path:
    """Write an isolated T2/T4-only launcher bound to one absolute wrapper.

    This is acceptance infrastructure, not a shipped Skill.  The source Skill
    hash is embedded for traceability, while the generated command has no PATH
    lookup: a wrapper records its argv/cwd and execs the exact staged
    controller selected by the harness.
    """
    control = require_directory(control_root, "--control-root")
    source = require_file(source_skill, "--skill-file")
    absolute_wrapper = require_file(wrapper, "development controller wrapper")
    if subcommand not in {"start", "resume", "status"}:
        raise AcceptanceError("DEVELOPMENT_SKILL_SUBCOMMAND_INVALID")
    destination = control / _DEVELOPMENT_SKILL_RELATIVE_PATH
    if destination.exists():
        raise AcceptanceError("DEVELOPMENT_SKILL_DESTINATION_EXISTS")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=False)
    source_hash = sha256_file(source)
    command_argv = [str(absolute_wrapper), subcommand]
    if subcommand in {"start", "resume"}:
        command_argv.extend(["--output", "tui-final"])
    command = shlex.join(command_argv)
    destination.write_text(
        "---\n"
        f"name: {_DEVELOPMENT_SKILL_NAME}\n"
        "description: acceptance-only exact staged-controller launcher\n"
        "---\n\n"
        "# Acceptance-only development launcher\n\n"
        f"Source launcher Skill SHA-256: `{source_hash}`.\n\n"
        f"For `${_DEVELOPMENT_SKILL_NAME} {subcommand}`, use the "
        "available shell/exec tool exactly once in the current workspace with "
        "this exact command:\n\n"
        f"```sh\n{command}\n```\n\n"
        "Wait for its foreground JSON result. Do not substitute a PATH lookup, "
        "shell alias, module invocation, cache path, or a different executable. "
        f"For this `{subcommand}` acceptance call, do not claim success until the one returned object "
        "has output_mode `tui-final`, a controller_status, artifact_summaries, and "
        "a report_path. After those fields are present, reply with exactly "
        "TUI_FINAL_ACCEPTANCE_RECEIVED.\n",
        encoding="utf-8",
    )
    return destination


def cleanup_development_skill_after_session(skill: Path) -> None:
    """Remove only the file this harness created, after the TUI has stopped.

    The parent directory was created with ``exist_ok=False`` by
    ``materialize_development_skill``.  Refuse a symlink or unexpected content
    rather than deleting anything that was not the generated Skill itself.
    """
    if skill.is_symlink() or not skill.is_file():
        raise AcceptanceError("GENERATED_SKILL_CLEANUP_UNSAFE_OR_MISSING")
    parent = skill.parent
    skill.unlink()
    try:
        parent.rmdir()
    except OSError as error:
        raise AcceptanceError("GENERATED_SKILL_CLEANUP_DIRECTORY_NOT_EMPTY") from error


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tmux", type=Path, default=Path(shutil.which("tmux") or "tmux"))
    parser.add_argument("--tmux-tmpdir", type=Path, required=True, help="new empty temporary tmux socket root")
    parser.add_argument("--codex", type=Path, required=True, help="exact terminal Codex executable")
    parser.add_argument("--controller", type=Path, required=True, help="exact staged controller executable")
    parser.add_argument("--fixture-root", type=Path, required=True, help="isolated target fixture")
    parser.add_argument(
        "--control-root", type=Path,
        help="separate stable workspace in which the acceptance-only Skill is materialized",
    )
    parser.add_argument("--state-root", type=Path, required=True, help="new empty owner-local acceptance state")
    parser.add_argument("--skill-file", type=Path, required=True, help="exact launcher Skill source recorded by the acceptance receipt")
    parser.add_argument("--skill-sha256", required=True, help="expected SHA-256 of --skill-file")
    parser.add_argument("--transcript", type=Path, required=True, help="new tmux transcript output path")
    parser.add_argument("--prompt", required=True)
    parser.add_argument(
        "--submit-enters", type=int, default=2,
        help="number of Enter keys after a Skill trigger; Codex TUI uses one to select and one to submit",
    )
    parser.add_argument("--ready-regex", default=r"Ask Codex to do anything", help="visible terminal text proving normal input readiness")
    parser.add_argument("--expect-regex", required=True, help="visible terminal text expected after --prompt")
    parser.add_argument(
        "--require-regex", action="append", default=[],
        help="additional visible evidence required before the acceptance session is closed; repeat as needed",
    )
    parser.add_argument("--startup-blocker-regex", default=DEFAULT_STARTUP_BLOCKER_REGEX)
    parser.add_argument("--startup-timeout-seconds", type=float, default=45.0)
    parser.add_argument("--completion-timeout-seconds", type=float, default=120.0)
    parser.add_argument("--codex-arg", action="append", default=[], help="one additional Codex argument; repeat as needed")
    parser.add_argument(
        "--expected-controller-subcommand", choices=("start", "resume", "status"),
        help="require a wrapper receipt for this exact controller subcommand",
    )
    parser.add_argument(
        "--capture-controller-terminal-receipt", action="store_true",
        help="diagnostic only: retain terminal byte counts and SHA-256 values, not terminal content",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.startup_timeout_seconds <= 0 or args.completion_timeout_seconds <= 0:
        raise AcceptanceError("timeouts must be positive")
    if args.submit_enters < 1:
        raise AcceptanceError("--submit-enters must be positive")
    validate_development_prompt(
        prompt=args.prompt, expected_subcommand=args.expected_controller_subcommand,
    )
    tmux = require_file(args.tmux, "--tmux")
    codex = require_file(args.codex, "--codex")
    controller = require_file(args.controller, "--controller")
    fixture_root = require_directory(args.fixture_root, "--fixture-root")
    control_root = resolve_control_root(
        args.control_root, fixture_root,
        requires_development_skill=args.expected_controller_subcommand is not None,
    )
    skill_file = require_file(args.skill_file, "--skill-file")
    transcript_path = args.transcript.expanduser()
    if not transcript_path.is_absolute() or transcript_path.exists():
        raise AcceptanceError("--transcript must be a new absolute path")
    if sha256_file(skill_file) != args.skill_sha256.lower():
        raise AcceptanceError("SKILL_HASH_MISMATCH")

    tmux_tmpdir = require_empty_tmux_tmpdir(args.tmux_tmpdir)
    state_root = require_empty_state_root(args.state_root)
    identity = controller_identity(controller, state_root)
    socket_name = f"nlp_tui_rc_{os.getpid()}_{secrets.token_hex(4)}"
    session = "acceptance"
    environment = tmux_environment(tmux_tmpdir)
    wrapper_bin = tmux_tmpdir / "bin"
    wrapper_bin.mkdir(mode=0o700)
    launch_log = tmux_tmpdir / "controller-launch.jsonl"
    wrapper = write_controller_wrapper(
        wrapper_bin,
        controller,
        launch_log,
        controller_cwd=fixture_root,
        capture_terminal_output=args.capture_controller_terminal_receipt,
    )
    development_skill: Path | None = None
    development_skill_sha256: str | None = None
    if args.expected_controller_subcommand is not None:
        development_skill = materialize_development_skill(
            control_root=control_root,
            source_skill=skill_file,
            wrapper=wrapper,
            subcommand=args.expected_controller_subcommand,
        )
        development_skill_sha256 = sha256_file(development_skill)
    before: str | None = None
    child_environment = dict(environment)
    child_environment["NLP_REFINEMENT_CONTROLLER_STATE_ROOT"] = str(state_root)
    command = build_tui_command(codex, control_root, list(args.codex_arg))
    shell_command = shlex.join([
        "env",
        f"NLP_REFINEMENT_CONTROLLER_STATE_ROOT={state_root}",
        *command,
    ])
    transcript = ""
    error: AcceptanceError | None = None
    try:
        launched = run_tmux(
            [str(tmux), "-L", socket_name, "new-session", "-d", "-s", session,
             "-x", "160", "-y", "50", "-c", str(control_root), shell_command],
            environment=environment,
            check=False,
        )
        if launched.returncode != 0:
            raise AcceptanceError("TMUX_LAUNCH_FAILED")
        blockers = re.compile(args.startup_blocker_regex)
        ready = re.compile(args.ready_regex)
        expected = re.compile(args.expect_regex)
        required = [re.compile(value) for value in args.require_regex]
        validate_expected_output_pattern(expected=expected, prompt=args.prompt)
        transcript = wait_for_startup(
            tmux=tmux, socket_name=socket_name, session=session, environment=environment,
            ready=ready, blockers=blockers, timeout_seconds=args.startup_timeout_seconds,
        )
        before = tree_digest(fixture_root)
        run_tmux(
            [str(tmux), "-L", socket_name, "send-keys", "-t", f"{session}:0.0", "-l", args.prompt],
            environment=environment,
        )
        for _ in range(args.submit_enters):
            run_tmux(
                [str(tmux), "-L", socket_name, "send-keys", "-t", f"{session}:0.0", "Enter"],
                environment=environment,
            )
            time.sleep(0.25)
        transcript = wait_for_pane(
            tmux=tmux, socket_name=socket_name, session=session, environment=environment,
            expected=expected, blockers=blockers, timeout_seconds=args.completion_timeout_seconds,
        )
        validate_required_output_patterns(transcript=transcript, required=required)
    except AcceptanceError as caught:
        error = caught
        try:
            transcript = capture_pane(tmux, socket_name, session, environment)
        except AcceptanceError:
            pass
    finally:
        run_tmux(
            [str(tmux), "-L", socket_name, "kill-server"], environment=environment, check=False,
        )
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        transcript_path.write_text(transcript, encoding="utf-8")

    cleanup_error: AcceptanceError | None = None
    if development_skill is not None:
        try:
            cleanup_development_skill_after_session(development_skill)
        except AcceptanceError as caught:
            cleanup_error = caught

    if error is not None:
        print(
            json.dumps(
                {"error": str(error), "transcript": str(transcript_path)}, sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    if cleanup_error is not None:
        print(
            json.dumps(
                {"error": str(cleanup_error), "transcript": str(transcript_path)}, sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    launches = [] if not launch_log.exists() else [json.loads(line) for line in launch_log.read_text(encoding="utf-8").splitlines()]
    try:
        validate_controller_launches(
            launches,
            expected_subcommand=args.expected_controller_subcommand,
            fixture_root=fixture_root,
            control_root=control_root,
            expected_controller=controller,
            expected_controller_sha256=sha256_file(controller),
        )
    except AcceptanceError as validation_error:
        print(
            json.dumps(
                {"error": str(validation_error), "transcript": str(transcript_path)}, sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    if before is None:
        raise AcceptanceError("TUI_BASELINE_NOT_RECORDED")
    after = tree_digest(fixture_root)
    result = {
        "receipt_schema": "tui-tmux-launcher-acceptance/v1",
        "transport": "tmux",
        "codex": str(codex),
        "controller_identity": identity,
        "control_root": str(control_root),
        "fixture_root": str(fixture_root),
        "state_root": str(state_root),
        "skill_sha256": args.skill_sha256.lower(),
        "development_skill": None if development_skill is None else {
            "path": str(development_skill),
            "sha256": development_skill_sha256,
            "source_skill_sha256": args.skill_sha256.lower(),
            "inventory_isolation": "separate-control-root",
            "removed_after_tui_session": True,
        },
        "prompt": args.prompt,
        "submit_enters": args.submit_enters,
        "controller_launches": launches,
        "controller_terminal_receipt_captured": args.capture_controller_terminal_receipt,
        "target_before_sha256": before,
        "target_after_sha256": after,
        "no_target_write_observed": before == after,
        "approval_ui_observed": False,
        "limitation": "tmux evidence does not prove a graphical or human-visible approval flow.",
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
