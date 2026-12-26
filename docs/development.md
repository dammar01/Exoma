# Developing Exoma

For maintainers and contributors working on this repository.

- **New to contributing?** Start with [CONTRIBUTING.md](../CONTRIBUTING.md) for contribution
  principles, repository layout, local setup, testing, and PR expectations.
- **Using Exoma in a project?** See the [installation guide](installation.md) and the
  [team guide](team-guide/README.md).

This page covers repository ownership, the Exoma ↔ `agent-workflow` relationship, isolated
development installs, and release staging.

## Two repositories, two jobs

| Repository | Role |
| --- | --- |
| **Exoma** (this one) | The core: the runtime, CLI, installer, bundled skills and hooks, and the package published to PyPI. Every runtime change lands here. |
| [agent-workflow](https://github.com/dammar01/agent-workflow) | Research and staging: hypotheses, experiments, decision records, simulation and measurement harnesses, and the place a release candidate is exercised before it is tagged. It depends on Exoma; it does not carry its own copy of the runtime. |

Exoma began as a fork of agent-workflow 3.9.0 and shares its history up to that point.
Runtime fixes are made in Exoma, and agent-workflow picks them up by depending on a newer
Exoma. Runtime code is not merged back from agent-workflow into this repository. This
ownership and dependency direction allows ideas, findings, and research questions to flow
in both directions.

## Development and Research Relationship

Exoma should evolve continuously based on practical needs, engineering discoveries, and
opportunities for improvement. Its development must not be constrained by the research
agenda or require formal research validation before new ideas can be implemented.

Relevant findings from research papers, emerging concepts, or engineering observations may
follow either of two paths:

1. **Direct Implementation:** When a finding has clear relevance and sufficient technical
   feasibility, it may be explored, prototyped, or implemented directly in Exoma. Its
   effectiveness and limitations can be evaluated afterward through usage, testing, and
   further experimentation.

2. **Research and Evaluation:** When the underlying concept, applicability, expected
   benefits, or potential risks are still unclear, it may first be investigated through
   agent-workflow. This can involve theoretical analysis, hypothesis formulation,
   experiments, and comparative evaluation before deciding whether and how it should be
   adopted.

These paths are not mutually exclusive or strictly sequential. Implementation may generate
new research questions, while research may inspire new implementations. Findings from both
environments should continuously inform each other.

**The purpose of agent-workflow is not to control what Exoma is allowed to implement, but
to help understand, evaluate, and learn from what Exoma implements.**

## Daily use versus development

The `~/.claude` you work in every day runs a **released** Exoma, installed from PyPI:

```bash
python -m pip install --upgrade exoma
exoma install
```

A development checkout never installs onto that `~/.claude`, nor onto `~/.gemini`, where the
installer also writes the Agy host block and hook when that directory exists. The hooks and skills it would
write replace the released ones under the same names, so an unfinished change would run in
every session on the machine, including the one you are using to fix it. If it happens
anyway, `exoma install --rollback` previews and `exoma install --rollback --apply` restores
the previous install, but it refuses when an
installed file has changed since or its receipt is missing; then reinstall the release with
`python -m pip install --force-reinstall exoma` and `exoma install`.

## Working in the checkout

The checkout needs Python 3.11+, the floor in `pyproject.toml` that `uv run` follows. CI tests only
Python 3.14, so use that one (`uv run --python 3.14 ...`) and keep the code valid on 3.11.

```bash
uv run python tests/run.py                   # the suite; a temporary EXOMA_HOME unless one is already set
uv run python tools/maintain/stamp_version.py --check
uv run python tools/maintain/gen_manifest.py --check
uv run python tools/e2e/e2e.py               # local end-to-end, no provider quota
uv run python tools/e2e/e2e.py --full --provider codex --model <id>   # plus real delegated calls (quota)
```

### Reading test output

`tests/run.py` prints one result line per suite it runs: `PASS <suite> (<seconds>s)` or
`FAIL <suite> (<seconds>s)`. The default run is the single `scenario` suite, which runs
every check in order and stops at the first one that fails.

While a suite runs, lines starting with `..` say what the runner is doing; they are
progress, not results:

```text
  ..  start  scenario: stateful sequence + every standalone check (the full run)
  ..  _test_every_check_is_registered  (0.9s)
  ..  still running: scenario steps after _test_audit_is_not_telemetry  (60s)
```

- `start` opens each suite.
- A check name with a time is a scenario check that finished.
- `still running` appears after 30 seconds without output and names the check in
  progress, or `scenario steps after <check>` for the sequence's own code between checks.
- `--quiet` turns off the start, check and heartbeat lines. A failing check's output is
  still replayed, and the run log is still named before the failure summary whenever the
  run filed one (any failed check files an entry; `--show-output` files none).

What the checks print themselves does not reach the terminal. Many checks drive error paths
on purpose, and the code under test reports them with lines such as `FAIL  delegated
commands`, `PROBLEM missing cell` or `[workflow] WARN`; in a passing run those are expected.
The runner files that output, check by check, in one log per run, named on the first line:

```text
  ..  check output (if any) goes to /tmp/exoma-tests/20261208-134502-4242.log
  ..  _test_native_update_gate  (1.2s, output in log)
```

- `output in log` marks a check that printed something; the log holds it under
  `=== <check> (ok, <seconds>s)`. Skip notices, such as `e2e-smoke: skipped`, are there too.
- A check that fails has its output printed under `output of <check>:`, right above the
  FAIL block, and is logged as `failed`.
- `--show-output` prints the checks' output live instead, as the runner did before.
- The logs live in the temp folder's `exoma-tests/`; each run keeps the 20 newest and
  removes older ones when it starts.
- Capture follows Python's `sys.stdout` and `sys.stderr` for the length of one check call,
  so two kinds of output escape it. A child process that writes straight to the inherited
  terminal handles reaches the terminal. A thread a check started that keeps writing after
  the check returned writes to the terminal too, and text such a thread writes into the
  capture after the check returned is not filed. Neither changes a result; keep a check's
  threads joined before it returns if their output matters.

Under a `FAIL` line the runner names what to look at:

```text
  FAIL  scenario  (412.3s)
        check:  _test_fact_selection > _fact_eviction_archive_and_dedupe
        where:  tests/checks/facts.py:362
        error:  AssertionError: an evicted fact is archived to fact_history.jsonl, not dropped: [...]
        rerun:  python tests/run.py --only fact-selection --traceback
```

- `check` is the chain of test functions, outermost first; the last one failed.
- `where` is the test line that failed: the assertion, or the call that raised.
- `raised` appears when the exception came from outside `tests/`, and names that line.
- `rerun` runs only the suite that holds the check, with the full traceback. Run it, fix,
  and run it again before the full suite. It keeps the failed run's options that change
  what a suite runs (`--update-artifacts`, `--update-manager`, `--update-report`,
  `--windows-observer-report`, `--tool-bin`), and for an opt-in suite the variables that
  enabled it (`WORKFLOW_E2E_SMOKE=1` for `e2e-smoke`, `WORKFLOW_CODEX_PROBE=1` and its
  model/version variables for `codex-write-probe`), written in POSIX `NAME=value` form.
- The scenario sequence's own steps are `_test_scenario_*` functions in
  `tests/scenario.py`, so a failure in one shows that step as its `check`, and progress
  names each step as it finishes. A step depends on what the steps before it built, so it
  has no smaller suite: its `rerun` is all of `scenario`. An assertion written directly in
  `run_tests` shows `check: run_tests`.

The same entry, with the error shortened, ends the output under `N of M suite(s) failed`.
`--keep-going` continues with the next suite after a failure, a suite that called
`sys.exit` included; Ctrl+C still ends the run and prints the summary. It cannot continue
inside `scenario`, whose later checks depend on the earlier ones. `python tests/run.py --list`
shows every suite name.

To try the installer or a workspace from the checkout, point every home at a temporary
directory so nothing reaches the real `~/.claude`, `~/.gemini` or user data directory:

```bash
export AGENT_HOME="$(mktemp -d)"
export EXOMA_HOME="$AGENT_HOME"   # separate line: in one export it would expand while still empty
uv run exoma install
uv run exoma init --work-dir "$(mktemp -d)"
```

`AGENT_HOME` redirects the install target and `EXOMA_HOME` the per-user data; their exact
behavior is in the [reference](reference.md#installer-details).

## Staging a release in agent-workflow

Before a version is tagged, agent-workflow runs its experiments and harnesses against the
release candidate rather than against the last published version:

1. Push the candidate to Exoma `main`, where CI (including the wheel install in the `dist`
   job) must be green.
2. In agent-workflow, point its Exoma dependency at that commit and run its staging suite,
   including the delegated end-to-end run that spends real provider quota.
3. Only then tag the release here ([RELEASE.md](../RELEASE.md), step 6b). The staging receipt
   in agent-workflow, with the GitHub release of the tag, carries the qualification evidence;
   a documentation-only commit after staging needs no re-staging
   ([Candidate and evidence](../RELEASE.md#candidate-and-evidence)).

This staging requirement is an engineering release gate under the
[Development and Research Relationship](#development-and-research-relationship).
Candidate compatibility, regression checks, delegated end-to-end coverage, and integrity
checks for research records maintained in agent-workflow remain required by the staging
procedure. Successful scientific validation or an answered research question is not a
prerequisite for implementing a change or accepting a release candidate. An Exoma feature
does not require its own research record; record-integrity checks apply to the records
maintained there. Direct implementation still follows applicable engineering planning,
user authorization, and verification requirements.

A failure found in staging is fixed in Exoma, never patched inside agent-workflow.

## Research boundary

Research records stay in agent-workflow. This repository carries no `docs/research/`; local
drafts may live in the git-ignored `docs/research-drafts/`, and tracked files never link
there.

## Reproducing the host checks

Install baseline and candidate separately under fresh temporary homes. Match host version,
model, project instructions, fixture origin, settings, and command arguments. On Claude, save
`/context` at startup and after the ready browser path. On OpenCode, inspect the actual
slash-command expansion and native skill tool results. Record which reference body was loaded,
the verdict, assertion coverage, and any compaction. Keep character counts separate from host
token measurements. Compare a ready run with setup and approval branches independently.

For Claude timeout calibration, use a scratch project and separate synthetic sessions. Run one
SessionStart command that exits immediately, one that sleeps beyond its one-second hook
timeout, and one interrupted before its deadline. Inspect only those fixture transcripts.
Record the host version, attachment type, boolean timeout flag and timestamp shape before
extending the supported schema. Exercise the reader with
`python tests/run.py --only claude-hook-timeouts --only session-retention`.

A paired Windows capture on 2026-11-22 used Claude Code 2.1.330, the same Sonnet model ID,
separate temporary installs, the same local two-step Chromium fixture, and deterministic
local model responses. Claude's own `/context` reported the following rounded estimates.
The configuration included the same 13.1k-token ancestor instruction file in both sessions.

| Checkpoint | Baseline `913c625` | W1 candidate based on `aba6587` |
| --- | ---: | ---: |
| Fresh session | 40.3k | 36.2k |
| After ready-path browser verification | 58.5k | 46.3k |

Both sessions loaded the browser core and exercised both fixture steps. The candidate loaded
zero continuation bodies. An OpenCode 1.19.3 run on the same candidate delivered the core
through the armed slash command, wrote the request and dispatched the runner, also with two
passing Chromium steps and zero continuation loads. These are host/fixture observations.
The scripted model responses do not measure production model choices or billed usage.

For conditional OpenCode browser branches, check the native skill result at the next model
request. The plugin checks the selected managed directory and the SHA-256 of the installed
reference. It rebuilds the response from that reference. A mismatch returns the incomplete
branch message and drops native attachments, output links and metadata.
