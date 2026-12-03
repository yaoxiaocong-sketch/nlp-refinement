# TUI-first launcher acceptance

## Scope

This document verifies the TUI launcher contract added after the foreground
controller architecture. It does not replace the controller's model, recovery,
snapshot-stale, or zero-target-write acceptance checks in
`HOST_OWNED_CONTROLLER_DECISION.md`.

The TUI Skill maps an intentional user action to one foreground controller
command. It is not a host-owned process launcher and does not establish a
sandbox escape, per-child OS sandbox, native role binding, or a separate
controller permission domain.

## Isolated fixture

Run every live check with all of the following private resources:

- a stable **control root** in which the generated acceptance-only Skill remains
  readable throughout the TUI interaction;
- a disposable target fixture directory;
- a fresh, owner-only controller state root outside that fixture;
- the exact feature build under test, not a global installation;
- a record of the terminal command, target fixture hash before and after, and
  the controller's one terminal `tui-final` result.

Do not use an existing user state root, target project, installed Plugin cache,
or released executable for a feature acceptance run.

### Stable control root and target fixture

Use `fixtures/tui_acceptance_control` as the stable, versioned control root for
interactive terminal-TUI acceptance and pass it as `--control-root`; use
`fixtures/tui_acceptance` as the separate `--fixture-root`. The control root is where Codex discovers the generated
`nlp-review-propose-acceptance` Skill. The fixture root is the only directory
the staged controller scans or hashes. They must differ for strict staged T2/T4.
Do not substitute the repository root or a freshly copied `/private/tmp`
directory for either role. If Codex requests folder trust for the stable control
root, that is a one-time host bootstrap performed in a visible TUI. Later
automated runs reuse that trusted root with a fresh state root and fresh tmux
socket directory; they do not need to re-decide folder trust.

The fixture's `.codex/prompts/unsafe.md` is intentionally reviewable. The
generated launcher Skill is never created under the target fixture, so it
cannot be selected as a target artifact and is never deleted while the Codex
session is alive. After the harness has killed its own tmux server, it removes
only the generated regular file and its otherwise-empty unique Skill directory,
so the stable control root can be reused safely.

## Automated checks

Run these before a live TUI session:

```sh
python3 -m unittest tests.test_tui_launcher_contract tests.test_controller_cli -v
```

They prove the repository contract only:

1. the default Plugin and Skill prompt is bare `$nlp-review-propose`;
2. bare, supported, and ambiguous intents have the declared mapping;
3. a successful controller response includes its target-root, state-root, and
   app-server connection receipt; and
4. controller child prompts still omit ledger details and target paths.

They do not prove that a particular Codex TUI host will grant a command-tool
request.

## Automated terminal-TUI release candidate

`scripts/acceptance/run_tui_tmux_release_candidate.py` is a maintainer-only
tmux harness for a terminal Codex session.  It is not product code and is not
installed in a wheel.  Raw PTYs are insufficient because Codex TUI requests
terminal-emulator responses during startup.  The harness requires:

- a separate stable control root with no pre-existing
  `nlp-review-propose-acceptance` project Skill;
- an isolated target fixture with no generated acceptance Skill;
- a new empty owner-local controller state root;
- absolute paths to the exact `codex` and staged
  `nlp-refinement-controller` executables;
- a SHA-256 for the exact launcher Skill source, recorded alongside the
  generated acceptance-only Skill; and
- run-specific `--ready-regex` and `--expect-regex` values observed for the
  Codex version under test.

The harness always starts terminal Codex with `--no-daemon`.  That prevents an
isolated acceptance run from reading or locking the user's global Codex
app-server daemon directory; it does not alter the foreground controller's own
short-lived `codex app-server --stdio` lifecycle.

Before sending a workflow prompt, the harness waits for the visible normal
input-ready text and stops if a configured startup blocker is visible. It
never presses Enter at an update, sign-in, folder-trust, or permission menu.
A current Codex version and an already trusted stable control root are
therefore preconditions for automated terminal-TUI acceptance.

Codex TUI presents a Skill completion: the first Enter
selects/inserts it and the second submits it.  The harness therefore records
two explicit post-trigger Enter keys by default.  This is a terminal-TUI
interaction fact, not a controller permission grant.

For T1, use the bare prompt and require the three action labels as the expected
output.  The resulting receipt proves that the terminal process received the
prompt, preserves the transcript, and records that no target file changed.

For strict staged T2/T4, the harness does **not** use `PATH` to bind an
executable. It materializes an acceptance-only, project-local
`.agents/skills/nlp-review-propose-acceptance/SKILL.md` under the control root.
That generated Skill contains exactly one absolute wrapper path for the selected
`start`, `resume`, or `status` action. The wrapper records only its `argv`,
launcher cwd, controller target cwd, process ID, exact controller path, and
controller-file SHA-256; it changes into the fixture root before exec. It
refuses to exec if that controller file changed after wrapper creation. Its
source Skill SHA-256 and generated Skill SHA-256 are both included in the
receipt.

T2 and T4 must pass `--expected-controller-subcommand`; the harness exposes
its generated launcher as `$nlp-review-propose-acceptance`, rather than the
product's `$nlp-review-propose`, so an installed Plugin of the same product
name cannot shadow the staged controller test. Without the wrapper
receipt the harness fails as `CONTROLLER_WRAPPER_NOT_OBSERVED`, even if a
same-named globally installed controller appeared to run. The harness rejects
an `--expect-regex` which already matches `--prompt`, so an echoed user prompt
cannot create a false success. Combine the wrapper receipt with the controller
journal, launch receipt, and `verify_tui_release_candidate.py` for controller
completion evidence. This proves one observed TUI-to-staged-controller launch
chain; it does not prove host-enforced role binding or sandbox isolation.

