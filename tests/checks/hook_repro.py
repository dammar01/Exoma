"""The hook failures reproduced on 2026-10-20, replayed through the real launchers (DEC-068).

Each block names the finding it pins (A-K in DEC-068) and fails on the hooks as they were
before that record: a payload past Windows' 32767-character environment limit crashed every
hook (A); a /branch session shared its parent's runtime state (B, C); the gate armed on
sentences, pasted text and unknown prompt sources (H) and refused skill reads, verify's diff
and multi-line runner tasks it was meant to pass (F, G); `git.exe commit` skipped approval
(J); and the launchers chose their own Python (K). The status-guard cases live with the
other hook contracts in hook_contract.py.

Called from hook_contract._test_hooks_run_through_their_launchers, so it runs wherever the
launcher contracts run. Needs bash (Git Bash on Windows), as those do.
"""

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tests.checks.support import assert_true, make_workspace
from exoma.utils import osutil
from tests.checks.support import no_console

HOOKS = Path(__file__).resolve().parents[2] / "src" / "exoma" / "_bundle" / "config" / "hosts" / "claude" / "hooks"
BIG = 40_000  # past the 32767-character limit Windows puts on one environment variable


class _Repro:
    """A throwaway home and project; every hook run as Claude Code runs it."""

    def __init__(self, bash: str):
        self.bash = bash
        self.base = Path(tempfile.mkdtemp(prefix="hook-repro-"))
        self.home = self.base / "home"
        self.project = self.base / "project"
        self.outside = self.base / "outside"
        (self.home / ".claude" / "skills").mkdir(parents=True)
        (self.home / ".claude" / "skills" / "analyze.md").write_text("# Skill: analyze\n", encoding="utf-8")
        make_workspace(self.project)
        self.outside.mkdir()
        (self.outside / ".git").mkdir()
        self.hooks = HOOKS

    def close(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)

    def env(self, **extra) -> dict:
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
               "AGENT_HOME": str(self.home), **extra}
        for key in ("WORKFLOW_LOCAL_MODE", "CLAUDE_HOOK_RAW", "CLAUDE_CONFIG_DIR"):
            env.pop(key, None)
        return env

    def run(self, hook: str, payload=None, raw: bytes | None = None, **env) -> tuple[int, str, str]:
        data = raw if raw is not None else json.dumps(payload).encode("utf-8")
        done = subprocess.run([self.bash, str(self.hooks / f"{hook}.sh")], input=data, capture_output=True,
                              env=self.env(**env), timeout=60, **no_console())
        return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")

    def bind(self, sid: str, source: str = "startup") -> str:
        self.run("session-bind", {"session_id": sid, "cwd": str(self.project), "source": source,
                                  "hook_event_name": "SessionStart"})
        registry = json.loads((self.home / ".claude" / "session_registry.json").read_text(encoding="utf-8"))
        return registry[sid]["main_session_id"]

    def runtime(self, main_id: str) -> Path:
        return self.project / ".workflow" / "data" / "sessions" / main_id / "runtime"

    def prompt(self, sid: str, text: str, **extra) -> tuple[int, str, str]:
        return self.run("intent-gate-set", {"session_id": sid, "cwd": str(self.project),
                                            "hook_event_name": "UserPromptSubmit", "prompt": text, **extra})

    def tool(self, sid: str, hook: str, name: str, tool_input: dict) -> int:
        return self.run(hook, {"session_id": sid, "cwd": str(self.project), "hook_event_name": "PreToolUse",
                               "tool_name": name, "tool_input": tool_input})[0]

    def arm(self, main_id: str, command: str) -> None:
        self.runtime(main_id).mkdir(parents=True, exist_ok=True)
        (self.runtime(main_id) / "delegated.marker").write_text(
            json.dumps({"command": command, "set_at": "2099-01-01T00:00:00+00:00"}), encoding="utf-8")


def _payload_size(r: _Repro) -> None:
    """A: no payload size crashes a hook, and the gates still decide on big payloads."""
    m = r.bind("a1")
    code, _, err = r.run("task-events", {"session_id": "a1", "cwd": str(r.project), "hook_event_name": "PostToolUse",
                                         "tool_name": "Edit", "tool_input": {"file_path": str(r.project / "x.py"),
                                                                             "old_string": "x" * BIG, "new_string": "y"}})
    assert_true(code == 0 and "Traceback" not in err, f"A: a {BIG}-character Edit payload runs task-events: {code} {err[-200:]!r}")
    r.prompt("a1", "/.execute -y\n\n<pasted_content>" + "x" * BIG + "</pasted_content>")
    assert_true((r.runtime(m) / "execute.token").is_file(), "A: `/.execute -y` beside a big paste still writes execute.token")
    # Outside the root and outside temp (which the root check allows); nothing is written.
    elsewhere = Path(r.base.anchor) / "hook-repro-not-a-project" / "big.txt"
    code = r.tool("a1", "execution-gate", "Write", {"file_path": str(elsewhere), "content": "x" * BIG})
    assert_true(code == 2, f"A: a big Write outside the root is still refused, not failed open: {code}")
    (r.runtime(m) / "execute.token").unlink()
    r.prompt("a1", "/.execute -y Á")  # UTF-8 0xC3 0x81: 0x81 has no cp1252 character
    assert_true((r.runtime(m) / "execute.token").is_file(), "A: stdin is read as UTF-8 whatever the console code page is")


