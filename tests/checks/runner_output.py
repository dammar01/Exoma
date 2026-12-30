"""What `tests/run.py` prints when a suite fails: the check, the line, and how to rerun it.

A failing `assert_true` raises a bare AssertionError, and the default run is the one
`scenario` suite, so the exception alone names neither the check that broke nor where.
The traceback still knows both; this module reads them out of it.
"""

import json
import traceback
from pathlib import Path

from tests.checks.support import assert_true

TESTS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TESTS_DIR.parent
# Frames that are plumbing, not the check: the runner itself, the progress wrapper around
# each scenario check, and the assertion helper every check calls.
_PLUMBING = {TESTS_DIR / "run.py", TESTS_DIR / "progress.py", TESTS_DIR / "checks" / "support.py"}
# The scenario sequence both dispatches to checks and asserts inline. Its frame locates an
# inline assertion, but it is no check name and no rerun target: its suite is `scenario`.
_SEQUENCE = (TESTS_DIR / "scenario.py", "run_tests")
SUMMARY_ERROR_CHARS = 300
# Opt-in suites read these variables to decide what they run. A rerun without them would
# skip the very part that failed, so the ones set for the failed run lead its rerun.
RERUN_ENV = {
    "e2e-smoke": ("WORKFLOW_E2E_SMOKE",),
    "codex-write-probe": ("WORKFLOW_CODEX_PROBE", "WORKFLOW_CODEX_PROBE_MODEL", "WORKFLOW_CODEX_PROBE_VERSION"),
}


def _relative(filename: str) -> str:
    path = Path(filename).resolve()
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _is_test_frame(frame: traceback.FrameSummary) -> bool:
    path = Path(frame.filename).resolve()
    if TESTS_DIR not in path.parents or frame.name.startswith("<"):
        return False
    return path not in _PLUMBING


def _is_sequence(frame: traceback.FrameSummary) -> bool:
    return (Path(frame.filename).resolve(), frame.name) == _SEQUENCE


def rerun_command(suite: str, flags: tuple[str, ...] = (), environ=None) -> str:
    """The command that reruns `suite` the way it failed: the opt-in variables its run had
    set (`RERUN_ENV`, POSIX `NAME=value` form) and the run's own option flags."""
    environ = {} if environ is None else environ
    prefix = "".join(
        f"{name}={environ[name]} " for name in RERUN_ENV.get(suite, ()) if environ.get(name)
    )
    suffix = "".join(f" {flag}" for flag in flags)
    return f"{prefix}python tests/run.py --only {suite} --traceback{suffix}"


def failure_report(
    suite: str, exc: BaseException, suites: dict, *, flags: tuple[str, ...] = (), environ=None
) -> dict:
    """Name the failing check chain, the test line that failed, and a rerun command.

    `where` is the last line inside tests/ (the assertion, or the call into the runtime
    that raised), the scenario sequence's own line included; `raised` is added when the
    exception came from outside tests/. An assertion written inline in the sequence names
    `run_tests` as its check and reruns the suite that failed. `flags` and `environ` are
    the failed run's options and environment, carried into the rerun (`rerun_command`).
    """
    frames = traceback.extract_tb(exc.__traceback__)
    tests = [frame for frame in frames if _is_test_frame(frame)]
    chain = [frame.name for frame in tests if not _is_sequence(frame)]
    report = {
        "suite": suite,
        "check": " > ".join(chain) or (tests[-1].name if tests else suite),
        "where": f"{_relative(tests[-1].filename)}:{tests[-1].lineno}" if tests else "unknown",
        "error": f"{type(exc).__name__}: {exc}",
    }
    if frames and frames[-1] is not (tests[-1] if tests else None):
        last = frames[-1]
        if TESTS_DIR not in Path(last.filename).resolve().parents:
            report["raised"] = f"{_relative(last.filename)}:{last.lineno}"
    by_callable = {getattr(run, "__name__", ""): name for name, (run, _) in suites.items()}
    rerun_suite = next((by_callable[name] for name in chain if name in by_callable), suite)
    report["rerun"] = rerun_command(rerun_suite, flags, environ)
    return report