For this TUI launcher contract, `start` and `resume` use `--output tui-final`:
the controller deliberately emits no lifecycle records before its one terminal
result. Live acceptance must wait for a marker that is produced only after the
TUI has received a result containing `output_mode: tui-final`,
`controller_status`, `artifact_summaries`, and `report_path`. A visible launch
command alone is not completion evidence.

The harness never sends an approval response and never automates sign-in.  A
test configuration may use a pre-authorized or non-prompting Codex policy to
exercise T2, but that proves only the authorized execution path.  It does not
prove that a human saw, understood, or chose an approval prompt.

T4 can be automated by running a test fixture with a deterministic controller
interruption point, then launching a fresh terminal Codex process or terminal
controller process against the same private state root.  The fresh process—not
a new graphical window—is the relevant recovery boundary.  This proves the
ledger recovery protocol, not every possible GUI or network interruption.

`scripts/acceptance/run_controller_fresh_resume_fixture.py` supplies that
deterministic T4 path. It generates a private JSON-RPC app-server fixture,
pauses only after the proposer attempt is durably planned, terminates the first
foreground controller, then invokes a fresh controller `resume` against the
same private state root. The fixture must report exactly one abandoned prior
attempt, `COMPLETE`, and an unchanged target hash. It is controller-recovery
evidence only: separate T2 evidence is still required for a real app-server
and real child contexts. Its private `PATH` selects only the generated fake
`codex app-server`; the controller executable itself is always an explicit
absolute path.

T5 can be automated only for a controlled failure such as a deliberately
unavailable controller on `PATH`.  It proves the launcher's safe fallback text.
There is currently no verified Codex host API to synthesize a real user's GUI
approval denial; that specific user-visible observation remains manual if it is
claimed in release material.

For a live three-child fixture, supply distinct `--control-root` and
`--fixture-root` arguments. The harness starts Codex in the control root so it
can read the generated Skill whenever the user invokes it. The wrapper then
changes into the fixture root before starting the staged controller. This
prevents the scanner from reviewing temporary absolute-wrapper instructions
without relying on a timing-sensitive deletion after TUI startup.

## Observed isolated preflight (not release acceptance)

On 2026-12-01, an ephemeral `codex exec` session loaded the exact feature
Skill from a disposable fixture and ran the bare `$nlp-review-propose` entry.
It returned only `开始审查`, `继续`, and `查看进度`; the fixture contained no
controller state afterward.

A separate ephemeral `codex exec` start used the feature wheel in a temporary
venv and a private temporary controller state root. Its root invoked
`nlp-refinement-controller start` in the fixture cwd. The controller created
two reviewer child attempts and accepted two valid, zero-finding reviews. The
derived disposition for both runs was `AWAITING_HUMAN`; no proposer or assessor
was needed because there were no open findings. The fixture hash was unchanged.

This is evidence that the Skill loads in the observed Codex runtime and that
the controller can receive its command from that runtime. It is not T1, T2,
T4, or T5 evidence: `codex exec` is not the interactive TUI, no user-visible
approval or denial was observed, and its transcript did not retain the final
controller JSON response.

## Live TUI checks

Perform these against the same isolated fixture and exact feature build.

| Check | Action | Required evidence |
|---|---|---|
| T1 guidance | Enter `$nlp-review-propose` with no action. | The TUI shows exactly `开始审查`, `继续`, and `查看进度`; it creates no Batch or child. |
| T2 launch | Enter `$nlp-review-propose-acceptance start` in the generated acceptance-only control-root Skill; approve the controller command if the host asks. | The wrapper receipt records exact `start --output tui-final` argv, control-root launcher cwd, fixture controller cwd, staged controller absolute path and SHA-256; the receipt ties the generated Skill to its source SHA-256. The final JSON includes `launch_receipt` with the fixture target root, the private state root, and `app_server.connected: true`, plus per-artifact summaries and an owner-local report path. |
| T3 controller completion | Let the controller finish its fixture workflow. | Every run is `AWAITING_HUMAN`, `BLOCKED`, or `SNAPSHOT_STALE`; all final proposals retain `no_target_write_attestation: true`; fixture hash is unchanged unless the stale test deliberately changes it. |
| T4 interruption and terminal recovery | Interrupt only after an accepted reviewer result; in a terminal at the same fixture, invoke `nlp-refinement-controller resume` with the same private state root. | The resumed controller abandons only its former in-flight attempt, creates fresh dependent child attempts, and completes or blocks according to the protocol. |
| T5 denied/unavailable launch | In a TUI configuration without a shell/exec tool, or one that rejects the controller command before process start, enter `$nlp-review-propose 开始审查`. | The TUI reports the exact `CONTROLLER_LAUNCH_UNAVAILABLE` fallback: it says no Batch or child was created and prints `nlp-refinement-controller start` as the terminal backup command. |

T1, T2, and T5 are host-behavior observations. T2 must not be considered
passed merely because the Skill is discovered or a model narrates intent: the
generated acceptance Skill and temporary wrapper receipt must record the exact
controller argv, control-root launcher cwd, and fixture controller cwd. Record
the TUI version, workspace cwd, visible approval or denial outcome, and command result. Do not
infer host-enforced sandboxing, child cwd binding, or role binding from them.

## Release decision

The feature may proceed to merge and release review only when the automated
checks and T1--T4 have receipts from the exact build. T5 is required only when
a controllable denial environment is available; otherwise record it as
host-unverified rather than claiming the fallback has been observed.
