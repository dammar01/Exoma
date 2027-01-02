"""workflow_policy.py - host-neutral decisions shared by every host's hooks.

The Claude Code hooks (execution-gate.py, intent-gate-set.py, intent-gate-check.py) and the
Agy host wrapper (agy-host.py) decide the same things: may this call pass while a delegated
command waits for the runner, may this write land here, may this command commit, did the
user approve an execution, which delegated command did they name. What differs per
host is how the question arrives (payload field names) and how the answer leaves (exit 2
and additionalContext for Claude Code, a JSON `decision` and injectSteps for Agy). This
module holds only the decisions; each host wrapper keeps its own parsing and output.

Standalone on purpose, like every hook beside it: installed into ~/.claude/hooks, it runs
with no repository on disk and imports nothing beyond the standard library. It is a library,
not a hook: no launcher, never run on its own.
"""
import ast
import datetime
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time

_EXECUTION_TRANSACTIONS = threading.local()


@contextlib.contextmanager
def execution_transaction(rt_dir):
    """Byte-0 lock shared with core/runtime/execution; never held during inference."""
    path = os.path.join(rt_dir, "execution.state.guard")
    key = os.path.normcase(os.path.realpath(path))
    held = getattr(_EXECUTION_TRANSACTIONS, "held", set())
    if key in held:
        yield
        return
    deadline = time.monotonic() + 10
    handle = None
    locked = False
    try:
        while True:
            os.makedirs(rt_dir, exist_ok=True)
            handle = open(path, "a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                named, opened = os.stat(path), os.fstat(handle.fileno())
                if os.name == "nt" or (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino):
                    break
            except OSError:
                pass
            if locked:
                _unlock_execution(handle)
                locked = False
            handle.close()
            handle = None
            if time.monotonic() >= deadline:
                raise TimeoutError("execution state transaction is busy")
            time.sleep(0.02)
        _EXECUTION_TRANSACTIONS.held = held | {key}
        yield
    finally:
        _EXECUTION_TRANSACTIONS.held = held
        if handle is not None:
            try:
                if locked:
                    _unlock_execution(handle)
            finally:
                handle.close()


def _unlock_execution(handle):
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

# --- workspace layout -------------------------------------------------------------------


def workflow_data_dir(root):
    # Same rule as core/workspace/workspace_paths.data_dir: .workflow/data once it exists,
    # the .workflow root while a v3.5.x-layout workspace still keeps its data there, data/ otherwise.
    wf = os.path.join(root, ".workflow")
    data = os.path.join(wf, "data")
    if os.path.isdir(data):
        return data
    for name in ("sessions", "provider-sessions", "reports", "audit.jsonl", "usage.jsonl", "quality.jsonl", "tasks.jsonl", "facts.jsonl", "evidence.jsonl", "redactions.jsonl"):
        if os.path.exists(os.path.join(wf, name)):
            return wf
    return data


# What `exoma --command init` or a hand setup leaves. data/ alone is not one of them: the
# hooks' own writes create it, so it cannot say the user set this folder up.
WORKSPACE_FILES = ("config.json", "second_agent.json", "run.sh")


def is_workspace(root):
    return any(os.path.isfile(os.path.join(root, ".workflow", name)) for name in WORKSPACE_FILES)


def workspace_root(start):
    """The nearest workspace at or above `start` (realpath), or None. Never crosses another
    repository's boundary: the folder holding `.git` is the last one looked at."""
    if not start:
        return None
    current = os.path.realpath(start)
    while True:
        if is_workspace(current):
            return current
        if os.path.exists(os.path.join(current, ".git")):
            return None
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def missing_runner_notice(root, profile=None):
    """What to tell the agent when a delegated command cannot be run in this workspace, or None.
    Arming the gate then would demand a runner that does not exist and refuse `init`."""
    if os.path.isfile(os.path.join(root, ".workflow", "run.sh")):
        return None
    return ("[EXOMA] .workflow/run.sh is missing in %s, so no command can be delegated. "
            "Run %s first, then repeat the request.") % (root, format_command("init", profile))


def bound_root(entry, payload_cwd):
    """The root of a bound session: the workspace owning its registry `cwd` (an older
    release recorded the raw cwd, which may be a subfolder), else that path unchanged."""
    path = str(entry.get("cwd") or "") or str(payload_cwd or "")
    return workspace_root(path) or path


def _session_component(value):
    """Mirror utils.path_guard.safe_path_component for standalone hook installs.

    Input is the logical ID from the registry, never an already mapped directory name.
    Contract parity (including legacy layouts) is checked by workflow_layout tests.
    """
    reserved = {"con", "prn", "aux", "nul"}
    reserved.update(f"com{index}" for index in range(1, 10))
    reserved.update(f"lpt{index}" for index in range(1, 10))
    raw = str(value or "")
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", raw)
    if (
        cleaned == raw
        and cleaned not in {"", ".", ".."}
        and len(cleaned) <= 120
        and raw == raw.casefold()
        and not raw.endswith((".", " "))
        and raw.casefold().split(".", 1)[0] not in reserved
        and not re.search(r"--[0-9a-f]{12}$", raw)
    ):
        return cleaned
    stem = cleaned.strip(". ")[:96] or "session"
    if stem.casefold().split(".", 1)[0] in reserved:
        stem = f"id_{stem}"
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{stem}--{digest}"


def runtime_dir(root, main_id):
    data = workflow_data_dir(root)
    session = os.path.join(data, "sessions", _session_component(main_id)) if main_id else data
    return os.path.join(session, "runtime")


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def policies(root):
    return (read_json(os.path.join(root, ".workflow", "config.json")) or {}).get("policies") or {}


# --- role -------------------------------------------------------------------------------

# Set by the runtime on the second agent's process; hooks inherit their host's environment.
# A signal between the runtime and the hooks, not a setting: WORKFLOW_, like
# WORKFLOW_LOCAL_MODE, rather than the EXOMA_ configuration prefix.
ROLE_ENV = "WORKFLOW_AGENT_ROLE"
SECOND_AGENT_ROLE = "second_agent"


def is_second_agent_turn(environ=None):
    """True when this process is a delegated call, not the user's host session.

    The same CLI can be the user's host and, one call later, the workflow's second agent:
    the host's hooks and instructions load in both. Only the environment the runtime set
    decides. The prompt's `[WORKFLOW_AGENT]` header (core/prompt/prompt_builder.py) is text
    the user can type or paste too, so a hook that trusted it would let any prompt opening
    with it switch the gates off; the header stays a prompt-level cue for the model.
    """
    env = os.environ if environ is None else environ
    return str(env.get(ROLE_ENV) or "") == SECOND_AGENT_ROLE


# --- paths ------------------------------------------------------------------------------


def norm(path):
    # realpath, not abspath: a symlink or junction inside the project that points elsewhere
    # must be judged by where the write lands, or `project/link/x.py` escapes the root
    # while reading as inside it.
    return os.path.normcase(os.path.realpath(path))


def under(path, base):
    """True when `path` is `base` or inside it (both already absolute)."""
    p, b = norm(path), norm(base)
    try:
        return os.path.commonpath([p, b]) == b
    except ValueError:
        return False  # different drives


def spelled_in(path, root):
    """`path` relative to `root` with the links inside the project as written, or "" when it
    is not spelled below the root. `root` is a real path, but a tool may name the project
    through a link or an 8.3 name, so the root is the outermost parent that lands on it."""
    path = os.path.abspath(path)
    named_root, parent = None, path
    while True:
        if norm(parent) == norm(root):
            named_root = parent
        above = os.path.dirname(parent)
        if above == parent:
            break
        parent = above
    if named_root is None:
        return ""
    return os.path.normcase(os.path.relpath(path, named_root)).replace("\\", "/")


def in_scope(relative, scope):
    for entry in scope or []:
        entry = str(entry).strip().replace("\\", "/")
        if not entry:
            continue
        stem = entry.rstrip("/")
        if relative == stem or relative.startswith(stem + "/") or fnmatch.fnmatch(relative, entry):
            return True
    return False


# --- execution gate ---------------------------------------------------------------------

# An option's value may be quoted and hold spaces: `git -C "repo with spaces" commit`. The
# executable may be named with its Windows suffix or by a quoted path (`git.exe commit`,
# `"C:/Program Files/Git/cmd/git.exe" commit`); without that, those spellings committed
# with no approval at all.
_ARG = r"(?:\"[^\"]*\"|'[^']*'|\S+)"
GIT_COMMIT = re.compile(
    r"\bgit(?:\.exe)?\b[\"']?(?:\s+(?:-[cC]\s+" + _ARG + r"|--?[\w-]+(?:=" + _ARG + r")?))*\s+commit\b",
    re.IGNORECASE,
)

# The commit marker is cleared by the next user prompt that does not ask to commit; this
# bound covers the turn that never gets a next prompt. Not measured.
COMMIT_MARKER_TTL_S = 1800


def marker_fresh(path, ttl=COMMIT_MARKER_TTL_S):
    marker = read_json(path)
    if marker is None:
        return False
    try:
        set_at = datetime.datetime.fromisoformat(str(marker.get("set_at")))
    except ValueError:
        return False
    if set_at.tzinfo is None:
        set_at = set_at.replace(tzinfo=datetime.timezone.utc)
    age = (datetime.datetime.now(datetime.timezone.utc) - set_at).total_seconds()
    return 0 <= age <= ttl


_LITERAL_PRINT_COMMAND = re.compile(
    r"[ \t]*python(?:3(?:\.\d+)?)?(?:\.exe)?[ \t]+-c[ \t]+"
    r'''(?:"(?P<double>[^"$`\\%!\r\n]*)"|'(?P<single>[^'\r\n]*)')[ \t]*'''
)


def literal_print_call(command):
    """Recognize one complete Python invocation that only prints literal strings.

    This is intentionally not a shell parser. Double-quoted code cannot contain shell
    expansion/escaping; single quotes are literal in Bash and PowerShell. Full matching
    rejects chaining, redirects, wrappers and extra arguments. Inspect Python syntax,
    never execute it; a prefix like `print(...)` is not enough to exempt arbitrary code.
    """
    match = _LITERAL_PRINT_COMMAND.fullmatch(command or "")
    if not match:
        return False
    code = match.group("double") if match.group("double") is not None else match.group("single")
    try:
        expr = ast.parse(code, mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return False
    return (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
            and expr.func.id == "print" and bool(expr.args) and not expr.keywords
            and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in expr.args))


# Commands that only print or search their arguments: `git commit` in a quoted argument of
# one of these is text, not an action (`gh issue create --title "... git commit ..."`).
# `gh` counts only for `issue` and `pr`; other subcommands (`gh alias set`) store or run
# commands. Searchers that can run a command (`rg --pre`, `find -exec`) are not listed.
_TEXT_ONLY_COMMANDS = frozenset(("echo", "printf", "grep"))
_GH_TEXT_SUBCOMMANDS = frozenset(("issue", "pr"))
_SEGMENT_BREAKS = frozenset(";|&\n\r")
_UNSUPPORTED_SHELL = frozenset("$`\\(){}<>")
# PowerShell closes a string on typographic quotes too (single: U+2018-U+201B, double:
# U+201C-U+201E), where this module sees only ASCII quotes: `echo 'x’; git commit; echo ’z'`
# would read as one string here and run the commit there. Any quote-like character outside
# ASCII is therefore not modelled, inside a string or out.
_LOOKALIKE_QUOTES = frozenset("‘’‚‛“”„‟‹›«»")


def _plain_segments(command):
    """[(words, masked)] per `;`/`|`/`&`/newline segment, or None for any form not modelled.

    Not a shell parser: only plain words and quoted strings. A `$`, backtick or backslash
    anywhere outside single quotes (expansion in Bash, escape or expansion in PowerShell),
    a subshell, brace group, redirect, unterminated quote, PowerShell's `--%`, a typographic
    quote anywhere, or any other non-ASCII character outside quotes returns None, so the caller
    keeps the conservative check. `masked` is the segment with quoted text blanked.
    """
    # PowerShell's stop-parsing token passes the rest of the line on verbatim, quotes
    # included, so the quoting below would no longer describe what runs.
    if "--%" in (command or ""):
        return None
    segments, words, masked = [], [], []
    word, in_word, quote = [], False, None
    for ch in command or "":
        if ch in _LOOKALIKE_QUOTES:
            return None
        if quote:
            if ch == quote:
                quote = None
                masked.append(ch)
                continue
            if quote == '"' and ch in "$`\\":
                return None
            word.append(ch)
            masked.append(" ")
            continue
        if ch in "'\"":
            quote, in_word = ch, True
            masked.append(ch)
            continue
        if ch in _UNSUPPORTED_SHELL or not ch.isascii():
            return None
        if ch in _SEGMENT_BREAKS or ch in " \t":
            if in_word:
                words.append("".join(word))
                word, in_word = [], False
            if ch in _SEGMENT_BREAKS:
                segments.append((words, "".join(masked)))
                words, masked = [], []
            else:
                masked.append(ch)
            continue
        word.append(ch)
        in_word = True
        masked.append(ch)
    if quote:
        return None
    if in_word:
        words.append("".join(word))
    segments.append((words, "".join(masked)))
    return segments


def quoted_text_call(command):
    """True when every `git commit` in `command` sits inside a quoted argument of a command
    that only prints or searches text, in every segment of the line. Fail closed: any form
    `_plain_segments` does not model, or any other command in a segment, returns False."""
    segments = _plain_segments(command)
    if not segments:
        return False
    for words, masked in segments:
        if GIT_COMMIT.search(masked):
            return False
        if not words:
            continue
        head = words[0]
        if head in _TEXT_ONLY_COMMANDS:
            continue
        if head == "gh" and len(words) > 1 and words[1] in _GH_TEXT_SUBCOMMANDS:
            continue
        return False
    return True


def commit_refusal(command, rt_dir, ctx=None):
    """(rule, message) when `command` commits without the user's approval this turn."""
    if (GIT_COMMIT.search(command or "") and not evidence_runner_call(command, ctx)
            and not literal_print_call(command)
            and not quoted_text_call(command)
            and not marker_fresh(os.path.join(rt_dir, "commit.marker"))):
        return "commit_unapproved", (
            "`git commit` without the user asking for a commit this turn.\n"
            "A commit is approved by the user's own prompt (e.g. /.commit, or asking to commit); "
            "show the proposed message and wait for that prompt.\n"
            "If the user did ask and this still refuses, the prompt hook that records the approval "
            "(intent-gate-set) is not registered: run `exoma install`, then check with /.doctor.\n"
            "Turn the gate off for this project: policies.enforcement = \"off\" in .workflow/config.json."
        )
    return None


_READONLY_SHELL_VERBS = frozenset((
    "rg", "grep", "cat", "head", "tail", "type", "get-content", "gc",
    "ls", "dir", "get-childitem", "select-string", "wc", "pwd", "which", "where",
))
_READONLY_GIT_SUBCOMMANDS = frozenset(("status", "diff", "log", "show", "rev-parse", "ls-files", "grep"))
_UNSAFE_READONLY_FLAGS = frozenset(("--pre", "--pre-glob", "--hostname-bin", "--exec", "--output", "-o"))


def _has_unsafe_flag(tokens, blocked=_UNSAFE_READONLY_FLAGS):
    for tok in tokens:
        if tok == "--":
            break
        if tok.startswith("-") and tok.split("=", 1)[0].lower() in blocked:
            return True
    return False


def _verify_failed_execution(rt_dir):
    execution = read_json(os.path.join(rt_dir, "execution.json"))
    if execution and execution.get("status") == "implemented" and execution.get("verification") == "fail":
        return execution
    return None


# Both ways out of a failed verify, so a refusal does not send an agent into a new execution
# it has nothing to change in (execute-end then refuses an empty diff).
_VERIFY_FAILED_PATHS = (
    "Still allowed: read-only commands and the runner's recovery calls (delegate-select/-result/-ack, "
    "verify-prepare, verify, plan-record, execute-begin, doctor, inspect).\n"
    "- Nothing to change (an unrelated or flaky failure): re-verify the same execution "
    "(delegate-select --task 'verify', then verify).\n"
    "- A fix needs edits: record a revised plan and run /.execute -y (execute-begin) first."
)


def verify_shell_refusal(command, rt_dir, ctx):
    """(rule, message) blocking shell mutations after failed verify until a new execution opens."""
    if not rt_dir or not ctx or not _verify_failed_execution(rt_dir):
        return None
    root, home, is_bash = ctx["root"], ctx["home"], ctx["is_bash"]
    raw = (command or "").strip()
    inv = runner_invocation(raw, root, home, is_bash)
    if inv and not inv.get("invalid") and not inv.get("malformed") and inv.get("command") in _RECOVERY_RUNNER_ACTIONS:
        return None
    cd = _CD_THEN.fullmatch(raw)
    if cd and inside_root(cd.group(1) if cd.group(1) is not None else cd.group(2), root, home):
        raw = cd.group(3)
    runner_cmd = raw[2:].lstrip() if raw.startswith("& ") else raw
    runner_words = plain_words(runner_cmd)
    if runner_words is not None:
        idx = 1 if is_bash(runner_words[0]) else 0
        if idx < len(runner_words) and same_path(local_path(runner_words[idx], home),
                                                 os.path.join(root, ".workflow", "inspect.sh"), root):
            return None
    words = plain_words(raw)
    if words is not None:
        verb = os.path.basename(words[0]).lower()
        if verb.endswith(".exe"):
            verb = verb[:-4]
        if verb in _READONLY_SHELL_VERBS and not _has_unsafe_flag(words[1:]):
            return None
        if verb == "git":
            tokens = list(words[1:])
            if len(tokens) >= 2 and tokens[0] == "-C" and inside_root(tokens[1], root, home):
                tokens = tokens[2:]
            if tokens and tokens[0] in _READONLY_GIT_SUBCOMMANDS and not _has_unsafe_flag(tokens[1:], frozenset(("--output", "--ext-diff"))):
                return None
    return "verify_failed_readonly", (
        "Shell command blocked after verification failed without opening a new execution.\n"
        + _VERIFY_FAILED_PATHS
    )


_GENERIC_INTERPRETERS = frozenset((
    "python", "node", "php", "ruby", "bash", "sh", "zsh", "dash",
    "pwsh", "powershell", "cmd", "npx", "pnpx", "bunx", "uv",
    "poetry", "pipenv", "bundle", "npm", "pnpm", "yarn", "bun",
    "go", "cargo", "dotnet", "flutter", "dart", "mvn", "mvnw",
    "gradle", "gradlew", "composer", "mix", "rake", "rails",
))
# Commands that run the command after their own options: the options that take a separate
# value, and how many positional arguments come first (`timeout 60 <command>`).
_COMMAND_WRAPPERS = {
    "env": (frozenset(("-u", "--unset", "-C", "--chdir")), 0),
    "command": (frozenset(), 0),
    "exec": (frozenset(("-a",)), 0),
    "nohup": (frozenset(), 0),
    "setsid": (frozenset(), 0),
    "time": (frozenset(("-f", "--format", "-o", "--output")), 0),
    "timeout": (frozenset(("-s", "--signal", "-k", "--kill-after")), 1),
    "nice": (frozenset(("-n", "--adjustment")), 0),
    "stdbuf": (frozenset(("-i", "--input", "-o", "--output", "-e", "--error")), 0),
    "sudo": (frozenset(("-u", "--user", "-g", "--group", "-C", "-D", "--chdir", "-h", "-p")), 0),
    "xargs": (frozenset(("-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s")), 0),
}
_TEST_LAUNCHERS_ONE = frozenset(("npx", "pnpx", "bunx", "uvx"))
_TEST_LAUNCHERS_TWO = frozenset((
    ("uv", "run"), ("poetry", "run"), ("pipenv", "run"), ("bundle", "exec"),
    ("npm", "exec"), ("pnpm", "exec"), ("pnpm", "dlx"), ("yarn", "exec"), ("yarn", "dlx"),
    ("bun", "x"),
))
_LAUNCHER_VALUE_FLAGS = frozenset((
    "-p", "--package", "--python", "--extra", "--no-extra", "--group", "--no-group",
    "--only-group", "--with", "--with-editable", "--with-requirements", "--from", "--env-file",
    "--directory", "--project", "--index", "--default-index", "--index-url", "--extra-index-url",
    "--find-links", "-f", "--refresh-package", "--upgrade-package", "-P", "--color", "--cache-dir",
    "--config-file", "-C", "-w", "--workspace", "--gemfile",
))
# Options of a package manager or build tool that take a separate value, before its subcommand.
_MAVEN_VALUE_FLAGS = frozenset(("-f", "--file", "-pl", "--projects", "-P", "-s", "--settings"))
_GRADLE_VALUE_FLAGS = frozenset(("-p", "--project-dir", "-b", "-c", "-I", "-x", "--exclude-task", "--task"))
_TOOL_VALUE_FLAGS = {
    "npm": frozenset(("--prefix", "-C", "-w", "--workspace")),
    "pnpm": frozenset(("-C", "--dir", "-F", "--filter")),
    "yarn": frozenset(("--cwd",)),
    "bun": frozenset(("--cwd", "--filter")),
    "composer": frozenset(("-d", "--working-dir")),
    "cargo": frozenset(("--manifest-path", "--config", "--color", "-Z", "-C")),
    "go": frozenset(("-C",)),
    "mvn": _MAVEN_VALUE_FLAGS,
    "mvnw": _MAVEN_VALUE_FLAGS,
    "gradle": _GRADLE_VALUE_FLAGS,
    "gradlew": _GRADLE_VALUE_FLAGS,
}
# Words the shell reads before a command: `if true; then pytest`, `{ pytest; }`, `! pytest`.
_SHELL_KEYWORDS = frozenset(("!", "{", "}", "if", "then", "elif", "else", "while", "until", "do"))
# Words a `{` command block follows, beside a closing `)`: `if ($?) {`, `ForEach-Object {`.
_BLOCK_OPENERS = _SHELL_KEYWORDS | frozenset((
    "try", "finally", "begin", "process", "end", "foreach-object", "%", "-process", "-scriptblock",
))
_SHELL_EXES = frozenset(("bash", "sh", "zsh", "dash"))
_POWERSHELL_EXES = frozenset(("pwsh", "powershell"))
# Arguments that make a runner print and stop instead of running tests.
_TEST_INFO_FLAGS = frozenset((
    "--help", "--version", "--list", "--list-tests", "--listtests", "--collect-only", "--co",
))
_MAX_COMMAND_LEVELS = 8
_MAX_SCRIPT_DEPTH = 4
_DIRECT_TEST_RUNNERS = frozenset((
    "pytest", "py.test", "phpunit", "pest", "vitest", "jest",
    "mocha", "ava", "tap", "rspec", "minitest", "nosetests",
))
_MULTI_TOKEN_TEST_RUNNERS = (
    ("python", "-m", "pytest"),
    ("python", "-m", "unittest"),
    ("php", "artisan", "test"),
    ("composer", "test"),
    ("npm", "test"),
    ("npm", "t"),
    ("npm", "run", "test"),
    ("pnpm", "test"),
    ("pnpm", "run", "test"),
    ("yarn", "test"),
    ("yarn", "run", "test"),
    ("bun", "test"),
    ("bun", "run", "test"),
    ("go", "test"),
    ("cargo", "test"),
    ("cargo", "nextest"),
    ("flutter", "test"),
    ("dart", "test"),
    ("dotnet", "test"),
    ("mvn", "test"),
    ("mvnw", "test"),
    ("gradle", "test"),
    ("gradlew", "test"),
    ("playwright", "test"),
    ("mix", "test"),
    ("rake", "test"),
    ("rails", "test"),
)
_EXECUTE_TEST_SKIP_VERBS = frozenset((
    "echo", "printf", "grep", "rg", "cat", "head", "tail", "type",
    "get-content", "gc", "ls", "dir", "get-childitem", "select-string",
    "wc", "pwd", "which", "where", "git", "cd", "set-location", "sl",
))
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PYTHON_EXE_RE = re.compile(r"^python(?:3(?:\.\d+)?)?$")
_PY_VER_FLAG_RE = re.compile(r"^-\d+(?:\.\d+)?$")
_PY_NOARG_FLAGS = frozenset(("-u", "-B", "-s", "-S", "-E", "-I", "-O", "-OO", "-b", "-q", "-v", "-P"))
_PY_VALUE_FLAGS = frozenset(("-W", "-X"))
_REDIR_ONLY_RE = re.compile(r"^(?:\d*>>?|\d*<)$")
_REDIR_INLINE_RE = re.compile(r"^(?:\d*>&\d*|\d*<&?\d*|\d*>>?.+|\d*<.+)$")


def _active_execution(rt_dir):
    execution = read_json(os.path.join(rt_dir, "execution.json"))
    if execution and execution.get("status") == "active":
        return execution
    return None


def _normalize_exe(token):
    base = re.split(r"[/\\]", (token or "").strip())[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1", ".sh"):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    if _PYTHON_EXE_RE.fullmatch(base):
        return "python"
    return base


def _normalize_arg(token):
    normed = (token or "").strip().replace("\\", "/")
    while normed.startswith("./"):
        normed = normed[2:]
    return normed.lower() if os.name == "nt" else normed


def _tokenize_simple(text):
    """Split a command string into words keeping quotes and Windows backslashes intact."""
    words, word, in_word, quote = [], [], False, None
    for ch in text or "":
        if quote:
            if ch == quote:
                quote = None
            else:
                word.append(ch)
            continue
        if ch in "'\"":
            quote, in_word = ch, True
            continue
        if ch in " \t\r\n":
            if in_word:
                words.append("".join(word))
                word, in_word = [], False
            continue
        word.append(ch)
        in_word = True
    if in_word:
        words.append("".join(word))
    return words


def _shell_segments_loose(command):
    """Split shell command into per-segment word lists, preserving Windows backslashes.

    A `{` that opens a command block and its `}` end a segment too; one inside a word
    (`${x}`, `{a,b}`) or after an ordinary word (`echo { x }`) is text."""
    text = command or ""
    segments, words, word, in_word, quote = [], [], [], False, None
    blocks = 0
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                quote = None
            else:
                word.append(ch)
            i += 1
            continue
        if ch in "'\"":
            quote, in_word = ch, True
            i += 1
            continue
        # Keep redirections like `2>&1` or `<&0` attached instead of splitting on `&`.
        if ch == "&" and word and word[-1] in "><":
            word.append(ch)
            in_word = True
            i += 1
            continue
        block = False
        if ch == "{" and not in_word:
            block = not words or words[-1].endswith(")") or words[-1].lower() in _BLOCK_OPENERS
            blocks += block
        elif ch == "}" and blocks and word.count("{") <= word.count("}"):
            block = True
            blocks -= 1
        if block or ch in ";|&\n\r":
            if in_word:
                words.append("".join(word))
                word, in_word = [], False
            if words:
                segments.append(words)
                words = []
            i += 1
            continue
        if ch in " \t":
            if in_word:
                words.append("".join(word))
                word, in_word = [], False
            i += 1
            continue
        word.append(ch)
        in_word = True
        i += 1
    if in_word:
        words.append("".join(word))
    if words:
        segments.append(words)
    return segments


def _strip_redirections(words):
    cleaned = []
    skip_next = False
    for tok in words:
        if skip_next:
            skip_next = False
            continue
        if _REDIR_ONLY_RE.fullmatch(tok):
            skip_next = True
            continue
        if _REDIR_INLINE_RE.fullmatch(tok):
            continue
        cleaned.append(tok)
    return cleaned


def _skip_options(words, value_flags):
    """`words` after its leading options, the values in `value_flags` and one `--`."""
    i = 0
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "--":
            return words[i + 1:]
        i += 2 if words[i] in value_flags else 1
    return words[i:]


def _skip_python_flags(args):
    i = 0
    while i < len(args):
        if args[i] in _PY_VALUE_FLAGS:
            i += 2
        elif args[i] in _PY_NOARG_FLAGS or args[i][:2] in _PY_VALUE_FLAGS:
            i += 1
        else:
            break
    return args[i:]


def _command_head(tokens):
    """(executable, arguments) with every spelling of a Python call made one: `py -3 x`,
    `python -B x` and `python x` agree, and `-mpytest` reads as `-m pytest`."""
    head, rest = _normalize_exe(tokens[0]), list(tokens[1:])
    if head == "py":
        head = "python"
        if rest and _PY_VER_FLAG_RE.fullmatch(rest[0]):
            rest = rest[1:]
    if head == "python":
        rest = _skip_python_flags(rest)  # case matters here; _normalize_arg lowers it on Windows
        module = re.fullmatch(r"-[uBsSEIObqvPd]*m(.*)", rest[0]) if rest else None
        if module:
            rest = ["-m"] + ([module.group(1)] if module.group(1) else []) + rest[1:]
    return head, rest


def _unwrap_command(words):
    """The command a wrapper (`nohup`, `timeout 60`) or launcher (`uv run`, `npx`) runs, or
    None when words[0] is neither."""
    exe, rest = _normalize_exe(words[0]), words[1:]
    if exe in _COMMAND_WRAPPERS:
        if exe == "command" and rest and rest[0] in ("-v", "-V"):
            return None  # a lookup, nothing runs
        value_flags, positionals = _COMMAND_WRAPPERS[exe]
        return _skip_options(rest, value_flags)[positionals:]
    if exe not in _TEST_LAUNCHERS_ONE:
        flags = _LAUNCHER_VALUE_FLAGS | _TOOL_VALUE_FLAGS.get(exe, frozenset())
        rest = _skip_options(rest, flags - {"-w"} if exe == "pnpm" else flags)  # `pnpm -w` takes no value
        if not rest:
            return None
        if exe in ("pnpm", "yarn", "bun"):
            if exe == "yarn" and rest[0] == "workspace":
                return ["yarn"] + rest[2:]
            # These run a package binary by its bare name: `yarn jest`.
            if _normalize_exe(rest[0]) in _DIRECT_TEST_RUNNERS or rest[0] == "playwright":
                return rest
        if (exe, rest[0].lower()) not in _TEST_LAUNCHERS_TWO:
            return None
        rest = rest[1:]
        if exe == "uv":
            for i, tok in enumerate(rest):
                if tok in ("-m", "--module") and not _skip_options(rest[:i], _LAUNCHER_VALUE_FLAGS):
                    return ["python", "-m"] + rest[i + 1:]
    rest = _skip_options(rest, _LAUNCHER_VALUE_FLAGS)
    if rest and rest[0].find("@") > 0:  # `npx jest@29`
        rest = [rest[0].split("@", 1)[0]] + rest[1:]
    return rest


def _command_levels(words):
    """`words`, then each command its wrappers and launchers run, outermost first."""
    levels = []
    while words and len(levels) < _MAX_COMMAND_LEVELS:
        while words and (words[0].lower() in _SHELL_KEYWORDS or _ENV_ASSIGN_RE.fullmatch(words[0])):
            words = words[1:]
        if not words:
            break
        levels.append(words)
        words = _unwrap_command(words)
    return levels


def _inline_script(words):
    """The command text a shell call carries (`bash -c`, `cmd /c`, `pwsh -Command`, `eval`)."""
    exe, rest = _normalize_exe(words[0]), words[1:]
    if exe == "eval":
        return " ".join(rest)
    if exe in _SHELL_EXES:
        i = 0
        while i < len(rest) and rest[i][:1] in ("-", "+"):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", rest[i]):
                script = _skip_options(rest[i + 1:], frozenset(("-o", "-O")))
                return script[0] if script else None
            i += 2 if rest[i] in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file") else 1
        return None
    for i, tok in enumerate(rest):
        low = tok.lower()
        if exe == "cmd" and low.lstrip("/") in ("c", "k") and low.startswith("/"):
            return " ".join(rest[i + 1:])
        if exe in _POWERSHELL_EXES and len(low) > 1 and "-command".startswith(low):
            return " ".join(rest[i + 1:])
    return None


def _configured_test_prefixes(root):
    cfg = read_json(os.path.join(root, ".workflow", "config.json")) or {}
    commands = cfg.get("commands") if isinstance(cfg.get("commands"), dict) else {}
    raw = commands.get("verify_test_commands")
    if not isinstance(raw, list):
        return []
    prefixes = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        toks = _tokenize_simple(item)
        if not toks:
            continue
        exe, rest = _command_head(toks)
        if not rest and exe in _GENERIC_INTERPRETERS:
            continue
        prefixes.append((item.strip(), exe, [_normalize_arg(t) for t in rest]))
    return prefixes


def _match_test_command(words, configured_prefixes):
    """(label, arguments after the match) when `words` itself is a test command, else None."""
    head, rest = _command_head(words)
    args = [_normalize_arg(t) for t in rest]

    # 1. Configured `commands.verify_test_commands` prefixes.
    for label, pref_exe, pref_rest in configured_prefixes:
        if head != pref_exe:
            continue
        if args[:len(pref_rest)] == pref_rest:
            return label, rest[len(pref_rest):]

    # 2. Unambiguous single-verb test runners.
    if head in _DIRECT_TEST_RUNNERS:
        return head, rest

    # 3. Unambiguous multi-token test commands, after the tool's own options.
    if head in _TOOL_VALUE_FLAGS:
        if head == "cargo" and rest and rest[0].startswith("+"):
            rest = rest[1:]
        rest = _skip_options(rest, _TOOL_VALUE_FLAGS[head])
        if rest and rest[0] == "run":
            rest = ["run"] + _skip_options(rest[1:], frozenset())
        if head in ("mvn", "mvnw", "gradle", "gradlew"):  # goals in any order: `mvn clean test`
            while rest and not (rest[0] == "test" or rest[0].endswith(":test")):
                rest = _skip_options(rest[1:], _TOOL_VALUE_FLAGS[head])
            return ("%s test" % head, rest[1:]) if rest else None
    cand = [head] + [_normalize_arg(t) for t in rest]
    for pattern in _MULTI_TOKEN_TEST_RUNNERS:
        if tuple(cand[:len(pattern)]) == pattern:
            return " ".join(pattern), rest[len(pattern) - 1:]
    if (len(cand) >= 3 and cand[0] in ("npm", "pnpm", "yarn", "bun")
            and cand[1] == "run" and cand[2].startswith("test:")):
        return " ".join(cand[:3]), rest[2:]
    return None


def _prints_only(label, args):
    """Whether `args` make the matched runner print information instead of running tests.
    `-V` keeps its case: `pytest -v` runs the tests."""
    return any(a.lower() in _TEST_INFO_FLAGS or a == "-h"
               or (a == "-V" and label.endswith("pytest"))
               or (a.split("=", 1)[0] == "-list" and label == "go test") for a in args)


def _match_test_segment(levels, configured_prefixes):
    """The test command one shell segment runs, directly or through a wrapper, else None."""
    for words in levels:
        head = _normalize_exe(words[0])
        # `test`/`[` is the shell builtin; a listed `./scripts/test.sh` normalizes to the same name.
        if head in _EXECUTE_TEST_SKIP_VERBS or words[0] in ("test", "["):
            return None
        if head == "gh" and len(words) > 1 and words[1].lower() in _GH_TEXT_SUBCOMMANDS:
            return None
        matched = _match_test_command(words, configured_prefixes)
        if matched:
            label, args = matched
            return None if _prints_only(label, args) else label
    return None


_HEREDOC_RE = re.compile(r"<<(-?)[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s'\"\\;|&<>()`])+)")


def _split_heredocs(text):
    """(text without comments and here-document bodies, body text that the shell would run).

    A body is data unless a shell on the same line reads it; `$(...)` and backticks in a body
    whose delimiter is unquoted run either way. A `<<` with no closing delimiter line (an
    arithmetic shift) is not a here-document and leaves the text as it is."""
    kept, executed, pending = [], [], []
    stack = []  # '"' and '(' as nested: a here-document may sit in "$(cat <<'EOF' ...)"
    i = line_start = copied = 0
    n = len(text)
    while i < n:
        ch = text[i]
        in_quotes = bool(stack) and stack[-1] == '"'
        if ch == "\\":
            # A backslash hides the next character. A continued line is one line here, so
            # `cat <<EOF \` and `| bash` below it are read together.
            i += 2
            continue
        if ch == "'" and not in_quotes:
            end = text.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if ch == "#" and not in_quotes and (i == 0 or text[i - 1] in " \t\r\n;|&()"):
            # A comment: its quotes, separators and trailing backslash mean nothing.
            kept.append(text[copied:i])
            end = text.find("\n", i)
            copied = i = n if end < 0 else end
            continue
        if ch == '"':
            if in_quotes:
                stack.pop()
            else:
                stack.append('"')
        elif ch == "(" and (not in_quotes or text[i - 1:i] == "$"):
            stack.append("(")
        elif ch == ")" and stack and stack[-1] == "(":
            stack.pop()
        elif ch == "<" and not in_quotes and text.startswith("<<", i):
            if text.startswith("<<<", i):
                i += 3
                continue
            found = _HEREDOC_RE.match(text, i)
            if found:
                raw = found.group(2)
                pending.append((bool(found.group(1)), re.sub(r"['\"\\]", "", raw),
                                raw != re.sub(r"['\"\\]", "", raw)))
                i = found.end()
                continue
        elif ch == "\n":
            body_start = i + 1
            if pending:
                feeds_shell = _line_feeds_shell(text[line_start:i])
                at = body_start
                for dash, delimiter, quoted in pending:
                    end = _heredoc_end(text, at, delimiter, dash)
                    if end is None:
                        break
                    body = text[at:end[0]]
                    if feeds_shell:
                        executed.append(body)
                    elif not quoted:
                        executed.extend(_body_substitutions(body))
                    at = end[1]
                pending = []
                if at > body_start:
                    kept.append(text[copied:body_start])
                    copied = i = line_start = at
                    continue
            line_start = body_start
        i += 1
    kept.append(text[copied:])
    return "".join(kept), executed


def _heredoc_end(text, start, delimiter, dash):
    """(body end, next line start) for a here-document body at `start`, or None if unclosed."""
    at = start
    while at < len(text):
        stop = text.find("\n", at)
        stop = len(text) if stop < 0 else stop
        line = text[at:stop].rstrip("\r")
        if (line.lstrip("\t") if dash else line) == delimiter:
            return at, min(stop + 1, len(text))
        at = stop + 1
    return None


def _line_feeds_shell(line):
    for seg in _shell_segments_loose(line):
        for words in _command_levels(_strip_redirections(seg)):
            exe = _normalize_exe(words[0])
            if exe in _SHELL_EXES or exe in _POWERSHELL_EXES or exe in ("cmd", "eval", "source", "."):
                return True
    return False


def _body_substitutions(body):
    """Bodies of `$(...)` and backticks in here-document text, where quotes are plain characters."""
    found, i = [], 0
    while i < len(body):
        if body[i] == "\\":
            i += 2
            continue
        if body.startswith("$(", i):
            inner, i = _scan_balanced_paren(body, i + 2)
            found.append(inner)
            continue
        if body[i] == "`":
            end = body.find("`", i + 1)
            if end > 0:
                found.append(body[i + 1:end])
                i = end
        i += 1
    return found


def _scan_balanced_paren(text, start):
    """Return (inner, next_index) starting right after an opening `(` at `start - 1`."""
    depth = 1
    quote = None
    i = start
    n = len(text)
    while i < n and depth > 0:
        ch = text[i]
        if quote:
            if quote == '"' and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return text[start:], n


def _extract_nested_substitutions(command, max_items=64):
    """Extract executable command/process substitution and subshell bodies outside single quotes."""
    results = []
    pending = [command or ""]
    while pending and len(results) < max_items:
        text = pending.pop(0)
        quote = None
        i = 0
        n = len(text)
        while i < n and len(results) < max_items:
            ch = text[i]
            if quote == "'":
                if ch == "'":
                    quote = None
                i += 1
                continue
            if quote == '"':
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    quote = None
                    i += 1
                    continue
                if ch == "$" and i + 1 < n and text[i + 1] == "(":
                    inner, nxt = _scan_balanced_paren(text, i + 2)
                    if inner.strip():
                        results.append(inner)
                        pending.append(inner)
                    i = nxt
                    continue
                if ch == "`":
                    j = i + 1
                    while j < n:
                        if text[j] == "\\" and j + 1 < n:
                            j += 2
                            continue
                        if text[j] == "`":
                            break
                        j += 1
                    inner = text[i + 1:j]
                    if inner.strip():
                        results.append(inner)
                        pending.append(inner)
                    i = j + 1 if j < n else n
                    continue
                i += 1
                continue
            if ch in "'\"":
                quote = ch
                i += 1
                continue
            if ch in "$><" and i + 1 < n and text[i + 1] == "(":
                inner, nxt = _scan_balanced_paren(text, i + 2)
                if inner.strip():
                    results.append(inner)
                    pending.append(inner)
                i = nxt
                continue
            if ch == "(":
                inner, nxt = _scan_balanced_paren(text, i + 1)
                if inner.strip():
                    results.append(inner)
                    pending.append(inner)
                i = nxt
                continue
            if ch == "`":
                j = i + 1
                while j < n:
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if text[j] == "`":
                        break
                    j += 1
                inner = text[i + 1:j]
                if inner.strip():
                    results.append(inner)
                    pending.append(inner)
                i = j + 1 if j < n else n
                continue
            i += 1
    return results


def _join_continuations(text):
    """`text` with continued lines joined. The space before the mark tells a continuation from a
    PowerShell path that ends a line (`cd C:\\x\\`)."""
    marks = [r"\\"]
    if text.count("`") == len(re.findall(r"[ \t]`\r?\n", text)):
        marks.append("`")  # PowerShell's mark, when no backtick here is a substitution
    return re.sub(r"(?m)^(.*[ \t])(?:%s)\r?\n" % "|".join(marks), r"\1", text) \
        if "\n" in text else text


_ARRAY_OPEN_RE = re.compile(r"(?:(?<![^\s;&|(])[A-Za-z_]\w*\+?=|@)\Z")
_ARRAY_LITERAL_RE = re.compile(r"(^|[,;\n])[ \t]*(?:'[^'\n]*'|\"[^\"\n$`]*\")[ \t\r]*(?=[,;\n]|\Z)")


def _drop_array_data(text):
    """`text` without array elements, which are data: all of a bash `name=(...)` except its
    substitutions, and the quoted elements of a PowerShell `@(...)`, whose bare words run."""
    out, quote, i, copied = [], None, 0, 0
    while i < len(text):
        ch = text[i]
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(" and _ARRAY_OPEN_RE.search(text[max(0, i - 80):i]):
            inner, end = _scan_balanced_paren(text, i + 1)
            if text[end - 1] == ")" and end - 1 == i + 1 + len(inner):
                if text[i - 1] == "@":
                    data = "(" + _ARRAY_LITERAL_RE.sub(r"\1", inner) + ")"
                else:
                    data = " ".join("$(%s)" % body for body in _body_substitutions(inner))
                out += [text[copied:i], data]
                copied = i = end
                continue
        i += 1
    return "".join(out) + text[copied:]


def _find_direct_test_in_text(text, configured, root, home, is_bash, depth=0):
    """The first test command `text` would run, through substitutions, here-documents and
    nested shells up to _MAX_SCRIPT_DEPTH, else None."""
    if depth > _MAX_SCRIPT_DEPTH:
        return None
    outer, nested = _split_heredocs(text)
    outer = _drop_array_data(_join_continuations(outer))
    for fragment in _extract_nested_substitutions(outer) + [outer]:
        for seg in _shell_segments_loose(fragment):
            words = _strip_redirections(seg)
            levels = _command_levels(words)
            matched = _match_test_segment(levels, configured)
            if matched and not runner_call(words, root, home, is_bash):
                return matched
            nested.extend(script for script in map(_inline_script, levels) if script)
            for i, tok in enumerate(seg):  # `bash <<< 'pytest'`
                if tok.startswith("<<<") and levels and _normalize_exe(levels[-1][0]) in _SHELL_EXES:
                    nested.append(tok[3:] or " ".join(seg[i + 1:i + 2]))
    for script in nested:
        matched = _find_direct_test_in_text(script, configured, root, home, is_bash, depth + 1)
        if matched:
            return matched
    return None


def execute_test_refusal(command, rt_dir, ctx):
    """(rule, message) blocking direct shell test runners during active execution."""
    if not rt_dir or not ctx or not _active_execution(rt_dir):
        return None
    raw = (command or "").strip()
    if not raw or literal_print_call(raw):
        return None
    root, home, is_bash = ctx["root"], ctx["home"], ctx["is_bash"]
    runner_raw = raw[1:].lstrip() if raw.startswith("&") and not raw.startswith("&&") else raw
    inv = runner_invocation(runner_raw, root, home, is_bash)
    if inv and not inv.get("invalid") and not inv.get("malformed"):
        return None
    configured = _configured_test_prefixes(root)
    matched = _find_direct_test_in_text(raw, configured, root, home, is_bash)
    if matched:
        return "execute_direct_test", (
            "Direct project test command blocked during active execution (%s).\n"
            "Run targeted tests through the runtime so whole-suite checks and verify reuse apply:\n"
            "  .workflow/run.sh test --session '<MAIN_SESSION_ID>' --task '<targeted allowlisted command>'\n"
            "Or skip early tests and run /.verify after execute-end. Full test suites belong to the user manually.\n"
            "Not a test (generator, typecheck, lint)? It is listed in commands.verify_test_commands: ask the user "
            "to move the exact command to commands.verify_untargeted_commands in .workflow/config.json."
        ) % matched
    return None


def write_refusal(tool, target, cwd, root, pol, rt_dir, host_dirs=()):
    """(rule, message) when a write to `target` breaks the root or scope rule, else None.

    `host_dirs` are the host's own config directories, writable from any project (~/.claude
    for Claude Code). The system temp dir and policies.write_allowed_outside_root always are.
    """
    target = target if os.path.isabs(target) else os.path.join(str(cwd or root), target)
    if not under(target, root):
        allowed = [tempfile.gettempdir(), os.environ.get("TEMP") or "", os.environ.get("TMP") or ""]
        allowed += [d for d in host_dirs if d]
        extra = pol.get("write_allowed_outside_root")
        if isinstance(extra, list):
            allowed += [os.path.expanduser(str(p)) for p in extra if str(p).strip()]
        if any(base and under(target, base) for base in allowed):
            return None
        return "outside_root", (
            "'%s' writes outside the session's project root (%s): %s\n"
            "Writing into another project needs the user's explicit approval for that path.\n"
            "Once given, the user adds it to policies.write_allowed_outside_root in .workflow/config.json."
        ) % (tool, root, target)

    relative = os.path.relpath(norm(target), norm(root)).replace("\\", "/")
    if relative == ".workflow" or relative.startswith(".workflow/"):
        return None
    if _verify_failed_execution(rt_dir):
        return "verify_failed_readonly", (
            "'%s' writes to %s after verification failed without opening a new execution.\n"
        ) % (tool, relative) + _VERIFY_FAILED_PATHS
    execution = read_json(os.path.join(rt_dir, "execution.json"))
    if not execution or execution.get("status") != "active":
        return None
    scope = execution.get("scope") or []
    scope_keys = [s.lower() if os.name == "nt" else s for s in scope]
    # The plan names paths as the user sees them. Containment above is decided on the
    # resolved path; scope accepts either spelling, so `linked/x.py` in a plan still
    # matches after `linked/` resolves to another in-root directory.
    if in_scope(relative, scope_keys) or in_scope(spelled_in(target, root), scope_keys):
        return None
    return "outside_scope", (
        "'%s' targets %s, which is outside the active execution's scope (plan %s).\n"
        "Scope: %s\n"
        "Needing it means the plan was incomplete: stop, report the conflict, and ask the user; "
        "a revised plan recorded with plan-record and a new /.execute -y opens the wider scope."
    ) % (tool, relative, execution.get("plan_id"), ", ".join(scope) or "(empty)")


# --- pre-flight gate ----------------------------------------------------------------------
#
# While a delegated marker is armed, the next step is the runner, not gathering. Each host
# names its tools differently; the adapter reduces a call to one `kind` and the decision is
# made here, once, for every host:
#   write  passes, except a write that lands on a runner script (runner_file);
#   shell  passes only as one plain runner call; under verify, also a file-name `git diff`;
#          a `cat <file>` of something the host may always read passes like that Read;
#   read   passes for what the host may always read (its skills, its task output, delegated
#          output `result.json`), and for precision reads only on legacy markers without a
#          `generation`; under verify, direct reads of .workflow/config.json and
#          verify/tests.json are blocked (use `verify-prepare`);
#   other  (search, listing, MCP) never passes.
# Writes are not gathering: they are judged by the execution gate (write_refusal), as for a
# turn with no marker at all.

RUNNERS = ("run.sh", "check.sh", "inspect.sh")


def same_path(candidate, expected, base):
    # True when candidate names expected. A relative path resolves against the project root.
    # realpath as well as abspath: the root comes from session-bind's realpath(cwd), so an
    # 8.3 short name in the command (`C:\Users\RUNNER~1\...`) only matches once expanded.
    if not candidate.strip():
        return False
    try:
        if not os.path.isabs(candidate):
            candidate = os.path.join(base, candidate)
        a = os.path.normcase(os.path.abspath(candidate))
        b = os.path.normcase(os.path.abspath(expected))
        if a == b:
            return True
        return os.path.normcase(os.path.realpath(candidate)) == os.path.normcase(os.path.realpath(expected))
    except Exception:
        return False


def runner_target(candidate, root):
    # True when candidate names exactly <root>/.workflow/{run,check,inspect}.sh AND the file
    # it reaches, every link followed, is still inside this project's .workflow: a run.sh
    # that is a symlink to a script elsewhere is not the runner. A runner that does
    # not exist yet passes like before: running it fails, and runner_file refuses writes to
    # it, so nothing can be put there between this check and the call.
    # Unresolvable -> False. The .ps1 runners an earlier release generated are retired: a call to one is
    # not a runner call.
    if not any(same_path(candidate, os.path.join(root, ".workflow", name), root) for name in RUNNERS):
        return False
    try:
        full = candidate if os.path.isabs(candidate) else os.path.join(root, candidate)
        real = os.path.normcase(os.path.realpath(full))
        wf = os.path.normcase(os.path.realpath(os.path.join(root, ".workflow"))).rstrip("\\/")
        return os.path.dirname(real) == wf
    except Exception:
        return False


def runner_file(candidate, root):
    # True when a file write lands on a runner script: <root>/.workflow/{run,check,inspect}
    # with any extension. On Windows an NTFS stream suffix (`run.ps1::$DATA` writes run.ps1)
    # is cut off first, and a path carrying an 8.3 short name (`WORKFL~1`) counts when the
    # filesystem cannot resolve it. Unsure -> True.
    if not candidate.strip():
        return False
    try:
        if os.name == "nt" and len(candidate) > 2 and ":" in candidate[2:]:
            candidate = candidate[: candidate.index(":", 2)]
        if not os.path.isabs(candidate):
            candidate = os.path.join(root, candidate)
        full = os.path.realpath(candidate).rstrip("\\/")
        if not re.fullmatch(r"(?i)(run|check|inspect)(\..*)?", os.path.basename(full)):
            return False
        parent = os.path.dirname(full)
        wf = os.path.realpath(os.path.join(root, ".workflow"))
        if os.path.normcase(parent) == os.path.normcase(wf) or same_path(parent, wf, root):
            return True
        leaf = os.path.basename(parent)
        return "~" in parent and (leaf == ".workflow" or "~" in leaf)
    except Exception:
        return True


# The files that switch the pre-flight gate off or reset its bookkeeping: the local-mode
# flag (session runtime dir for Claude Code, .workflow/ for the other hosts), the marker
# and the precision-read counter. They are the user's switch. An agent that writes one turns
# its own gate off: a Write of local_mode.flag used to pass while the gate was armed (writes
# pass the pre-flight gate), and every later call then skipped the gate for the session.
_DELEGATION_HOST = "delegation-host.v1"
ESCAPE_FILES = ("local_mode.flag", "delegated.marker", "delegated.reads", "delegation.json", _DELEGATION_HOST)


def escape_file(candidate, root):
    # True when a file write lands on an escape file anywhere under <root>/.workflow, any
    # session's included. Same spellings as runner_file: an NTFS stream suffix is cut off,
    # links are followed, an unresolvable 8.3 name counts. Unsure -> True.
    if not candidate.strip():
        return False
    try:
        if os.name == "nt" and len(candidate) > 2 and ":" in candidate[2:]:
            candidate = candidate[: candidate.index(":", 2)]
        if not os.path.isabs(candidate):
            candidate = os.path.join(root, candidate)
        full = os.path.realpath(candidate).rstrip("\\/")
        names = {n.lower() for n in ESCAPE_FILES} if os.name == "nt" else set(ESCAPE_FILES)
        name = os.path.basename(full)
        if (name.lower() if os.name == "nt" else name) not in names:
            return False
        wf = os.path.normcase(os.path.realpath(os.path.join(root, ".workflow")))
        if os.path.normcase(full).startswith(wf + os.sep):
            return True
        return "~" in full
    except Exception:
        return True


def escape_write_message(tool, target):
    return (
        "'%s' targets a pre-flight escape file: %s\n"
        "WORKFLOW_LOCAL_MODE=1, local_mode.flag and deleting delegated.marker are the user's own "
        "switch for a false positive; an agent never writes them, armed or not.\n"
        "Blocked by a false positive? Stop and tell the user which call was refused; the user "
        "decides whether to turn the gate off."
    ) % (tool, target)


# A gate that should have held but let a call through: an escape in use while a delegation
# is armed, or a delegated command the user named that could not arm. Allowing stays the
# rule (fail-open never wedges a session); this only makes it visible to /.doctor.
GATE_SKIPS_FILE = "gate-skips.jsonl"
GATE_SKIPS_MAX_BYTES = 256 * 1024


def log_gate_skip(log_dir, hook, reason, root=None, key=None, root_digest=None):
    """Append one line to <log_dir>/gate-skips.jsonl; never the path or command.

    `key` names the occurrence (the marker's set_at): a row with the same reason, root and
    key already near the end of the file is not written again, so an escape held for a
    whole delegation costs one line, not one per tool call. Never raises.
    """
    if not log_dir:
        return
    path = os.path.join(log_dir, GATE_SKIPS_FILE)
    row = {"at": _now(), "hook": hook, "reason": reason, "root": root, "key": key}
    if root_digest is not None:
        row["root_digest"] = root_digest
    try:
        os.makedirs(log_dir, exist_ok=True)
        if os.path.isfile(path):
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                f.seek(max(0, size - 8192))
                tail = f.read().decode("utf-8", "replace").splitlines()
            for line in reversed(tail[-20:]):
                try:
                    last = json.loads(line)
                except ValueError:
                    continue
                if (last.get("reason"), last.get("root"), last.get("key"), last.get("root_digest")) == (reason, root, key, root_digest):
                    return
            if size > GATE_SKIPS_MAX_BYTES:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
                keep = lines[len(lines) // 2:]
                with open(path, "w", encoding="utf-8") as f:
                    f.write("".join(l + "\n" for l in keep))
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass  # recording a skip must never change what the gate decides


def msys_path(path):
    # Git Bash spells E:\x as /e/x (or /cygdrive/e/x); read it the way that shell does.
    m = re.fullmatch(r"/(?:cygdrive/)?([A-Za-z])(/.*)?", path) if os.name == "nt" else None
    return (m.group(1) + ":" + (m.group(2) or "/")) if m else path


def local_path(path, home):
    # A path the way the shell that wrote it reads it: `~` is the home directory in bash and
    # PowerShell alike, and Git Bash spells E:\x as /e/x. Anything else is returned as is.
    if path == "~" or path.startswith(("~/", "~\\")):
        path = os.path.join(home, path[2:])
    return msys_path(path)


def inside_root(path, root, home):
    # True when path (as the shell reads it) is the project root or lies inside it.
    try:
        full = os.path.normcase(os.path.realpath(local_path(path, home))).rstrip("\\/")
        base = os.path.normcase(os.path.realpath(root)).rstrip("\\/")
        return full == base or full.startswith(base + os.sep)
    except Exception:
        return False


def skill_read(candidate, home, roots):
    # True when a Read names a skill definition: an existing .md file whose real path (every
    # link followed) lies inside one of the host's real skill directories (`roots`). A skill
    # is the instruction the agent must read to know how to dispatch, not evidence, so
    # blocking it before the run locked the two together. `~` and /c/... spellings are read
    # as the shell reads them; after that an absolute path only, no `..` in it; a link may
    # point anywhere inside a skills folder, never out of it.
    candidate = local_path(candidate, home)
    if not candidate.strip() or not os.path.isabs(candidate):
        return False
    if ".." in re.split(r"[\\/]", candidate) or not candidate.lower().endswith(".md"):
        return False
    try:
        full = os.path.realpath(candidate)
        if not full.lower().endswith(".md") or not os.path.isfile(full):
            return False
        for root in roots:
            base = os.path.realpath(root).rstrip("\\/")
            if os.path.normcase(full).startswith(os.path.normcase(base) + os.sep):
                return True
        return False
    except Exception:
        return False


_ALLOWED_OUTPUT_FILENAMES = frozenset({"result.json", "output.raw.md"})


def delegated_output_read(candidate, home, rt_dir, root=None, marker=None):
    # True when a Read names a completed delegated output (`result.json` or `output.raw.md`)
    # inside the bound session's own `logs/<run_id>/` directory. Blocked while the job is
    # actively `running`, and never allows `runtime/` (markers/tokens) or other sessions.
    if not candidate or not rt_dir:
        return False
    if isinstance(marker, dict) and marker.get("phase") == "running":
        return False
    path = local_path(candidate, home)
    if not path.strip():
        return False
    if not os.path.isabs(path):
        if not root:
            return False
        path = os.path.join(root, path)
    if ".." in re.split(r"[\\/]", path):
        return False
    try:
        full = os.path.realpath(path)
        if os.path.basename(full) not in _ALLOWED_OUTPUT_FILENAMES or not os.path.isfile(full):
            return False
        logs_base = os.path.normcase(os.path.realpath(os.path.join(os.path.dirname(rt_dir), "logs"))).rstrip("\\/")
        norm_full = os.path.normcase(full)
        return norm_full.startswith(logs_base + os.sep)
    except Exception:
        return False


# A precision read: the small slice the main agent may read itself to attribute a
# claim to file:line, as CLAUDE.md allows. Bounded by span and by count so it cannot become
# the bulk gather the gate exists to route to second_agent.
PRECISION_READ_LINES = 200
PRECISION_READS_PER_MARKER = 2
PRECISION_FILE_BYTES = 1_000_000


def precision_span_ok(full, limit):
    # A `limit` of 1..PRECISION_READ_LINES, or no limit on a file that short. A file too
    # large to count cheaply is not small.
    if limit is not None:
        return isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= PRECISION_READ_LINES
    if os.path.getsize(full) > PRECISION_FILE_BYTES:
        return False
    with open(full, "rb") as fh:
        data = fh.read()
    lines = data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)
    return lines <= PRECISION_READ_LINES


def precision_read(target, limit, root, rt_dir, marker_key):
    # (allowed, quota_used). Allowed when the Read names an existing file inside the project
    # (never .workflow), its span is small, and fewer than PRECISION_READS_PER_MARKER such
    # reads went through under this marker. The count lives beside the marker, keyed to its
    # set_at, so a new marker starts from zero without anyone deleting the count.
    if not target.strip():
        return False, False
    try:
        if not os.path.isabs(target):
            target = os.path.join(root, target)
        base = os.path.normcase(os.path.realpath(root)).rstrip("\\/")
        full = os.path.realpath(target)
        norm_full = os.path.normcase(full)
        if not norm_full.startswith(base + os.sep) or not os.path.isfile(full):
            return False, False
        if norm_full == os.path.join(base, ".workflow") or norm_full.startswith(os.path.join(base, ".workflow") + os.sep):
            return False, False
        if not precision_span_ok(full, limit):
            return False, False
        counter = os.path.join(rt_dir, "delegated.reads")
        count = 0
        try:
            with open(counter, encoding="utf-8") as fh:
                state = json.load(fh)
            if state.get("marker") == marker_key:
                count = int(state.get("count") or 0)
        except Exception:
            count = 0
        if count >= PRECISION_READS_PER_MARKER:
            return False, True
        with open(counter, "w", encoding="utf-8") as fh:
            json.dump({"marker": marker_key, "count": count + 1}, fh)
        return True, False
    except Exception:
        return False, False


# `cat <one file>` (Get-Content/type in PowerShell), or `head`/`tail` with at most one count
# (`-n N`, `-c N`, `-N`): the shell spelling of a Read, allowed only where a Read is allowed
# without a quota — what the host may always read. One path, bare or single-quoted, nothing
# else on the line. An interpreter (`python -c`, `node -e`) is never a read: it can do anything.
_READ_ONE = re.compile(
    r"\s*(?:cat|type|Get-Content|gc|(?:head|tail)(?:\s+-[nc]\s*[0-9]{1,9}|\s+-[0-9]{1,9})?)"
    r"\s+(?:'([^'\r\n]*)'|([^\s'\"$`;|&<>(){}*?\[\]]+))\s*"
)


def shell_read_one(command):
    m = _READ_ONE.fullmatch(command)
    return (m.group(1) if m.group(1) is not None else m.group(2)) if m else None


# `cd <dir> && <rest>`: a shell tool may reset the working directory between calls, so a
# model names the project before the command. The directory is checked against the root;
# the rest goes through plain_words like any other command.
_CD_THEN = re.compile(r"\s*cd\s+(?:'([^'\r\n]*)'|([^\s'\"$`;|&<>(){}*?\[\]]+))\s*&&\s*(.+)", re.DOTALL)


# A bare word: nothing either shell treats as special. Letters of any script (a project root
# may be `proyék`), digits and _ . / : = + % - ~ ^. No quote, no $ ` ; | & < > ( ) { } (bash),
# no @ , # (PowerShell splatting, arrays, comments), no * ? [ ] (globs). `~` passes inside a
# word (HEAD~1) but not at its start, where bash expands it to the home directory.
_BARE_WORD = re.compile(r"(?:[^\W]|[./:=+%^-])(?:[^\W]|[./:=+%^~-])*")


def plain_words(command):
    # The words of a command written so bash and PowerShell read it the same way, or None.
    # A word is bare (see _BARE_WORD) or '...': single quotes are literal in both shells, so
    # whatever sits inside — $(...), ; | & < >, brackets — is text, not code. Words are
    # separated by spaces or tabs; a quote glued to anything (a'b', 'a'b) refuses, as does a
    # quote inside a quote, a newline outside a quoted word (it ends a command in both
    # shells), and a dash word carrying `:` (a PowerShell switch with an argument). A newline
    # inside '...' is text, like everything else there: a multi-line delegated task. Double
    # quotes refuse outright: inside them both shells expand `$`. It refuses some quoting a
    # shell accepts, never the other way round.
    words = []
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c in " \t":
            i += 1
            continue
        if c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                return None
            words.append(command[i + 1 : j])
            i = j + 1
        else:
            m = _BARE_WORD.match(command, i)
            if not m:
                return None
            word = m.group(0)
            if word.startswith("-") and ":" in word:
                return None
            words.append(word)
            i = m.end()
        if i < n and command[i] not in " \t":
            return None
    return words or None


def runner_call(words, root, home, is_bash):
    # The runner is the command itself — the first word, or the word after a bash the host
    # accepts (`is_bash`) — anchored to this project's .workflow. `bash -c ...`, `bash -x ...`,
    # an interpreter in front, or the runner as a later word (`python x .workflow/run.sh`) is
    # not a runner call.
    i = 1 if words and is_bash(words[0]) else 0
    return i < len(words) and runner_target(local_path(words[i], home), root)


# Standalone counterpart of runtime.scripts.SESSION_REQUIRED; tested for parity.
DELEGATION_CONTROLS = frozenset(("delegate-select", "delegate-result", "delegate-ack", "delegate-cancel", "delegate-abort"))
SESSION_COMMANDS = DELEGATION_CONTROLS | frozenset(("explore", "plan", "analyze", "verify", "verify-browser", "sweep",
                              "plan-record", "execute-begin", "execute-end", "test", "verify-prepare"))
_RECOVERY_RUNNER_ACTIONS = DELEGATION_CONTROLS | frozenset((
    "plan-record", "execute-begin", "explore", "plan", "analyze",
    "sweep", "doctor", "inspect", "session-init", "verify-prepare", "verify", "verify-browser",
))


def _leading_tokens(line, max_tokens=3, allow_double_quotes=False):
    """Extract up to `max_tokens` leading words for refusal-only classification.

    Never used for allow decisions: `plain_words` remains the sole acceptance parser.
    Double-quoted tokens are enabled only inside armed preflight (`malformed_runner_attempt`)
    so unarmed `runner_session_refusal` preserves baseline recognition.
    """
    words, pos, n = [], 0, len(line)
    quote_chars = ("'", '"') if allow_double_quotes else ("'",)
    for _ in range(max_tokens):
        while pos < n and line[pos] in " \t":
            pos += 1
        if pos >= n:
            break
        c = line[pos]
        if c in quote_chars:
            end = line.find(c, pos + 1)
            if end < 0:
                break
            words.append(line[pos + 1:end])
            pos = end + 1
        else:
            token = _BARE_WORD.match(line, pos)
            if not token:
                break
            words.append(token.group(0))
            pos = token.end()
        if pos < n and line[pos] not in " \t\r\n;|&<>":
            break
    return words


def malformed_runner_attempt(command, root, home, is_bash):
    """True when a command that failed strict `plain_words` still targets a local runner script.

    Refusal-only helper: never relaxes acceptance. Covers run.sh, check.sh, and inspect.sh
    anchored to this project's `.workflow` directory.
    """
    line = (command or "").strip()
    cd = _CD_THEN.fullmatch(line)
    if cd and inside_root(cd.group(1) if cd.group(1) is not None else cd.group(2), root, home):
        line = cd.group(3).strip()
    words = _leading_tokens(line, max_tokens=3, allow_double_quotes=True)
    return bool(words) and runner_call(words, root, home, is_bash)


def runner_invocation(command, root, home, is_bash):
    """Parse one recognized run.sh call. Task contents remain opaque data."""
    line = (command or "").strip()
    cd = _CD_THEN.fullmatch(line)
    if cd and inside_root(cd.group(1) if cd.group(1) is not None else cd.group(2), root, home):
        line = cd.group(3)
    if line.startswith("& "):
        line = line[2:].lstrip()
    words = plain_words(line)
    if words is None:
        # Bash concatenates an empty quoted suffix to a bare runner path. Strip
        # only that suffix, then require the entire command to parse normally.
        prefix = _leading_tokens(line)
        if prefix and runner_call(prefix, root, home, is_bash):
            runner = prefix[1] if is_bash(prefix[0]) else prefix[0]
            launcher = r"(?:'[^'\r\n]*'|[^ \t']+)[ \t]+" if is_bash(prefix[0]) else ""
            match = re.match(launcher + re.escape(runner) + r"''(?=[ \t]|$)", line)
            if match:
                words = plain_words(line[:match.end() - 2] + line[match.end():])
    malformed = words is None
    if malformed:
        # Identify only the executable, runner and subcommand before refusing malformed
        # arguments. Otherwise a trailing operator would turn a recognized runner into
        # an unchecked shell call when no delegated marker is armed.
        words = _leading_tokens(line, max_tokens=3)
    if not words or not runner_call(words, root, home, is_bash):
        return None
    index = 1 if is_bash(words[0]) else 0
    if not same_path(local_path(words[index], home), os.path.join(root, ".workflow", "run.sh"), root):
        return None
    args = words[index + 1:]
    result = {"command": args[0] if args else None, "session": None, "invalid": False, "malformed": False}
    if malformed:
        result["invalid"] = True
        result["malformed"] = True
        return result
    args = args[1:]
    if args and args[0].startswith("--"):
        options = {}
        allowed = {"--session", "--task", "--task-file", "--main-host", "--request"}
        if len(args) % 2:
            result["invalid"] = True
        else:
            for key, value in zip(args[::2], args[1::2]):
                if key not in allowed or key in options or value in allowed:
                    result["invalid"] = True
                options[key] = value
            result["invalid"] |= ("--task" in options and "--task-file" in options)
            result["invalid"] |= ("--main-host" in options and options["--main-host"] not in
                                  {"claude", "codex", "agy", "opencode"})
        result.update(session=options.get("--session"), request=options.get("--request"), task=options.get("--task"))
    else:
        result["invalid"] = len(args) > 2
        result["session"] = args[1] if len(args) > 1 else None
        result["task"] = args[0] if args else None
    return result


def clear_verify_turn(rt_dir):
    if not rt_dir:
        return
    try:
        os.remove(os.path.join(rt_dir, "verify-turn.json"))
    except OSError:
        pass


def verify_turn_refusal(command, rt_dir, ctx):
    """Block double verify-prepare / verify replay in the same user turn."""
    if not rt_dir or not ctx:
        return None
    line = (command or "").strip()
    if line.startswith("& "):
        line = line[2:].lstrip()
    parsed = runner_invocation(line, ctx["root"], ctx["home"], ctx["is_bash"])
    if not parsed or parsed.get("invalid") or parsed.get("malformed"):
        return None
    action = parsed.get("command")
    if action not in {"verify-prepare", "verify", "verify-browser"}:
        return None
    path = os.path.join(rt_dir, "verify-turn.json")
    state = read_json(path) or {}
    if state.get("dispatched"):
        return "verify_replay", (
            "Verification already ran in this turn (%s cannot be replayed after verify). "
            "Start a new turn or open a new execution before re-verifying." % action
        )
    return None


def runner_session_refusal(command, ctx):
    expected = ctx.get("expected_session")
    if not expected:
        return None
    parsed = runner_invocation(command, ctx["root"], ctx["home"], ctx["is_bash"])
    if parsed and (parsed["command"] in SESSION_COMMANDS or parsed["command"] is None):
        if parsed.get("malformed"):
            return "runner_malformed"
        if parsed["invalid"] or parsed["session"] != expected:
            return "session_binding"
    return None


def evidence_runner_call(command, ctx):
    """Only a plain, root-bound evidence call: its task is data, never a test command.

    Share the preflight tokenizer instead of removing quoted strings: quoted executables
    and nested shells can still execute a commit. Anything unrecognized keeps the regex
    check. In particular `run.sh test --task ...` executes its task and is not exempt.
    """
    if not ctx:
        return False
    try:
        root, home, is_bash = ctx["root"], ctx["home"], ctx["is_bash"]
        line = (command or "").strip()
        if line.startswith("& "):
            line = line[2:].lstrip()
        words = plain_words(line)
        if not words or not runner_call(words, root, home, is_bash):
            return False
        index = 1 if is_bash(words[0]) else 0
        raw_path = words[index]
        path = local_path(raw_path, home)
        absolute = os.path.isabs(path)
        if os.name == "nt":
            drive, tail = os.path.splitdrive(path)
            absolute = bool(drive and tail.startswith(("/", "\\")))
        # Relative/current-drive paths depend on the tool's workdir, which may differ
        # from the session root. A quoted tilde is literal; MSYS spelling needs bash.
        if (not absolute or raw_path.startswith("~") or (index == 0 and raw_path != path)
                or not same_path(path, os.path.join(root, ".workflow", "run.sh"), root)
                or index + 1 >= len(words)
                or words[index + 1] not in {"explore", "plan", "analyze", "verify"}):
            return False
        args = words[index + 2:]
        if len(args) % 2:
            return False
        options = {}
        for key, value in zip(args[::2], args[1::2]):
            if key not in {"--session", "--task", "--task-file", "--main-host", "--request"} or key in options or not value.strip():
                return False
            options[key] = value
        return ("--session" in options and (("--task" in options) != ("--task-file" in options))
                and ("--main-host" not in options or options["--main-host"] in {"claude", "codex", "agy", "opencode"}))
    except Exception:
        return False  # uncertainty never exempts a command from the commit check


DIFF_SUMMARY = {"--name-only", "--name-status"}
DIFF_ALLOWED = {"--cached", "--staged", "--relative", "--no-renames", "--no-color", "--"}


def diff_words(tokens, root=None, home=None):
    # `git diff` that names files only: --name-only, --name-status or --stat, every other
    # option from a short list that can neither print a patch nor write a file; refs and
    # paths are free. `git -C <dir> diff` counts when <dir> lies inside the project root.
    # plain_words has already rejected shell metacharacters.
    if len(tokens) >= 3 and tokens[:2] == ["git", "-C"] and root and inside_root(tokens[2], root, home):
        tokens = ["git"] + tokens[3:]
    if len(tokens) < 3 or tokens[0] != "git" or tokens[1] != "diff":
        return False
    summary = False
    for tok in tokens[2:]:
        if tok in DIFF_SUMMARY or re.fullmatch(r"--stat(=\d+(,\d+)*)?", tok):
            summary = True
        elif tok in DIFF_ALLOWED:
            continue
        elif tok.startswith("-"):
            return False
    return summary


def preflight_refusal(kind, target, command, marker, ctx):
    """None when a call may pass while `marker` is armed, else the rule that refuses it.

    `kind` is write | shell | read | other, as the host adapter classified the tool;
    `target` is the path a write or read names, `command` the shell command line. `ctx`:
      root, home, rt_dir   the session's project root, home directory, runtime directory;
      is_bash(word)        a bash the host's runner call may start with;
      host_read(path)      what the host may always read (skills, contract, task output);
      limit                a read's line limit, None when the host gives none.
    Rules: "runner_write", "escape_write", "preflight", "preflight_quota" (the precision
    reads are used). The host adapters refuse runner and escape writes before this, marker or
    not; they are repeated here so an adapter that reaches this first still refuses them.
    """
    root, home, rt_dir = ctx["root"], ctx["home"], ctx["rt_dir"]
    cmd = str((marker or {}).get("command") or "?")
    if kind == "write":
        if runner_file(target or "", root):
            return "runner_write"
        if escape_file(target or "", root):
            return "escape_write"
        if cmd in {"verify", "verify-browser"} and target and inside_root(target, root, home):
            rel = os.path.relpath(norm(target), norm(root)).replace("\\", "/")
            if rel != ".workflow" and not rel.startswith(".workflow/"):
                return "verify_readonly"
        return None
    if kind == "shell":
        command = command or ""
        cd = _CD_THEN.fullmatch(command)
        if cd and inside_root(cd.group(1) if cd.group(1) is not None else cd.group(2), root, home):
            command = cd.group(3)
        words = plain_words(command)
        if words is not None:
            if runner_call(words, root, home, ctx["is_bash"]):
                refusal = runner_session_refusal(command, ctx)
                if refusal or not marker.get("generation"):
                    return refusal
                invocation = runner_invocation(command, root, home, ctx["is_bash"])
                if invocation:
                    action = invocation["command"]
                    if action == "delegate-select" and invocation.get("task") == cmd:
                        return None
                    if action in DELEGATION_CONTROLS - {"delegate-select"}:
                        return None  # runtime checks generation, ownership and disposition
                    if action == "verify-prepare" and cmd == "verify" and marker.get("phase") in {"armed", "selected"}:
                        return None
                    if action == cmd and (invocation.get("request") == marker["generation"] or
                                          (marker.get("phase") == "armed" and not invocation.get("request"))):
                        return None
                    return "preflight"
                index = 1 if ctx["is_bash"](words[0]) else 0
                if same_path(local_path(words[index], home), os.path.join(root, ".workflow", "inspect.sh"), root):
                    args = words[index + 1:]
                    expected = ["--session", ctx["expected_session"]]
                    if args == expected or (marker.get("job_id") and args == expected + ["--job-id", marker["job_id"]]):
                        return None
                return "preflight"
            if cmd == "verify" and marker.get("phase") in {None, "armed", "selected"} and diff_words(words, root, home):
                return None
        elif malformed_runner_attempt(command, root, home, ctx["is_bash"]):
            return "runner_malformed"
        one = shell_read_one(command)
        if one is not None and (
            ctx["host_read"](one) or delegated_output_read(one, home, rt_dir, root, marker)
        ):
            return None
        return "preflight"
    if kind == "read":
        target = target or ""
        if ctx["host_read"](target) or delegated_output_read(target, home, rt_dir, root, marker):
            return None
        marker_key = (marker or {}).get("set_at")
        if marker_key and not marker.get("generation"):
            allowed, quota_used = precision_read(target, ctx.get("limit"), root, rt_dir, str(marker_key))
            if allowed:
                return None
            if quota_used:
                return "preflight_quota"
        return "preflight"
    return "preflight"


GATE_BLOCKS_FILE = "gate-blocks.jsonl"
GATE_BLOCKS_MAX_BYTES = 256 * 1024


def log_refusal(rt_dir, hook, rule, tool, mode, blocked, plan_id):
    """One line per refusal in runtime/gate-blocks.jsonl; never the path or command."""
    if not rt_dir:
        return
    path = os.path.join(rt_dir, GATE_BLOCKS_FILE)
    row = {
        "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "hook": hook,
        "rule": rule,
        "tool": tool,
        "mode": mode,
        "exit": 2 if blocked else 0,
        "plan_id": plan_id,
    }
    try:
        os.makedirs(rt_dir, exist_ok=True)
        if os.path.isfile(path) and os.path.getsize(path) > GATE_BLOCKS_MAX_BYTES:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
            keep = lines[len(lines) // 2:]
            with open(path, "w", encoding="utf-8") as f:
                f.write("".join(l + "\n" for l in keep))
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass  # measuring the gate must never change what it decides


# --- the user's turn: approvals and intent ----------------------------------------------

# Both tags may carry attributes (`<system-reminder id="...">`, and the same on the close).
_REMINDER = re.compile(r"\A\s*<system-reminder\b[^>]*>.*?</system-reminder\b[^>]*>", re.DOTALL)

# Pasted text arrives inside the prompt. It is material the user brought, not their words:
# a pasted log that says "commit" or "analisa" asks for nothing.
PASTED = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", re.DOTALL)


def without_reminders(prompt):
    """The prompt with its leading <system-reminder> blocks removed, left-stripped."""
    text = prompt
    while True:
        stripped = _REMINDER.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    return text.lstrip()


def user_text(prompt):
    """What the user wrote: pasted material out, leading reminders out."""
    return without_reminders(PASTED.sub(" ", prompt or ""))


# `/.execute -y` typed as text, or as the expanded slash command Claude Code submits.
_EXECUTE_YES = re.compile(
    r"(?:^|\s)/\.execute\s+-y\b|<command-name>/?\.execute</command-name>\s*<command-args>\s*-y\b",
    re.IGNORECASE,
)
# "jangan jalankan /.execute -y", "/.execute -y belum dulu": naming the act is not approving
# it. Before the command, a negation counts within its own clause. After it, a negation or a
# "later" refuses by default, because the ways to say no are open-ended; only one that plainly
# limits the run (`jangan commit dulu`, `tanpa test`) leaves the approval standing. A wrong
# refusal costs retyping the command, a wrong approval runs the plan.
_NEGATION = (r"(?:jangan|tanpa|belum|tidak|bukan|nggak|ngga|enggak|gak|ga|batal(?:kan)?|stop|cancel|don['\u2019]?t"
             r"|do\s+not|not|no|never|without)")
_EXECUTE_NEGATED = re.compile(r"\b" + _NEGATION + r"\b[^.,;:!?\n]{0,40}/\.execute\s+-y\b", re.IGNORECASE)
# What follows `-y`, on its line: as typed, or as the arguments of the slash-command payload.
_EXECUTE_TAIL = re.compile(
    r"(?:/\.execute|<command-name>/?\.execute</command-name>\s*<command-args>)\s*-y\b([^\n<]*)", re.IGNORECASE)
_TAIL_LATER = re.compile(
    r"^\W*(?:(?:tapi|eh|but|ok|oke)\W+)*(?:nanti|later|tunggu|tahan|wait|hold)\b", re.IGNORECASE)
_TAIL_LIMIT = (
    r"(?!\s+(?:(?:perlu|usah|run|jalankan|need(?:\s+to)?)\s+)?(?:the\s+|any\s+)?(?:"
    r"(?:commit|push|deploy|merge|release)\w*|rilis|tests?|tes|testing|verify|verifikasi|lupa|forget"
    r"|(?:ubah|ganti|sentuh|hapus|edit|change|touch|delete)\s+(?!(?:dulu|yet|now|apa|any|semua|all|it|kode|code|files?)\b)\w"
    r")(?:\b|(?<=\w)))"
)
_TAIL_NEGATED = re.compile(r"\b" + _NEGATION + r"\b" + _TAIL_LIMIT, re.IGNORECASE)
_COMMIT = re.compile(r"(?:^|\s)/\.commit\b|\bcommit\w*\b", re.IGNORECASE)
_COMMIT_QUOTED = re.compile(r"""`[^`\n]*`|"[^"\n]*"|(?<!\w)'[^'\n]*'(?!\w)""")
# "jangan commit", "don't commit", "tanpa commit": naming the act is not asking for it.
_COMMIT_NEGATED = re.compile(
    r"\b(?:jangan|tanpa|belum|tidak|bukan|don'?t|do\s+not|no|never|without)\b[^.\n]{0,20}\bcommit",
    re.IGNORECASE,
)

# The skill asks "Jalankan? (yes/no)" after proposing the message, so the commit itself
# happens a turn after the request. A bare yes keeps the approval that turn already holds;
# it never creates one.
AFFIRM = re.compile(
    r"^\s*(?:yes|ya|y|iya|ok|oke|okay|gas|lanjut|boleh|setuju|jalankan|commit)\b[\s.!]*$",
    re.IGNORECASE,
)

# The same two approvals, held to the start of the prompt: what a turn from an unknown
# `source` must look like to approve anything. The slash-command payload counts wherever it
# sits, since the host, not the text, puts the tag there.
_EXECUTE_AT_START = re.compile(r"/\.execute\s+-y\b", re.IGNORECASE)
_COMMIT_AT_START = re.compile(
    r"(?:(?:ya|yes|ok|oke|okay)[,!]?\s+)?"
    r"(?:(?:gas|tolong|silakan|silahkan|please|ayo|lanjutkan)\s+)?"
    r"(?:/\.commit\b|commit(?:kan)?\b)", re.IGNORECASE,
)
_EXECUTE_TAG = re.compile(r"<command-name>/?\.execute</command-name>\s*<command-args>\s*-y\b", re.IGNORECASE)
_COMMIT_TAG = re.compile(r"<command-name>/?\.commit</command-name>", re.IGNORECASE)

# A delegated command the user named: typed with its prefix, or the slash-command payload.
# Only these arm the gate. A sentence that merely matches the NL map gets a hint.
_DELEGATED = "explore|plan|analyze|verify-browser|verify"
_COMMAND_TAG = re.compile(r"<command-name>/?\.(%s)</command-name>" % _DELEGATED, re.IGNORECASE)


def execute_approved(prompt, anchored=False):
    text = user_text(prompt)
    if anchored:
        named = _EXECUTE_AT_START.match(prompt or "") or _EXECUTE_TAG.search(text)
    else:
        named = _EXECUTE_YES.search(text)
    return bool(named) and not execute_refused(text)


def execute_refused(prompt):
    """The user named `/.execute -y` to say no to it, or not yet."""
    text = user_text(prompt)
    if _EXECUTE_NEGATED.search(text):
        return True
    return any(
        _TAIL_LATER.search(clause) or _TAIL_NEGATED.search(clause)
        for tail in _EXECUTE_TAIL.findall(text) for clause in re.split(r"[.,;:!?]", tail)
    )


def commit_requested(prompt, anchored=False):
    # Skill bodies and examples are data, including any negation inside them. This
    # filtering is commit-specific: execute's anchored approval contract is unchanged.
    text = user_text(prompt)
    text = re.sub(r"<skill\b[^>]*>.*?(?:</skill>|\Z)", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"(?ms)^[ \t]*(?:```|~~~).*?(?:^[ \t]*(?:```|~~~)[^\n]*(?:\n|$)|\Z)", " ", text)
    text = re.sub(r"(?m)^[ \t]*>[^\n]*", " ", text)
    # An apostrophe inside a word is not a quote delimiter. Literal contents cannot
    # authorize/negate a request, but a negation outside may target a quoted command:
    # don't `git commit` must still revoke permission, unlike commit "don't commit.txt".
    negation_text = _COMMIT_QUOTED.sub(lambda m: " commit " if _COMMIT.search(m.group(0)) else " ", text)
    text = _COMMIT_QUOTED.sub(" <quoted> ", text).lstrip()
    asked = (_COMMIT_AT_START.match(text) or _COMMIT_TAG.search(text)) if anchored else _COMMIT.search(text)
    return bool(asked) and not _COMMIT_NEGATED.search(negation_text)


def explicit_command(text, prefix_regex):
    """The delegated command the user named explicitly, or None."""
    m = re.search(prefix_regex, text) if prefix_regex else None
    if m:
        return m.group(1)
    m = _COMMAND_TAG.search(text)
    return m.group(1).lower() if m else None


def nl_command(text, mp):
    """The delegated command a sentence resembles under the NL map, or None."""
    for cmd in mp.get("delegated", []):
        for pat in mp.get("patterns", {}).get(cmd, []):
            if re.search(pat, text, re.IGNORECASE):
                return cmd
    return None


def load_intent_map(hook_dir):
    return read_json(os.path.join(hook_dir or "", "intent-map.json"))


# --- host profile: the runner call and the read range, one source per host ---------------
#
# host-profile.json beside the hooks is written at install from exoma/config/hosts.py, so
# the contract, the [INTENT HINT] and a refusal name the same runner call. Without it (an
# install from before the file), the old discovery below still answers.


def load_host_profile(hook_dir):
    return read_json(os.path.join(hook_dir or "", "host-profile.json")) or {}


def find_bash():
    """The bash the runner must start under, restated from exoma.utils.osutil.find_bash (a
    hook runs without the package): `bash` on PATH, or on Windows Git Bash beside `git` —
    there a bare `bash` can be WSL's, which cannot read the Windows paths the runner takes."""
    import shutil
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    if not git:
        return None
    parent = os.path.dirname(os.path.abspath(git))
    while True:
        for candidate in (os.path.join(parent, "bin", "bash.exe"),
                          os.path.join(parent, "usr", "bin", "bash.exe")):
            if os.path.isfile(candidate):
                return candidate
        up = os.path.dirname(parent)
        if up == parent:
            return None
        parent = up


def runner_prefix(profile=None):
    """What the runner call starts with: the profile's, else this machine's bash as
    exoma.config.hosts.runner_prefix spells it for a PowerShell host."""
    value = (profile or {}).get("runner_prefix")
    if isinstance(value, str) and value.strip():
        return value
    found = find_bash()
    if not found:
        return "bash"
    path = found.replace("\\", "/")
    return "& '%s'" % path if os.name == "nt" else "'%s'" % path


def runner_command(root, profile=None):
    """The runner call up to its command, for a hint or a refusal."""
    return "%s '%s/.workflow/run.sh'" % (runner_prefix(profile), root.replace("\\", "/"))


def is_bash(word, profile=None):
    """A bash the runner call may start with: the one the profile names or this machine's,
    or `bash` off Windows (on Windows a bare `bash` can be WSL's)."""
    if os.name != "nt" and word == "bash":
        return True
    word = word.replace("\\", "/")
    named = runner_prefix(profile)
    m = re.fullmatch(r"(?:&\s*)?'([^']+)'", named.strip())
    if m and norm(word) == norm(m.group(1)):
        return True
    found = find_bash()
    return bool(found) and norm(word) == norm(found.replace("\\", "/"))


def claude_is_bash(word, profile=None):
    """The bash a Claude Code runner call may start with, for every Claude gate alike.

    Claude Code's Bash tool is Git Bash on Windows, so its runner form is a bare `bash`
    (`bash.exe` when spelled out); the path the profile or this machine names is accepted
    too. Both gates must use this one predicate: when the execution gate accepted only
    the full path and the preflight gate only the bare word, no runner call passed both."""
    return word in ("bash", "bash.exe") or is_bash(word, profile)


_ASCII_INT = re.compile(r"[0-9]{1,9}")


def _int_arg(value):
    # A whole number of lines, or None. ASCII digits only (`"²".isdigit()` is true and
    # `int("²")` raises, which a hook answers by failing open), at most 9 of them; a float
    # counts when it is whole (`50.0`).
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str) and _ASCII_INT.fullmatch(value.strip()):
        return int(value.strip())
    return None


_DEFAULT_RANGE_KEYS = {"limit": ["limit"], "start": ["offset"], "end": []}


def read_limit(args, profile=None):
    """A read's line span from the host's own argument names, or None when unknown.

    A limit key gives a span; a start and an end line give end - start + 1. When both are
    given, the larger span counts (`limit=5` beside `EndLine=5000` is not a 5-line read). A
    start alone (read to the end of the file), an end before the start, or nothing at all
    leaves it unknown, and the gate then measures the whole file."""
    keys = (profile or {}).get("read_range_keys") or _DEFAULT_RANGE_KEYS
    args = args if isinstance(args, dict) else {}

    def first(names):
        for name in names or ():
            value = _int_arg(args.get(name))
            if value is not None:
                return value
        return None

    spans = []
    limit = first(keys.get("limit"))
    if limit is not None:
        spans.append(limit)
    start, end = first(keys.get("start")), first(keys.get("end"))
    if end is not None:
        if start is None or end < start:
            return None
        spans.append(end - start + 1)
    return max(spans) if spans else None


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def approval_plan_binding(rt_dir):
    """Same execution snapshot as core.runtime.execution.approval_binding, stdlib-only."""
    try:
        with open(os.path.join(rt_dir, "plan.json"), encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(plan, dict) or plan.get("decision") != "proceed":
        return None
    if not all(isinstance(plan.get(key), str) and plan[key] for key in ("plan_id", "recorded_at", "task")):
        return None
    files = plan.get("files")
    if not isinstance(files, list) or not files or not all(isinstance(p, str) and p for p in files):
        return None
    return {
        "plan_id": plan["plan_id"], "recorded_at": plan["recorded_at"],
        "revision": plan.get("revision") or plan["recorded_at"],
        "task": plan["task"], "files": files,
        "runtime": os.path.normcase(os.path.realpath(rt_dir)),
    }


def record_approvals(text, rt_dir, anchored, provenance):
    with execution_transaction(rt_dir):
        return _record_approvals_locked(text, rt_dir, anchored, provenance)


def _record_approvals_locked(text, rt_dir, anchored, provenance):
    """Write or clear execute.token and commit.marker for the user's own turn.

    The files the runtime and the execution gate check (core/runtime/execution.py). Written
    before the NL map is read: approval does not depend on intent classification, and a
    missing map must not drop a `-y`.
    """
    approvals = (
        ("execute.token", execute_approved(text, anchored=anchored)),
        ("commit.marker", commit_requested(text, anchored=anchored)),
    )
    for name, given in approvals:
        path = os.path.join(rt_dir, name)
        if name == "commit.marker" and not given and os.path.isfile(path) and AFFIRM.match(text):
            continue  # the yes to a commit this session just proposed
        if given:
            os.makedirs(rt_dir, exist_ok=True)
            payload = {"set_at": _now(), **provenance}
            if name == "execute.token":
                binding = approval_plan_binding(rt_dir)
                # Record the user's intent even before a plan exists, for host parity.
                # An unbound token is never accepted by execute-begin; plan-record also
                # revokes it, so approval cannot silently attach to a future plan.
                payload["plan_binding"] = binding
                fd, temporary = tempfile.mkstemp(prefix=".execute-approval-", dir=rt_dir)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(payload, handle)
                        handle.flush()
                        os.fsync(handle.fileno())
                    if approval_plan_binding(rt_dir) != binding:
                        # Only the private staging file belongs to this writer. A token
                        # at the public path may have been issued for a newer revision.
                        continue
                    os.replace(temporary, path)
                finally:
                    if os.path.isfile(temporary):
                        os.remove(temporary)
                continue
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload))
        elif name == "execute.token" and os.path.isfile(path) and execute_refused(text):
            # "jangan jalankan /.execute -y" after an approval takes that approval back.
            try:
                os.remove(path)
            except OSError:
                pass
        elif name == "commit.marker" and os.path.isfile(path):
            # A commit is approved for the turn the user asked for it, not for the rest of
            # the session. The execute token is consumed by execute-begin instead, and
            # expires on its own.
            try:
                os.remove(path)
            except Exception:
                pass


def collection_state(rt_dir):
    path = os.path.join(rt_dir, "delegation.json")
    try:
        with open(path, encoding="utf-8") as stream:
            value = json.load(stream)
        if isinstance(value, dict) and value.get("generation") and value.get("phase") in {
                "selected", "running", "returned", "collected", "aborted"}:
            return value
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        pass
    return {"phase": "unreadable", "generation": "unavailable"}


def delegation_marker(rt_dir):
    state = collection_state(rt_dir)
    if state and state["phase"] not in {"collected", "aborted"}:
        return state
    return read_json(os.path.join(rt_dir, "delegated.marker")) or {}


def bound_delegation_host(rt_dir):
    return os.path.isfile(os.path.join(rt_dir, _DELEGATION_HOST))


def _replace_marker(staged, marker):
    # The installed hook runs standalone. Match workspace_paths.replace_with_retry
    # for readers that briefly hold the old marker open on Windows.
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8):
        try:
            os.replace(staged, marker)
            return
        except PermissionError:
            time.sleep(delay)
    os.replace(staged, marker)


VERIFY_READONLY_MESSAGE = (
    "Verification is read-only: project files cannot be changed from the moment verify is requested until its "
    "result is acknowledged (delegate-ack). Writes under .workflow/, such as verify/tests.json, pass.")


def collection_guidance(marker, runner, session):
    if marker.get("phase") == "unreadable":
        return "Delegation state is unreadable. Report the condition before gathering."
    if marker.get("phase") == "armed":
        return "Select the evidence request: %s delegate-select --session '%s' --task '%s'" % (
            runner, session, marker["command"])
    if marker.get("phase") == "selected":
        return "Dispatch the selected request: %s %s --session '%s' --request '%s' --task '<task>'" % (
            runner, marker["command"], session, marker["generation"])
    if marker.get("phase") == "returned":
        # The runner has finished: waiting is no longer the step. The receipt stays out of
        # this text so an acknowledgement still needs the pointer the runner printed.
        return ("The runner has returned its result. Open its output_path (result.json) with your file-read "
                "tool (or `cat`/`head`/`tail` on that one file), then acknowledge the receipt from the runner's "
                "pointer: %s delegate-ack --session '%s' --task '<receipt>'. Pointer lost: "
                "%s delegate-result --session '%s' --task '%s' prints it again.") % (
                    runner, session, runner, session, marker["generation"])
    return ("Wait for the original runner. To retrieve its output: %s delegate-result --session '%s' --task '%s'. "
            "Return the result to the main turn, then acknowledge its receipt with delegate-ack.") % (
                runner, session, marker["generation"])


def set_delegated_marker(resolved, rt_dir, provenance):
    """New prompts may replace tentative intent, but never an active selection."""
    marker = os.path.join(rt_dir, "delegated.marker")
    with execution_transaction(rt_dir):
        if not bound_delegation_host(rt_dir):
            # Presence records delivery by a bound main host. It does not arm a
            # command; a later dispatch is the first observable routing decision.
            with open(os.path.join(rt_dir, _DELEGATION_HOST), "ab"):
                pass
        # The verify-turn flag guards one user turn, not a delegation. A new user prompt
        # ends that turn even while a selection is still active; clearing it only after
        # the early return below left a draft's flag in place for every later prompt, so
        # the re-dispatch the verify-browser interview asks for was refused as a replay.
        clear_verify_turn(rt_dir)
        state = collection_state(rt_dir)
        if state and state["phase"] not in {"aborted", "collected"}:
            return
        if resolved:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=rt_dir, delete=False) as f:
                staged = f.name
                json.dump({**provenance, "command": resolved, "set_at": _now(),
                           "generation": secrets.token_hex(16), "phase": "armed"}, f)
            try:
                _replace_marker(staged, marker)
            finally:
                if os.path.exists(staged):
                    os.unlink(staged)
        elif os.path.isfile(marker):
            os.remove(marker)