def _fork_isolation(r: _Repro) -> None:
    """B, C: a fork is its own session; one window's prompt cannot clear the other's approval."""
    parent = r.bind("b1")
    fork = r.bind("b2", source="fork")
    assert_true(fork != parent, "B: a fork gets its own MAIN_SESSION_ID")
    r.prompt("b2", "/.commit")
    r.prompt("b1", "hanya fitur besar, untuk perbaikan bisa di skip")
    r.prompt("b2", "yes")
    code = r.tool("b2", "execution-gate", "Bash", {"command": "git commit -q -F msg.txt"})
    assert_true(code == 0, f"C: the parent's prompt leaves the fork's commit approval alone: {code}")


def _commit_strict(r: _Repro) -> None:
    """D (kept strict by decision) and J."""
    r.bind("d1")
    r.prompt("d1", "/.commit")
    r.prompt("d1", "saes")
    r.prompt("d1", "yes")
    code = r.tool("d1", "execution-gate", "Bash", {"command": "git commit -m x"})
    assert_true(code == 2, f"D: any other prompt between /.commit and yes withdraws the approval: {code}")
    for command in ("git.exe commit -m x", '"C:/Program Files/Git/cmd/git.exe" commit -m x'):
        code = r.tool("d1", "execution-gate", "Bash", {"command": command})
        assert_true(code == 2, f"J: `{command}` needs approval like `git commit`: {code}")


def _skill_and_task_reads(r: _Repro) -> None:
    """F, G: what the gate exists to let through while armed."""
    m = r.bind("f1")
    r.arm(m, "analyze")
    skill = r.home / ".claude" / "skills" / "analyze.md"
    spellings = [str(skill), skill.as_posix(), "~/.claude/skills/analyze.md"]
    if osutil.IS_WINDOWS:
        posix = skill.as_posix()
        spellings.append(f"/{posix[0].lower()}{posix[2:]}")
    for path in spellings:
        assert_true(r.tool("f1", "intent-gate-check", "Read", {"file_path": path}) == 0, f"F: Read of the skill as {path!r} passes")
    for command in ("cat ~/.claude/skills/analyze.md", f"cat '{skill.as_posix()}'", f"Get-Content '{skill}'"):
        assert_true(r.tool("f1", "intent-gate-check", "Bash", {"command": command}) == 0, f"F: `{command}` passes")
    (r.project / "src.py").write_text("x = 1\n", encoding="utf-8")
    for command in (f"cat '{(r.project / 'src.py').as_posix()}'", "cat ~/.claude/skills/../settings.json",
                    "cat ~/.claude/skills/analyze.md | head"):
        assert_true(r.tool("f1", "intent-gate-check", "Bash", {"command": command}) == 2, f"F: `{command}` is still gated")

    tasks = Path(tempfile.mkdtemp(prefix="claude-hook-repro-")) / "s1" / "tasks"
    try:
        tasks.mkdir(parents=True)
        (tasks / "b1.output").write_text("{}", encoding="utf-8")
        (tasks.parent / "other.output").write_text("{}", encoding="utf-8")
        output = tasks / "b1.output"
        assert_true(r.tool("f1", "intent-gate-check", "Read", {"file_path": str(output)}) == 0,
                    "G: Read of a background task's output passes")
        assert_true(r.tool("f1", "intent-gate-check", "Bash", {"command": f"cat '{output.as_posix()}'"}) == 0,
                    "G: cat of a background task's output passes")
        assert_true(r.tool("f1", "intent-gate-check", "Read", {"file_path": str(tasks.parent / "other.output")}) == 2,
                    "G: an .output file outside a tasks/ folder is still gated")
    finally:
        shutil.rmtree(tasks.parent.parent, ignore_errors=True)

    # Delegated session logs (result.json / output.raw.md) pass Read & cat once returned,
    # while runtime/ files, wrong sessions, traversal, and running phase stay gated.
    out_sid = "output-read"
    out_main = r.bind(out_sid)
    r.prompt(out_sid, "/.analyze check output")
    logs_dir = r.project / ".workflow" / "data" / "sessions" / out_main / "logs" / "p1"
    logs_dir.mkdir(parents=True, exist_ok=True)
    res_json = logs_dir / "result.json"
    raw_md = logs_dir / "output.raw.md"
    res_json.write_text('{"ok": true}', encoding="utf-8")
    raw_md.write_text("[EVIDENCE]\n", encoding="utf-8")
    rt_dir = r.project / ".workflow" / "data" / "sessions" / out_main / "runtime"
    marker_file = rt_dir / "delegated.marker"
    marker_data = json.loads(marker_file.read_text(encoding="utf-8"))
    marker_file.write_text(json.dumps({**marker_data, "phase": "running", "generation": "g1"}), encoding="utf-8")
    assert_true(
        r.tool(out_sid, "intent-gate-check", "Read", {"file_path": str(res_json)}) == 2,
        "H: reading result.json while job is actively running stays gated",
    )
    marker_file.write_text(json.dumps({**marker_data, "phase": "returned", "generation": "g1"}), encoding="utf-8")
    assert_true(
        r.tool(out_sid, "intent-gate-check", "Read", {"file_path": str(res_json)}) == 0
        and r.tool(out_sid, "intent-gate-check", "Read", {"file_path": str(raw_md)}) == 0
        and r.tool(out_sid, "intent-gate-check", "Bash", {"command": f"cat '{res_json.as_posix()}'"}) == 0,
        "H: reading completed session result.json and output.raw.md passes Read and cat",
    )
    other_logs = r.project / ".workflow" / "data" / "sessions" / "other_session" / "logs" / "p1"
    other_logs.mkdir(parents=True, exist_ok=True)
    (other_logs / "result.json").write_text("{}", encoding="utf-8")
    assert_true(
        r.tool(out_sid, "intent-gate-check", "Read", {"file_path": str(other_logs / "result.json")}) == 2
        and r.tool(out_sid, "intent-gate-check", "Read", {"file_path": str(logs_dir / ".." / ".." / "runtime" / "delegated.marker")}) == 2,
        "H: other session logs and runtime traversal remain gated",
    )


