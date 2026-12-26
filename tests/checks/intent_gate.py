"""The intent gate's SET side, run as shipped.

intent-gate-set once read the prompt from `user_prompt`, a field Claude Code never sends (it
sends `prompt`), so the runtime gate never armed. It must also leave alone every turn the user
did not write (DEC-045, DEC-059). Pinned on the real scripts: each hook's .py directly, and its
bash launcher as Claude Code runs it (Git Bash on Windows).
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.checks.support import assert_true, make_workspace
from exoma.utils.osutil import find_bash
from tests.checks.support import no_console

HOOKS = Path(__file__).resolve().parents[2] / "src" / "exoma" / "_bundle" / "config" / "hosts" / "claude" / "hooks"


def _hook_runners(stem: str) -> list[tuple[str, list[str]]]:
    runners = [("py", [sys.executable, str(HOOKS / f"{stem}.py")])]
    bash = find_bash()
    if bash:
        runners.append(("sh", [bash, str(HOOKS / f"{stem}.sh")]))
    return runners


def _runners() -> list[tuple[str, list[str]]]:
    return _hook_runners("intent-gate-set")


def _test_intent_gate_reads_the_prompt_field() -> None:
    _check_collection_boundary()
    _check_returned_result_reads()
    _check_prompt_field()
    _check_subagent_stays_gated()
    _check_verify_lane()
    _check_skill_read_lane()
    _check_precision_read_lane()


def _check_collection_boundary() -> None:
    from unittest.mock import patch
    from exoma._bundle.config.hosts.claude.hooks import workflow_policy as policy
    from exoma.core.runtime.scripts import _build_run_scripts

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # The first replacement can conflict with a reader holding the old
        # marker open. The second call must replace it with the new command.
        policy.set_delegated_marker("plan", tmp, {})
        replace = policy.os.replace
        attempts = []

        def busy_once(source, target):
            attempts.append(target)
            if len(attempts) == 1:
                raise PermissionError("fixture reader still holds marker")
            return replace(source, target)

        with patch.object(policy.os, "replace", side_effect=busy_once):
            policy.set_delegated_marker("analyze", tmp, {})
        assert_true(len(attempts) == 2 and policy.delegation_marker(tmp)["command"] == "analyze",
                    "temporary replacement conflict preserves the new prompt selection")
        generated = dict(_build_run_scripts(root))[root / ".workflow/run.sh"]
        assert_true('rm -f "$MK"' not in generated, "launch preserves the collection gate")
        gate = _ArmedGate("collection", [sys.executable, str(HOOKS / "intent-gate-check.py")])
        try:
            target = gate.project / "one-line.py"
            target.write_text("x = 1\n", encoding="utf-8")
            for phase in ("armed", "selected", "running", "returned"):
                marker = {"command": "analyze", "set_at": "now", "generation": "request-a", "phase": phase}
                record = gate.runtime / ("delegated.marker" if phase == "armed" else "delegation.json")
                record.write_text(json.dumps(marker), encoding="utf-8")
                gate.expect("Read", {"file_path": str(target)}, 2, f"no project read in {phase}")
                if phase != "armed":
                    policy.set_delegated_marker(None, str(gate.runtime), {})
                    assert_true(policy.delegation_marker(gate.runtime) == marker, "steering preserves selected job")
        finally:
            gate.close()


def _check_returned_result_reads() -> None:
    """A returned result is read, not waited for; a shell read of it matches a Read.

    In v1.3.0 every phase after `selected` answered "Wait for the original runner", so an
    agent holding a terminal pointer kept retrying `delegate-result`, and `tail`/`head` of
    the same result.json a Read could open were refused as a bulk gather."""
    from exoma._bundle.config.hosts.claude.hooks import workflow_policy as policy

    runner = "bash '/p/.workflow/run.sh'"
    returned = policy.collection_guidance(
        {"command": "plan", "generation": "gen-1", "phase": "returned", "receipt": "secret-receipt"}, runner, "main_x")
    assert_true("Wait for the original runner" not in returned and "delegate-ack" in returned
                and "output_path" in returned and "secret-receipt" not in returned
                and "delegate-result --session 'main_x' --task 'gen-1'" in returned,
                f"a returned result names the read and the acknowledgement, never the receipt: {returned}")
    running = policy.collection_guidance({"command": "plan", "generation": "gen-1", "phase": "running"}, runner, "main_x")
    assert_true(running.startswith("Wait for the original runner"), f"a running job still waits: {running}")

    for command, path in (("tail -n 25 'C:/t/a.output'", "C:/t/a.output"), ("head -c 4000 /t/a.json", "/t/a.json"),
                          ("tail -20 /t/a.json", "/t/a.json"), ("cat /t/a.json", "/t/a.json")):
        assert_true(policy.shell_read_one(command) == path, f"one-file read is recognised: {command}")
    for command in ("tail -f /t/a.json", "tail -n 5 /t/a /t/b", "python -c 'print(1)'", "grep -v x /t/a.json",
                    "head -n 5 /t/a.json | wc -l", "tail -n $N /t/a.json"):
        assert_true(policy.shell_read_one(command) is None, f"not a one-file read: {command}")

    with tempfile.TemporaryDirectory() as tmp:
        root = (Path(tmp) / "project").resolve()
        session = root / ".workflow" / "data" / "sessions" / "main_x"
        rt_dir = session / "runtime"
        result = session / "logs" / "run-1" / "result.json"
        rt_dir.mkdir(parents=True)
        result.parent.mkdir(parents=True)
        result.write_text('{"ok": true}', encoding="utf-8")
        ctx = {"root": root.as_posix(), "home": str(Path.home()), "rt_dir": str(rt_dir), "limit": None,
               "is_bash": lambda word: word == "bash", "host_read": lambda path: False,
               "expected_session": "main_x"}
        tail = f"tail -n 40 '{result.as_posix()}'"
        marker = {"command": "plan", "generation": "gen-1", "phase": "returned"}
        assert_true(policy.preflight_refusal("shell", "", tail, marker, ctx) is None
                    and policy.preflight_refusal("read", str(result), "", marker, ctx) is None,
                    "after return, tail of this session's result.json passes like a Read")
        running = dict(marker, phase="running")
        assert_true(policy.preflight_refusal("shell", "", tail, running, ctx) == "preflight",
                    "while the job runs, its result is still not read")
        script = f"python -c 'print(open(\"{result.as_posix()}\").read())'"
        assert_true(policy.preflight_refusal("shell", "", script, marker, ctx) == "preflight",
                    "an interpreter is never a read, even of the returned result")


def _check_prompt_field() -> None:
    for label, command in _runners():
        base = Path(tempfile.mkdtemp(prefix=f"gate-set-{label.replace(':', '-')}-"))
        try:
            home, project = base / "home", base / "project"
            (home / ".claude").mkdir(parents=True)
            make_workspace(project)
            registry = {"c1": {"main_session_id": "m1", "cwd": str(project)}}
            (home / ".claude" / "session_registry.json").write_text(json.dumps(registry), encoding="utf-8")
            payload = json.dumps({
                "session_id": "c1", "cwd": str(project),
                "hook_event_name": "UserPromptSubmit", "prompt": "/.plan add a feature",
            })
            env = {
                **os.environ, "HOME": str(home), "USERPROFILE": str(home),
                # What the bash wrapper hands its embedded python.
                "CLAUDE_HOOK_RAW": payload, "HOOK_DIR": str(HOOKS),
            }
            subprocess.run(command, input=payload, text=True, env=env, capture_output=True, timeout=60, **no_console())
            marker = project / ".workflow" / "data" / "sessions" / "m1" / "runtime" / "delegated.marker"
            assert_true(marker.is_file(), f"[{label}] a delegated prompt in Claude Code's `prompt` field arms the gate")

            # DEC-045: a background task's notification is not the user's prompt. One whose
            # text matches the NL map neither arms the gate nor clears the user's marker.
            def notify(text: str) -> None:
                note = json.dumps({"session_id": "c1", "cwd": str(project), "hook_event_name": "UserPromptSubmit", "prompt": text})
                subprocess.run(command, input=note, text=True, env={**env, "CLAUDE_HOOK_RAW": note}, capture_output=True, timeout=60, **no_console())

            notification = (
                "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n"
                "<summary>Background command \"Delegate analyze audit to second agent\" completed</summary>\n"
                "</task-notification>"
            )
            armed_by_user = marker.read_text(encoding="utf-8")
            notify(notification)
            assert_true(
                marker.is_file() and marker.read_text(encoding="utf-8") == armed_by_user,
                f"[{label}] a task notification leaves the user's marker as it was",
            )
            marker.unlink()
            notify(notification)
            assert_true(not marker.exists(), f"[{label}] a task notification matching the NL map does not arm the gate")
            notify("  " + notification)
            assert_true(not marker.exists(), f"[{label}] leading whitespace does not hide a task notification")
            notify("/.analyze kenapa <task-notification> muncul di log")
            assert_true(marker.is_file(), f"[{label}] a user prompt that merely mentions the tag still arms the gate")

            # A partial install without the intent map must release an earlier user's gate.
            partial_hooks = base / "hooks-no-intent-map"
            shutil.copytree(HOOKS, partial_hooks,
                            ignore=shutil.ignore_patterns("intent-map.json", "__pycache__"))
            plain = json.dumps({"session_id": "c1", "cwd": str(project),
                                "hook_event_name": "UserPromptSubmit", "prompt": "normal question"})
            partial_command = [arg.replace(str(HOOKS), str(partial_hooks)) for arg in command]
            partial = subprocess.run(partial_command, input=plain, text=True,
                                     env={**env, "HOOK_DIR": str(partial_hooks), "CLAUDE_HOOK_RAW": plain},
                                     capture_output=True, timeout=60, **no_console())
            assert_true(partial.returncode == 0 and not marker.exists(),
                        f"[{label}] a missing intent map clears the previous user's delegation marker")
            notify("/.analyze kenapa gate ini memblokir")
            assert_true(marker.is_file(), f"[{label}] the marker is armed again")

            # An intent map that is valid JSON but not an object is as unusable as a missing one.
            list_hooks = base / "hooks-list-intent-map"
            shutil.copytree(HOOKS, list_hooks, ignore=shutil.ignore_patterns("__pycache__"))
            (list_hooks / "intent-map.json").write_text("[]", encoding="utf-8")
            list_command = [arg.replace(str(HOOKS), str(list_hooks)) for arg in command]
            listed = subprocess.run(list_command, input=plain, text=True,
                                    env={**env, "HOOK_DIR": str(list_hooks), "CLAUDE_HOOK_RAW": plain},
                                    capture_output=True, timeout=60, **no_console())
            assert_true(listed.returncode == 0 and not marker.exists(),
                        f"[{label}] a non-object intent map clears the previous user's delegation marker")
            notify("/.analyze kenapa gate ini memblokir")
            assert_true(marker.is_file(), f"[{label}] the marker is armed again after the non-object map case")

            # DEC-068: a sentence that only resembles a delegated command arms nothing and
            # clears the marker the previous command left; it gets a hint instead.
            sentence = json.dumps({"session_id": "c1", "cwd": str(project), "hook_event_name": "UserPromptSubmit",
                                   "prompt": "saat saya analisa, ada titik dimana terlogout"})
            done = subprocess.run(command, input=sentence, text=True, env={**env, "CLAUDE_HOOK_RAW": sentence},
                                  capture_output=True, timeout=60, **no_console())
            assert_true(not marker.exists(), f"[{label}] an NL sentence does not arm the gate and clears the last marker")
            assert_true((marker.parent / "delegation-host.v1").is_file(), f"[{label}] Claude registers bound first dispatch")
            assert_true("[INTENT HINT]" in done.stdout and "/.analyze" in done.stdout,
                        f"[{label}] an NL sentence gets an intent hint: {done.stdout[:200]!r}")
            notify("/.analyze kenapa <task-notification> muncul di log")

            # DEC-059: the other turns the host writes, a subagent's hand-back among them,
            # armed the gate in the middle of an /.execute. Each fixture matches the NL map,
            # so passing here means the provenance check, not a missed pattern, held it back.
            def send(case: dict) -> None:
                body = {"session_id": "c1", "cwd": str(project), "hook_event_name": "UserPromptSubmit", "prompt": case["prompt"]}
                body.update(case.get("payload") or {})
                raw = json.dumps(body)
                subprocess.run(command, input=raw, text=True, env={**env, "CLAUDE_HOOK_RAW": raw}, capture_output=True, timeout=60, **no_console())

            for case in _HOST_TURNS["host"]:
                assert_true(_matches_map(case["prompt"]), f"fixture `{case['name']}` must match the NL map to test anything")
                armed_by_user = marker.read_text(encoding="utf-8")
                send(case)
                assert_true(
                    marker.is_file() and marker.read_text(encoding="utf-8") == armed_by_user,
                    f"[{label}] `{case['name']}` leaves the user's marker as it was",
                )
                marker.unlink()
                send(case)
                assert_true(not marker.exists(), f"[{label}] `{case['name']}` does not arm the gate")
                notify("/.analyze kenapa gate ini memblokir")
            for case in _HOST_TURNS["user"]:
                marker.unlink()
                send(case)
                assert_true(marker.is_file(), f"[{label}] `{case['name']}` is the user's own prompt and arms the gate")
            recorded = json.loads(marker.read_text(encoding="utf-8"))
            assert_true(
                {"source", "has_agent_id", "prompt_id"} <= recorded.keys(),
                f"[{label}] the marker records the prompt's provenance: {recorded}",
            )
        finally:
            shutil.rmtree(base, ignore_errors=True)


_HOST_TURNS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "hooks" / "host_turns.json").read_text(encoding="utf-8")
)


def _matches_map(prompt: str) -> bool:
    import re

    mp = json.loads((HOOKS / "intent-map.json").read_text(encoding="utf-8"))
    if mp.get("prefix_regex") and re.search(mp["prefix_regex"], prompt):
        return True
    return any(
        re.search(pat, prompt, re.IGNORECASE)
        for cmd in mp.get("delegated", [])
        for pat in mp.get("patterns", {}).get(cmd, [])
    )


def _check_subagent_stays_gated() -> None:
    """DEC-059 keeps a real marker binding on subagents: a native subagent is not the
    default evidence path, so a gather call that carries `agent_id` is refused like the
    main agent's. Only false arming was fixed, not the gate's reach."""
    for label, command in _check_runners():
        base = Path(tempfile.mkdtemp(prefix=f"gate-sub-{label.replace(':', '-')}-"))
        try:
            home, project = base / "home", base / "project"
            (home / ".claude").mkdir(parents=True)
            make_workspace(project)
            runtime = project / ".workflow" / "data" / "sessions" / "m1" / "runtime"
            runtime.mkdir(parents=True)
            registry = {"c1": {"main_session_id": "m1", "cwd": str(project)}}
            (home / ".claude" / "session_registry.json").write_text(json.dumps(registry), encoding="utf-8")
            (runtime / "delegated.marker").write_text(json.dumps({"command": "analyze"}), encoding="utf-8")
            env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
            env.pop("WORKFLOW_LOCAL_MODE", None)
            payload = json.dumps({
                "session_id": "c1", "cwd": str(project), "hook_event_name": "PreToolUse",
                "agent_id": "a0000000000000003", "agent_type": "general-purpose",
                "tool_name": "Bash", "tool_input": {"command": "grep -rn gate ."},
            })
            done = subprocess.run(
                command, input=payload, text=True, env={**env, "CLAUDE_HOOK_RAW": payload},
                capture_output=True, timeout=60,
                **no_console(),
            )
            assert_true(done.returncode == 2, f"[{label}] a subagent's gather call stays gated by a real marker: {done.returncode}")
        finally:
            shutil.rmtree(base, ignore_errors=True)


def _check_runners() -> list[tuple[str, list[str]]]:
    return _hook_runners("intent-gate-check")


def _check_verify_lane() -> None:
    """A pending verify opens exactly what skills/verify.md needs before the run.

    The skill has main_agent inspect policy via `verify-prepare`, pick tests from file-name
    diffs, and write this session's `tests.json` before `.workflow/run verify`, while the gate
    blocks direct Read of `.workflow/config.json`, `tests.json`, or source files, as well as
    pipes/patches; no other delegated command gets the lane.
    """
    for label, command in _check_runners():
        base = Path(tempfile.mkdtemp(prefix=f"gate-check-{label.replace(':', '-')}-"))
        try:
            home, project = base / "home", base / "project"
            (home / ".claude").mkdir(parents=True)
            make_workspace(project)
            session = project / ".workflow" / "data" / "sessions" / "m1"
            (session / "runtime").mkdir(parents=True)
            registry = {"c1": {"main_session_id": "m1", "cwd": str(project)}}
            (home / ".claude" / "session_registry.json").write_text(json.dumps(registry), encoding="utf-8")
            env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
            env.pop("WORKFLOW_LOCAL_MODE", None)
            tests_json = session / "verify" / "tests.json"
            config = project / ".workflow" / "config.json"
            other_tests = project / ".workflow" / "data" / "sessions" / "m2" / "verify" / "tests.json"

            def exit_code(tool: str, tool_input: dict) -> int:
                payload = json.dumps({
                    "session_id": "c1", "cwd": str(project), "hook_event_name": "PreToolUse",
                    "tool_name": tool, "tool_input": tool_input,
                })
                done = subprocess.run(
                    command, input=payload, text=True, env={**env, "CLAUDE_HOOK_RAW": payload},
                    capture_output=True, timeout=60,
                    **no_console(),
                )
                stderr[0] = done.stderr
                return done.returncode

            stderr = [""]

            def arm(intent: str) -> None:
                (session / "runtime" / "delegated.marker").write_text(json.dumps({"command": intent}), encoding="utf-8")

            arm("verify")
            allowed = [
                ("Bash", {"command": "git diff --name-only"}),
                ("Bash", {"command": "git diff --name-only HEAD"}),
                ("Bash", {"command": "git diff --stat HEAD~1 -- src"}),
                ("Bash", {"command": "git diff --cached --name-status"}),
                ("Bash", {"command": "bash .workflow/run.sh verify 't' 'm1'"}),
                ("Bash", {"command": "bash .workflow/run.sh verify-prepare --session 'm1'"}),
                ("Write", {"file_path": str(tests_json), "content": "{}"}),
                ("PowerShell", {"command": "git diff --name-only HEAD"}),
            ]
            for tool, tool_input in allowed:
                code = exit_code(tool, tool_input)
                assert_true(code == 0, f"[{label}] verify lane must allow {tool} {tool_input}; exit {code}")
            blocked = [
                ("Bash", {"command": "git diff --name-only | cat"}),
                ("Bash", {"command": "git diff --name-only && cat src/app.py"}),
                ("Bash", {"command": "git diff --stat > out.txt"}),
                ("Bash", {"command": "git diff --stat -p"}),
                ("Bash", {"command": "git diff --name-only --output=out.txt"}),
                ("Bash", {"command": "git diff HEAD"}),
                ("Bash", {"command": "git show HEAD"}),
                ("Bash", {"command": "cat .workflow/config.json"}),
                ("Read", {"file_path": str(config)}),
                ("Read", {"file_path": ".workflow/config.json"}),
                ("Read", {"file_path": str(tests_json)}),
                ("Read", {"file_path": str(project / "src" / "app.py")}),
                ("Read", {"file_path": str(other_tests)}),
                ("Grep", {"pattern": "x"}),
                ("PowerShell", {"command": "git diff --name-only | Out-String"}),
                ("PowerShell", {"command": "git diff HEAD"}),
            ]
            for tool, tool_input in blocked:
                code = exit_code(tool, tool_input)
                assert_true(code == 2, f"[{label}] verify lane must still block {tool} {tool_input}; exit {code}")
            code = exit_code("Write", {"file_path": str(project / "src" / "app.py"), "content": "x"})
            assert_true(code == 2 and "Verification is read-only" in stderr[0],
                        f"[{label}] a project write under verify is refused with its own reason; exit {code} {stderr[0][:200]!r}")

            # Another delegated intent gets no lane.
            arm("plan")
            for tool, tool_input in [("Bash", {"command": "git diff --name-only"}), ("Read", {"file_path": str(config)})]:
                code = exit_code(tool, tool_input)
                assert_true(code == 2, f"[{label}] a pending plan must block {tool} {tool_input}; exit {code}")

            # The runner passes only as the command itself, never as a word inside another one.
            runner_calls = [
                "bash .workflow/run.sh plan 't' 'm1'",
                "./.workflow/run.sh plan 't' 'm1'",
                f"bash {project.as_posix()}/.workflow/run.sh plan 't' 'm1'",
                "bash .workflow/inspect.sh",
            ]
            for runner_call in runner_calls:
                code = exit_code("Bash", {"command": runner_call})
                assert_true(code == 0, f"[{label}] a runner call must pass the gate: {runner_call}; exit {code}")
            smuggled = [
                "python -c \"open('secret').read()\" /tmp/.workflow/run.sh",
                "cat src/app.py .workflow/run.sh",
                "rg secret .workflow/check.sh",
                "powershell -Command Get-Content secret .workflow/run.sh",
                ".workflow/run.sh.bak plan",
                # retired: the .ps1 runners pass no more, however they are called
                ".workflow/run.ps1 plan 't' 'm1'",
                "powershell -NoProfile -ExecutionPolicy Bypass -File .workflow/run.ps1 plan 't' 'm1'",
            ]
            for command_line in smuggled:
                code = exit_code("Bash", {"command": command_line})
                assert_true(code == 2, f"[{label}] a runner path inside another command must block: {command_line}; exit {code}")
        finally:
            shutil.rmtree(base, ignore_errors=True)


def _check_skill_read_lane() -> None:
    """Under any pending marker a Read of a skill definition passes, and nothing near it.

    The Skill tool tells the agent to read ~/.claude/skills/<name>.md, while the prompt
    that invoked it already armed the gate: the instruction saying how to dispatch was
    blocked until after the dispatch. The lane is an existing .md whose real path lies in
    ~/.claude/skills; `..`, a relative path, another extension, a missing file, and a link
    that leaves the folder stay blocked.
    """
    for label, command in _check_runners():
        gate = _ArmedGate(label, command)
        try:
            skills = gate.home / ".claude" / "skills"
            (skills / "pkg").mkdir(parents=True)
            (skills / "verify-browser").mkdir(parents=True)
            (skills / "analyze.md").write_text("# Skill: analyze\n", encoding="utf-8")
            (skills / "pkg" / "SKILL.md").write_text("# nested\n", encoding="utf-8")
            (skills / "verify-browser" / "interview.md").write_text("# interview ref\n", encoding="utf-8")
            (skills / "notes.txt").write_text("x\n", encoding="utf-8")
            (gate.home / ".claude" / "settings.md").write_text("x\n", encoding="utf-8")
            (gate.project / "secret.md").write_text("x\n", encoding="utf-8")
            for intent in ("plan", "analyze", "verify", "verify-browser"):
                gate.arm(intent)
                gate.expect("Read", {"file_path": str(skills / "analyze.md")}, 0, f"a pending {intent} lets a skill be read")
                gate.expect("Read", {"file_path": str(skills / "pkg" / "SKILL.md")}, 0, "a skill in a subfolder")
                gate.expect("Read", {"file_path": str(skills / "verify-browser" / "interview.md")}, 0,
                            f"a pending {intent} lets a nested skill reference be read")
                gate.expect("Bash", {"command": f"cat '{(skills / 'verify-browser' / 'interview.md').as_posix()}'"}, 0,
                            f"a pending {intent} lets a single-file shell read of a nested skill reference")
            gate.arm("plan")
            blocked = [
                (str(skills / "notes.txt"), "a file that is not .md"),
                (str(skills / "missing.md"), "a skill that does not exist"),
                (str(gate.home / ".claude" / "settings.md"), "a .md outside the skills folder"),
                (str(skills / ".." / "settings.md"), "a path stepping out with .."),
                (os.path.join(".claude", "skills", "analyze.md"), "a relative path"),
                (str(gate.project / "secret.md"), "a project file"),
            ]
            for path, why in blocked:
                gate.expect("Read", {"file_path": path}, 2, f"{why} stays blocked")
            gate.expect("Grep", {"pattern": "x", "path": str(skills)}, 2, "a Grep over the skills folder stays blocked")
            try:
                os.symlink(gate.project / "secret.md", skills / "out.md")
                os.symlink(skills / "analyze.md", skills / "in.md")
            except (OSError, NotImplementedError):
                print(f"  note: [{label}] no symlink privilege; the link cases of the skill-read lane are not exercised")
            else:
                gate.expect("Read", {"file_path": str(skills / "out.md")}, 2, "a link leaving the skills folder stays blocked")
                gate.expect("Read", {"file_path": str(skills / "in.md")}, 0, "a link inside the skills folder passes")
            gate.disarm()
            gate.expect("Read", {"file_path": str(gate.project / "secret.md")}, 0, "with no marker every Read passes")
        finally:
            gate.close()


def _check_precision_read_lane() -> None:
    """DEC-043: under any marker the main agent may read a small slice itself, as CLAUDE.md
    allows for file:line attribution: a project file outside .workflow, at most 200 lines
    (`limit`, or a file that short), two per marker. A third, a longer span, a whole large
    file, a file outside the project, and Grep stay blocked; a new marker starts a new count.
    """
    for label, command in _check_runners():
        gate = _ArmedGate(label, command)
        try:
            src = gate.project / "src"
            src.mkdir()
            big = src / "big.tsx"
            big.write_text("\n".join(f"line {n}" for n in range(500)) + "\n", encoding="utf-8")
            small = src / "small.py"
            small.write_text("\n".join(f"x{n} = {n}" for n in range(200)) + "\n", encoding="utf-8")
            (gate.project / ".workflow" / "config.json").write_text("{}", encoding="utf-8")
            outside = gate.base / "outside.py"
            outside.write_text("x = 1\n", encoding="utf-8")

            gate.arm("plan", set_at="2026-10-04T00:00:00+00:00")
            for tool_input, why in (
                ({"file_path": str(big), "offset": 1, "limit": 201}, "a span over 200 lines"),
                ({"file_path": str(big)}, "a whole file over 200 lines"),
                ({"file_path": str(outside), "limit": 10}, "a file outside the project"),
                ({"file_path": str(gate.project / ".workflow" / "config.json"), "limit": 5}, "a .workflow file"),
                ({"file_path": str(src / "missing.py"), "limit": 5}, "a file that does not exist"),
                ({"file_path": str(big), "limit": "50"}, "a limit that is not a number"),
            ):
                gate.expect("Read", tool_input, 2, f"{why} is not a precision read")
            gate.expect("Read", {"file_path": str(big), "offset": 100, "limit": 200}, 0, "a 200-line slice of a large file passes")
            gate.expect("Read", {"file_path": str(small)}, 0, "a 200-line file read whole passes")
            gate.expect("Read", {"file_path": str(big), "offset": 1, "limit": 10}, 2, "a third precision read is over the quota")
            gate.expect("Grep", {"pattern": "line", "path": str(src)}, 2, "Grep stays blocked")

            gate.arm("plan", set_at="2026-10-04T00:05:00+00:00")
            gate.expect("Read", {"file_path": os.path.join("src", "small.py"), "limit": 20}, 0, "a new marker starts a new count; a relative path resolves to the project")
            gate.arm("plan")
            gate.expect("Read", {"file_path": str(small), "limit": 20}, 2, "a marker without set_at keys no count, so no precision read")
        finally:
            gate.close()


class _ArmedGate:
    """A throwaway home + project with the gate armed, and one way to run the hook."""

    def __init__(self, label: str, command: list[str], root_name: str = "project") -> None:
        self.label, self.command = label, command
        self.base = Path(tempfile.mkdtemp(prefix=f"gate-arm-{label.replace(':', '-')}-"))
        self.home, self.project = self.base / "home", self.base / root_name
        self.foreign = self.base / "other"
        (self.home / ".claude").mkdir(parents=True)
        make_workspace(self.project)
        self.runtime = self.project / ".workflow" / "data" / "sessions" / "m1" / "runtime"
        self.runtime.mkdir(parents=True)
        (self.foreign / ".workflow").mkdir(parents=True)
        registry = {"c1": {"main_session_id": "m1", "cwd": str(self.project)}}
        # session-bind writes UTF-8 without a BOM; so does this.
        (self.home / ".claude" / "session_registry.json").write_bytes(json.dumps(registry, ensure_ascii=False).encode("utf-8"))
        self.env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home)}
        self.env.pop("WORKFLOW_LOCAL_MODE", None)

    def arm(self, intent: str = "plan", set_at: str | None = None) -> None:
        """Without `set_at` the marker keys no precision-read count, so that lane stays shut
        and the other lanes are tested alone; intent-gate-set always writes one."""
        marker = {"command": intent}
        if set_at is not None:
            marker["set_at"] = set_at
        (self.runtime / "delegated.marker").write_text(json.dumps(marker), encoding="utf-8")

    def disarm(self) -> None:
        (self.runtime / "delegated.marker").unlink(missing_ok=True)

    def run_raw(self, tool: str, tool_input: dict) -> tuple[int, str, str]:
        payload = json.dumps({
            "session_id": "c1", "cwd": str(self.project), "hook_event_name": "PreToolUse",
            "tool_name": tool, "tool_input": tool_input,
        })
        done = subprocess.run(
            self.command, input=payload, text=True, encoding="utf-8", errors="replace",
            env={**self.env, "CLAUDE_HOOK_RAW": payload}, capture_output=True, timeout=60,
            **no_console(),
        )
        return done.returncode, done.stdout, done.stderr

    def exit_code(self, tool: str, tool_input: dict) -> int:
        return self.run_raw(tool, tool_input)[0]

    def expect(self, tool: str, tool_input: dict, code: int, why: str) -> None:
        got = self.exit_code(tool, tool_input)
        assert_true(got == code, f"[{self.label}] {why}: {tool} {tool_input}; exit {got}, expected {code}")

    def close(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


def _flavours() -> list[tuple[str, list[str]]]:
    runners = _check_runners()
    if "sh" not in {label for label, _ in runners}:
        print("  note: no bash found; intent-gate-check runs only through its .py, not its launcher")
    return runners


def _test_intent_gate_runner_parsed() -> None:
    """The runner allowlist is a parse, not a pattern, and is anchored to the project root.

    The regex let any directory sit in front of `.workflow/run.sh` and let an interpreter
    flag such as `-c`/`-Command` hand the rest of the line to PowerShell, and the PowerShell
    tool was never gated at all. One tokeniser now reads both tools (K5): words bare or in
    single quotes, which both shells take literally, so every case below is asked of the Bash
    and the PowerShell tool alike, through the .py and its launcher, with one verdict.
    """
    for label, command in _flavours():
        gate = _ArmedGate(label, command)
        try:
            gate.arm("plan")
            posix_root = gate.project.as_posix()
            foreign = gate.foreign.as_posix()
            allowed = [
                f"bash {posix_root}/.workflow/run.sh analyze 'task (x) kenapa' 'm1'",
                "bash .workflow/run.sh plan 't' 'm1'",
                "./.workflow/run.sh plan 't (x)' 'm1'",
                "bash .workflow/run.sh plan 'rancang X; lalu cek $(y) | z > w' 'm1'",
                "bash .workflow/check.sh job_1 --wait",
                "bash .workflow/inspect.sh",
                ".workflow/sub/../run.sh plan --session 'm1'",
                "bash .workflow/run.sh plan 'HEAD~1' 'm1'",
            ]
            refused = [
                # a gather, plain
                "cat README.md",
                "Get-Content README.md",
                "Get-ChildItem -Recurse",
                # anything outside single quotes that either shell would act on
                "bash .workflow/run.sh plan \"x $(cat README.md)\" 'm1'",
                "bash .workflow/run.sh plan \"x $HOME\" 'm1'",
                "bash .workflow/run.sh plan \"$env:USERPROFILE\"",
                "bash .workflow/run.sh plan $x",
                "bash .workflow/run.sh plan 't'; cat README.md",
                "bash .workflow/run.sh plan | cat",
                "bash .workflow/run.sh plan > out.txt",
                "bash .workflow/run.sh plan & cat secret",
                "bash .workflow/run.sh plan `id`",
                "bash .workflow/run.sh (Get-Content README.md -Raw)",
                "bash .workflow/run.sh @{x=(gc y)}",
                "bash .workflow/run.sh -Task:x",
                "bash .workflow/run.sh plan\ncat README.md",
                "bash .workflow/run.sh 'plan",
                "bash .workflow/run.sh pl'a'n",
                "bash .workflow/run.sh ~/x",
                "bash .workflow/run.sh “plan”",
                # the runner must be the command itself, anchored to this project
                f"bash {foreign}/.workflow/run.sh plan",
                ".workflow/runx.sh plan",
                "../.workflow/run.sh plan",
                ".workflow/../../other/.workflow/run.sh plan",
                "bash -c .workflow/run.sh",
                "bash -x .workflow/run.sh plan",
                "FOO=1 .workflow/run.sh plan",
                "& .workflow/run.sh plan",
                ". .workflow/run.sh plan",
                "python x .workflow/run.sh",
                # the retired .ps1 runners, however they are called
                ".workflow/run.ps1 plan 't' 'm1'",
                "& .workflow/run.ps1 plan",
                f"{posix_root}/.workflow/run.ps1 plan",
                "powershell -NoProfile -ExecutionPolicy Bypass -File .workflow/run.ps1 plan",
                "pwsh -File .workflow/check.ps1",
            ]
            for tool in ("Bash", "PowerShell"):
                for line in allowed:
                    gate.expect(tool, {"command": line}, 0, "a plain runner call must pass")
                for line in refused:
                    gate.expect(tool, {"command": line}, 2, "a line that is not one plain anchored runner call must block")

            # W3: verify-prepare piped/redirected and session_binding report accurate causes
            # and log privacy-safe structured rows to runtime/gate-blocks.jsonl.
            blocks_file = gate.runtime / "gate-blocks.jsonl"
            blocks_file.unlink(missing_ok=True)
            gate.arm("verify")
            gate.expect("Bash", {"command": "bash .workflow/run.sh verify-prepare --session 'm1'"}, 0,
                        "plain verify-prepare passes the armed verify gate")
            for bad_prepare in (
                "bash .workflow/run.sh verify-prepare --session 'm1' | python -c 'import json; print(1)'",
                "bash .workflow/run.sh verify-prepare --session 'm1' | head -c 500",
                "bash .workflow/run.sh verify-prepare --session 'm1' > out.json",
                'bash ".workflow/run.sh" verify-prepare --session "m1"',
            ):
                code, _out, err = gate.run_raw("Bash", {"command": bad_prepare})
                assert_true(
                    code == 2 and "disallowed shell form" in err and "a shell read" not in err
                    and "has NOT run this turn" not in err,
                    f"[{label}] malformed verify-prepare must explain shell-form violation: rc={code} err={err!r}",
                )
            for bad_session in (
                "bash .workflow/run.sh verify-prepare --session 'wrong'",
                "bash .workflow/run.sh verify-prepare",
            ):
                code, _out, err = gate.run_raw("Bash", {"command": bad_session})
                assert_true(
                    code == 2 and "--session 'm1'" in err and "a shell read" not in err,
                    f"[{label}] wrong/missing session must name authoritative session: rc={code} err={err!r}",
                )
            code, _out, err = gate.run_raw("Write", {"file_path": str(gate.project / ".workflow" / "run.sh"), "content": "x"})
            assert_true(code == 2, f"[{label}] runner_write must exit 2")
            code, _out, err = gate.run_raw("Write", {"file_path": str(gate.runtime / "local_mode.flag"), "content": "x"})
            assert_true(code == 2, f"[{label}] escape_write must exit 2")

            raw_blocks = blocks_file.read_text(encoding="utf-8")
            rows = [json.loads(line) for line in raw_blocks.splitlines()]
            rules = [r["rule"] for r in rows]
            assert_true(
                rules.count("runner_malformed") == 4 and rules.count("session_binding") == 2
                and "runner_write" in rules and "escape_write" in rules
                and all(r["hook"] == "intent-gate-check" and r["exit"] == 2 and r["mode"] == "hybrid" for r in rows),
                f"[{label}] Claude preflight must log structured refusal rows: {rows}",
            )
            assert_true(
                "import json" not in raw_blocks and "head -c" not in raw_blocks
                and "out.json" not in raw_blocks and "local_mode.flag" not in raw_blocks,
                f"[{label}] gate-blocks.jsonl must never store raw commands or paths",
            )

            # Doctor bounded reader: aggregates recent refusals, handles invalid/truncated bounds,
            # never marks ordinary refusals as workspace readiness issues.
            from exoma.core.audit import diagnostics
            summary = diagnostics._gate_blocks(gate.project, gate.project / ".workflow" / "data")
            assert_true(
                summary["status"] == "ok" and summary["total"] == len(rows)
                and summary["blocked"] == len(rows) and summary["warned"] == 0
                and summary["by_rule"]["runner_malformed"] == 4
                and summary["by_rule"]["session_binding"] == 2
                and summary["by_hook"]["intent-gate-check"] == len(rows)
                and summary["latest"] is not None,
                f"[{label}] doctor _gate_blocks must summarize recorded refusals: {summary}",
            )
            bounded = diagnostics._gate_blocks(gate.project, gate.project / ".workflow" / "data", max_lines=3)
            assert_true(
                bounded["status"] == "partial" and bounded["truncated"] is True and bounded["total"] == 3,
                f"[{label}] doctor _gate_blocks must report partial when scan bounds hit: {bounded}",
            )
            with blocks_file.open("a", encoding="utf-8") as fh:
                fh.write("{corrupt-json\n")
                fh.write(json.dumps({
                    "at": rows[-1]["at"], "hook": "unknown-custom-hook", "rule": "custom_secret_rule",
                    "tool": "Bash", "mode": "warn", "exit": 0, "plan_id": None,
                }) + "\n")
            partial = diagnostics._gate_blocks(gate.project, gate.project / ".workflow" / "data")
            assert_true(
                partial["status"] == "partial" and partial["invalid_rows"] == 1
                and partial["warned"] == 1 and partial["by_rule"].get("other") == 1
                and partial["by_hook"].get("other") == 1
                and "custom_secret_rule" not in json.dumps(partial)
                and "unknown-custom-hook" not in json.dumps(partial),
                f"[{label}] doctor _gate_blocks must bucket unknown labels and flag invalid rows: {partial}",
            )
            from unittest.mock import patch
            from contextlib import contextmanager
            data = gate.project / ".workflow" / "data"
            blocked = {**rows[0], "rule": "runner_malformed", "exit": 2}
            warning = {**blocked, "mode": "warn", "exit": 0}
            blocks_file.write_text("\n".join(map(json.dumps, (blocked, warning))), encoding="utf-8")
            counts = diagnostics._gate_blocks(gate.project, data)
            assert counts["by_rule"]["runner_malformed"] == 2
            assert counts["blocked_by_rule"]["runner_malformed"] == 1
            blocks_file.write_text(json.dumps({**blocked, "at": "2000-01-01T00:00:00+00:00"}))
            real_scandir = os.scandir

            @contextmanager
            def interrupted_scandir(path):
                def entries():
                    with real_scandir(path) as scan:
                        yield from scan
                    raise OSError("directory enumeration interrupted")
                yield entries()

            with patch.object(diagnostics.os, "scandir", interrupted_scandir):
                counts = diagnostics._gate_blocks(gate.project, data)
            assert counts["status"] == "partial" and counts["total"] == 0 and counts["unreadable_files"]
        finally:
            gate.close()


def _test_intent_gate_runner_tamper() -> None:
    """While the gate is armed, the runner scripts cannot be rewritten; other writes pass.

    The runner is the one command the gate lets through, so a Write of run.sh followed by
    running it would have been an arbitrary command. Writes elsewhere are not gather and are
    not the gate's business (verify writes tests.json, verify-browser its request draft).
    """
    for label, command in _flavours():
        gate = _ArmedGate(label, command)
        try:
            wf = gate.project / ".workflow"
            gate.arm("plan")
            refused = [
                ("Write", {"file_path": str(wf / "run.sh"), "content": "cat secret"}),
                ("Write", {"file_path": str(wf / "sub" / ".." / "run.ps1"), "content": "x"}),
                ("Edit", {"file_path": ".workflow/run.ps1", "old_string": "a", "new_string": "b"}),
                ("MultiEdit", {"file_path": str(wf / "check.ps1"), "edits": []}),
                ("NotebookEdit", {"notebook_path": str(wf / "inspect.sh"), "new_source": "x"}),
                ("Write", {"file_path": str(wf / "RUN.PS1"), "content": "x"}),
            ]
            for tool, tool_input in refused:
                gate.expect(tool, tool_input, 2, "a write of a runner script must block while armed")
            allowed = [
                ("Write", {"file_path": str(gate.project / "src" / "app.py"), "content": "x"}),
                ("Write", {"file_path": str(wf / "config.json"), "content": "{}"}),
                ("Edit", {"file_path": str(wf / "runner-notes.md"), "old_string": "a", "new_string": "b"}),
                ("Write", {"file_path": str(gate.foreign / ".workflow" / "run.sh"), "content": "x"}),
            ]
            for tool, tool_input in allowed:
                gate.expect(tool, tool_input, 0, "a write that is not a runner script must pass")
            gate.disarm()
            # The runner is never written by hand: a runner rewritten between delegations
            # would pass the next armed gate as an arbitrary command.
            gate.expect("Write", {"file_path": str(wf / "run.sh"), "content": "x"}, 2, "with no marker the runner is still refused")
            gate.expect("Write", {"file_path": str(gate.project / "src" / "app.py"), "content": "x"}, 0,
                        "with no marker other writes pass")
        finally:
            gate.close()
    _check_escape_files_are_the_users()
    _check_gate_skips_are_recorded()
    _check_unarmed_delegation_is_recorded()


def _check_unarmed_delegation_is_recorded() -> None:
    """A delegated command the user named that cannot arm is recorded; anything else is not."""
    from unittest.mock import patch

    from exoma.core.audit.diagnostics import _gate_skips

    for label, command in _runners():
        gate = _ArmedGate(label, command)
        try:
            log = gate.home / ".claude" / "gate-skips.jsonl"

            def submit(prompt: str, sid: str = "c9", cwd: Path | None = None) -> None:
                payload = json.dumps({"session_id": sid, "cwd": str(cwd or gate.project),
                                      "hook_event_name": "UserPromptSubmit", "prompt": prompt})
                done = subprocess.run(command, input=payload, text=True, capture_output=True, timeout=60,
                                      env={**gate.env, "CLAUDE_HOOK_RAW": payload, "HOOK_DIR": str(HOOKS)},
                                      **no_console())
                assert_true(done.returncode == 0, f"[{label}] the prompt is never blocked: {done.stderr}")

            submit("pertanyaan biasa saja")
            submit("/.explore peta modul", cwd=gate.base / "no-workflow")
            assert_true(not log.exists(), f"[{label}] no delegated command, or no Exoma project: nothing recorded")
            submit("/.explore peta modul")
            submit("/.explore peta modul")
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            assert_true(
                [(r["reason"], r["root"]) for r in rows] == [("session_not_bound", os.path.realpath(gate.project))],
                f"[{label}] an unbound session that named /.explore is recorded once: {rows}",
            )
            # Doctor started from a linked spelling of the project still finds the row.
            linked = gate.base / "linked"
            if os.name == "nt":  # a junction needs no privilege
                subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(linked), str(gate.project)],
                               check=True, capture_output=True, timeout=30, **no_console())
            else:
                linked.symlink_to(gate.project, target_is_directory=True)
            with patch.dict(os.environ, {"HOME": str(gate.home), "USERPROFILE": str(gate.home)}):
                for root in (gate.project, linked):
                    found = _gate_skips(root, root / ".workflow" / "data")
                    assert_true(found and found["by_reason"] == {"session_not_bound": 1}, f"[{label}] {root}: {found}")
        finally:
            gate.close()


def _check_escape_files_are_the_users() -> None:
    """An agent cannot turn its own gate off by writing an escape file, armed or not.

    Writes pass the pre-flight gate, and local_mode.flag was checked before the marker, so a
    Write of runtime/local_mode.flag while armed switched the gate off for the session.
    """
    for label, command in _flavours():
        gate = _ArmedGate(label, command)
        try:
            wf = gate.project / ".workflow"
            other_rt = wf / "data" / "sessions" / "m2" / "runtime"
            escapes = [
                ("Write", {"file_path": str(gate.runtime / "local_mode.flag"), "content": ""}),
                ("Write", {"file_path": str(wf / "local_mode.flag"), "content": ""}),
                ("Write", {"file_path": str(gate.runtime / "delegated.reads"), "content": "{}"}),
                ("Edit", {"file_path": str(gate.runtime / "delegated.marker"), "old_string": "a", "new_string": "b"}),
                ("Write", {"file_path": str(other_rt / "local_mode.flag"), "content": ""}),
                ("Write", {"file_path": ".workflow/data/sessions/m1/runtime/local_mode.flag", "content": ""}),
            ]
            gate.arm("plan", set_at="k1")
            for tool, tool_input in escapes:
                gate.expect(tool, tool_input, 2, "an escape file is refused while armed")
            gate.disarm()
            for tool, tool_input in escapes:
                gate.expect(tool, tool_input, 2, "an escape file is refused with no marker too")
            gate.expect("Write", {"file_path": str(gate.runtime / "plan.input.json"), "content": "{}"}, 0,
                        "other runtime files (the plan input) still pass")
            gate.expect("Write", {"file_path": str(gate.project / "notes" / "local_mode.flag.md"), "content": "x"}, 0,
                        "a file that only shares the name's prefix passes")
            assert_true(not (gate.runtime / "local_mode.flag").exists(), f"[{label}] nothing wrote the flag")
        finally:
            gate.close()


def _check_gate_skips_are_recorded() -> None:
    """An escape used while armed is written down once per marker, and doctor reports it."""
    from exoma.core.audit import diagnostics

    for label, command in _flavours():
        gate = _ArmedGate(label, command)
        try:
            skips = gate.runtime / "gate-skips.jsonl"
            (gate.runtime / "local_mode.flag").write_text("", encoding="utf-8")  # the user's own escape
            gate.arm("plan", set_at="k1")
            gate.expect("Grep", {"pattern": "x"}, 0, "the user's flag still lets a gather through")
            gate.expect("Glob", {"pattern": "*"}, 0, "and again")
            rows = [json.loads(line) for line in skips.read_text(encoding="utf-8").splitlines()]
            assert_true(
                [(r["reason"], r["key"]) for r in rows] == [("local_mode_flag", "k1")],
                f"[{label}] one row per marker, not one per call: {rows}",
            )
            gate.arm("plan", set_at="k2")
            gate.expect("Grep", {"pattern": "x"}, 0, "a new delegation under the flag")
            rows = [json.loads(line) for line in skips.read_text(encoding="utf-8").splitlines()]
            assert_true([r["key"] for r in rows] == ["k1", "k2"], f"[{label}] a new marker is a new row: {rows}")
            assert_true(all("pattern" not in json.dumps(r) for r in rows), f"[{label}] no tool input is recorded")

            (gate.runtime / "local_mode.flag").unlink()
            gate.disarm()
            gate.expect("Grep", {"pattern": "x"}, 0, "no marker, no flag: nothing to record")
            gate.env["WORKFLOW_LOCAL_MODE"] = "1"
            gate.arm("plan", set_at="k3")
            gate.expect("Grep", {"pattern": "x"}, 0, "the environment escape still allows")
            wf = gate.project / ".workflow"
            gate.expect("Write", {"file_path": str(wf / "run.sh"), "content": "x"}, 2,
                        "the environment escape does not lift the runner refusal")
            gate.expect("Write", {"file_path": str(gate.runtime / "local_mode.flag"), "content": ""}, 2,
                        "nor the escape-file refusal")
            gate.disarm()
            gate.expect("Write", {"file_path": str(wf / "run.sh"), "content": "x"}, 2,
                        "unarmed under the environment escape, the runner is still refused")
            gate.arm("plan", set_at="k3")
            gate.env.pop("WORKFLOW_LOCAL_MODE")
            rows = [json.loads(line) for line in skips.read_text(encoding="utf-8").splitlines()]
            assert_true(rows[-1]["reason"] == "env_local_mode" and len(rows) == 3,
                        f"[{label}] the environment escape is recorded too: {rows}")

            saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE")}
            os.environ["HOME"] = os.environ["USERPROFILE"] = str(gate.home)
            try:
                (gate.home / ".claude" / "gate-skips.jsonl").write_text(
                    json.dumps({"at": rows[0]["at"], "reason": "session_not_bound", "root": str(gate.project)}) + "\n"
                    + json.dumps({"at": rows[0]["at"], "reason": "session_not_bound", "root": str(gate.foreign)}) + "\n"
                    + json.dumps({"at": "2001-01-01T00:00:00+00:00", "reason": "old", "root": str(gate.project)}) + "\n",
                    encoding="utf-8",
                )
                found = diagnostics._gate_skips(gate.project, gate.project / ".workflow" / "data")
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            assert_true(
                found is not None and found["count"] == 4
                and found["by_reason"] == {"local_mode_flag": 2, "env_local_mode": 1, "session_not_bound": 1},
                f"[{label}] doctor counts this project's recent skips only: {found}",
            )
        finally:
            gate.close()


def _test_intent_gate_non_ascii_root() -> None:
    """A project root with non-ASCII characters still resolves through the registry.

    session-bind writes the registry as UTF-8 without a BOM; Windows PowerShell 5.1 read it
    as ANSI (`proyék` -> `proyÃ©k`), resolved a root that does not exist, found no marker and
    let everything through. Both hooks, run both ways.
    """
    for label, command in _flavours():
        gate = _ArmedGate(label, command, root_name="proyék")
        try:
            gate.arm("plan")
            gate.expect("Grep", {"pattern": "x"}, 2, "a non-ASCII root must still arm the check")
            gate.expect("Bash", {"command": "bash .workflow/run.sh plan 't' 'm1'"}, 0, "the runner under a non-ASCII root must pass")
            gate.expect("Bash", {"command": f"bash {gate.project.as_posix()}/.workflow/run.sh plan 't' 'm1'"}, 0, "an absolute runner path through a non-ASCII root must pass")
        finally:
            gate.close()
    for label, command in _runners():
        base = Path(tempfile.mkdtemp(prefix=f"gate-set-{label.replace(':', '-')}-"))
        try:
            home, project = base / "home", base / "proyék"
            (home / ".claude").mkdir(parents=True)
            make_workspace(project)
            registry = {"c1": {"main_session_id": "m1", "cwd": str(project)}}
            (home / ".claude" / "session_registry.json").write_bytes(json.dumps(registry, ensure_ascii=False).encode("utf-8"))
            payload = json.dumps({
                "session_id": "c1", "cwd": str(project),
                "hook_event_name": "UserPromptSubmit", "prompt": "/.plan add a feature",
            })
            env = {
                **os.environ, "HOME": str(home), "USERPROFILE": str(home),
                "CLAUDE_HOOK_RAW": payload, "HOOK_DIR": str(HOOKS),
            }
            subprocess.run(command, input=payload, text=True, encoding="utf-8", errors="replace", env=env, capture_output=True, timeout=60, **no_console())
            marker = project / ".workflow" / "data" / "sessions" / "m1" / "runtime" / "delegated.marker"
            assert_true(marker.is_file(), f"[{label}] intent-gate-set must arm the gate under a non-ASCII root")
        finally:
            shutil.rmtree(base, ignore_errors=True)
