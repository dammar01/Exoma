"""Readiness checks: doctor, sweep, bundle integrity, MCP scan, prune."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from exoma.core.workspace.workspace_paths import (
    LOCK_TTL_SECONDS,
    WORKSPACE_FILES,
    atomic_write_json,
    atomic_write_text,
    is_workspace,
    now_iso,
    read_json_file,
    workflow_paths,
)
from exoma.utils import osutil
from exoma.utils.osutil import provider_callable

# Split out of this module; re-exported for callers that still import them from here.
from exoma.core.audit.bundle_integrity import (  # noqa: E402,F401
    _bundle_integrity,
    _host_status,
    _expand_home,
    _installed_intent_mode,
    _installed_path_for,
    _marker_block,
    _select_intent_section,
)
from exoma.config.providers import bundled_providers as _bundled_providers  # noqa: E402
from exoma.config.providers import provider_boundary as _provider_boundary  # noqa: E402
from exoma.core.audit.mcp_scan import (  # noqa: E402,F401
    _classify_mcp,
    _mcp_config_candidates,
    _mcp_reachable,
    _scan_mcp,
)

# Providers whose install reports `not_enforceable`: no read boundary holds, and the adapter
# passes the full environment. Selecting one means trusting it; doctor says so every run.
_UNBOUNDED_READ_PROVIDERS = tuple(
    name for name in _bundled_providers() if _provider_boundary(name)["reads"] == "unbounded"
)


def check_writable(path: Path) -> tuple[bool, str | None]:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8"):
            pass
        return True, None
    except OSError as exc:
        return False, str(exc)


def _is_windows_codex_host() -> bool:
    """Whether the Windows Store pwsh.exe alias check applies on this host.

    A named seam rather than a bare `osutil.IS_WINDOWS` read so POSIX tests can
    exercise the Codex pwsh warning/NOT_READY branch without forging the global
    platform flag across earlier subprocess probes (such as `python_callable`,
    whose `osutil.hidden_run_kwargs()` accesses `subprocess.CREATE_NO_WINDOW`).
    """
    return osutil.IS_WINDOWS


def python_callable() -> tuple[bool, str]:
    """Whether the hooks and the generated scripts find an interpreter, the way they look.

    Same order as the launchers (execution-gate.sh and its siblings): the pinned
    python.path first, then `python3`, `python`, `py -3` from PATH, each run and required
    to be at least MIN_PYTHON. A missing `python` alias is not a failure while `python3`
    runs; a Windows Store alias that opens the Store instead of running is.
    """
    pinned = osutil.pinned_python()
    if pinned:
        # The launchers take the pin without asking its version, so a pin left behind by an
        # install under an older Python keeps running there; name it instead of passing it.
        version = osutil._probe_python([pinned])
        if version is not None and version < osutil.MIN_PYTHON:
            minimum = "%d.%d" % osutil.MIN_PYTHON
            return False, (
                f"{pinned} pinned in {osutil.pinned_python_path()} is Python {version[0]}.{version[1]}, "
                f"older than {minimum}: run `exoma install` from a Python >= {minimum} environment, "
                "then `exoma upgrade` in each workspace"
            )
    argv = [pinned] if pinned else osutil.find_python()
    if not argv:
        names = ", ".join(" ".join(c) for c in osutil._PYTHON_CANDIDATES)
        return False, (
            f"no {osutil.pinned_python_path()} and none of {names} runs as "
            f"Python >= {osutil.MIN_PYTHON[0]}.{osutil.MIN_PYTHON[1]}"
        )
    try:
        completed = subprocess.run(
            [*argv, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            **osutil.hidden_run_kwargs(),  # Windows: no console flash on readiness probe
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{' '.join(argv)}: {exc}"
    output = (completed.stdout or completed.stderr or "").strip()
    return completed.returncode == 0, f"{' '.join(argv)}: {output}"


def deselect_hint(host: str, chosen) -> str:
    # One helper for doctor, the install report and --check (installer/base.py).
    from exoma.installer.base import deselect_hint as _hint

    return _hint(host, chosen)


def _free_tier_models(config: dict) -> list[tuple[str, str]]:
    """`(where, model)` for every configured model id that names a free tier.

    Reported, never rewritten. The shape is the evidence: `opencode/mimo-v2.5-free` came
    from a tool-level seed written once and copied into every new project, so a project
    running a `-free` model is usually running a default nobody re-examined. Some are
    deliberate, which is why this is a recommended fix and not an issue.
    """
    found: list[tuple[str, str]] = []
    default = config.get("default_model")
    if isinstance(default, str) and default.lower().endswith("-free"):
        found.append(("default_model", default))
    routes = config.get("routes") if isinstance(config.get("routes"), dict) else {}
    for name, entry in sorted(routes.items()):
        model = entry.get("model") if isinstance(entry, dict) else None
        if isinstance(model, str) and model.lower().endswith("-free") and model != default:
            found.append((f"routes.{name}", model))
    return found


_OLD_GLOBAL_HEADER = "# Claude Code — Personal Global Config (v"
CLAUDE_MD_WARNING_THRESHOLD_CHARS = 40_000
CLAUDE_MD_NEAR_THRESHOLD_CHARS = 36_000
_GRAPHIFY_SCAN_MAX_BYTES = 512 * 1024
_GRAPHIFY_INSTRUCTION_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
_GRAPHIFY_NEGATION = re.compile(
    r"\b(?:never|do\s+not|don't|not\s+yours|jangan|belongs\s+to\s+(?:the\s+)?stop\s+hook|"
    r"owned\s+by\s+(?:the\s+)?stop\s+hook|"
    r"absent|not\s+exists|tidak\s+ada|bootstrap|initial|first\s+time|offer|tawarkan|\.graphifyignore)\b",
    re.IGNORECASE,
)
_GRAPHIFY_DIRECTIVE = re.compile(
    r"^(?:[-*+]\s+|\d+[.)]\s+)?(?:after\b[^.!?]{0,80}?,\s*|setelah\b[^.!?]{0,80}?,\s*)?"
    r"(?:always\s+|must\s+|selalu\s+)?(?:auto[- ]run|run|jalankan)\s+`?graphify\s+update\b",
    re.I,
)
_GRAPHIFY_AFTER_EDIT = re.compile(
    r"\b(?:(?:after|setelah|each|every)\s+(?:(?:every|each|a|code|source|file|kode)\s+){0,3}"
    r"(?:edits?|editing|changes?|modifications?|perubahan)|post[- ]edit|perubahan\s+kode)\b", re.I,
)
_HOOK_LAUNCHERS = frozenset({"bash", "bash.exe", "sh", "sh.exe", "python", "python3", "python.exe", "py", "py.exe"})
_GRAPH_REFRESH_SCRIPTS = frozenset({"graph-refresh.sh", "graph-refresh.py", "graph-refresh.ps1"})


def _split_hook_argv(cmd: str) -> list[tuple[str, str]]:
    """Keep the original spelling alongside each decoded argument for shell expansion."""
    tokens = []
    buf = []
    quote = None
    start = 0
    for index, ch in enumerate(cmd):
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
        elif ch in ('"', "'"):
            quote = ch
        elif ch in (" ", "\t"):
            if index > start:
                tokens.append(("".join(buf), cmd[start:index]))
                buf.clear()
            start = index + 1
        else:
            buf.append(ch)
    if quote is not None:
        return []
    if start < len(cmd):
        tokens.append(("".join(buf), cmd[start:]))
    return tokens


def _matches_installed_graph_refresh_path(token: str, spelling: str, hooks_dir: Path) -> bool:
    """Match installed paths with the expansion permitted by their original quoting."""
    norm = token.replace("\\", "/")
    name = norm.rsplit("/", 1)[-1].lower()
    if name not in _GRAPH_REFRESH_SCRIPTS:
        return False
    parent = norm.rsplit("/", 1)[0] if "/" in norm else ""
    if not parent:
        return False
    lower_parent = parent.lower()
    if lower_parent == "~/.claude/hooks":
        # Bash does not expand `~` inside quotes; only unquoted `~/...` reaches the hook.
        return spelling.startswith("~/")
    if lower_parent in ("$home/.claude/hooks", "${home}/.claude/hooks"):
        return spelling.startswith(("$HOME/", "${HOME}/", '"$HOME/', '"${HOME}/', '"$HOME"/', '"${HOME}"/'))
    if lower_parent == "%userprofile%/.claude/hooks":
        return True
    try:
        resolved_dir = os.path.normcase(os.path.abspath(str(Path(parent))))
        expected_dir = os.path.normcase(os.path.abspath(str(hooks_dir)))
        return resolved_dir == expected_dir
    except OSError:
        return False


def _is_installed_graph_refresh_command(cmd: str, hooks_dir: Path) -> bool:
    """True only when `cmd` directly invokes Exoma's installed graph-refresh hook script."""
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    argv = _split_hook_argv(cmd.strip())
    if not argv:
        return False
    if _matches_installed_graph_refresh_path(argv[0][0], argv[0][1], hooks_dir):
        return True
    launcher = argv[0][0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if launcher not in _HOOK_LAUNCHERS:
        return False
    idx = 1
    if launcher in ("py", "py.exe") and idx < len(argv) and argv[idx][0].startswith("-"):
        idx += 1
    return idx < len(argv) and _matches_installed_graph_refresh_path(argv[idx][0], argv[idx][1], hooks_dir)


def _installed_claude_md_path() -> Path:
    """Installed ~/.claude/CLAUDE.md honoring AGENT_HOME (same root as installer)."""
    return osutil.agent_home() / ".claude" / "CLAUDE.md"


def _claude_md_leftover() -> str | None:
    """~/.claude/CLAUDE.md when it holds the old global header outside the managed block."""
    path = _installed_claude_md_path()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    while (block := _marker_block(text, "WORKFLOW-MAIN-AGENT:START", "WORKFLOW-MAIN-AGENT:END")):
        text = text.replace(block, "")
    found = any(line.startswith(_OLD_GLOBAL_HEADER) for line in text.splitlines())
    return str(path) if found else None


def _claude_md_leftover_exact_cleanable() -> bool:
    """True when the leftover header in ~/.claude/CLAUDE.md matches an exact removable template."""
    from exoma.installer.base import _has_symlink_component, strip_exact_legacy_claude_header_bytes

    home = osutil.agent_home()
    path = home / ".claude" / "CLAUDE.md"
    if _has_symlink_component(path, home):
        return False
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    _, matched = strip_exact_legacy_claude_header_bytes(raw)
    return matched is not None


def _claude_md_size() -> dict:
    """Measure installed ~/.claude/CLAUDE.md against the documented context warning boundary."""
    path = _installed_claude_md_path()
    base = {
        "path": str(path),
        "warning_threshold_chars": CLAUDE_MD_WARNING_THRESHOLD_CHARS,
        "near_threshold_chars": CLAUDE_MD_NEAR_THRESHOLD_CHARS,
        "threshold_source": "claude_code_prompt_budget_advisory",
    }
    if not path.exists():
        return {**base, "status": "absent"}
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeDecodeError) as exc:
        return {**base, "status": "unavailable", "error": type(exc).__name__}
    managed = _marker_block(text, "WORKFLOW-MAIN-AGENT:START", "WORKFLOW-MAIN-AGENT:END")
    total_chars = len(text)
    managed_chars = len(managed) if managed else 0
    user_chars = max(0, total_chars - managed_chars)
    if total_chars >= CLAUDE_MD_WARNING_THRESHOLD_CHARS:
        status = "over_threshold"
    elif total_chars >= CLAUDE_MD_NEAR_THRESHOLD_CHARS:
        status = "near_threshold"
    else:
        status = "ok"
    return {
        **base,
        "status": status,
        "total_chars": total_chars,
        "total_bytes": len(raw),
        "managed_block_chars": managed_chars,
        "user_chars": user_chars,
        "remaining_chars": CLAUDE_MD_WARNING_THRESHOLD_CHARS - total_chars,
    }