def failure_lines(report: dict) -> list[str]:
    """The block under a FAIL line: every field, the error in full."""
    keys = ("check", "where", "raised", "error", "rerun")
    indent = " " * 16  # continuation lines sit under the value column
    return [
        f"        {key + ':':<7} " + str(report[key]).replace("\n", "\n" + indent)
        for key in keys
        if key in report
    ]


def summary_lines(report: dict) -> list[str]:
    """The end-of-run entry: short, since verify keeps only the tail of test output."""
    error = " ".join(report["error"].split())
    if len(error) > SUMMARY_ERROR_CHARS:
        error = error[: SUMMARY_ERROR_CHARS - 3] + "..."
    check = report["check"].rsplit(" > ", 1)[-1]
    return [
        f"  - {report['suite']}: {check} at {report['where']}",
        f"      {error}",
        f"      rerun: {report['rerun']}",
    ]


def _runner_fixture_inner() -> None:
    assert_true(False, "the fixture fails here " + "x" * 600)


def _runner_fixture_outer() -> None:
    _runner_fixture_inner()


def _runner_fixture_runtime_error() -> None:
    json.loads("{")


def _caught(function) -> BaseException:
    try:
        function()
    except BaseException as exc:  # noqa: BLE001 — the fixture always raises
        return exc
    raise AssertionError(f"{function.__name__} did not raise")


def _as_test_file(name: str, source: str) -> dict:
    """Run `source` as if it were tests/<name>, so its frames carry that file and line."""
    namespace = {"assert_true": assert_true, "_runner_fixture_outer": _runner_fixture_outer}
    exec(compile(source, str(TESTS_DIR / name), "exec"), namespace)  # noqa: S102 — fixed fixture text
    return namespace


# The runner catches a suite's exception in tests/run.py, which is plumbing; a catch here
# would add its own frame to the chain.
_RUNNER = _as_test_file(
    "run.py",
    "def catch(function):\n"
    "    try:\n"
    "        function()\n"
    "    except BaseException as exc:\n"
    "        return exc\n",
)


def _check_sequence_failures_are_located() -> None:
    """An assertion inline in scenario.run_tests is located on its own line; a check it
    dispatches to keeps its own name and its own suite."""
    inline = _as_test_file(
        "scenario.py",
        "def run_tests():\n"
        "    assert_true(False, 'first line\\nsecond line')\n",
    )
    report = failure_report("scenario", _RUNNER["catch"](inline["run_tests"]), {"scenario": (inline["run_tests"], "")})
    assert_true(
        report["where"] == "tests/scenario.py:2"
        and report["check"] == "run_tests"
        and report["rerun"] == "python tests/run.py --only scenario --traceback"
        and "raised" not in report,
        f"an inline scenario assertion names run_tests and its scenario.py line: {report}",
    )
    error_line = next(line for line in failure_lines(report) if line.lstrip().startswith("error:"))
    assert_true(
        error_line.endswith("first line\n" + " " * 16 + "second line"),
        f"a multi-line error continues under the value column: {error_line!r}",
    )

    stepped = _as_test_file(
        "scenario.py",
        "def _test_scenario_step(work_dir):\n"
        "    assert_true(False, 'step failed')\n"
        "def run_tests():\n"
        "    _test_scenario_step('dir')\n",
    )
    report = failure_report("scenario", _RUNNER["catch"](stepped["run_tests"]), {"scenario": (stepped["run_tests"], "")})
    assert_true(
        report["check"] == "_test_scenario_step"
        and report["where"] == "tests/scenario.py:2"
        and report["rerun"] == "python tests/run.py --only scenario --traceback",
        f"a sequence step names itself as the check and reruns all of scenario: {report}",
    )

    nested = _as_test_file("scenario.py", "def run_tests():\n    _runner_fixture_outer()\n")
    suites = {"scenario": (nested["run_tests"], ""), "outer-suite": (_runner_fixture_outer, "")}
    report = failure_report("scenario", _RUNNER["catch"](nested["run_tests"]), suites)
    assert_true(
        report["check"] == "_runner_fixture_outer > _runner_fixture_inner"
        and report["where"] == f"tests/checks/runner_output.py:{_runner_fixture_inner.__code__.co_firstlineno + 1}"
        and report["rerun"] == "python tests/run.py --only outer-suite --traceback",
        f"the sequence frame is neither part of the check chain nor the rerun target: {report}",
    )