def _commit_runner_data(r: _Repro) -> None:
    """Commit text in an evidence task is data; shell execution and test tasks are not."""
    sid = "commit-data"
    main = r.bind(sid)
    r.prompt(sid, "explain changes")
    base = f"'{Path(r.bash).as_posix()}' '{r.project.as_posix()}/.workflow/run.sh'"
    for tool in ("Bash", "PowerShell"):
        runner = ("& " if tool == "PowerShell" else "") + base
        literal = 'python -c "print(\'git commit\')"'
        assert_true(r.tool(sid, "execution-gate", tool, {"command": literal}) == 0,
                    f"{tool}: a literal Python print passes through the real launcher")
        for command in (
            literal + "; git commit -m x",
            literal + " | git commit -m x",
            'python -c "print(\'$(git commit)\')"',
            'python -c "print(\'git commit\'); __import__(\'os\').system(\'git commit\')"',
        ):
            assert_true(r.tool(sid, "execution-gate", tool, {"command": command}) == 2,
                        f"{tool}: a mention never exempts execution: {command!r}")
        for op in ("plan", "analyze", "explore", "verify"):
            command = f"{runner} {op} --session '{main}' --task 'Explain git commit\n$(git commit); | &'"
            code = r.tool(sid, "execution-gate", tool, {"command": command})
            assert_true(code == 0, f"{tool} recognizes task data in a plain {op} runner call: {code}")
        file_call = f"{runner} plan --task-file 'notes git commit.txt' --session '{main}'"
        assert_true(r.tool(sid, "execution-gate", tool, {"command": file_call}) == 0,
                    "an evidence task-file name does not execute its contents")
        data = f"{runner} plan --session '{main}' --task 'git commit'"
        for command in (data + "; git commit -m x", data + "\ngit commit -m x", data + " | git commit -m x",
                        f"{runner} test --session '{main}' --task 'git commit -m x'",
                        data + " --task-file duplicate", data + " --session duplicate",
                        f"'{Path(r.bash).as_posix()}' '.workflow/run.sh' plan --session '{main}' --task 'git commit'",
                        f"{runner} plan 'git commit' '{main}'", 'bash -c "git commit -m x"'):
            assert_true(r.tool(sid, "execution-gate", tool, {"command": command}) == 2,
                        f"execution or an unsupported runner form still needs commit approval: {command!r}")


def _runner_and_verify_lanes(r: _Repro) -> None:
    """G: the runner with a multi-line task, and verify's file-name diff as models write it."""
    m = r.bind("g1")
    root = r.project.as_posix()
    r.arm(m, "plan")
    task = "Susun rencana.\n\nKEPUTUSAN:\nA. pakai $VAR; tanpa | pipe"
    code = r.tool("g1", "intent-gate-check", "Bash", {"command": f"bash '{root}/.workflow/run.sh' plan '{task}' '{m}'"})
    assert_true(code == 0, f"G: a runner call whose single-quoted task spans lines passes: {code}")
    code = r.tool("g1", "intent-gate-check", "Bash", {"command": f"bash '{root}/.workflow/run.sh' plan 'x'\ncat secrets '{m}'"})
    assert_true(code == 2, f"G: a newline outside quotes still ends the command and is refused: {code}")
    r.arm(m, "verify")
    outside = r.outside.as_posix()
    for command, want in ((f"cd '{root}' && git diff --name-only", 0), (f"git -C '{root}' diff --stat", 0),
                          (f"cd '{outside}' && git diff --name-only", 2), (f"git -C '{outside}' diff --stat", 2),
                          (f"cd '{root}' && git diff", 2), (f"cd '{root}' && cat src.py", 2)):
        code = r.tool("g1", "intent-gate-check", "Bash", {"command": command})
        assert_true(code == want, f"G: `{command}` under verify -> {want}, got {code}")


def _explicit_arming(r: _Repro) -> None:
    """H: only a command the user named arms the gate; the rest gets a hint."""
    m = r.bind("h1")
    marker = r.runtime(m) / "delegated.marker"
    for text in ("terkait playwright ini, sebelumnya saya menggunakan celery, apakah tetap menggunakan celery ini?",
                 "saat saya analisa, ada titik dimana terlogout tetapi arahnya membaik",
                 '<pasted_content id="1">\n/.analyze ini dulu, lalu commit\n</pasted_content>'):
        _, out, _ = r.prompt("h1", text)
        assert_true(not marker.exists(), f"H: {text[:40]!r} arms nothing")
        assert_true(not (r.runtime(m) / "commit.marker").exists(), f"H: {text[:40]!r} approves no commit")
    _, out, _ = r.prompt("h1", "saat saya analisa, ada titik dimana terlogout")
    assert_true("[INTENT HINT]" in out, f"H: a sentence that resembles a command gets a hint: {out[:160]!r}")
    r.prompt("h1", "<command-message>.analyze</command-message>\n<command-name>/.analyze</command-name>\n<command-args>x</command-args>")
    assert_true(marker.is_file() and json.loads(marker.read_text(encoding="utf-8"))["command"] == "analyze",
                "H: the slash-command payload arms the gate")

    r.prompt("h1", "analisa ulang dan commit", source="future_host_source")
    assert_true(not (r.runtime(m) / "commit.marker").exists(), "H: an unknown source approves a commit only from the prompt's start")
    r.prompt("h1", "commit perubahan ini", source="future_host_source")
    assert_true((r.runtime(m) / "commit.marker").is_file(), "H: an unknown source still counts as the user's")
    seen = json.loads((r.home / ".claude" / "prompt-sources.json").read_text(encoding="utf-8"))
    assert_true(seen.get("future_host_source", {}).get("count") == 2, f"H: unknown sources are counted: {seen}")

    (r.project / ".workflow" / "config.json").write_text(
        json.dumps({"policies": {"prompt_sources": {"host": ["future_host_source"]}}}), encoding="utf-8")
    r.prompt("h1", "/.execute -y", source="future_host_source")
    assert_true(not (r.runtime(m) / "execute.token").exists(), "H: a source the project names as host approves nothing")
    (r.project / ".workflow" / "config.json").write_text("{}", encoding="utf-8")