def _claude_graph_refresh_hook_state() -> str:
    """Check whether Claude settings.json registers Exoma's Stop graph-refresh hook."""
    home = osutil.agent_home()
    settings_path = home / ".claude" / "settings.json"
    hooks_dir = home / ".claude" / "hooks"
    if not settings_path.exists():
        return "inactive"
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unavailable"
    if isinstance(data, dict) and data.get("disableAllHooks") is True:
        return "inactive"
    hooks = data.get("hooks") if isinstance(data, dict) else None
    stop_entries = hooks.get("Stop") if isinstance(hooks, dict) else None
    if not isinstance(stop_entries, list):
        return "inactive"
    for entry in stop_entries:
        sub = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(sub, list):
            continue
        for hook in sub:
            cmd = str(hook.get("command") or "") if isinstance(hook, dict) else ""
            if isinstance(hook, dict) and hook.get("type") == "command" and _is_installed_graph_refresh_command(cmd, hooks_dir):
                for token, quoted in _split_hook_argv(cmd):
                    if _matches_installed_graph_refresh_path(token, quoted, hooks_dir):
                        script = hooks_dir / token.replace("\\", "/").rsplit("/", 1)[-1]
                        if script.is_file() and not script.is_symlink():
                            return "active"
    return "inactive"


def _graphify_instruction_conflict(project_root: Path) -> dict:
    """Detect project-owned instructions telling the agent to run post-edit `graphify update`
    while Exoma's Claude Stop hook already owns graph refresh. Read-only; never edits files."""
    hook_state = _claude_graph_refresh_hook_state()
    if hook_state == "active" and not (project_root / "graphify-out" / "graph.json").is_file():
        hook_state = "no_graph"
    if hook_state == "active" and not shutil.which("graphify"):
        hook_state = "no_graphify"
    checked: list[str] = []
    unreadable: list[str] = []
    truncated: list[str] = []
    conflicts: list[dict] = []
    if hook_state != "active":
        return {
            "status": "unavailable" if hook_state == "unavailable" else "inactive_hook",
            "stop_hook": hook_state,
            "hook_execution": "unconfirmed",
            "checked_files": checked,
            "conflicts": conflicts,
        }
    for rel in _GRAPHIFY_INSTRUCTION_FILES:
        path = project_root / rel
        try:
            if not stat.S_ISREG(path.lstat().st_mode) or path.parent.is_symlink():
                unreadable.append(rel)
                continue
            with path.open("rb") as fh:
                raw = fh.read(_GRAPHIFY_SCAN_MAX_BYTES + 1)
            if len(raw) > _GRAPHIFY_SCAN_MAX_BYTES:
                truncated.append(rel)
                raw = raw[:_GRAPHIFY_SCAN_MAX_BYTES].rpartition(b"\n")[0]
            text = raw.decode("utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError):
            unreadable.append(rel)
            continue
        checked.append(rel)
        # Ignore Exoma's own managed block if present; inspect only project-owned lines.
        managed = _marker_block(text, "WORKFLOW-MAIN-AGENT:START", "WORKFLOW-MAIN-AGENT:END")
        managed_lines: set[int] = set()
        if managed:
            start_idx = text.find(managed)
            if start_idx >= 0:
                first_line = text[:start_idx].count("\n") + 1
                span = managed.count("\n") + 1
                managed_lines = set(range(first_line, first_line + span))
        fence = ""
        in_comment = False
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if lineno in managed_lines:
                continue
            if fence:
                if len(line) >= len(fence) and not line.strip(fence[0]):
                    fence = ""
                continue
            marker = re.match(r"^(`{3,}|~{3,})", line)
            if marker:
                fence = marker[1]
                continue
            if in_comment or "<!--" in line:
                in_comment = "-->" not in line
                continue
            if "graphify update" not in line.lower():
                continue
            if _GRAPHIFY_NEGATION.search(line):
                continue
            if _GRAPHIFY_DIRECTIVE.search(line) and _GRAPHIFY_AFTER_EDIT.search(line):
                conflicts.append({"file": rel, "line": lineno})
    status = "conflict" if conflicts else ("unavailable" if unreadable and not checked else "none")
    if truncated or (unreadable and checked):
        status = "partial"
    result = {
        "status": status,
        "stop_hook": hook_state,
        "hook_execution": "unconfirmed",
        "truncated_files": truncated,
        "checked_files": checked,
        "conflicts": conflicts,
    }
    if unreadable:
        result["unreadable_files"] = unreadable
    return result


# What a v3.5.x layout legitimately keeps at the .workflow root, so doctor does not call a
# not-yet-migrated workspace's own data "stray".
_LEGACY_ROOT_ITEMS = frozenset(
    {
        "sessions", "provider-sessions", "reports", "audit.jsonl", "usage.jsonl", "quality.jsonl",
        "redactions.jsonl", "evidence.jsonl", "facts.jsonl", "recurrence-cache.json",
        "capabilities.json", "graph-meta.json", "graph-stale.json", "e2e-knowledge.jsonl",
        "state.json", "scope.json", "command-cache.json", "runtime", "logs",
        "facts.jsonl.lock", "evidence.jsonl.lock", "e2e-knowledge.jsonl.lock", "promote.lock",
    }
)


GATE_SKIPS_FILE = "gate-skips.jsonl"
GATE_BLOCKS_FILE = "gate-blocks.jsonl"
# How far back /.doctor reports gate skips and refusals. A week covers the sessions a user still
# remembers; older rows describe a setup that has likely changed since. Not measured.
GATE_SKIP_WINDOW_DAYS = 7
GATE_BLOCKS_MAX_FILES = 64
GATE_BLOCKS_MAX_BYTES_PER_FILE = 256 * 1024
GATE_BLOCKS_MAX_LINES = 5000
_GATE_BLOCK_HOOKS = frozenset({
    "intent-gate-check", "execution-gate", "agy-host", "codex-host", "opencode-host", "omp-host",
})
_GATE_BLOCK_RULES = frozenset({
    "preflight", "preflight_quota", "runner_malformed", "session_binding",
    "runner_write", "escape_write", "commit_unapproved", "outside_root", "outside_scope",
    "execute_direct_test", "verify_failed_readonly", "verify_readonly", "verify_replay",
})


def _gate_skips(project_root: Path, data_dir: Path) -> dict | None:
    """Recent pre-flight gate skips for this project, or None when there are none.

    Sample up to 512 session entries in filesystem order, up to 64 local logs and the
    project-filtered shared log. Each tail is limited to 256 KiB over seven days.
    A cap or read error marks the sample partial. Malformed rows are skipped.
    """
    import json as _json

    cutoff = datetime.now(timezone.utc) - timedelta(days=GATE_SKIP_WINDOW_DAYS)
    canonical_root = os.path.normcase(os.path.realpath(str(project_root)))
    # The hooks record the real path; rows from before they did name the path as given.
    own_roots = {canonical_root, os.path.normcase(os.path.abspath(str(project_root)))}
    own_digest = hashlib.sha256(canonical_root.encode("utf-8")).hexdigest()
    files: list[tuple[Path, bool]] = []
    sessions = Path(data_dir) / "sessions"
    partial = False
    try:
        with os.scandir(sessions) as entries:
            for index, entry in enumerate(entries):
                if index >= 512:
                    partial = True
                    break
                if entry.is_dir(follow_symlinks=False):
                    path = Path(entry.path) / "runtime" / GATE_SKIPS_FILE
                    if path.is_file():
                        if len(files) >= GATE_BLOCKS_MAX_FILES:
                            partial = True
                            break
                        files.append((path, False))
    except FileNotFoundError:
        pass
    except OSError:
        partial = True
    files.append((Path(os.path.expanduser("~")) / ".claude" / GATE_SKIPS_FILE, True))
    by_reason: dict[str, int] = {}
    by_hook: dict[str, dict[str, int]] = {}
    latest = None
    for path, shared in files:
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - GATE_BLOCKS_MAX_BYTES_PER_FILE))
                raw = stream.read(GATE_BLOCKS_MAX_BYTES_PER_FILE)
            if size > GATE_BLOCKS_MAX_BYTES_PER_FILE:
                partial = True
                raw = raw.partition(b"\n")[2]
            lines = raw.decode("utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            continue
        except OSError:
            partial = True
            continue
        for line in lines:
            try:
                row = _json.loads(line)
                at = datetime.fromisoformat(str(row.get("at")))
            except (ValueError, TypeError, AttributeError, RecursionError):
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            if at < cutoff:
                continue
            if shared:
                root = row.get("root")
                matches = row.get("root_digest") == own_digest or (
                    root and os.path.normcase(os.path.abspath(str(root))) in own_roots
                )
                if not matches:
                    continue
            reason = str(row.get("reason") or "unknown")
            by_reason[reason] = by_reason.get(reason, 0) + 1
            hook_reasons = by_hook.setdefault(str(row.get("hook") or "preflight"), {})
            hook_reasons[reason] = hook_reasons.get(reason, 0) + 1
            if latest is None or at > latest:
                latest = at
    if not by_reason and not partial:
        return None
    return {
        "status": "partial" if partial else "complete",
        "count": sum(by_reason.values()),
        "by_reason": by_reason,
        "by_hook": by_hook,
        "latest": latest.isoformat() if latest else None,
    }


def _gate_blocks(
    project_root: Path,
    data_dir: Path,
    *,
    window_days: int = GATE_SKIP_WINDOW_DAYS,
    max_files: int = GATE_BLOCKS_MAX_FILES,
    max_bytes_per_file: int = GATE_BLOCKS_MAX_BYTES_PER_FILE,
    max_lines: int = GATE_BLOCKS_MAX_LINES,
    max_scan_entries: int = 512,
) -> dict:
    """Bounded, privacy-safe summary of recent gate refusals across project sessions."""
    import json as _json
    import stat as _stat

    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    sessions = Path(data_dir) / "sessions"
    candidates: list[tuple[float, Path]] = []
    unreadable_files = 0
    truncated = False
    try:
        scanned_entries = 0
        with os.scandir(sessions) as entries_iter:
            for entry in entries_iter:
                if scanned_entries >= max_scan_entries:
                    truncated = True
                    break
                scanned_entries += 1
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    unreadable_files += 1
                    continue
                path = Path(entry.path) / "runtime" / GATE_BLOCKS_FILE
                try:
                    st = path.stat()
                except FileNotFoundError:
                    continue
                except OSError:
                    unreadable_files += 1
                    continue
                if not _stat.S_ISREG(st.st_mode):
                    unreadable_files += 1
                    continue
                candidates.append((st.st_mtime, path))
    except FileNotFoundError:
        pass
    except OSError:
        unreadable_files += 1
    candidates.sort(key=lambda item: item[0], reverse=True)
    if len(candidates) > max_files:
        candidates = candidates[:max_files]
        truncated = True

    by_rule: dict[str, int] = {}
    by_hook: dict[str, int] = {}
    readable_files = 0
    blocked_by_rule: dict[str, int] = {}
    total = 0
    blocked = 0
    warned = 0
    invalid_rows = 0
    lines_scanned = 0
    latest: datetime | None = None

    for _mtime, path in candidates:
        if lines_scanned >= max_lines:
            truncated = True
            break
        try:
            st = path.stat()
            if not _stat.S_ISREG(st.st_mode):
                unreadable_files += 1
                continue
            with path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                dropped_prefix = False
                if size > max_bytes_per_file:
                    fh.seek(size - max_bytes_per_file)
                    dropped_prefix = True
                    truncated = True
                else:
                    fh.seek(0)
                raw = fh.read(max_bytes_per_file + 1)
                if len(raw) > max_bytes_per_file:
                    raw = raw[:max_bytes_per_file]
                    truncated = True
        except OSError:
            unreadable_files += 1
            continue
        readable_files += 1
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if dropped_prefix and lines:
            lines = lines[1:]
        for line in lines:
            if not line.strip():
                continue
            if lines_scanned >= max_lines:
                truncated = True
                break
            lines_scanned += 1
            try:
                row = _json.loads(line)
            except (ValueError, RecursionError):
                invalid_rows += 1
                continue
            if not isinstance(row, dict):
                invalid_rows += 1
                continue
            try:
                at = datetime.fromisoformat(str(row.get("at")))
            except (ValueError, TypeError, AttributeError):
                invalid_rows += 1
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            if at < cutoff:
                continue
            raw_rule = row.get("rule")
            raw_hook = row.get("hook")
            if not isinstance(raw_rule, str) or not raw_rule.strip() or not isinstance(raw_hook, str) or not raw_hook.strip():
                invalid_rows += 1
                continue
            rule = raw_rule if raw_rule in _GATE_BLOCK_RULES else "other"
            hook = raw_hook if raw_hook in _GATE_BLOCK_HOOKS else "other"
            exit_code = row.get("exit")
            mode = str(row.get("mode") or "")
            if isinstance(exit_code, int) and not isinstance(exit_code, bool):
                is_blocked = exit_code != 0
            else:
                is_blocked = mode != "warn"
            total += 1
            if is_blocked:
                blocked += 1
                blocked_by_rule[rule] = blocked_by_rule.get(rule, 0) + 1
            else:
                warned += 1
            by_rule[rule] = by_rule.get(rule, 0) + 1
            by_hook[hook] = by_hook.get(hook, 0) + 1
            if latest is None or at > latest:
                latest = at

    if unreadable_files > 0 and readable_files == 0 and not truncated:
        status = "unavailable"
    elif unreadable_files > 0 or invalid_rows > 0 or truncated:
        status = "partial"
    elif total == 0:
        status = "none"
    else:
        status = "ok"

    return {
        "status": status,
        "total": total,
        "blocked": blocked,
        "blocked_by_rule": dict(sorted(blocked_by_rule.items())),
        "warned": warned,
        "window_days": window_days,
        "by_rule": dict(sorted(by_rule.items())),
        "by_hook": dict(sorted(by_hook.items())),
        "latest": latest.isoformat() if latest else None,
        "invalid_rows": invalid_rows,
        "unreadable_files": unreadable_files,
        "truncated": truncated,
    }


def run_doctor(
    project_root: Path, provider_command: str, session_id: str | None = None, main_host: str | None = None
) -> dict:
    from exoma.config.hosts import command_invocation
    from exoma.core.runtime.config_defaults import validate_config
    from exoma.core.runtime.scripts import script_drift
    from exoma.core.runtime.upgrade import needs_upgrade, resolve_runtime, workspace_versions

    def invoke(name):
        return command_invocation(main_host or "claude", name)

    try:
        paths = workflow_paths(project_root, session_id)
    except OSError as exc:
        return {
            "ok": False, "content": f"NOT_READY: {exc}",
            "meta": {"status": "NOT_READY", "issues": [str(exc)], "doctor_report": None,
                     "recommended_fixes": ["Inspect the workspace layout and reconcile its task stream."],
                     "project_root": str(project_root)},
        }
    issues: list[str] = []
    recommended_fixes: list[str] = []
    checks: dict[str, object] = {}

    checks["project_root_valid"] = project_root.exists()
    # Without a workspace doctor only reads: a probe or a report would create `.workflow/`
    # in a project that never asked for one.
    in_workspace = is_workspace(project_root)

    def workspace_writable(path: Path) -> tuple[bool | str, str | None]:
        return check_writable(path) if in_workspace else ("skipped: no workspace", None)

    def workspace_folder_writable(folder: Path) -> tuple[bool | str, str | None]:
        probe = folder / ".touch"
        outcome = workspace_writable(probe)
        if in_workspace:
            try:
                probe.unlink()
            except OSError:
                pass  # never created: `outcome` already says why
        return outcome

    if not in_workspace:
        issues.append(
            f".workflow has none of {', '.join(WORKSPACE_FILES)}"
            if paths["workflow_dir"].exists() else ".workflow directory missing"
        )
        recommended_fixes.append("Run init first")
    else:
        from exoma.core.runtime.migrations import LAYOUT_VERSION, _EDITABLE, _SCRIPT_STEMS, pending_migration
        from exoma.core.workspace.workspace_paths import DATA_DIRNAME, is_legacy_layout

        legacy = is_legacy_layout(project_root)
        staging_name = f"{DATA_DIRNAME}.migrating"
        stray = sorted(
            entry.name
            for entry in paths["workflow_dir"].iterdir()
            if entry.name not in _EDITABLE
            and entry.name != staging_name
            and not (entry.name.partition(".")[0] in _SCRIPT_STEMS and entry.name.partition(".")[2] in ("ps1", "sh"))
            and not (legacy and entry.name in _LEGACY_ROOT_ITEMS)
        )
        pending = None if legacy else pending_migration(project_root)
        staging_left = (paths["workflow_dir"] / staging_name).is_dir()
        checks["workspace_layout"] = {
            "layout_version": 1 if legacy else LAYOUT_VERSION,
            "data_dir": str(paths["data_dir"]),
            "stray_at_root": stray or "none",
            "migration_pending": pending["pending"] if pending else "none",
            "migration_staging_leftover": staging_left,
        }
        if pending:
            # An issue, unlike the legacy layout: an unconverted secrets.json stops every
            # browser run, and stale evidence paths quietly defeat reuse.
            issues.append(f"workspace migration incomplete: still to run {', '.join(pending['pending']) or 'finalize'}")
            recommended_fixes.append("Run `--command upgrade` to resume the migration from the step that failed")
        if staging_left:
            issues.append(f".workflow/{staging_name}/ is left from an interrupted migration")
            recommended_fixes.append(
                f"Run `--command upgrade`: it restores .workflow/{staging_name}/ to the root, or names the "
                "entries that exist in both places for you to reconcile first"
                if legacy
                else f"Run `--command upgrade`: it carries backups-only .workflow/{staging_name}/ into data/, "
                "and otherwise refuses, naming the entries to compare with data/ and reconcile by hand"
            )
        if legacy:
            # A recommendation, not an issue: the runtime reads a v3.5.x layout correctly.
            recommended_fixes.append(
                "Run `--command upgrade` to move .workflow's internal files into .workflow/data/ "
                "(backed up first; config.json becomes overrides only)"
            )
        if stray:
            recommended_fixes.append(
                f"Unrecognised files at the .workflow root: {', '.join(stray)} — nothing reads "
                "them; move or delete them if they are not yours"
            )

    # config.json is static (strict); per-session state/scope/cache are created lazily
    # on first delegated call, so absence is normal, not a failure.
    try:
        checks["config_json_valid"] = paths["config"].exists() and isinstance(
            read_json_file(paths["config"]), dict
        )
    except ValueError as exc:
        checks["config_json_valid"] = False
        issues.append(str(exc))
        recommended_fixes.append(f"Fix invalid JSON at {paths['config']}")

    for key, path in {
        "state_json_valid": paths["state"],
        "scope_json_valid": paths["scope"],
        "command_cache_json_valid": paths["command_cache"],
    }.items():
        if not path.exists():
            checks[key] = "lazy (created on first delegated call)"
            continue
        try:
            checks[key] = isinstance(read_json_file(path), dict)
        except ValueError as exc:
            checks[key] = False
            issues.append(str(exc))
            recommended_fixes.append(f"Fix invalid JSON at {path}")

    runtime_writable, runtime_error = workspace_folder_writable(paths["runtime_dir"])
    checks["runtime_folder_writable"] = runtime_writable
    if runtime_error:
        issues.append(f"runtime folder not writable: {runtime_error}")

    # The global job store: every delegated submit writes it, from outside the project.
    # Run inside the host's sandbox, this fails exactly when submit would (CASE-034).
    from exoma.config.settings import JOB_DIR
    from exoma.core.jobs.job_lifecycle import job_store_fix

    job_probe = JOB_DIR / ".doctor-probe"
    job_store_writable, job_store_error = check_writable(job_probe)
    try:
        job_probe.unlink()
    except OSError:
        pass
    checks["job_store_writable"] = job_store_writable
    if job_store_error:
        fix = job_store_fix(JOB_DIR)
        issues.append(f"job store not writable: {job_store_error}")
        recommended_fixes.append(
            f"Grant the host's sandbox write access to {fix['writable_root']}. For Codex, run "
            "`exoma install` again with codex among the chosen hosts (it writes the grant into "
            "~/.codex/config.toml unless you "
            f"keep your own [sandbox_workspace_write] table), or add to that file:\n{fix['snippet']}\n"
            "`exoma install --check` reports whether the grant Exoma wrote is missing or drifted; "
            "doctor only probes the store. "
            "Or start the host with EXOMA_HOME set to a directory it can write"
        )

    prompt_writable, prompt_error = workspace_writable(paths["prompt"])
    checks["prompt_writable"] = prompt_writable
    if prompt_error:
        issues.append(f"prompt.txt not writable: {prompt_error}")

    try:
        if paths["prompt_meta"].exists():
            read_json_file(paths["prompt_meta"])
        checks["prompt_meta_valid_or_creatable"] = True
    except ValueError as exc:
        checks["prompt_meta_valid_or_creatable"] = False
        issues.append(str(exc))

    lock_state = "missing"
    if paths["lock"].exists():
        try:
            lock_data = read_json_file(paths["lock"])
            created = datetime.fromisoformat(lock_data.get("created_at"))
            lock_state = (
                "active"
                if datetime.now(timezone.utc) - created
                <= timedelta(seconds=LOCK_TTL_SECONDS)
                else "stale"
            )
        except Exception:
            lock_state = "stale"
    checks["lock_state"] = lock_state
    if lock_state == "stale":
        # "stale" alone is a diagnosis that stops at the adjective: it names the state and
        # leaves the user to guess the remedy. A stale lock blocks every delegated call in
        # this session, so the way out belongs next to the finding, not in the docs.
        recommended_fixes.append(
            f"Session lock older than {LOCK_TTL_SECONDS}s and blocking delegated calls: "
            f"run `--command clean` for this session, or delete {paths['lock']} "
            "once no worker is still running"
        )

    # The graph refresh lock. graphify runs without a time limit (DEC-042), so a hung one
    # holds the graph for as long as its worker lives: readers fall back to no graph leads.
    # Reported, never a readiness issue, because delegated work goes on without the graph.
    from exoma.core.graph import graph_index

    refresh = graph_index.refresh_lock_state(project_root)
    checks["graph_refresh_lock"] = {k: refresh[k] for k in ("state", "age", "beat_age", "pid", "graphify_pid") if k in refresh}
    if refresh["state"] == "active" and refresh.get("age", 0) >= 3600:
        recommended_fixes.append(
            f"A graph refresh has held {refresh['path']} for {refresh['age'] // 60} min (worker pid "
            f"{refresh.get('pid')}, graphify pid {refresh.get('graphify_pid')}); the graph is unread meanwhile. "
            "If graphify is stuck, stop that process; its lock then goes stale and `--command clean` removes it"
        )
    elif refresh["state"] == "stale":
        recommended_fixes.append(
            f"Graph refresh lock {refresh['path']} has no live worker behind it: run `--command clean` to remove it"
        )

    reports_writable, reports_error = workspace_writable(paths["doctor_report"])
    checks["reports_folder_writable"] = reports_writable
    if reports_error:
        issues.append(f"reports folder not writable: {reports_error}")

    gitignore_ok = False
    gitignore_path = project_root / ".gitignore"
    if gitignore_path.exists():
        gitignore_ok = ".workflow/" in [
            line.strip()
            for line in gitignore_path.read_text(encoding="utf-8").splitlines()
        ]
    checks["root_gitignore_ignores_workflow"] = gitignore_ok
    if not gitignore_ok:
        issues.append("root .gitignore does not ignore .workflow/")
        recommended_fixes.append("Add .workflow/ to root .gitignore or rerun init")

    # --- promote readiness ---
    # Doctor used to answer READY for a workspace where /.promote could not run at all.
    # A readiness report that is silent about a command's preconditions is worse than one
    # that omits the command: the user reads READY and blames the feature.
    from exoma.core.knowledge import schema as knowledge_schema
    from exoma.core.knowledge import store as knowledge_store
    from exoma.core.runtime.config_defaults import knowledge_relevant_limit, production_branch
    from exoma.utils import git as git_util

    try:
        knowledge_dir = knowledge_store.knowledge_dir(project_root)
    except knowledge_store.KnowledgePathError as exc:
        knowledge_dir = None
        checks["knowledge_folder_writable"] = False
        issues.append(f"knowledge folder refused: {exc}")
        recommended_fixes.append("Point policies.knowledge_dir at a directory inside the project")
    if knowledge_dir is None:
        pass
    elif knowledge_dir.exists():
        knowledge_writable, knowledge_error = workspace_folder_writable(knowledge_dir)
        checks["knowledge_folder_writable"] = knowledge_writable
        if knowledge_error:
            issues.append(f"knowledge folder not writable: {knowledge_error}")
            recommended_fixes.append(f"Make {knowledge_dir} writable, or repoint policies.knowledge_dir")
    else:
        # Absence is the normal state for a project that has never promoted. Reported as
        # lazy rather than missing so it does not read as a fault to fix.
        checks["knowledge_folder_writable"] = "lazy (created on first promotion)"

    expected_branch = production_branch(project_root)
    current_branch = git_util.current_branch(project_root)
    checks["promote_branch"] = {
        "production_branch": expected_branch,
        "current_branch": current_branch,
        "promotable": current_branch == expected_branch,
    }
    if current_branch != expected_branch:
        # NOT an issue. Working on a feature branch is the normal case, and flagging it
        # would make doctor cry wolf on every branch. It is reported so that a later
        # refusal from promote-write is something the user was already told about.
        recommended_fixes.append(
            f"{invoke('promote')} only writes from {expected_branch!r}"
            + (f"; currently on {current_branch!r}" if current_branch else "; currently on no branch")
        )

    malformed: list[str] = []
    invalid: list[str] = []
    for doc_id in knowledge_store.list_docs(project_root):
        loaded = knowledge_store.load(project_root, doc_id)
        if not loaded.get("ok"):
            malformed.append(doc_id)
            continue
        if knowledge_schema.validate(loaded.get("doc")):
            invalid.append(doc_id)
    checks["knowledge_documents"] = {
        "count": len(knowledge_store.list_docs(project_root)),
        "malformed": malformed,
        "schema_invalid": invalid,
    }
    if malformed or invalid:
        # These are shared, Git-tracked files. A broken one is somebody's merge landing
        # badly, and the next promotion of that subject refuses rather than repairs it.
        issues.append(
            "knowledge documents unreadable or schema-invalid: "
            + ", ".join(sorted(malformed + invalid))
        )
        recommended_fixes.append(
            f"Repair or remove the reported file(s) under {knowledge_dir}"
        )

    checks["knowledge_relevant_limit"] = knowledge_relevant_limit(project_root)

    # The scripts call the running build; what agent-workflow recorded (a checkout's
    # main.py, $AGENT_PATH) is reported under `legacy` and never followed.
    checks["runtime_resolver"] = resolve_runtime(project_root)

    python_ok, python_output = python_callable()
    checks["python_callable"] = {"ok": python_ok, "output": python_output}
    if not python_ok:
        issues.append(f"python not callable ({python_output})")
        recommended_fixes.append(
            "Install Python %d.%d+ as python3 (or python / py -3 on Windows) on PATH, "
            "or re-run `exoma install` to pin the interpreter Exoma runs under" % osutil.MIN_PYTHON
        )

    provider_ok, provider_output = provider_callable(provider_command)
    checks["provider_callable"] = {"ok": provider_ok, "output": provider_output}
    if not provider_ok:
        # Named, not hardcoded: reporting "opencode not callable" while the project runs
        # codex sends the reader to install the wrong CLI.
        issues.append(f"{provider_command} not callable")
        recommended_fixes.append(
            f"Ensure the {provider_command} CLI is installed and available in PATH, or "
            "fix provider_command in .workflow/second_agent.json"
        )

    from exoma.core.audit.claude_hook_timeouts import claude_hook_timeouts
    from exoma.core.audit.retention import retention_report

    checks["claude_hook_timeouts"] = claude_hook_timeouts(project_root)
    checks["data_retention"] = retention_report(project_root)
    checks["graphify_out_exists"] = (project_root / "graphify-out").exists()
    graphify_conflict = _graphify_instruction_conflict(project_root)
    checks["graphify_instruction_conflict"] = graphify_conflict
    if graphify_conflict["conflicts"]:
        locations = ", ".join(f"{c['file']}:{c['line']}" for c in graphify_conflict["conflicts"][:5])
        recommended_fixes.append(
            f"Project instruction conflict with Exoma's Stop hook `graph-refresh` at {locations}: "
            "Exoma's configured Stop hook also requests post-edit `graphify update`; remove or narrow that "
            "project instruction by hand to avoid duplicate refreshes"
        )

    # Config knob sanity: unknown keys / wrong types silently do nothing. Surfaced as a
    # recommended fix, not an issue — the runtime readers fall back safely, so a typo must
    # not make an otherwise-working workspace report NOT_READY.
    try:
        parsed_config = read_json_file(paths["config"])
    except (OSError, ValueError):
        parsed_config = None
    config_warnings = (
        validate_config(parsed_config) if isinstance(parsed_config, dict) else []
    )
    checks["config_warnings"] = config_warnings or "none"
    if config_warnings:
        recommended_fixes.append(
            f"Review .workflow/config.json: {len(config_warnings)} knob warning(s) "
            "(unknown key or wrong type — silently ignored)"
        )

    # An empty allowlist is advisory: a project may rely on review checks alone.
    from exoma.core.evidence import verify_tests

    test_allowlist = verify_tests.configured(project_root)
    checks["verify_test_commands"] = "configured" if test_allowlist else "empty"
    if not test_allowlist:
        recommended_fixes.append(
            "WARNING: commands.verify_test_commands in .workflow/config.json is empty, so "
            f"{invoke('verify')} runs no tests. List allowed prefixes, e.g. [\"python -m pytest\", \"npm test\"]. "
            "If no test applies, a review-only pass requires actual review checks and a tests.json "
            "request with commands: [] and a one-line reason. A missing or invalid request leaves "
            "verification incomplete."
        )

    # A pre-marker install wrote the main-agent config as plain text at the top of
    # ~/.claude/CLAUDE.md. Install now owns only the marked block, so that copy is no longer
    # updated or removed by anything: stale instructions read beside the current ones.
    leftover = _claude_md_leftover()
    checks["claude_md_leftover_header"] = leftover or "none"
    if leftover:
        if _claude_md_leftover_exact_cleanable():
            recommended_fixes.append(
                f"WARNING: {leftover} has an exact historical '# Claude Code — Personal Global Config (v...' "
                "header outside the WORKFLOW-MAIN-AGENT markers — preview removal with "
                "`exoma install --clean-legacy` (apply with `--apply`), or delete that section by hand"
            )
        else:
            recommended_fixes.append(
                f"WARNING: {leftover} has a '# Claude Code — Personal Global Config (v...' header "
                "outside the WORKFLOW-MAIN-AGENT markers — leftover from an old install. It is "
                "your text now (install never touches it); delete that section by hand"
            )

    claude_size = _claude_md_size()
    checks["claude_md_size"] = claude_size
    if claude_size["status"] in ("over_threshold", "near_threshold"):
        label = "exceeds" if claude_size["status"] == "over_threshold" else "is approaching"
        recommended_fixes.append(
            f"WARNING: {claude_size['path']} is {claude_size['total_chars']:,} chars "
            f"(Exoma block {claude_size['managed_block_chars']:,} + user text {claude_size['user_chars']:,}), "
            f"which {label} the {claude_size['warning_threshold_chars']:,}-char advisory boundary"
        )

    # /.verify-browser readiness, metadata only and never an issue: the browser and the
    # app URL are checked by each run's preflight against the URL that run was given, and
    # a project that never opens a browser has nothing to fix here.
    from exoma.core.evidence.e2e.preflight import readiness as e2e_readiness

    e2e = e2e_readiness()
    checks["e2e_readiness"] = e2e
    if e2e["fix"]:
        recommended_fixes.append(e2e["fix"])

    # Version drift: the workspace still works, but its generated scripts and config
    # defaults are the previous build's. Reported as its own status rather than as an
    # issue — calling a working workspace NOT_READY would block flows over staleness.
    checks["workspace_versions"] = workspace_versions(project_root)
    workspace_stale = needs_upgrade(project_root)
    checks["workspace_upgrade_needed"] = workspace_stale
    if workspace_stale:
        recommended_fixes.append(
            "Run `--command upgrade` to regenerate .workflow scripts, restamp config.json and migrate the layout if needed"
        )

    # Script drift: the entry scripts are the only way in, so one that no longer matches the
    # generator routes commands the CLI has since stopped accepting. An issue, not a note —
    # a workspace whose front door rejects its own commands is not ready.
    drifted = script_drift(project_root)
    checks["run_script_drift"] = drifted or "none"
    checks["delegation_collection"] = {
        "runner": "upgrade_required" if any(d["script"] == "run.sh" for d in drifted) else "current",
        "host_interception": "unconfirmed",
        "main_turn_delivery": "unconfirmed",
    }
    if drifted:
        issues.append(
            "entry script drift: "
            + ", ".join(f"{d['script']} ({d['state']})" for d in drifted)
        )
        if any(d["state"] != "retired_leftover" for d in drifted):
            recommended_fixes.append(
                "Run `--command upgrade` to rewrite the drifted .workflow entry script(s)"
            )
        # upgrade deletes these, but it cannot always: a read-only mount, a network
        # share, another process holding the handle. Naming the manual route as well
        # keeps a workspace from sitting at NOT_READY with only advice that failed.
        leftovers = [
            d["script"] for d in drifted if d["state"] == "retired_leftover"
        ]
        if leftovers:
            recommended_fixes.append(
                "Run `--command upgrade` to remove the retired PowerShell "
                f"script(s): {', '.join(f'.workflow/{name}' for name in leftovers)} "
                "— delete them by hand if upgrade has already run and they remain"
            )

    try:
        from exoma.config.settings import resolve_provider_config_for
        from exoma.core.workspace.workspace_paths import PROVIDER_CONFIG_NAME

        resolved = resolve_provider_config_for(project_root)
        provider_config = {
            "source": resolved.get("source"),
            "path": resolved.get("path"),
            "default_model": resolved.get("config", {}).get("default_model"),
        }
        if resolved.get("error"):
            provider_config["error"] = resolved["error"]
        provider_warnings = list(resolved.get("warnings") or [])
        free_models = _free_tier_models(resolved.get("config") or {})
        if free_models:
            provider_config["free_tier_models"] = free_models
            provider_warnings.append(
                "free-tier model(s) selected: "
                + ", ".join(f"{where}={model}" for where, model in free_models)
                + f" — often an old seed default rather than a choice; re-pick with {invoke('provider')}"
            )
        provider_config["warnings"] = provider_warnings or "none"
        checks["provider_config"] = provider_config
        if provider_warnings:
            # A recommended fix, not an issue: the file parsed and its valid keys applied.
            # Only the flagged knobs are inert, so this must not read as NOT_READY.
            recommended_fixes.append(
                f"Review {resolved.get('path')}: {len(provider_warnings)} knob "
                f"warning(s) — {'; '.join(provider_warnings)}"
            )

        # The read boundary is opencode's alone: codex and agy report `not_enforceable` at
        # install (adapters/install/{codex,agy}_install.py), and they inherit the full process
        # environment. Choosing one is accepted as trusting it with every file and env var —
        # a warning the user must see here, not a NOT_READY, because the choice is theirs.
        active = str((resolved.get("config") or {}).get("provider") or "")
        if active in _UNBOUNDED_READ_PROVIDERS:
            # Name the files, not only the risk: a warning that reads the same in a repo
            # with no secrets and in one holding three `.env` files gets skimmed in both.
            # Names only — `find_secret_files` never opens a file.
            from exoma.core.policy.secret_patterns import find_secret_files

            secrets = find_secret_files(project_root)
            checks["second_agent_read_boundary"] = {
                "provider": active,
                "status": "not_enforceable",
                "trusted": True,
                "secret_files": {
                    "count": len(secrets["files"]),
                    "sample": secrets["files"][:10],
                    "truncated": secrets["truncated"],
                },
            }
            if secrets["files"]:
                shown = ", ".join(secrets["files"][:5])
                more = len(secrets["files"]) - 5
                found = f"{shown}{f' and {more} more' if more > 0 else ''}"
                exposure = (
                    f"and {len(secrets['files'])} file(s) here match the secret patterns "
                    f"({found})"
                )
            else:
                exposure = "although no file here matches the secret patterns"
            recommended_fixes.append(
                f"WARNING: second_agent provider '{active}' can read every file in this project "
                f"(`.env` and key files included), {exposure}, and receives the full "
                "environment — it is treated as a trusted provider. Switch to opencode with "
                f"{invoke('provider')} if the project's secrets must stay unreadable to the second agent"
            )
        elif active:
            checks["second_agent_read_boundary"] = {"provider": active, "status": "enforceable"}
        if active:
            # The write side, apart from the read side: codex reads everything but its
            # sandbox stops writes; agy stops neither, and `agy_guard` only reports a write
            # after it happened. Trusting a reader is not the same as trusting a writer.
            writes = _provider_boundary(active)["writes"]
            checks["second_agent_write_boundary"] = {"provider": active, "writes": writes}
            if writes == "unbounded":
                recommended_fixes.append(
                    f"WARNING: second_agent provider '{active}' can WRITE to this project — "
                    "no sandbox or permission map stops it, and the working-tree guard only "
                    "detects a write after it happened. Review `git status` after delegated "
                    f"calls, or switch to codex/opencode with {invoke('provider')}"
                )
        from exoma.config.settings import legacy_env_in_use

        legacy = legacy_env_in_use()
        if legacy:
            checks["legacy_env"] = legacy
            recommended_fixes.append(
                "Rename the pre-rename environment variable(s) "
                + ", ".join(legacy)
                + " to their EXOMA_* spelling; they are still read, and EXOMA_* wins when both are set"
            )
        if active:
            # Which provider CLI release this project runs, against the release this workflow
            # version was tested on. codex's Windows sandbox broke between releases (CASE-015);
            # an untested release is a warning, never an issue (core/provider/versions.py).
            from exoma.config.providers import PROVIDER_BUNDLES
            from exoma.core.provider import versions

            command = (resolved.get("config") or {}).get("provider_command") or (
                PROVIDER_BUNDLES.get(active, {}).get("default_command") or active
            )
            found = versions.describe(active, str(command))
            checks["provider_version"] = {
                "provider": active, "version": found["version"] or "unreadable",
                "status": found["status"], "stable": found["stable"],
            }
            if found["version"] is None:
                recommended_fixes.append(
                    f"`{command} --version` did not answer; check that the {active} CLI on PATH runs"
                )
            elif found["status"] == "untested" and found["stable"]:
                recommended_fixes.append(
                    f"WARNING: {active} {versions.release(found['version'])} is not the release this "
                    f"workflow version was tested on ({found['stable']}). It still runs; if delegated "
                    f"calls fail, pin {active} back to {found['stable']} (see docs/reference.md, "
                    "\"Provider releases\")"
                )
            if _is_windows_codex_host() and active == "codex":
                pwsh_status = osutil.codex_pwsh_status()
                checks["codex_pwsh_alias"] = {
                    "affected": pwsh_status["affected"],
                    "pwsh": pwsh_status["pwsh"],
                    "fallback": pwsh_status["fallback"],
                }
                if pwsh_status["affected"]:
                    if pwsh_status["fallback"]:
                        recommended_fixes.append(
                            f"WARNING: pwsh resolves to Microsoft Store WindowsApps ({pwsh_status['pwsh']}), "
                            "which can fail under codex's Windows sandbox (CreateProcessAsUserW Access is denied). "
                            f"Exoma filters WindowsApps from codex child PATH to fall back to {pwsh_status['fallback']}; "
                            "disable the Store pwsh.exe App Execution Alias or install standalone PowerShell 7 "
                            "to avoid relying on the fallback"
                        )
                    else:
                        issues.append(
                            f"codex Windows shell unusable: pwsh resolves to Microsoft Store WindowsApps "
                            f"({pwsh_status['pwsh']}) with no non-Store PowerShell fallback on PATH"
                        )
                        recommended_fixes.append(
                            "Disable the Store pwsh.exe App Execution Alias in Windows Settings -> Apps -> "
                            "Advanced app settings -> App execution aliases, install standalone PowerShell 7 "
                            f"(MSI / winget) outside WindowsApps, or switch providers with {invoke('provider')}"
                        )

        project_file = paths["workflow_dir"] / PROVIDER_CONFIG_NAME
        if resolved.get("error"):
            issues.append(
                f"provider config unreadable: {resolved.get('path')} — {resolved['error']}; "
                "delegated commands are refused until it parses (provider_config_invalid)"
            )
            recommended_fixes.append(
                f"Fix the JSON in {resolved.get('path')}, or delete it and run --command init"
            )
        elif resolved.get("source") == "missing":
            issues.append(
                f"provider config missing: {resolved.get('path')} — delegated commands are "
                "refused (provider_config_missing); there is no machine-wide fallback"
            )
            recommended_fixes.append(
                f"Run --command init to create it from the tool seed, then {invoke('provider')} to "
                "choose provider and model"
            )
        elif project_file.exists() and resolved.get("source") != "project":
            issues.append(
                f"provider config ignored: {project_file} exists but the runtime resolved "
                f"'{resolved.get('source')}' ({resolved.get('path')}) — model/timeout tuning "
                "in this project is not being applied"
            )
            recommended_fixes.append(
                "Provider config resolution is picking the wrong file — report this; "
                "as a stopgap, tune the resolved file instead"
            )
    except Exception as exc:
        checks["provider_config"] = f"SKIPPED — {exc}"

    # second_agent MCP safety: enumerate opencode MCP servers, flag any that exceed
    # the read-only evidence role (write/exec/fs/db/browser/etc).
    mcp = _scan_mcp(project_root)
    checks["mcp_second_agent"] = mcp
    for entry in mcp.get("unreadable") or []:
        issues.append(
            f"provider config unreadable: {entry['path']} — {entry['error']}; the MCP list "
            "above is built without it (a sandboxed host denies files outside the workspace, "
            "or the file is not UTF-8)"
        )
        recommended_fixes.append(
            f"Run doctor where {entry['path']} can be read (outside the host's sandbox), "
            "grant read access to it, or save it as UTF-8"
        )
    for warn in mcp.get("config_warnings") or []:
        issues.append(f"provider config warning ({warn['path']}): {warn['detail']}")
        recommended_fixes.append(
            f"Clean up invalid/ignored key(s) in {warn['path']} so second_agent MCP loads without warnings"
        )
    active_risky = [
        s["name"]
        for s in mcp["servers"]
        if s["enabled"] and s["classification"] == "risk"
    ]
    active_unknown = [
        s["name"]
        for s in mcp["servers"]
        if s["enabled"] and s["classification"] == "unknown"
    ]
    if active_risky:
        issues.append(
            f"second_agent MCP risk: {', '.join(active_risky)} — write/exec-capable, exceeds read-only role"
        )
        recommended_fixes.append(
            f"Disable write/exec-capable MCP for {provider_command} (second_agent = read-only evidence), or confirm intended"
        )
    if active_unknown:
        issues.append(
            f"second_agent MCP unknown: {', '.join(active_unknown)} — capability unverified for read-only safety"
        )
        recommended_fixes.append(
            "Review the flagged MCP server(s); ensure second_agent stays read-only"
        )
    # Permitted DB/data-inspection servers (laravel-boost family) — reported, not flagged:
    # second_agent MAY use these for read-only DB evidence.
    active_inspect = [
        s["name"]
        for s in mcp["servers"]
        if s["enabled"] and s["classification"] == "inspect"
    ]
    if active_inspect:
        checks["mcp_inspect_permitted"] = active_inspect
    # Liveness: an enabled server whose launch command is missing can never answer.
    unreachable = [
        s["name"]
        for s in mcp["servers"]
        if s["enabled"] and s.get("reachable") is False
    ]
    if unreachable:
        issues.append(
            f"second_agent MCP unreachable: {', '.join(unreachable)} — declared but launch command not on PATH"
        )
        recommended_fixes.append(
            f"Install/fix the server command, or remove the dead MCP entry from the {provider_command} config"
        )

    # Session continuation: is the current main session linked to a thread of the provider
    # that is selected NOW? An unlinked session re-bootstraps every call (breaks 1 main =
    # 1 second); a thread issued by another provider cannot be resumed at all.
    import re as _re
    from exoma.config.settings import SESSION_DIR, resolve_provider_config_for

    try:
        active_provider = (resolve_provider_config_for(project_root).get("config") or {}).get("provider")
    except Exception:
        active_provider = None

    if not session_id:
        try:
            session_block = read_json_file(paths["state"]).get("session")
            if isinstance(session_block, dict):
                session_id = session_block.get("id")
        except (ValueError, OSError):
            session_id = None

    if not session_id:
        checks["session_continuation"] = "no active session (state.json)"
    else:
        safe = _re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)
        # The runtime reads the project-local store (`main._session_manager_for`); the
        # global SESSION_DIR is only its fallback. Checking the fallback alone reported a
        # healthy session as BROKEN and a broken one as linked.
        candidates = [
            workflow_paths(Path(project_root))["provider_sessions_dir"] / f"{safe}.json",
            Path(SESSION_DIR) / f"{safe}.json",
        ]
        session_file = next((path for path in candidates if path.exists()), None)
        if session_file is None:
            checks["session_continuation"] = (
                f"no session record for {session_id} (first delegated call will bootstrap)"
            )
        else:
            try:
                record = read_json_file(session_file)
            except (ValueError, OSError):
                record = {}
            threads = record.get("provider_sessions")
            if isinstance(threads, dict) and active_provider:
                linked_id = threads.get(active_provider)
            else:
                linked_id = record.get("provider_session_id")
            if linked_id:
                checks["session_continuation"] = (
                    f"linked: {session_id} -> {active_provider or 'provider'} {linked_id}"
                )
            elif isinstance(threads, dict) and threads:
                # Not broken: the next call on this provider bootstraps its own thread and
                # the other providers' threads stay resumable for when they are selected.
                checks["session_continuation"] = (
                    f"no {active_provider} thread yet for {session_id} "
                    f"(threads held for: {', '.join(sorted(threads))}); next call bootstraps one"
                )
            else:
                checks["session_continuation"] = (
                    f"BROKEN: {session_id} has no provider_session_id — continuation re-bootstraps each call"
                )
                issues.append(
                    "session continuation broken: provider_session_id not captured for active session"
                )
                recommended_fixes.append(
                    f"Re-run a delegated command; if it keeps failing, {provider_command} session capture is failing (check its output for a session id)"
                )

    # Pre-flight gate skips: an escape in use while a delegation was armed, or a delegated
    # command the user named that could not arm. Fail-open is the design, so these are not
    # issues; they are named so a gate that was off does not look like a gate that held.
    skips = _gate_skips(project_root, paths["data_dir"])
    checks["gate_skips"] = skips or "none"
    policy = (parsed_config or {}).get("policies") or {}
    mode = str(policy.get("enforcement") or "hybrid") if isinstance(policy, dict) else "unknown"
    execution_skips = (skips or {}).get("by_hook", {}).get("execution-gate", {})
    failures = {reason: count for reason, count in execution_skips.items() if reason != "enforcement_off"}
    checks["execution_gate"] = {
        "configured_mode": mode,
        "configuration_status": "disabled" if mode == "off" else "enabled" if mode in ("hybrid", "warn") else "unknown",
        # No skips is not evidence that a hook ran, was trusted, or enforced a decision.
        "observation_status": "unavailable_reported" if failures else "unconfirmed",
        "trust_status": "unknown",
        "blocking_configured": mode == "hybrid",
        "recent_fail_open": failures,
    }
    actionable_skips = {reason: count for reason, count in (skips or {}).get("by_reason", {}).items()
                        if reason != "enforcement_off"}
    if actionable_skips:
        reasons = ", ".join(f"{k} x{v}" for k, v in sorted(actionable_skips.items()))
        recommended_fixes.append(
            f"Workflow gates reported {sum(actionable_skips.values())} skipped check(s) in the last "
            f"{GATE_SKIP_WINDOW_DAYS} days ({reasons}); if you did not set the escape, check "
            "local_mode.flag / WORKFLOW_LOCAL_MODE, session binding, and hook installation (gate-skips.jsonl)"
        )

    gate_blocks = _gate_blocks(project_root, paths["data_dir"])
    checks["gate_blocks"] = gate_blocks
    runner_refusals = {
        rule: count
        for rule, count in (gate_blocks.get("blocked_by_rule") or {}).items()
        if rule in ("runner_malformed", "session_binding") and count > 0
    }
    if runner_refusals:
        parts = ", ".join(f"{k} x{v}" for k, v in sorted(runner_refusals.items()))
        recommended_fixes.append(
            f"Workflow gates refused {sum(runner_refusals.values())} runner invocation(s) in the last "
            f"{GATE_SKIP_WINDOW_DAYS} days ({parts}); call .workflow/run.sh as one plain standalone command "
            "without pipes/redirects/double quotes and with --session '<MAIN_SESSION_ID>' (gate-blocks.jsonl)"
        )
    if gate_blocks.get("status") == "unavailable":
        recommended_fixes.append(
            "Gate refusal logs (runtime/gate-blocks.jsonl) could not be read; check file permissions"
        )
    elif gate_blocks.get("status") == "partial":
        details = []
        if gate_blocks.get("truncated"):
            details.append("scan bounds reached")
        if gate_blocks.get("invalid_rows"):
            details.append(f"{gate_blocks['invalid_rows']} invalid row(s)")
        if gate_blocks.get("unreadable_files"):
            details.append(f"{gate_blocks['unreadable_files']} unreadable file(s)")
        recommended_fixes.append(
            "Gate refusal summary (checks.gate_blocks) is partial (" + ", ".join(details) + ")"
        )

    from exoma.core.audit.task_telemetry import load_hook_diagnostics

    task_hook_health = load_hook_diagnostics(project_root, window_days=GATE_SKIP_WINDOW_DAYS)
    checks["task_events_health"] = task_hook_health
    if task_hook_health.get("total", 0) > 0:
        reasons = ", ".join(
            f"{k} x{v}" for k, v in sorted((task_hook_health.get("by_reason") or {}).items())
        )
        recommended_fixes.append(
            f"task-events hook recorded {task_hook_health['total']} observation failure(s) in the last "
            f"{GATE_SKIP_WINDOW_DAYS} days ({reasons}); inspect .workflow/data/task-hook/diagnostics.jsonl"
        )
    elif task_hook_health.get("status") == "unavailable":
        recommended_fixes.append(
            "task-events diagnostic log (.workflow/data/task-hook/diagnostics.jsonl) could not be read; "
            "check file permissions"
        )

    # Release integrity: the installed bundle must match the package's _bundle/manifest.json
    # exactly, the manifest must not be older than its sources, and required hooks must be
    # installed. A drifted/stale/incomplete bundle still "runs" but ships behaviour nobody
    # reviewed.
    from exoma.config.settings import BUNDLE_CONFIG_DIR, BUNDLE_MANIFEST

    from exoma.installer.method import claude_config_dir_notice, user_site_notice

    self_update_notice = user_site_notice()
    checks["self_update"] = self_update_notice or "available"
    if self_update_notice:
        recommended_fixes.append(f"WARNING: this Exoma was {self_update_notice}")

    profile_error: str | None = None
    try:
        integrity: object = _bundle_integrity(BUNDLE_CONFIG_DIR, BUNDLE_MANIFEST, project_root)
    except ValueError as exc:
        if str(exc) != "invalid OMP_PROFILE name":
            raise
        integrity = {"profile_invalid": str(exc)}
        profile_error = str(exc)
    checks["bundle_integrity"] = integrity
    if isinstance(integrity, dict):
        if integrity.get("error"):
            issues.append(f"bundle integrity uncheckable: {integrity['error']}")
            recommended_fixes.append(
                "Regenerate the manifest: python tools/maintain/gen_manifest.py"
            )
        # Name the file AND why it drifted. "2 files differ" is the same sentence whether
        # the user edited a block on purpose or an install never ran, and those need
        # opposite responses.
        drift_by_reason: dict[str, list[str]] = {}
        for item in integrity.get("drift") or []:
            drift_by_reason.setdefault(item["reason"], []).append(item["path"])
        for reason, paths_ in sorted(drift_by_reason.items()):
            issues.append(
                f"bundle {reason}: {len(paths_)} file(s) — {', '.join(paths_[:5])}"
            )
        if "locally_edited" in drift_by_reason or "content_differs" in drift_by_reason:
            recommended_fixes.append(
                "Re-run `exoma install` to reinstall the shipped bundle; if the bundle "
                "changed on purpose, regenerate the manifest (python tools/maintain/gen_manifest.py)"
            )
        if "not_installed" in drift_by_reason:
            recommended_fixes.append("Re-run install to place the missing bundle files")
        if integrity.get("manifest_fresh") is False:
            issues.append(
                "stale manifest: bundle sources are newer than _bundle/manifest.json"
            )
            recommended_fixes.append("Run: python tools/maintain/gen_manifest.py")
        if integrity.get("hooks_installed") is False:
            issues.append(
                "required hooks missing from install "
                "(session-bind/intent-gate-set/intent-gate-check)"
            )
            recommended_fixes.append("Re-run install to place the hook scripts")
        if integrity.get("hooks_registered") is False:
            issues.append(
                "intent-gate-set is not registered on UserPromptSubmit in ~/.claude/settings.json: "
                "commit and /.execute -y approvals cannot be recorded"
            )
            recommended_fixes.append("Re-run `exoma install` to register the shipped hooks")

    # Each chosen host's own files (`both` reports both). Loading them is the host's to
    # prove: the Agy /.doctor skill asks the model in that session to look.
    try:
        hosts = _host_status()
    except ValueError as exc:
        if str(exc) != "invalid OMP_PROFILE name":
            raise
        hosts = {"chosen": [], "hosts": {}}
        profile_error = profile_error or str(exc)
    checks["hosts"] = hosts
    config_dir_notice = claude_config_dir_notice() if "claude" in hosts["chosen"] else None
    if config_dir_notice:
        checks["claude_config_dir"] = config_dir_notice
        recommended_fixes.append(f"WARNING: {config_dir_notice}")
    if profile_error:
        issues.append(f"host omp: {profile_error}")
        recommended_fixes.append(
            "Set OMP_PROFILE to a name matching [A-Za-z0-9_-]+, or unset it, then rerun doctor"
        )
    for host, state in hosts["hosts"].items():
        if state.get("refused"):
            # A chosen host that cannot be installed on this machine: one issue naming
            # why, and the two ways out. Re-running the same install cannot change it.
            issues.append(f"host {host}: not installable on this machine — {state['refused']}")
            recommended_fixes.append(
                f"Install Exoma from an interpreter on a plain path, or drop the {host} host: "
                f"{deselect_hint(host, hosts['chosen'])}"
            )
            if state.get("leftover_block"):
                # The same drift `exoma install --check` reports for this file.
                issues.append(f"host {host}: drift — leftover {state['leftover_block']}")
                recommended_fixes.append(
                    f"{state['leftover_block']} is an instructions block with no hook enforcing it; "
                    "the next `exoma install` takes it out (backed up, receipted for --rollback)"
                )
        if state["missing"]:
            issues.append(f"host {host}: missing {', '.join(state['missing'][:5])}")
            recommended_fixes.append(f"Re-run `exoma install {host}` to restore the {host} host's files")

    if issues:
        status = "NOT_READY"
    elif workspace_stale:
        status = "NEEDS_UPGRADE"
    else:
        status = "READY"
    # `checked_at` is the only field that changes between two runs over identical state.
    # Kept out of `result` so `doctor` twice can be diffed directly — with it inline, every
    # comparison showed a difference and proved nothing.
    payload = {
        "meta": {"checked_at": now_iso()},
        "result": {
            "status": status,
            "project_root": str(project_root),
            "issues": issues,
            "recommended_fixes": recommended_fixes,
            "checks": checks,
        },
        # Flat copies kept so existing readers of doctor.json keep working.
        "status": status,
        "checked_at": now_iso(),
        "project_root": str(project_root),
        "issues": issues,
        "recommended_fixes": recommended_fixes,
        "checks": checks,
    }
    # An unwritable folder is already an issue above; the result still has to reach the caller.
    write_report = in_workspace and not reports_error
    if write_report:
        atomic_write_json(paths["doctor_report"], payload)
    return {
        # NEEDS_UPGRADE is still ok: the workspace runs, it is just built by an older
        # build. Only real issues make doctor fail.
        "ok": status != "NOT_READY",
        "content": f"{status}: {len(issues)} issue(s), {len(recommended_fixes)} recommended fix(es)",
        "meta": {
            "status": status,
            "issues": issues,
            "recommended_fixes": recommended_fixes,
            "doctor_report": str(paths["doctor_report"]) if write_report else None,
            "project_root": str(project_root),
        },
    }