def _check_progress_reports_checks_and_silence() -> None:
    """Progress names each finished check and a silent one, writes only to its own stream,
    wraps a check once, puts it back, and stays out of a failure's check chain."""
    import io
    import sys
    import threading
    import types

    from tests.progress import Progress

    def _test_quick():
        return "value"

    def _test_slow():
        threading.Event().wait(0.3)

    def _test_broken():
        assert_true(False, "broken check")

    module = types.ModuleType("fake_sequence")
    module._test_quick, module._test_slow, module._test_broken = _test_quick, _test_slow, _test_broken
    module.helper = _test_quick
    stream = io.StringIO()
    progress = Progress(stream=stream, heartbeat_seconds=0.05)
    progress.start("fake", "a fake sequence")
    progress.wrap(module)
    nested = Progress(stream=io.StringIO(), heartbeat_seconds=0)
    nested.wrap(module)
    wrapped_once = getattr(module._test_quick, "_progress_original", None) is _test_quick
    swapped, saved = io.StringIO(), sys.stdout
    sys.stdout = swapped
    try:
        value = module._test_quick()
        module._test_slow()
        broken = _RUNNER["catch"](module._test_broken)
    finally:
        sys.stdout = saved
        nested.stop()
        still_wrapped = hasattr(module._test_quick, "_progress_original")
        progress.stop()

    text = stream.getvalue()
    assert_true(
        "  ..  start  fake: a fake sequence\n" in text
        and "  ..  _test_quick  (" in text
        and "still running: _test_slow" in text
        and "_test_broken  (" not in text,
        f"progress names the suite, each finished check, and a check that has gone quiet: {text!r}",
    )
    assert_true(
        value == "value" and swapped.getvalue() == "",
        f"a wrapped check returns its value, and progress never writes to a swapped sys.stdout: {swapped.getvalue()!r}",
    )
    assert_true(
        wrapped_once and still_wrapped
        and module._test_quick is _test_quick and module._test_broken is _test_broken
        and module.helper is _test_quick
        and not progress._thread.is_alive(),
        "a check is wrapped once, a nested Progress leaves the outer wrapping alone, and stop restores it all",
    )
    report = failure_report("fake", broken, {})
    assert_true(
        report["check"] == "_test_broken",
        f"the progress wrapper is plumbing, not part of the check chain: {report}",
    )