def _git_bash_env() -> None:
    """I: Windows installs name Git Bash to Claude Code; the user's own value wins."""
    from exoma.installer import settings as installer_settings
    from exoma.installer.base import Plan

    env = installer_settings._git_bash_env()
    if osutil.IS_WINDOWS and osutil.find_bash():
        value = env.get(installer_settings.GIT_BASH_ENV)
        assert_true(value and os.path.isfile(value), f"I: Windows settings carry {installer_settings.GIT_BASH_ENV}: {env}")
    else:
        assert_true(env == {}, f"I: no Git Bash variable off Windows: {env}")
    template = {"env": {installer_settings.GIT_BASH_ENV: "C:/Git/bin/bash.exe"}}
    merged, added = installer_settings._merge_env({"env": {"MINE": "1"}}, template, Plan())
    assert_true(added == [installer_settings.GIT_BASH_ENV] and merged["MINE"] == "1", f"I: a missing key is added beside the user's: {merged}")
    merged, added = installer_settings._merge_env({"env": {installer_settings.GIT_BASH_ENV: "D:/mine/bash.exe"}}, template, Plan())
    assert_true(merged is None and added == [], "I: the user's own Git Bash path is kept")


def _pin_beside_settings(r: _Repro) -> None:
    """K: the pin lands beside the settings.json being written, never in the real home."""
    from exoma.installer import settings as installer_settings
    from exoma.installer.base import Plan

    real_pin = osutil.pinned_python_path()
    existed = real_pin.exists()
    dest = r.base / "claude-dir" / "settings.json"
    installer_settings._pin_python(dest, Plan(), True, r.base / "backup")
    pin = dest.parent / "hooks" / osutil.PINNED_PYTHON_FILE
    assert_true(pin.read_text(encoding="utf-8").strip() == Path(sys.executable).as_posix(),
                f"K: the pin is written beside the target settings.json: {pin}")
    assert_true(real_pin.exists() == existed, f"K: installing elsewhere leaves {real_pin} as it was")


