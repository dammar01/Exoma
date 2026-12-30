"""`python main.py` as a script, not as an imported module.

Written after `_browser_exit_commands` landed below the `if __name__ == "__main__":` block.
Every other check imports `main`, which skips that block entirely, so the whole suite
stayed green while every real CLI invocation printed its JSON and then died on a
`NameError` at the exit-code step. Only a subprocess runs the file the way users do.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from exoma import cli as main
from tests.checks.support import assert_true
from tests.checks.support import no_console

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "main.py"), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        **no_console(),
    )


def _check_command_help() -> None:
    for spelling in (("doctor", "--help"), ("--command", "doctor", "-h"), ("-c", "doctor", "--help"),
                     ("--command=doctor", "--help")):
        shown = _run_cli(*spelling)
        assert_true(shown.returncode == 0 and "usage: exoma doctor" in shown.stdout,
                    f"{spelling} shows doctor's help: {shown.stdout[:200]!r}")
        assert_true("--work-dir" in shown.stdout and "--job-id" not in shown.stdout
                    and "--poll-interval" not in shown.stdout, f"{spelling} lists doctor's options only")
    explore = _run_cli("explore", "--help").stdout
    assert_true("--prompt" in explore and "--job-id" not in explore, "explore lists the prompt options")
    init = _run_cli("init", "--help").stdout
    assert_true("--host" in init and "--model" not in init, "init lists --host")
    assert_true("usage: exoma inspect" in _run_cli("inspect", "--help").stdout, "inspect, parsed before the rest, names itself")
    provider = _run_cli("provider", "--help").stdout
    assert_true("--prompt-file" in provider and "PROVIDER|MODEL" in provider, "provider explains its own --prompt")
    missing = _run_cli("explore", "--prompt", "-h")
    assert_true(missing.returncode == 2 and "expected one argument" in missing.stderr, "a missing value stays a usage error")
    submit = _run_cli("submit", "--help")
    assert_true(submit.returncode == 0 and "Runtime command" in submit.stdout and "--job-command" in submit.stdout,
                "a runtime command keeps full help")
    overview = _run_cli("--help").stdout
    assert_true("facts" in overview, "facts is listed")

    from exoma import cli_help

    assert_true(set(cli_help.COMMAND_HELP) <= set(main.COMMANDS), "every described command exists")
    value = _run_cli("status", "--job-id", "none", "--prompt=--help")
    assert_true(json.loads(value.stdout)["status"] == "not_found", "--help inside a value is not a help request")


def _check_usage_errors() -> None:
    bare = _run_cli()
    assert_true(bare.returncode == 2 and not bare.stdout, "no command is a usage error")
    assert_true("Commands" in bare.stderr and "explore" in bare.stderr and "--poll-interval" not in bare.stderr,
                f"and shows the short overview: {bare.stderr[:200]!r}")
    for typed, meant in (("explor", "explore"), ("instal", "install"), ("job", "jobs")):
        typo = _run_cli(typed)
        assert_true(typo.returncode == 2 and f"unknown command '{typed}'. Did you mean '{meant}'?" in typo.stderr, typo.stderr)
    other = _run_cli("zzz")
    assert_true(other.returncode == 2 and "unknown command 'zzz'." in other.stderr and "Did you mean" not in other.stderr
                and "exoma --help" in other.stderr, other.stderr)
    version = _run_cli("version")
    assert_true(version.returncode == 2 and "Did you mean 'exoma --version'?" in version.stderr, version.stderr)
    option = _run_cli("--pretty")
    assert_true(option.returncode == 2 and "Traceback" not in option.stderr, "an option without a command stays a usage error")


def _check_read_only_startup() -> None:
    for args in (["--version"], ["-V"], ["install", "claude", "--no-input", "--dry-run"]):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, USERPROFILE=home, AGENT_HOME=home, EXOMA_HOME=home,
                       PYTHONPATH=str(REPO_ROOT / "src"))
            env.pop("CLAUDE_CONFIG_DIR", None)
            proc = subprocess.run([sys.executable, "-m", "exoma", *args], env=env, cwd=home,
                                  capture_output=True, timeout=60, **no_console())
            expected = b"DRY RUN" if args[0] == "install" else b"exoma "
            assert_true(proc.returncode == 0 and expected in proc.stdout, f"{args}: {proc.stderr!r}")
            assert_true(not any(Path(home).iterdir()), f"{args} must leave an empty home untouched")


def _check_browser_attach() -> None:
    import contextlib
    import io
    from unittest.mock import patch
    from exoma import check

    with tempfile.TemporaryDirectory() as tmp:
        jobs = check.JobManager(Path(tmp) / "jobs")
        for verdict, expected in (("pass", 0), ("fail", 2), ("incomplete", 2), (None, 0)):
            job = jobs.create_job("verify-browser", "check", "browser", tmp, None)
            meta = {"command": "verify", "verdict": verdict} if verdict else {"command": "verify-browser", "phase": "draft"}
            content = verdict or "draft"
            jobs.complete_job(job["job_id"], {"ok": True, "content": content, "meta": meta})
            for flags in ([], ["--wait"]):
                argv = ["exoma check", job["job_id"], "--result", *flags]
                with patch.object(check, "JOB_MANAGER", jobs), patch.object(sys, "argv", argv), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    code = check.main()
                assert_true(code == expected and out.getvalue() == content,
                            f"{argv} for {content}: exit {code}, output {out.getvalue()!r}")


def _test_cli_script_reaches_its_exit_code() -> None:
    _check_command_help()
    _check_usage_errors()
    _check_read_only_startup()
    _check_browser_attach()
    # `status` for a job that does not exist: no provider, no workspace write, and it still
    # travels the full print-then-exit path at the bottom of the `__main__` block.
    proc = _run_cli("--command", "status", "--job-id", "job_cli_probe_does_not_exist")
    assert_true(
        "Traceback" not in proc.stderr,
        f"the CLI must exit through its exit-code mapping, not an exception:\n{proc.stderr[-800:]}",
    )
    try:
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise AssertionError(f"stdout must end in one JSON result ({exc}): {proc.stdout[-400:]!r}")
    assert_true(
        payload.get("ok") is False and payload.get("status") == "not_found",
        f"an unknown job reports not_found: {payload}",
    )
    assert_true(
        proc.returncode == 1,
        f"a failed non-verify command exits 1, got {proc.returncode}",
    )

    # The mapping the script applies before exiting. Four shapes reach it: a foreground
    # draft, a foreground completed run, `await` (flat output) and `result` (nested output).
    ran = {"ok": True, "meta": {"command": "verify", "verdict": "pass"}}
    draft = {"ok": True, "meta": {"command": "verify-browser", "phase": "draft"}}
    cases = [
        (("verify-browser", draft, None), ("verify-browser", None), "a foreground draft keeps its own command"),
        (("verify-browser", ran, None), ("verify", None), "a foreground completed run exits like verify"),
        (("await", ran, "verify-browser"), ("await", "verify"), "await reads the flat output"),
        (("await", draft, "verify-browser"), ("await", "verify-browser"), "an awaited draft stays verify-browser"),
        (("result", {"ok": True, "status": "completed", "output": ran}, "verify-browser"), ("result", "verify"), "result reads the nested output"),
        (("explore", {"ok": True, "meta": {"command": "verify"}}, None), ("explore", None), "other commands pass through untouched"),
        (("await", ran, "explore"), ("await", "explore"), "a non-browser job passes through untouched"),
    ]
    for arguments, expected, label in cases:
        got = main._browser_exit_commands(*arguments)
        assert_true(got == expected, f"{label}: expected {expected}, got {got}")

    from exoma.core.evidence.result_shaping import archive_and_pointer_result

    with tempfile.TemporaryDirectory(prefix="exoma-cli-ptr-") as tmp:
        root = Path(tmp)
        (root / ".workflow").mkdir()
        art = root / ".workflow" / "data" / "sessions" / "s1" / "logs" / "p1" / "output.raw.md"
        art.parent.mkdir(parents=True)
        art.write_text("[EVIDENCE]\n" + "x" * 5000, encoding="utf-8")
        sample = {
            "ok": True,
            "content": "[EVIDENCE]\n" + "x" * 5000,
            "digest": {"summary": "big"},
            "evidence_ref": {"artifact_path": str(art)},
            "meta": {"prompt_id": "p1", "delegation": {"generation": "g1", "receipt": "r1", "command": "analyze"}},
        }
        full, ptr = archive_and_pointer_result(sample, project_root=root, session_id="s1", command="await")
        out_file = Path(ptr["output_path"])
        assert_true(
            out_file.is_file()
            and ptr["ok"] is True
            and ptr["receipt"] == "r1"
            and ptr["meta"]["delegation"]["receipt"] == "r1"
            and "content" not in ptr
            and len(json.dumps(ptr)) < 1024
            and json.loads(out_file.read_text(encoding="utf-8"))["digest"] == {"summary": "big"},
            f"path-only CLI pointer must stay compact and archive full JSON: {ptr}",
        )
        assert_true("verdict" not in ptr["meta"], "a non-verify pointer carries no verdict")
        # A completed verify is `ok: true` whatever it found; the pointer names the verdict
        # so `ok` is not read as a pass (the exit status is 2 for a non-pass verdict).
        verified = dict(sample, meta={**sample["meta"], "prompt_id": "p2", "verdict": "fail",
                                      "delegation": {"generation": "g2", "receipt": "r2", "command": "verify"}})
        _, verify_ptr = archive_and_pointer_result(verified, project_root=root, session_id="s1", command="await")
        assert_true(verify_ptr["ok"] is True and verify_ptr["meta"]["verdict"] == "fail",
                    f"a verify pointer carries its verdict beside ok: {verify_ptr}")
    _check_doctor_text()


def _check_doctor_text() -> None:
    import io
    from unittest.mock import patch

    from exoma.core.audit.diagnostics import doctor_text

    meta = {"status": "NOT_READY", "issues": ["a is missing"], "recommended_fixes": ["Run init first", "line one\nline two"],
            "doctor_report": None, "project_root": "/p"}
    assert_true(doctor_text({"ok": False, "meta": meta}) == (
        "NOT_READY  /p\n\nIssues\n  - a is missing\n\nRecommended fixes\n  1. Run init first\n  2. line one\n     line two\n"),
        doctor_text({"ok": False, "meta": meta}))
    ready = {**meta, "status": "READY", "issues": [], "recommended_fixes": [], "doctor_report": "/p/doctor.json"}
    assert_true(doctor_text({"ok": True, "meta": ready}) == "READY  /p\n\nFull report: /p/doctor.json\n", "no empty headings")

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def shown(stream, *extra: str) -> str:
        with patch.object(main, "run", return_value={"ok": False, "content": "x", "meta": meta}), patch.object(sys, "stdout", stream):
            try:
                main.main(["doctor", *extra])
            except SystemExit as exc:
                assert_true(exc.code == 1, f"NOT_READY exits 1, got {exc.code}")
        return stream.getvalue()

    assert_true(shown(Terminal()).startswith("NOT_READY  /p"), "a terminal gets text")
    for stream, extra in ((io.StringIO(), ()), (Terminal(), ("--pretty",))):
        assert_true(json.loads(shown(stream, *extra))["meta"]["status"] == "NOT_READY", "a pipe or --pretty gets JSON")