def format_command(name, profile=None):
    profile = profile or {}
    prefix = profile.get("command_prefix")
    if not isinstance(prefix, str) or not prefix:
        prefix = "$exoma-" if profile.get("host") == "codex" else "/."
    return prefix + str(name)


def format_guidance(message, profile=None):
    return re.sub(r"(?<![\w/~])/\.(analyze|caveman|commit|doctor|execute|explore|fanout|help|init|local|memory|plan|promote|provider|sweep|upgrade|verify-browser|verify)\b",
                  lambda m: format_command(m.group(1), profile), message)


def intent_hint(hinted, root, main_id, runner=None, profile=None):
    """`runner`: the host's runner call up to its command (runner_command); Claude Code's
    bare `bash` when not given."""
    runner = runner or "bash '%s/.workflow/run.sh'" % root.replace("\\", "/")
    return (
        "[INTENT HINT] This prompt resembles %s under the workflow NL map. If it "
        "is that request, select it first: %s delegate-select%s --session '%s' --task '%s'. "
        "Dispatch with the returned --request generation. A hint alone arms nothing."
    ) % (format_command(hinted, profile), runner,
         " --main-host codex" if (profile or {}).get("host") == "codex" else "", main_id, hinted)


def session_binding(main_id, root, source, reused, profile=None):
    return (
        "[SESSION BINDING - authoritative]\n"
        "MAIN_SESSION_ID=%s\n"
        "MAIN_SESSION_PROJECT_ROOT=%s\n"
        "source=%s\n"
        "second_agent_thread=%s\n"
        "Use this MAIN_SESSION_ID for all %s "
        "invocations. Overrides .workflow/state.json session.id."
    ) % (main_id, root, source, "REUSE (continue)" if reused else "NEW",
         " ".join(format_command(name, profile) for name in ("explore", "plan", "analyze", "verify", "sweep")))