def _pinned_python(r: _Repro) -> None:
    """K: the launcher runs the interpreter install.py pinned, PATH or no PATH."""
    hooks = r.base / "hooks"
    shutil.copytree(HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__"))
    r.hooks = hooks
    try:
        bare_path = str(Path(r.bash).parent)  # bash itself, no python beside it
        start = {"session_id": "k1", "cwd": str(r.project), "source": "startup", "hook_event_name": "SessionStart"}
        _, out, _ = r.run("session-bind", start, PATH=bare_path)
        if "MAIN_SESSION_ID=" not in out:  # the bash folder has no python: the case this pins
            (hooks / osutil.PINNED_PYTHON_FILE).write_text(Path(sys.executable).as_posix() + "\r\n", encoding="utf-8")
            _, out, _ = r.run("session-bind", start, PATH=bare_path)
            assert_true("MAIN_SESSION_ID=" in out, f"K: the pinned interpreter runs with no python on PATH: {out[:160]!r}")
    finally:
        r.hooks = HOOKS
    pin = osutil.pinned_python_path(r.home)
    pin.parent.mkdir(parents=True, exist_ok=True)
    pin.write_text(sys.executable + "\n", encoding="utf-8")
    assert_true(osutil.pinned_python(r.home) == sys.executable, "K: the generated scripts read the same pin")
    pin.write_text(str(r.base / "gone" / "python.exe"), encoding="utf-8")
    assert_true(osutil.pinned_python(r.home) is None, "K: a pin naming a missing interpreter is ignored")


def _pin_follows_agent_home(r: _Repro) -> None:
    """K: the pin is read from AGENT_HOME, where an install into AGENT_HOME wrote it (CASE-029)."""
    saved = os.environ.get("AGENT_HOME")
    os.environ["AGENT_HOME"] = str(r.home)
    try:
        assert_true(osutil.pinned_python_path() == r.home / ".claude" / "hooks" / osutil.PINNED_PYTHON_FILE,
                    f"K: the pin lookup follows AGENT_HOME: {osutil.pinned_python_path()}")
    finally:
        if saved is None:
            os.environ.pop("AGENT_HOME", None)
        else:
            os.environ["AGENT_HOME"] = saved
    assert_true(osutil.agent_home() == (Path(saved).expanduser() if saved else Path.home()),
                "K: without the override the lookup is the user's home again")


def _policy_helper_missing(r: _Repro) -> None:
    """A partial install stays fail-open, with a minimal execution-gate warning and row."""
    m = r.bind("p1")
    hooks = r.base / "hooks-no-policy"
    shutil.copytree(HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__", "workflow_policy.py"))
    r.hooks = hooks
    log_path = r.home / ".claude" / "hook-errors.log"
    before = log_path.read_text(encoding="utf-8").count("--- ") if log_path.exists() else 0
    try:
        code, _, _ = r.prompt("p1", "/.analyze why")
        assert_true(code == 0 and not (r.runtime(m) / "delegated.marker").exists(),
                    f"partial install: intent-gate-set arms nothing and exits 0, got {code}")
        code, out, err = r.run("execution-gate", {
            "session_id": "p1", "cwd": str(r.project), "hook_event_name": "PreToolUse",
            "tool_name": "Write", "tool_input": {"file_path": str(r.outside / "x.txt"), "content": "x"}})
        assert_true(code == 0, f"partial install: execution-gate fails open, got {code}")
        try:
            message = json.loads(out).get("systemMessage", "")
        except ValueError:
            message = ""
        assert_true("[EXECUTION GATE: unavailable]" in message and "helper_unavailable" in message,
                    f"partial install: the fail-open is announced, not silent: {out!r}")
        assert_true("Traceback" not in err, f"partial install: no traceback on the fail-open path: {err!r}")
        skips = r.home / ".claude" / "gate-skips.jsonl"
        rows = [json.loads(line) for line in skips.read_text(encoding="utf-8").splitlines()]
        assert_true(any(row.get("reason") == "helper_unavailable" and row.get("root_digest") for row in rows),
                    "a missing helper still records an attributable fallback observation")
        assert_true(str(r.project) not in skips.read_text(encoding="utf-8"),
                    "emergency logging does not expose the raw project path")
        prior = skips.read_text(encoding="utf-8")
        code, out, err = r.run("execution-gate", {"cwd": str(r.outside), "session_id": "outside",
                                                 "tool_name": "Write", "tool_input": {}})
        assert_true(code == 0 and not out.strip() and skips.read_text(encoding="utf-8") == prior,
                    "a missing helper does not produce false warnings in non-Exoma projects: "
                    f"exit {code}, stdout {out[-400:]!r}, stderr {err[-400:]!r}")
        code, _, _ = r.run("status-guard", {"session_id": "p1", "cwd": str(r.project), "hook_event_name": "Stop"})
        assert_true(code == 0, f"partial install: status-guard fails open, got {code}")
        after = log_path.read_text(encoding="utf-8").count("--- ") if log_path.exists() else 0
        assert_true(after == before, "partial install: a missing helper is not logged as a hook crash")
    finally:
        r.hooks = HOOKS


def _exit_codes(r: _Repro) -> None:
    """A hook exiting anything but 0 or 2 is failed open and logged, not shown as an error."""
    hooks = r.base / "hooks-exit"
    shutil.copytree(HOOKS, hooks, ignore=shutil.ignore_patterns("__pycache__"))
    r.hooks = hooks
    try:
        stop = {"session_id": "x", "cwd": str(r.project), "hook_event_name": "Stop"}
        log_path = r.home / ".claude" / "hook-errors.log"
        before = log_path.read_text(encoding="utf-8").count("--- ") if log_path.exists() else 0
        for body, label in (("import sys\nsys.exit(3)\n", "exit 3"), ("import sys\nsys.exit('broken')\n", "a message exit"),
                            ("raise RuntimeError('boom')\n", "an exception")):
            (hooks / "status-guard.py").write_text(body, encoding="utf-8")
            code, _, _ = r.run("status-guard", stop)
            assert_true(code == 0, f"escalation: {label} fails open with 0, got {code}")
        log = log_path.read_text(encoding="utf-8")
        assert_true(log.count("--- ") - before == 3 and "boom" in log, f"escalation: each failure is logged in ~/.claude: {log[-300:]!r}")
        assert_true(not (hooks / "hook-errors.log").exists(), "escalation: nothing is logged beside the hook scripts")
        (hooks / "status-guard.py").write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
        assert_true(r.run("status-guard", stop)[0] == 2, "escalation: exit 2 still blocks")
    finally:
        r.hooks = HOOKS


def _registry_concurrency(r: _Repro) -> None:
    """Sessions starting together all keep their binding, round after round (a lock that gave
    up on Windows' busy-delete PermissionError lost bindings only some of the time)."""
    lock = r.home / ".claude" / "session_registry.json.lock"
    for rnd in range(3):
        sids = [f"r{rnd}c{i}" for i in range(8)]
        procs = []
        for sid in sids:
            payload = json.dumps({"session_id": sid, "cwd": str(r.project), "source": "startup",
                                  "hook_event_name": "SessionStart"}).encode("utf-8")
            p = subprocess.Popen([r.bash, str(HOOKS / "session-bind.sh")], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=r.env(), **no_console())
            procs.append((p, payload))
        for p, payload in procs:
            p.communicate(payload, timeout=60)
        registry = json.loads((r.home / ".claude" / "session_registry.json").read_text(encoding="utf-8"))
        missing = [sid for sid in sids if sid not in registry]
        assert_true(not missing, f"escalation: concurrent session starts lose no binding (round {rnd}); missing {missing}")
        assert_true(not lock.exists(), "escalation: the registry lock is released")

    # A lock someone else holds now is left alone; one left by a dead holder is broken.
    lock.write_text("foreign-live", encoding="ascii")
    r.bind("held")
    assert_true(lock.read_text(encoding="ascii") == "foreign-live", "escalation: a bind never removes a live lock it does not own")
    registry = json.loads((r.home / ".claude" / "session_registry.json").read_text(encoding="utf-8"))
    assert_true("held" in registry, "escalation: past the wait a bind goes ahead unlocked")
    old = time.time() - 60
    os.utime(lock, (old, old))
    r.bind("stale")
    assert_true(not lock.exists(), "escalation: a lock left by a dead holder is broken and the new one released")


def _runner_symlink(r: _Repro) -> None:
    """A run.sh that links outside the project is not the runner."""
    m = r.bind("s1")
    r.arm(m, "plan")
    elsewhere = r.outside / "run.sh"
    elsewhere.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    link = r.project / ".workflow" / "run.sh"
    link.unlink()
    try:
        os.symlink(elsewhere, link)
    except (OSError, NotImplementedError):
        link.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        print("  hook-repro: symlinks not permitted here; runner-symlink case skipped")
        return
    try:
        code = r.tool("s1", "intent-gate-check", "Bash", {"command": f"bash '{link.as_posix()}' plan 'x' '{m}'"})
        assert_true(code == 2, f"escalation: a runner symlinked outside the project is refused: {code}")
    finally:
        link.unlink()
    link.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    code = r.tool("s1", "intent-gate-check", "Bash", {"command": f"bash '{link.as_posix()}' plan 'x' '{m}'"})
    assert_true(code == 0, f"escalation: the project's own runner still passes: {code}")


def _link_dir(link: Path, target: Path) -> bool:
    """A directory junction on Windows (no privilege needed), a symlink elsewhere."""
    try:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True,
                           capture_output=True, **no_console())
        else:
            os.symlink(target, link, target_is_directory=True)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def _workspace_roots(r: _Repro) -> None:
    """Which folder is an Exoma workspace, and which one a session is bound to."""
    from exoma._bundle.config.hosts.claude.hooks import workflow_policy as wp

    base = r.base / "roots"
    repo = make_workspace(base / "repo")
    (repo / ".git").mkdir()
    sub = repo / "packages" / "api"
    sub.mkdir(parents=True)
    nested = repo / "vendor" / "lib"
    (nested / ".git").mkdir(parents=True)
    stray = base / "stray"
    (stray / ".workflow" / "data" / "sessions").mkdir(parents=True)

    same = lambda a, b: a is not None and Path(a).resolve() == Path(b).resolve()
    assert_true(wp.is_workspace(str(repo)) and not wp.is_workspace(str(stray)), "a folder with only data/ is no workspace")
    assert_true(same(wp.workspace_root(str(sub)), repo), "a subfolder belongs to the workspace above it")
    assert_true(wp.workspace_root(str(nested)) is None, "the search stops at another repository")
    assert_true(same(wp.bound_root({"cwd": str(sub)}, None), repo), "an entry bound to a subfolder resolves to the workspace")
    assert_true(same(wp.bound_root({"cwd": str(stray)}, None), stray), "without a workspace the bound cwd stays")
    for name in wp.WORKSPACE_FILES:
        only = base / f"only-{name}"
        (only / ".workflow").mkdir(parents=True)
        (only / ".workflow" / name).write_text("broken", encoding="utf-8")
        assert_true(wp.is_workspace(str(only)), f"{name} alone still marks a workspace")
    # execution-gate repeats the names for an install whose workflow_policy cannot be imported.
    names = [ast.literal_eval(node.value)
             for node in ast.parse((HOOKS / "execution-gate.py").read_text(encoding="utf-8")).body
             if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "WORKSPACE_FILES"]
    assert_true(names == [wp.WORKSPACE_FILES], f"execution-gate's fallback names the same files: {names}")

    # A linked folder belongs where it points, not to the folders above the link.
    pkg = base / "other" / "pkg"
    pkg.mkdir(parents=True)
    (base / "other" / ".git").mkdir()
    out_of_workspace, into_workspace = repo / "link", base / "alias"
    if not (_link_dir(out_of_workspace, pkg) and _link_dir(into_workspace, sub)):
        print("  hook-repro: no symlink or junction could be made; linked-folder cases skipped")
        return
    assert_true(wp.workspace_root(str(out_of_workspace)) is None,
                "a link out of a workspace does not inherit its gate")
    assert_true(same(wp.bound_root({"cwd": str(out_of_workspace)}, None), pkg),
                "and the bound folder stays the linked one")
    assert_true(same(wp.workspace_root(str(into_workspace)), repo),
                "a link into a workspace belongs to that workspace")
    for sid, link, expected in (("link-out", out_of_workspace, pkg), ("link-in", into_workspace, repo)):
        _, out, _ = r.run("session-bind", {"session_id": sid, "cwd": str(link), "source": "startup",
                                           "hook_event_name": "SessionStart"})
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        root_line = next(l for l in context.splitlines() if l.startswith("MAIN_SESSION_PROJECT_ROOT="))
        assert_true(root_line.split("=", 1)[1] == os.path.realpath(expected), f"{sid} binds the real folder: {root_line}")


def _subfolder_session_stays_guarded(r: _Repro) -> None:
    sub = r.project / "packages" / "api"
    sub.mkdir(parents=True)
    at = lambda hook, **p: r.run(hook, {"session_id": "sub1", "cwd": str(sub), **p})
    _, out, _ = at("session-bind", source="startup", hook_event_name="SessionStart")
    context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    root_line = next(l for l in context.splitlines() if l.startswith("MAIN_SESSION_PROJECT_ROOT="))
    assert_true(Path(root_line.split("=", 1)[1]) == r.project.resolve(), f"the binding names the workspace root: {root_line}")
    commit = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "git commit -m x"})
    assert_true(at("execution-gate", **commit)[0] == 2, "an unrequested commit is refused before any prompt")
    at("intent-gate-set", prompt="hello", hook_event_name="UserPromptSubmit")
    assert_true(at("execution-gate", **commit)[0] == 2, "and after an ordinary prompt")
    at("intent-gate-set", prompt="commit this", hook_event_name="UserPromptSubmit")
    assert_true(at("execution-gate", **commit)[0] == 0, "the user's own request passes")
    assert_true(not (sub / ".workflow").exists(), "no workspace appears in the subfolder")
    # A registry written by an older release still names the subfolder.
    path = r.home / ".claude" / "session_registry.json"
    registry = json.loads(path.read_text(encoding="utf-8"))
    registry["sub1"]["cwd"] = str(sub)
    path.write_text(json.dumps(registry), encoding="utf-8")
    at("intent-gate-set", prompt="hello again", hook_event_name="UserPromptSubmit")
    assert_true(at("execution-gate", **commit)[0] == 2, "an older subfolder binding is still guarded")
    main = registry["sub1"]["main_session_id"]
    r.arm(main, "explore")
    code = at("intent-gate-check", hook_event_name="PreToolUse", tool_name="Grep", tool_input={"pattern": "x"})[0]
    assert_true(code == 2, f"an older subfolder binding still meets the armed gate: {code}")
    (r.runtime(main) / "execution.json").write_text(
        json.dumps({"status": "implemented", "plan_id": "p1", "verification": "not_run"}), encoding="utf-8")
    _, out, _ = at("status-guard", hook_event_name="Stop", last_assistant_message="[EXECUTION RESULT]\nstatus: done")
    assert_true("STATUS GUARD" in out, f"and the status guard: {out[:200]!r}")
    # A session the registry does not know is recorded against the workspace above its folder.
    skips = r.home / ".claude" / "gate-skips.jsonl"
    skips.unlink(missing_ok=True)
    r.run("intent-gate-set", {"session_id": "sub-unbound", "cwd": str(sub), "prompt": "/.explore x",
                              "hook_event_name": "UserPromptSubmit"})
    rows = [json.loads(line) for line in skips.read_text(encoding="utf-8").splitlines()] if skips.exists() else []
    assert_true([(row["reason"], Path(row["root"])) for row in rows] == [("session_not_bound", r.project.resolve())],
                f"the unarmed command is recorded against the workspace: {rows}")