def _check_capture_files_output_and_replays_failure() -> None:
    """A passing check's own output goes to the run log, not the terminal; a failing
    check's output is replayed on the terminal; a check's inner redirect still works."""
    import io
    import shutil
    import sys
    import tempfile
    import types
    from contextlib import redirect_stdout

    from tests.progress import Progress

    def _test_noisy():
        print("  FAIL     delegated commands  - deliberate error path")
        print("PROBLEM expected by this check", file=sys.stderr)

    def _test_own_redirect():
        with redirect_stdout(io.StringIO()) as own:
            print("kept by the check")
        return own.getvalue()

    def _test_silent():
        return None

    def _test_failing():
        print("context before the failure")
        assert_true(False, "failing check")

    module = types.ModuleType("fake_sequence")
    for check in (_test_noisy, _test_own_redirect, _test_silent, _test_failing):
        setattr(module, check.__name__, check)
    folder = Path(tempfile.mkdtemp(prefix="runner-capture-"))
    log_path = folder / "nested" / "run.log"
    stream = io.StringIO()
    progress = Progress(stream=stream, heartbeat_seconds=0, log_path=log_path)
    progress.start("fake", "a fake sequence")
    progress.wrap(module)
    real_stdout, real_stderr = sys.stdout, sys.stderr
    terminal = io.StringIO()
    sys.stdout = sys.stderr = terminal
    try:
        module._test_noisy()
        inner = module._test_own_redirect()
        module._test_silent()
        failed = _RUNNER["catch"](module._test_failing)
        suite_value = progress.call("standalone", lambda: print("suite noise") or "done")
    finally:
        sys.stdout, sys.stderr = real_stdout, real_stderr
        progress.stop()
    try:
        log = log_path.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    shown = stream.getvalue()

    assert_true(
        terminal.getvalue() == "" and "deliberate error path" not in shown and "PROBLEM" not in shown,
        f"a passing check's own output reaches neither the terminal nor the progress stream: {terminal.getvalue()!r} {shown!r}",
    )
    assert_true(
        "=== _test_noisy (ok, " in log
        and "deliberate error path" in log and "PROBLEM expected by this check" in log
        and "suite noise" in log and "_test_silent" not in log,
        f"the run log files each check's output under its name and skips silent checks: {log!r}",
    )
    assert_true(
        "  ..  _test_noisy  (" in shown and ", output in log)" in shown
        and "  ..  _test_silent  (0.0s)\n" in shown,
        f"the progress line says when a check wrote output: {shown!r}",
    )
    assert_true(
        inner == "kept by the check\n" and suite_value == "done",
        f"a check's own redirect still receives its text, and a captured suite returns its value: {inner!r}",
    )
    assert_true(
        isinstance(failed, AssertionError)
        and "  ..  output of _test_failing:\n        context before the failure\n" in shown
        and "=== _test_failing (failed, " in log,
        f"a failing check's output is replayed on the terminal and logged as failed: {shown!r}",
    )


def _check_rerun_carries_opt_in_env_and_flags() -> None:
    """An opt-in suite's rerun keeps the variables that made it run, and every rerun keeps
    the failed run's option flags; a plain suite's rerun is unchanged."""
    environ = {"WORKFLOW_E2E_SMOKE": "1", "WORKFLOW_CODEX_PROBE": "", "UNRELATED": "x"}
    assert_true(
        rerun_command("e2e-smoke", (), environ)
        == "WORKFLOW_E2E_SMOKE=1 python tests/run.py --only e2e-smoke --traceback",
        f"an opt-in suite reruns with its variable: {rerun_command('e2e-smoke', (), environ)}",
    )
    assert_true(
        rerun_command("codex-write-probe", (), environ)
        == "python tests/run.py --only codex-write-probe --traceback",
        "an unset or empty opt-in variable is not invented for the rerun",
    )
    flags = ("--update-artifacts handoff", '--update-report "C:/run reports/r.json"')
    assert_true(
        rerun_command("self-update", flags, environ)
        == 'python tests/run.py --only self-update --traceback --update-artifacts handoff '
           '--update-report "C:/run reports/r.json"',
        f"the run's flags follow the rerun: {rerun_command('self-update', flags, environ)}",
    )
    report = failure_report(
        "e2e-smoke", _caught(_runner_fixture_outer), {}, flags=("--tool-bin bin",), environ=environ
    )
    assert_true(
        report["rerun"] == "WORKFLOW_E2E_SMOKE=1 python tests/run.py --only e2e-smoke --traceback --tool-bin bin",
        f"failure_report builds its rerun the same way: {report}",
    )


