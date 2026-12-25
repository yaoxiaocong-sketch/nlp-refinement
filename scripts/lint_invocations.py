"""Validate documented calls against the actual parsers without executing commands."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import re
import shlex
import subprocess
from unittest.mock import patch

from nlp_refinement import controller_cli, evidence_broker, refine, review_adapter
from nlp_refinement.version import CLI_VERSION
from scripts import nlp_refinement_runtime_setup as setup


def validate(setup_text, review_text):
    errors = []
    calls = re.findall(r'`python3 -IB scripts/nlp_refinement_runtime_setup\.py ([^`\n]*)`', setup_text)
    if len(calls) != 1:
        errors.append("setup: expected one preview invocation")
    else:
        try:
            preview = shlex.split(calls[0])
            for extra in ([], ["--select-controller", "/example/controller"],
                          ["--apply", "--confirmed-plan-sha256", "0" * 64]):
                with patch.object(setup, "run", return_value={"status": "BLOCKED"}) as run, \
                        redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    setup.main(preview + extra)
                expected = dict(plugin_root=Path("<absolute Plugin root>"), apply="--apply" in extra,
                                select_controller=Path("/example/controller") if "--select-controller" in extra else None,
                                confirmed_plan_sha256="0" * 64 if "--apply" in extra else None)
                if run.call_count != 1 or run.call_args.kwargs != expected:
                    errors.append("setup: invocation changes root or consent mode")
        except (ValueError, SystemExit):
            errors.append("setup: invalid invocation or missing required argument")
    parser = controller_cli.build_parser()
    for flag, schemas in evidence_broker.RECEIPT_TYPES.items():
        clauses = re.findall(r'`' + re.escape(flag) + r' ABSOLUTE_FILE`([^\.\n]*)', review_text)
        if not clauses:
            errors.append(f"{flag}: missing receipt contract")
        for clause in clauses:
            names = re.findall(r'[a-z-]+/v\d+|\bv\d+\b', clause)
            actual = []
            for name in names:
                if '/' not in name and actual:
                    name = actual[-1].split('/')[0] + '/' + name
                actual.append(name)
            if set(actual) != set(schemas):
                errors.append(f"{flag}: receipt types differ from runtime")
        try:
            prefix = ["--recheck", "batch"] if flag == "--evidence" else []
            with redirect_stderr(StringIO()):
                args = parser.parse_args(["start", *prefix, flag, "/example/receipt"])
            if getattr(args, flag[2:].replace("-", "_"), None) != Path("/example/receipt"):
                errors.append(f"{flag}: receipt path not parsed")
        except SystemExit:
            errors.append(f"{flag}: invalid invocation")
    return errors


def examples(text):
    """Yield inline code and standalone shell lines, with original line numbers."""
    start, pending = 0, ""
    for number, line in enumerate(text.splitlines(), 1):
        if not pending:
            start = number
        pending += line.strip()
        if pending.endswith("\\"):
            pending = pending[:-1] + " "
            continue
        for snippet in re.findall(r"`([^`\n]+)`", pending):
            yield start, snippet, True
        yield start, pending.removeprefix("$ "), False
        pending = ""
    if pending:
        yield start, pending + "\\", False


def validate_examples(path, text, parsers, seen):
    errors = []
    for line, code, inline in examples(text):
        words = code.split(maxsplit=1)
        if not words:
            continue
        name = Path(words[0]).name
        if inline and len(words) == 1:
            continue
        if name not in parsers:
            if name.startswith("nlp-refinement-") and len(words) > 1:
                errors.append(f"{path}:{line}: unknown CLI {name}")
            continue
        parser = parsers[name]
        diagnostic = StringIO()
        try:
            argv = shlex.split(code, comments=True)[1:]
            with redirect_stderr(diagnostic), redirect_stdout(StringIO()):
                args = parser.parse_args(argv)
            if name == "nlp-refinement-controller" and args.command == "start":
                controller_cli.validate_start_options(args)
            seen.add((name, args.command))
        except SystemExit as exc:
            if exc.code:
                errors.append(f"{path}:{line}: {diagnostic.getvalue().strip().splitlines()[-1]}")
        except ValueError as exc:
            errors.append(f"{path}:{line}: {name}: {exc}")
    return errors


def check_documents(root):
    # Use the published tree in a checkout. Private experiment notes can
    # intentionally exercise retired interfaces. Also support source archives.
    if (root / ".git").exists():
        files = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "*.md"], cwd=root
        ).decode("utf-8").split("\0")
        paths = [Path(f) for f in files if f]
    else:
        paths = [p.relative_to(root) for p in root.rglob("*.md")]
    controller, maintenance = controller_cli.build_parser(), refine.build_parser()
    parsers = {parser.prog: parser for parser in (controller, maintenance)}
    errors = []
    if Path("README.md") not in paths:
        errors.append("README.md: missing CLI documentation")
    for path in sorted(paths):
        if len(path.parts) > 1 and path.parts[0] not in {"docs", ".agents"}:
            continue
        if not (root / path).is_file():
            errors.append(f"{path}: tracked document missing")
            continue
        text = (root / path).read_text(encoding="utf-8")
        seen = set()
        errors.extend(validate_examples(path, text, parsers, seen))
        if path == Path("README.md"):
            for command in controller_cli.CONTROLLER_SUBCOMMANDS:
                if (controller.prog, command) not in seen:
                    errors.append(f"{path}: missing valid example for {controller.prog} {command}")
            for prefix in ("[v", "--ref v", "nlp-refinement-cli==", "releases/tag/v", "pypi.org/project/nlp-refinement-cli/"):
                versions = re.findall(re.escape(prefix) + r"(\d[\w.+-]*)", text)
                if set(versions) != {CLI_VERSION}:
                    errors.append(f"{path}: expected {prefix}{CLI_VERSION}")
            if f"`{controller_cli.CONTROLLER_INTERFACE}`" not in text:
                errors.append(f"{path}: incorrect controller interface")
        if path.name == "CROSS_FILE_REVIEW_ACCEPTANCE.md":
            for flag, schemas in evidence_broker.RECEIPT_TYPES.items():
                clause = re.search(re.escape(f"`{flag}`") + r"([^。，\n]+)", text)
                if not clause or set(re.findall(r"[a-z-]+/v\d+", clause[1])) != set(schemas):
                    errors.append(f"{path}: {flag} receipt types differ from runtime")
        if path.name == "M3_REVIEW_ADAPTER.md":
            if set(re.findall(r"review-judgment/v\d+", text)) != {review_adapter.REVIEW_JUDGMENT_SCHEMA}:
                errors.append(f"{path}: review judgment schema differs from runtime")
    return errors


def check():
    root = Path(__file__).resolve().parents[1]
    skills = root / ".agents/skills"
    errors = validate(*((skills / name / "SKILL.md").read_text(encoding="utf-8")
                        for name in ("nlp-refine-setup", "nlp-review-propose")))
    return errors + check_documents(root)