def _telemetry_follows_the_binding(r: _Repro) -> None:
    """task-events records into the workspace the gates guard, never one around another repository."""
    outer = make_workspace(r.base / "telemetry" / "outer")
    (outer / ".git").mkdir()
    sub = outer / "packages" / "api"
    sub.mkdir(parents=True)
    nested = outer / "vendor" / "lib"
    (nested / ".git").mkdir(parents=True)
    # A workspace of its own that has no data/ yet: still not the outer one's business.
    fresh = outer / "vendor" / "fresh"
    (fresh / ".workflow").mkdir(parents=True)
    (fresh / ".workflow" / "config.json").write_text("{}", encoding="utf-8")
    stream = outer / ".workflow" / "data" / "tasks.jsonl"

    def edit(sid: str, cwd: Path, target: Path, bind: bool = True) -> list[str]:
        """The edit paths the outer workspace holds after one Edit; its stream starts empty."""
        stream.unlink(missing_ok=True)
        if bind:
            r.run("session-bind", {"session_id": sid, "cwd": str(cwd), "source": "startup",
                                   "hook_event_name": "SessionStart"})
        code, _, err = r.run("task-events", {"session_id": sid, "cwd": str(cwd), "hook_event_name": "PostToolUse",
                                             "tool_name": "Edit", "tool_input": {"file_path": str(target)}})
        assert_true(code == 0 and "Traceback" not in err, f"task-events exits 0 for {sid}: {code} {err[-200:]!r}")
        rows = stream.read_text(encoding="utf-8").splitlines() if stream.exists() else []
        return [json.loads(row)["path"] for row in rows]

    def cases(tag: str) -> None:
        for bind in (True, False):
            name = f"{tag}-{'bound' if bind else 'unbound'}"
            rows = edit(f"{name}-sub", sub, sub / "a.py", bind)
            assert_true(rows == ["packages/api/a.py"], f"{name}: a subfolder session records in its workspace: {rows}")
            rows = edit(f"{name}-nested", nested, nested / "a.py", bind)
            assert_true(rows == [], f"{name}: a nested repository records nothing in the outer workspace: {rows}")

    cases("telemetry")
    rows = edit("telemetry-fresh", fresh, fresh / "a.py")
    assert_true(rows == [] and not (fresh / ".workflow" / "data" / "tasks.jsonl").exists(),
                f"a nested workspace without data/ records nowhere: {rows}")
    # The binding decides, not where the shell went: the session is still the outer one's.
    r.run("session-bind", {"session_id": "telemetry-cd", "cwd": str(outer), "source": "startup",
                           "hook_event_name": "SessionStart"})
    rows = edit("telemetry-cd", nested, nested / "a.py", bind=False)
    assert_true(rows == ["vendor/lib/a.py"], f"a session that moved into a nested repository keeps its workspace: {rows}")

    alias = r.base / "telemetry" / "alias"
    if _link_dir(alias, outer):
        rows = edit("telemetry-link", alias, alias / "packages" / "api" / "a.py")
        assert_true(rows == ["packages/api/a.py"], f"an edit named through a link to the project is recorded: {rows}")
        rows = edit("telemetry-link", alias, alias / ".workflow" / "config.json")
        assert_true(rows == [], f"and .workflow/ stays excluded through it: {rows}")
    else:
        print("  hook-repro: no symlink or junction could be made; linked telemetry cases skipped")

    # Without the shared helper the hook walks up itself, under the same boundary.
    r.hooks = r.base / "hooks-telemetry-no-policy"
    shutil.copytree(HOOKS, r.hooks, ignore=shutil.ignore_patterns("__pycache__", "workflow_policy.py"))
    try:
        cases("partial")
    finally:
        r.hooks = HOOKS