def _run_main(argv: list[str], suites: dict) -> tuple[int, str]:
    """Run tests/run.py's main() over fixture suites; return its exit code and output."""
    import io
    import sys
    from contextlib import redirect_stderr, redirect_stdout

    import tests.run as runner

    saved_argv, saved_suites = sys.argv, runner.SUITES
    out = io.StringIO()
    sys.argv, runner.SUITES = ["run.py", *argv], suites
    try:
        with redirect_stdout(out), redirect_stderr(out):
            code = runner.main()
    finally:
        sys.argv, runner.SUITES = saved_argv, saved_suites
    return code, out.getvalue()


def _fixture_noisy_failure() -> None:
    print("context the failing suite printed")
    assert_true(False, "fixture suite fails")


def _check_main_names_the_run_log_on_failure() -> None:
    """A failed run names its log before the summary, even under --quiet, and the log holds
    the failing suite's output; with --show-output there is no log to name."""
    import re

    code, text = _run_main(["--only", "fx-fail", "--quiet"], {"fx-fail": (_fixture_noisy_failure, "fixture")})
    named = re.search(r"^check output log: (.+\.log)$", text, re.MULTILINE)
    assert_true(code == 1 and named is not None, f"a failed --quiet run names its log: {text!r}")
    log = Path(named.group(1))
    assert_true(
        log.is_file() and "=== fx-fail (failed, " in log.read_text(encoding="utf-8")
        and "context the failing suite printed" in log.read_text(encoding="utf-8")
        and text.index("check output log:") < text.index("suite(s) failed:"),
        f"the named log holds the failed suite's output, named before the summary: {text!r}",
    )
    code, text = _run_main(
        ["--only", "fx-fail", "--quiet", "--show-output"], {"fx-fail": (_fixture_noisy_failure, "fixture")}
    )
    assert_true(
        code == 1 and "check output log:" not in text and "context the failing suite printed" in text,
        f"--show-output prints the output live and names no log: {text!r}",
    )


def _check_attempted_suites() -> None:
    """The summary and the quality record cover exactly the calls made, including Ctrl+C."""
    import tempfile

    from exoma.core.evidence.contracts import QUALITY_STREAM_NAME
    from exoma.core.workspace.workspace_paths import data_dir

    ran: list[str] = []

    def _fixture_interrupt() -> None:
        ran.append("fx-interrupt")
        raise KeyboardInterrupt

    def _fixture_exit() -> None:
        ran.append("fx-exit")
        raise SystemExit(3)

    def _fixture_after() -> None:
        ran.append("fx-after")

    suites = {
        "fx-exit": (_fixture_exit, "fixture"),
        "fx-interrupt": (_fixture_interrupt, "fixture"),
        "fx-after": (_fixture_after, "fixture"),
    }
    for selected, keep_going, attempted, failed in (
        (["fx-exit", "fx-after"], False, ["fx-exit"], ["fx-exit"]),
        (["fx-exit", "fx-interrupt", "fx-after"], True, ["fx-exit", "fx-interrupt"], ["fx-exit", "fx-interrupt"]),
        (["fx-exit", "fx-after"], True, ["fx-exit", "fx-after"], ["fx-exit"]),
        (["fx-after", "fx-after"], False, ["fx-after", "fx-after"], []),
    ):
        ran.clear()
        with tempfile.TemporaryDirectory(prefix="runner-record-") as root:
            args = ["--record", root, "--quiet", "--show-output"]
            if keep_going:
                args.append("--keep-going")
            for name in selected:
                args.extend(("--only", name))
            code, text = _run_main(args, suites)
            row = json.loads((data_dir(Path(root)) / QUALITY_STREAM_NAME).read_text(encoding="utf-8"))
        summary = (f"{len(failed)} of {len(attempted)} suite(s) failed:" if failed
                   else f"tests: success ({len(attempted)} suite(s))")
        assert_true(
            code == int(bool(failed)) and ran == attempted and text.count(summary) == (2 if failed else 1)
            and all(f"FAIL  {name}" in text for name in failed)
            and all(name not in text for name in selected[len(attempted):])
            and row["kind"] == "tests" and row["ok"] is (not failed)
            and row["suites"] == attempted and row["failed"] == failed,
            f"summary and record follow attempted suites: {args} {ran} {row} {text!r}",
        )