def doctor_text(result: dict) -> str:
    """The doctor result as a person reads it in a terminal: status, issues, then fixes."""
    meta = result["meta"]
    blocks = [f"{meta['status']}  {meta['project_root']}"]
    if meta["issues"]:
        blocks.append("\n".join(["Issues", *(_list_item("  - ", issue) for issue in meta["issues"])]))
    if meta["recommended_fixes"]:
        fixes = (_list_item(f"  {n}. ", fix) for n, fix in enumerate(meta["recommended_fixes"], 1))
        blocks.append("\n".join(["Recommended fixes", *fixes]))
    if meta["doctor_report"]:
        blocks.append(f"Full report: {meta['doctor_report']}")
    return "\n\n".join(blocks) + "\n"


def _list_item(marker: str, text: str) -> str:
    return marker + str(text).replace("\n", "\n" + " " * len(marker))


def run_sweep(project_root: Path, session_id: str | None = None) -> dict:
    from exoma.core.runtime.state import load_workspace_state, update_command_cache

    paths = workflow_paths(project_root, session_id)
    changed_files: list[str] = []
    diff_summary = ""

    def git_error(detail: str, operation: str) -> dict:
        from exoma.core.evidence.contract import make_error

        return make_error(
            "sweep_git_error",
            detail or f"{operation} failed",
            next_action=(
                "Run the reported Git command in the project, fix the repository or "
                "Git installation, then retry sweep."
            ),
            meta={"project_root": str(project_root), "operation": operation},
        )

    def git_run(argv: list[str]):
        return subprocess.run(
            argv,
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
            **osutil.hidden_run_kwargs(),
        )

    try:
        name_results = [
            ("unstaged diff", git_run(["git", "diff", "--name-only"])),
            ("staged diff", git_run(["git", "diff", "--cached", "--name-only"])),
            (
                "untracked files",
                git_run(["git", "ls-files", "--others", "--exclude-standard"]),
            ),
        ]
        for operation, result in name_results:
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                return git_error(detail, operation)
        changed_files = list(
            dict.fromkeys(
                line.strip()
                for _operation, result in name_results
                for line in result.stdout.splitlines()
                if line.strip()
            )
        )
        stat_results = [
            ("unstaged stat", git_run(["git", "diff", "--stat"])),
            ("staged stat", git_run(["git", "diff", "--cached", "--stat"])),
        ]
        for operation, result in stat_results:
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                return git_error(detail, operation)
        diff_summary = "\n".join(
            result.stdout.strip()
            for _operation, result in stat_results
            if result.stdout.strip()
        )
    except OSError as exc:
        return git_error(str(exc), "launch git")

    loaded = load_workspace_state(project_root, session_id)
    scope = loaded["scope"]
    impact_radius = scope.get("impact_radius") or []
    risk_hits = []
    for file_path in changed_files:
        lower = file_path.lower()
        if any(
            token in lower
            for token in (
                "config",
                "auth",
                "payment",
                "schema",
                "migration",
                ".env",
                "secret",
                "credential",
            )
        ):
            risk_hits.append(file_path)
        if impact_radius and any(
            target and target in file_path for target in impact_radius
        ):
            risk_hits.append(file_path)

    if not changed_files:
        verdict = "skipped"
        reason = "no file changes detected"
    elif risk_hits:
        verdict = "repair_required"
        reason = f"risk indicators found in {len(set(risk_hits))} changed file(s)"
    else:
        verdict = "pass"
        reason = "no obvious impact issues detected"

    lines = [
        f"# Sweep Report",
        "",
        f"- verdict: {verdict}",
        f"- reason: {reason}",
        f"- checked_at: {now_iso()}",
        "",
        "## Changed Files",
    ]
    if changed_files:
        lines.extend(f"- {item}" for item in changed_files)
    else:
        lines.append("- none")
    lines.extend(["", "## Diff Summary", diff_summary or "(empty)"])
    if impact_radius:
        lines.extend(
            ["", "## Scope Impact Radius", *[f"- {item}" for item in impact_radius]]
        )
    if risk_hits:
        lines.extend(
            ["", "## Risk Signals", *[f"- {item}" for item in sorted(set(risk_hits))]]
        )
    report = "\n".join(lines).strip() + "\n"
    atomic_write_text(paths["sweep_report"], report)
    update_command_cache(
        project_root,
        "last_sweep_result",
        {
            "verdict": verdict,
            "reason": reason,
            "changed_files": changed_files,
            "diff_summary": diff_summary,
        },
        (loaded["state"].get("session") or {}).get("id"),
    )
    return {
        "ok": True,
        "content": (
            f"sweep {verdict}: {reason}; " f"{len(changed_files)} changed file(s)"
        ),
        "meta": {
            "verdict": verdict,
            "reason": reason,
            "changed_files": changed_files,
            "report": str(paths["sweep_report"]),
            "project_root": str(project_root),
        },
    }


def retained_session_entries(project_root: Path) -> dict:
    """Count retained session directories and provider records without opening their contents."""
    paths = workflow_paths(project_root)
    kept = 0
    partial = False
    for key in ("sessions_dir", "provider_sessions_dir"):
        try:
            directory = paths[key]
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                partial = True
                continue
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= 10000:
                        partial = True
                        break
                    if key == "sessions_dir":
                        kept += entry.is_dir(follow_symlinks=False)
                    elif entry.name.endswith(".json"):
                        kept += entry.is_file(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            partial = True
    return {"removed": 0, "kept": kept, "kept_is_lower_bound": partial}
