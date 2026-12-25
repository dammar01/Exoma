"""`python main.py` as a script, not as an imported module.

Written after `_browser_exit_commands` landed below the `if __name__ == "__main__":` block.
Every other check imports `main`, which skips that block entirely, so the whole suite
stayed green while every real CLI invocation printed its JSON and then died on a
`NameError` at the exit-code step. Only a subprocess runs the file the way users do.
"""

import json
import subprocess
import sys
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


def _test_cli_script_reaches_its_exit_code() -> None:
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

    import tempfile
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