def _check_run_logs_are_pruned() -> None:
    """Only the newest run logs stay in the temp folder; other files are left alone."""
    import os
    import shutil
    import tempfile

    from tests.run import _prune_run_logs

    folder = Path(tempfile.mkdtemp(prefix="runner-logs-"))
    try:
        for index in range(5):
            log = folder / f"run-{index}.log"
            log.write_text("x", encoding="utf-8")
            os.utime(log, (1_000_000 + index, 1_000_000 + index))
        (folder / "notes.txt").write_text("kept", encoding="utf-8")
        _prune_run_logs(folder, keep=2)
        left = sorted(path.name for path in folder.iterdir())
        assert_true(
            left == ["notes.txt", "run-3.log", "run-4.log"],
            f"pruning keeps the newest logs and touches nothing else: {left}",
        )
        _prune_run_logs(folder / "missing", keep=2)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _test_runner_failure_report() -> None:
    here = "tests/checks/runner_output.py"
    assert_line = _runner_fixture_inner.__code__.co_firstlineno + 1
    suites = {"scenario": (lambda: None, ""), "outer-suite": (_runner_fixture_outer, "")}

    report = failure_report("scenario", _caught(_runner_fixture_outer), suites)
    assert_true(
        report["check"] == "_caught > _runner_fixture_outer > _runner_fixture_inner",
        f"the check chain runs from the outermost test function to the failing one: {report}",
    )
    assert_true(
        report["where"] == f"{here}:{assert_line}" and "raised" not in report,
        f"where is the assertion's own line, not the assert helper's: {report}",
    )
    assert_true(
        report["rerun"] == "python tests/run.py --only outer-suite --traceback",
        f"a check that is its own suite is rerun on its own: {report}",
    )

    alone = failure_report("scenario", _caught(_runner_fixture_outer), {"scenario": suites["scenario"]})
    assert_true(
        alone["rerun"] == "python tests/run.py --only scenario --traceback",
        f"a check with no suite of its own reruns the suite that failed: {alone}",
    )

    summary = summary_lines(report)
    assert_true(
        summary[0] == f"  - scenario: _runner_fixture_inner at {here}:{assert_line}"
        and len(summary[1]) <= SUMMARY_ERROR_CHARS + 6 and summary[1].endswith("...")
        and summary[2].endswith(report["rerun"]),
        f"the summary names the failing function and line, cuts the error, ends on the rerun: {summary}",
    )
    block = failure_lines(report)
    assert_true(
        [line.split()[0] for line in block] == ["check:", "where:", "error:", "rerun:"]
        and "x" * 600 in block[2],
        f"the block under FAIL keeps the full error: {block}",
    )

    raised = failure_report("scenario", _caught(_runner_fixture_runtime_error), suites)
    runtime_line = _runner_fixture_runtime_error.__code__.co_firstlineno + 1
    assert_true(
        raised["where"] == f"{here}:{runtime_line}"
        and raised.get("raised", "").rsplit(":", 1)[0].endswith("json/decoder.py")
        and raised["error"].startswith("JSONDecodeError"),
        f"an error from outside tests/ keeps the test line and adds where it was raised: {raised}",
    )

    _check_sequence_failures_are_located()
    _check_progress_reports_checks_and_silence()
    _check_capture_files_output_and_replays_failure()
    _check_rerun_carries_opt_in_env_and_flags()
    _check_main_names_the_run_log_on_failure()
    _check_attempted_suites()
    _check_run_logs_are_pruned()