def _foreign_project_is_left_alone(r: _Repro) -> None:
    """A repository that never used Exoma: nothing written, nothing refused."""
    repo = r.base / "foreign"
    (repo / ".git").mkdir(parents=True)
    at = lambda hook, **p: r.run(hook, {"session_id": "f1", "cwd": str(repo), **p})
    commit = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "git commit -m x"})
    init = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "exoma init --work-dir ."})
    at("session-bind", source="startup", hook_event_name="SessionStart")
    for text in ("hello, fix the typo", "commit this", "/.execute -y", "/.explore where is auth?"):
        at("intent-gate-set", prompt=text, hook_event_name="UserPromptSubmit")
        assert_true(not (repo / ".workflow").exists(), f"{text!r} creates no .workflow/")
        assert_true(at("execution-gate", **commit)[0] == 0, f"after {text!r} a commit passes")
        assert_true(at("intent-gate-check", **init)[0] == 0, f"after {text!r} exoma init passes")


def _stray_workspace_is_inert(r: _Repro) -> None:
    """The folder earlier releases left behind, with a marker still armed in it."""
    repo = r.base / "stray"
    (repo / ".git").mkdir(parents=True)
    at = lambda hook, **p: r.run(hook, {"session_id": "s1", "cwd": str(repo), **p})
    at("session-bind", source="startup", hook_event_name="SessionStart")
    registry = json.loads((r.home / ".claude" / "session_registry.json").read_text(encoding="utf-8"))
    runtime = repo / ".workflow" / "data" / "sessions" / registry["s1"]["main_session_id"] / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "delegated.marker").write_text(json.dumps({"command": "explore", "set_at": "2099-01-01T00:00:00+00:00"}), encoding="utf-8")
    before = sorted(p.name for p in runtime.iterdir())
    for hook, command in (("intent-gate-check", "ls"), ("execution-gate", "git commit -m x")):
        code = at(hook, hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": command})[0]
        assert_true(code == 0, f"{hook} ignores a folder that is no workspace")
    assert_true(sorted(p.name for p in runtime.iterdir()) == before, "and writes nothing into it")
    at("task-events", hook_event_name="PostToolUse", tool_name="Edit", tool_input={"file_path": str(repo / "x.py")})
    assert_true(not (repo / ".workflow" / "data" / "tasks.jsonl").exists(), "task-events records nothing there")
    (runtime / "execution.json").write_text(
        json.dumps({"status": "implemented", "plan_id": "p1", "verification": "not_run"}), encoding="utf-8")
    _, out, _ = at("status-guard", hook_event_name="Stop", last_assistant_message="[EXECUTION RESULT]\nstatus: done")
    assert_true(not out.strip(), f"status-guard says nothing there: {out[:200]!r}")


def _workspace_without_runner(r: _Repro) -> None:
    repo = make_workspace(r.base / "norunner")
    (repo / ".workflow" / "run.sh").unlink()
    at = lambda hook, **p: r.run(hook, {"session_id": "n1", "cwd": str(repo), **p})
    at("session-bind", source="startup", hook_event_name="SessionStart")
    _, out, _ = at("intent-gate-set", prompt="/.explore x", hook_event_name="UserPromptSubmit")
    assert_true(".workflow/run.sh is missing" in out and "/.init" in out, f"the agent is told what to run: {out[:200]!r}")
    shell = lambda c: dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": c})
    assert_true(at("intent-gate-check", **shell("exoma init --work-dir ."))[0] == 0, "init is not blocked")
    assert_true(at("execution-gate", **shell("git commit -m x"))[0] == 2, "the commit gate stays on")


def check_repro_matrix() -> None:
    bash = osutil.find_bash()
    if not bash:
        print("  hook-repro: no bash on this machine, skipped (the launchers need it)")
        return
    r = _Repro(bash)
    # Running the shipped hooks must leave nothing behind in dist/ (a log written beside the
    # scripts once landed in the bundle and its manifest).
    shipped = {p.name for p in HOOKS.iterdir() if p.name != "__pycache__"}
    try:
        _payload_size(r)
        _fork_isolation(r)
        _commit_strict(r)
        _commit_runner_data(r)
        _skill_and_task_reads(r)
        _runner_and_verify_lanes(r)
        _explicit_arming(r)
        _git_bash_env()
        _pinned_python(r)
        _pin_follows_agent_home(r)
        _policy_helper_missing(r)
        _exit_codes(r)
        _registry_concurrency(r)
        _runner_symlink(r)
        _pin_beside_settings(r)
        _workspace_roots(r)
        _subfolder_session_stays_guarded(r)
        _telemetry_follows_the_binding(r)
        _foreign_project_is_left_alone(r)
        _stray_workspace_is_inert(r)
        _workspace_without_runner(r)
        left = {p.name for p in HOOKS.iterdir() if p.name != "__pycache__"} - shipped
        assert_true(not left, f"running the hooks wrote into src/exoma/_bundle/config/hosts/claude/hooks: {sorted(left)}")
    finally:
        r.close()
