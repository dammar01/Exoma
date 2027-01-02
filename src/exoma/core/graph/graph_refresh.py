"""Host-independent lifecycle triggers and detached worker for `graphify update`.

Keeps `graphify-out/graph.json` fresh across hosts (Claude, Agy, Codex, OpenCode) at
bounded lifecycle boundaries (`execute_end`, `verify_pass`, `git_commit`, `manual`)
with source-extension filtering, cooldown deduplication, and `.refresh.lock` safety.
Never runs `graphify init`, `graphify build`, or `graphify watch`.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from exoma.core.graph import graph_index
from exoma.core.runtime.config_defaults import graph_refresh_cooldown_seconds
from exoma.core.workspace.workspace_paths import atomic_write_text, workflow_paths
from exoma.utils import git, osutil

DEFAULT_BEAT_INTERVAL_S = 15.0
STATE_FILENAME = "graph-refresh-state.json"

_WORKER = r'''
import json, os, shutil, subprocess, sys, time
root, trigger, token = sys.argv[1], sys.argv[2], sys.argv[3]
interval = float(sys.argv[4])
graph = os.path.join(root, "graphify-out", "graph.json")
lock = os.path.join(root, "graphify-out", ".refresh.lock")

def beat(graphify_pid):
    staged = lock + ".beat." + token
    try:
        with open(lock, encoding="utf-8") as fh:
            current = json.load(fh)
        if current.get("token") != token:
            return
        current["beat"] = int(time.time())
        current["graphify_pid"] = graphify_pid
        with open(staged, "w", encoding="utf-8") as fh:
            json.dump(current, fh)
        os.replace(staged, lock)
    except Exception:
        pass
    finally:
        try:
            os.remove(staged)
        except OSError:
            pass

hide = {}
if os.name == "nt":
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0
    hide = {"startupinfo": info, "creationflags": 0x08000000}

outcome, exit_code, graphify_ms, rewritten = "error", None, 0, False
try:
    before = os.path.getmtime(graph)
    started = time.monotonic()
    proc = subprocess.Popen(
        [shutil.which("graphify") or "graphify", "update"],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **hide,
    )
    beat(proc.pid)
    while True:
        try:
            exit_code = proc.wait(timeout=interval)
            break
        except subprocess.TimeoutExpired:
            beat(proc.pid)
    graphify_ms = int((time.monotonic() - started) * 1000)
    rewritten = os.path.getmtime(graph) != before
    if rewritten:
        try:
            with open(graph, encoding="utf-8") as fh:
                json.load(fh)
            outcome = "refreshed"
        except Exception:
            outcome = "corrupt"
except Exception:
    pass
finally:
    data = os.path.join(root, ".workflow", "data")
    if os.path.isdir(data):
        row = {
            "kind": "graph_refresh",
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "hook": "runtime",
            "trigger": trigger,
            "outcome": outcome,
            "graphify_ms": graphify_ms,
            "graphify_exit": exit_code,
            "graph_rewritten": rewritten,
        }
        try:
            with open(os.path.join(data, "quality.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
        except Exception:
            pass
    try:
        with open(lock, encoding="utf-8") as fh:
            owned = json.load(fh).get("token") == token
        if owned:
            os.remove(lock)
    except Exception:
        pass
'''


def _state_path(project_root: Path) -> Path:
    return workflow_paths(Path(project_root))["data_dir"] / STATE_FILENAME


def _quality_path(project_root: Path) -> Path:
    return workflow_paths(Path(project_root))["data_dir"] / "quality.jsonl"


def _write_quality_row(project_root: Path, row: dict) -> None:
    try:
        path = _quality_path(project_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "kind": "graph_refresh",
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "hook": "runtime",
            **row,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload) + "\n")
    except OSError:
        pass


def _is_source_path(rel_path: str) -> bool:
    norm = str(rel_path or "").replace("\\", "/").lstrip("./")
    if not norm or not norm.lower().endswith(graph_index.SOURCE_EXTENSIONS):
        return False
    parts = Path(norm).parts
    return not any(part.lower() in graph_index._SKIP_DIRS for part in parts[:-1])


def _read_refresh_state(project_root: Path) -> dict:
    try:
        data = json.loads(_state_path(project_root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_refresh_state(project_root: Path, payload: dict) -> None:
    try:
        atomic_write_text(_state_path(project_root), json.dumps(payload, sort_keys=True))
    except OSError:
        pass


def _last_quality_refresh_ts(project_root: Path) -> float | None:
    path = _quality_path(project_root)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines[-50:]):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") == "graph_refresh":
            if row.get("outcome") == "refreshed":
                try:
                    return path.stat().st_mtime
                except OSError:
                    return None
    return None


def _hand_off_lock(lock_path: Path, token: str, worker_pid: int) -> None:
    staged = lock_path.with_name(lock_path.name + f".handoff.{token}")
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        if data.get("token") != token:
            return
        data["pid"] = worker_pid
        data["beat"] = int(time.time())
        staged.write_text(json.dumps(data), encoding="utf-8")
        os.replace(staged, lock_path)
    except Exception:
        pass
    finally:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass


def maybe_spawn_refresh(
    project_root: Path,
    *,
    trigger: str,
    changed_paths: list[str] | set[str] | None = None,
    cooldown_seconds: int | None = None,
) -> dict:
    """Spawn a detached `graphify update` worker when gated conditions pass (fail-open)."""
    root = Path(project_root)
    gpath = graph_index.graph_path(root)
    if not gpath.is_file():
        return {"spawned": False, "outcome": "absent", "trigger": trigger}

    graph_index.release_stale_refresh_lock(root)
    if graph_index.refresh_in_progress(root):
        _write_quality_row(root, {"trigger": trigger, "outcome": "skipped_running"})
        return {"spawned": False, "outcome": "skipped_running", "trigger": trigger}

    if changed_paths is not None:
        source_hits = [p for p in changed_paths if _is_source_path(p)]
        if not source_hits:
            return {"spawned": False, "outcome": "skipped_non_source", "trigger": trigger}

    cooldown = (
        cooldown_seconds
        if cooldown_seconds is not None
        else graph_refresh_cooldown_seconds(root)
    )
    state = _read_refresh_state(root)
    now = time.time()
    if trigger not in ("verify_pass", "git_commit", "manual") and cooldown > 0:
        last_ts = state.get("last_triggered_at")
        if not isinstance(last_ts, (int, float)):
            last_ts = _last_quality_refresh_ts(root)
        if isinstance(last_ts, (int, float)) and (now - float(last_ts)) < cooldown:
            return {"spawned": False, "outcome": "skipped_cooldown", "trigger": trigger}

    if trigger != "git_commit":
        stale = graph_index.is_stale(root)
        if stale is False:
            _write_quality_row(root, {"trigger": trigger, "outcome": "skipped_fresh"})
            return {"spawned": False, "outcome": "skipped_fresh", "trigger": trigger}

    if not shutil.which("graphify"):
        _write_quality_row(root, {"trigger": trigger, "outcome": "no_graphify"})
        return {"spawned": False, "outcome": "no_graphify", "trigger": trigger}

    lock_path = gpath.with_name(graph_index.REFRESH_LOCK_FILENAME)
    token = os.urandom(8).hex()
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        ts = int(now)
        os.write(
            fd,
            json.dumps({"pid": os.getpid(), "token": token, "started": ts, "beat": ts}).encode("utf-8"),
        )
        os.close(fd)
    except OSError:
        return {"spawned": False, "outcome": "skipped_running", "trigger": trigger}

    try:
        beat_s = float(str(os.environ.get("GRAPH_REFRESH_BEAT_S", "")).strip() or DEFAULT_BEAT_INTERVAL_S)
    except ValueError:
        beat_s = DEFAULT_BEAT_INTERVAL_S
    if not (0 < beat_s < graph_index._REFRESH_BEAT_STALE_SECONDS):
        beat_s = DEFAULT_BEAT_INTERVAL_S

    head_sha = git.head_commit(root)
    try:
        worker = subprocess.Popen(
            [sys.executable, "-P", "-c", _WORKER, str(root), trigger, token, str(beat_s)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **osutil.detached_popen_kwargs(),
        )
        _hand_off_lock(lock_path, token, worker.pid)
        _write_refresh_state(
            root,
            {
                "last_triggered_at": now,
                "last_trigger": trigger,
                "last_head": head_sha,
            },
        )
        return {"spawned": True, "outcome": "spawned", "trigger": trigger, "pid": worker.pid}
    except Exception as exc:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "spawned": False,
            "outcome": "error",
            "trigger": trigger,
            "error": f"{type(exc).__name__}: {exc}",
        }
