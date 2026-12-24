"""Validate documented calls against the actual parsers without executing commands."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import re
import shlex
from unittest.mock import patch

from nlp_refinement import controller_cli, evidence_broker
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


def check():
    root = Path(__file__).resolve().parents[1] / ".agents/skills"
    return validate(*((root / name / "SKILL.md").read_text(encoding="utf-8")
                      for name in ("nlp-refine-setup", "nlp-review-propose")))