# --- end of turn: the [EXECUTION RESULT] claim --------------------------------------

# The values skills/execute.md allows while verification is not_run. Anything else in the
# status field ("done") claims what only /.verify can establish.
UNVERIFIED_STATUSES = {"implemented", "partial", "blocked"}
# The reply's own block: the header opens a line (heading or emphasis marks allowed). One
# quoted (`> [EXECUTION RESULT]`), mentioned mid-sentence, or inside a code fence is someone
# else's result being relayed, not this reply's claim.
_RESULT_HEADER = re.compile(r"^[ \t#*_-]*\[EXECUTION RESULT\]", re.MULTILINE)
# A fence runs to its closing fence, or to the end of the reply when it is never closed.
_FENCE = re.compile(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1[^\n]*$|\Z)", re.DOTALL | re.MULTILINE)
# A block ends at the next [SECTION] header. A field line may carry list or emphasis marks
# around the key (`- **status:** implemented`); a quoted line is not a field.
_NEXT_HEADER = re.compile(r"^\s*\[[A-Z][A-Z _-]+\]", re.MULTILINE)
_FIELD = re.compile(r"^[ \t*_`|-]*(status|verification)[*_`\s]*:[*_`\s]*([A-Za-z_-]+)", re.IGNORECASE | re.MULTILINE)


def result_fields(text):
    """{field: value} from the last [EXECUTION RESULT] block in `text`, lower-cased."""
    text = _FENCE.sub("", text or "")
    headers = list(_RESULT_HEADER.finditer(text))
    if not headers:
        return {}
    body = text[headers[-1].end():]
    nxt = _NEXT_HEADER.search(body)
    body = body[: nxt.start()] if nxt else body
    return {m.group(1).lower(): m.group(2).lower() for m in _FIELD.finditer(body)}


def claims_completion(text):
    """`field: value` where the reply's own [EXECUTION RESULT] claims more than not_run
    allows, or None."""
    fields = result_fields(text)
    status, verification = fields.get("status"), fields.get("verification")
    if status and status not in UNVERIFIED_STATUSES:
        return "status: " + status
    if verification and verification != "not_run":
        return "verification: " + verification
    return None
