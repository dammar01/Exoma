"""Offline OMP failure/recovery checks using the real stdin/JSONL transport."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from exoma.adapters.providers.omp_adapter import OmpAdapter
from exoma.core.workspace.session_manager import SessionManager
from exoma.utils import osutil
from tests.checks.support import assert_true, no_console


# Only the executable launch is substituted. The adapter still builds its OMP argv,
# writes stdin, drains both pipes, captures the session, supervises the timeout, kills
# the child and classifies the result. No installed OMP or provider API is involved.
_CHILD = r'''
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

mode, observation_path, session_path, release_path = sys.argv[1:5]
args = sys.argv[5:]
prompt = sys.stdin.read()
resumed = "--resume" in args
session_id = args[args.index("--resume" if resumed else "--session-id") + 1]
assert str(uuid.UUID(session_id)) == session_id
assert resumed == (mode == "resume")
print(json.dumps({"type": "session", "id": session_id}), flush=True)
if not resumed:
    # The child cannot finish until the live session callback has saved the id.
    # This handshake proves persistence happened before EOF/timeout, not in a
    # post-run fallback. The outer transport deadline bounds a broken handshake.
    deadline = time.monotonic() + 15
    while not Path(release_path).exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("live session callback did not release the child")
        time.sleep(0.01)
stored = json.loads(Path(session_path).read_text(encoding="utf-8"))
assert stored["provider_session_id"] == session_id
assert stored["provider_sessions"]["omp"] == session_id
Path(observation_path).write_text(json.dumps({
    "args": args, "prompt": prompt, "session_id": session_id,
    "persisted_during_stream": True, "pid": os.getpid(),
}), encoding="utf-8")
message = {"role": "assistant", "stopReason": "stop", "content": [
    {"type": "text", "text": "Recovered offline evidence for " + session_id}
]}
print(json.dumps({"type": "message_end", "message": message}), flush=True)
if mode == "eof":
    # A complete assistant message is not a completed OMP turn. Even a clean
    # process exit and an EOF inside the terminal event must fail closed.
    sys.stdout.write('{"type":"agent_end","isTerminal":')
    sys.stdout.flush()
elif mode == "reset":
    print("connection reset by peer", file=sys.stderr, flush=True)
    sys.exit(7)
elif mode == "timeout":
    # Stay blocked until the real transport deadline terminates this process.
    threading.Event().wait(60)
else:
    print(json.dumps({"type": "agent_end", "isTerminal": True,
                      "messages": [message]}), flush=True)
'''


def _run_child(adapter, mode, root, session, observation, session_path, release):
    build_args = adapter._build_args
    launches = []

    def launch(**kwargs):
        args = build_args(**kwargs)
        launches.append(args)
        return [sys.executable, "-I", "-c", _CHILD, mode, str(observation),
                str(session_path), str(release), *args[1:]]

    prompt = f"offline {mode}: quoted \"data\" & | % !\nsecond line"
    with patch.object(adapter, "_build_args", side_effect=launch):
        result = adapter.run(prompt, session, model="offline/recovery", work_dir=str(root))
    assert_true(len(launches) == 1, f"{mode}: no automatic retry or provider fallback")
    assert_true(observation.exists(), f"{mode}: child reached the live persistence handshake: {result}")
    observed = json.loads(observation.read_text(encoding="utf-8"))
    assert_true(observed["prompt"] == prompt and prompt not in observed["args"],
                f"{mode}: the actual child received the exact prompt through stdin")
    assert_true(observed["persisted_during_stream"], f"{mode}: session was saved before the stream ended")
    return result, observed


def _check_project_session_dir(root):
    (root / ".git").mkdir()
    subdir = root / "src"
    subdir.mkdir()
    adapter = OmpAdapter(command="omp")
    workflow = root / ".workflow"
    (workflow / "sessions").mkdir(parents=True)
    for location in (workflow, workflow / "data"):
        location.mkdir(exist_ok=True)
        for cwd, resume in ((subdir, None), (root, "01a0a4e5-f884-71e3-968e-d68ac3a944ea")):
            args = adapter._build_args(resume_id=resume, model="a/b", cwd=str(cwd))
            assert_true(Path(args[args.index("--session-dir") + 1]) == location.resolve() / "omp-sessions",
                        "fresh and resumed OMP calls share the project's active layout")

    if os.name == "nt":
        native = root / "omp.exe"
        native.touch()
        (root / "omp.cmd").touch()
        with patch.dict(os.environ, PATH=str(root)):
            assert_true(Path(osutil.resolve_exe("omp")) == native and osutil.provider_callable("omp")[0],
                        "a neighboring shim cannot shadow native OMP")
            native.unlink()
            assert_true(not osutil.provider_callable("omp")[0], "a shim alone is not a usable OMP installation")


def _test_omp_recovery():
    with tempfile.TemporaryDirectory(prefix="omp-recovery-") as tmp:
        root = Path(tmp)
        home = root / "home"
        home.mkdir()
        env = {"AGENT_HOME": str(home / "agent"), "EXOMA_HOME": str(home / "exoma"),
               "HOME": str(home), "USERPROFILE": str(home),
               "APPDATA": str(home / "appdata"), "LOCALAPPDATA": str(home / "local"),
               "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache")}
        with patch.dict(os.environ, env):
            _check_project_session_dir(root)
            for mode, expected in (("eof", "streaming_failed"),
                                   ("reset", "streaming_failed"), ("timeout", "timeout")):
                case = root / mode
                case.mkdir()
                store = SessionManager(case / "sessions")
                session = store.load_or_create("offline-recovery")
                store.update_provider_session_id(session, "01a0a4e5-f884-71e3-968e-d68ac3a944ea")
                store.bind_provider(session, "omp")
                assert_true(session["provider_session_id"] is None, "a legacy UUID is not proof of an OMP thread")
                session_path = store.session_dir / "offline-recovery.json"
                release = case / "session-saved"
                # An absolute, nonexistent command prevents even the version probe
                # from finding a real OMP on PATH. _build_args alone redirects launch.
                command = str(case / "not-installed" / "omp.exe")
                adapter = OmpAdapter(command=command, timeout_seconds=5)
                adapter.poll_interval = 0.2
                captured = []

                def save_session(session_id):
                    store.update_provider_session_id(session, session_id)
                    captured.append(session_id)
                    release.touch()

                adapter.on_session_created = save_session
                failed, observed = _run_child(adapter, mode, case, session,
                                               case / "failed-child.json", session_path, release)
                meta = failed.get("meta") or {}
                session_id = observed["session_id"]
                assert_true(not failed["ok"] and meta.get("error_type") == expected,
                            f"{mode}: incomplete evidence must report {expected}: {failed}")
                with patch.object(OmpAdapter, "run", return_value=failed):
                    probe = adapter.probe(model="offline/recovery", work_dir=str(case))
                assert_true(probe["stream_failed"] is (expected == "streaming_failed")
                            and probe["reason"] == ("probe_timeout" if mode == "timeout" else "probe_stream_failed"),
                            f"{mode}: the watchdog distinguishes dropped streams from timeout")
                assert_true("Recovered offline evidence for " + session_id not in failed.get("content", ""),
                            f"{mode}: a partial assistant answer cannot become evidence")
                assert_true(captured == [session_id] and meta.get("provider_session_id") == session_id,
                            f"{mode}: the live captured identity survives the failure")
                assert_true(not meta.get("resumed") and not meta.get("thread_changed"),
                            f"{mode}: the first call owns a fresh provider session")
                assert_true(meta.get("output_complete") is True and not meta.get("stdin_write_failed"),
                            f"{mode}: actual stdin and both output pipes finished draining: {meta}")
                if mode == "timeout":
                    assert_true(meta.get("timed_out") is True and meta.get("returncode") not in (None, 0),
                                f"timeout: the blocked child was terminated and reaped: {meta}")
                    assert_true((meta.get("kill") or {}).get("ok") is True,
                                f"timeout: real process termination succeeded: {meta}")
                else:
                    assert_true(meta.get("timed_out") is False and not meta.get("kill"),
                                f"{mode}: a natural EOF/reset is not misreported as timeout")
                    assert_true(meta.get("returncode") == (7 if mode == "reset" else 0),
                                f"{mode}: preserve the real child exit status: {meta}")

                store.bind_provider(session, "codex")
                assert_true(session["provider_session_id"] is None, "Codex cannot resume the OMP thread")
                store.update_provider_session_id(session, "codex-thread")

                # A fresh Python caller has no original adapter, session dictionary
                # or module cache. Only the callback's saved JSON crosses restart.
                restart_code = '''
import json
import sys
from pathlib import Path
repo, directory, command = sys.argv[1:]
sys.path[:0] = [str(Path(repo) / "src"), repo]
from tests.checks.omp_recovery import OmpAdapter, SessionManager, _run_child
root = Path(directory)
store = SessionManager(root / "sessions")
session = store.load_or_create("offline-recovery")
store.bind_provider(session, "omp")
adapter = OmpAdapter(command=command, timeout_seconds=5)
adapter.poll_interval = 0.2
created = []
adapter.on_session_created = created.append
result, observed = _run_child(adapter, "resume", root, session,
    root / "resumed-child.json", store.session_dir / "offline-recovery.json",
    root / "session-saved")
print(json.dumps({"result": result, "observed": observed, "created": created}))
'''
                restart = subprocess.run(
                    [sys.executable, "-I", "-c", restart_code,
                     str(Path(__file__).resolve().parents[2]), str(case), command],
                    cwd=str(case), capture_output=True, text=True, encoding="utf-8",
                    timeout=15, **no_console(),
                )
                assert_true(restart.returncode == 0,
                            f"{mode}: fresh caller resumes from the saved record: {restart.stderr}")
                restarted = json.loads(restart.stdout)
                recovered, resumed = restarted["result"], restarted["observed"]
                resumed_meta = recovered.get("meta") or {}
                assert_true(recovered["ok"] and recovered["content"] == "Recovered offline evidence for " + session_id,
                            f"{mode}: resumed real transport returns the completed evidence: {recovered}")
                args = resumed["args"]
                assert_true("--session-id" not in args and args[args.index("--resume") + 1] == session_id,
                            f"{mode}: restart sends the persisted id, never a fresh session")
                assert_true(resumed_meta.get("resumed") is True and not resumed_meta.get("thread_changed")
                            and resumed_meta.get("provider_session_id") == session_id and not restarted["created"],
                            f"{mode}: resume retains identity without creating another provider session")
