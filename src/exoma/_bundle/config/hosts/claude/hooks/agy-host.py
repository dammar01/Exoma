"""agy-host.py - the Agy (Antigravity CLI) host wrapper, one entry point for every event.

    <python> agy-host.py <Event>     (stdin: Agy's hook JSON; stdout: Agy's hook JSON)

Registered by the installer in ~/.gemini/config/hooks.json under the hook name `exoma`, and
installed with workflow_policy.py and intent-map.json into ~/.gemini/antigravity-cli/exoma/
hooks, so an Agy session never reads ~/.claude. It
gives an Agy session what the Claude Code hooks give a Claude session, through Agy's own
contract as calibrated (CASE-030; docs/reference.md, "Hosts"):

  PreInvocation  invocationNum 0 is the start of a user turn: bind the conversation to a
                 MAIN_SESSION_ID, record the user's approvals (execute.token, commit.marker),
                 arm or clear the pre-flight marker, and inject [SESSION BINDING] (plus an
                 [INTENT HINT]) as an ephemeral message. SessionStart cannot do this: its
                 injectSteps never reach the model, and a resumed conversation skips it.
  PreToolUse     the pre-flight gate and the execution gate, answered with an explicit
                 decision. Agy treats `{}` as deny, so every path here says `allow` or `deny`.
  Stop           the status guard. Agy has no warning channel at Stop, so a completion
                 claim against verification: not_run asks the agent to continue once and
                 correct it.

Fail-open, deliberately against Agy's grain: Agy fails the tool call when a hook crashes or
exits non-zero, so a bug here would block every tool. Every error is logged to
~/.gemini/exoma-hook-errors.log and answered with `allow`.

A process with WORKFLOW_AGENT_ROLE=second_agent (set by the agy adapter) is the runtime's
delegated call, not the user's session: allowed through untouched. The prompt's
[WORKFLOW_AGENT] header is not trusted for that: the user can type or paste it.

Standalone stdlib, like every hook beside it; the decisions come from workflow_policy.py.
"""
import datetime
import json
import os
import random
import re
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

EVENTS = ("SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "PostToolUse", "Stop")
ERROR_LOG = "exoma-hook-errors.log"
REGISTRY = "exoma_session_registry.json"
_ERROR_LOG_MAX_BYTES = 256 * 1024

# Agy's tool names and argument keys (as calibrated: read_file {"Path": ...}, run_command; the
# write tools as listed in adapters/install/agy_install.py). They are matched by name shape
# as well as by list, so a renamed edit tool is still gated rather than waved through.
WRITE_TOOLS = ("write_to_file", "replace_file_content", "multi_replace_file_content", "sed_file",
               "notebook_edit", "edit_file", "create_file")
_WRITE_SHAPE = re.compile(r"(?:^|_)(?:write|replace|edit|create)(?:_|$)")
SHELL_TOOLS = ("run_command",)
GATHER_TOOLS = ("read_file", "view_file", "view_file_outline", "view_code_item", "list_dir",
                "grep_search", "find_by_name", "codebase_search", "read_url_content", "search_web")
PATH_KEYS = ("TargetFile", "AbsolutePath", "Path", "path", "file_path", "FilePath")
COMMAND_KEYS = ("CommandLine", "Command", "command")


def gemini_dir():
    return os.path.join(os.path.expanduser("~"), ".gemini")


def log_error(event):
    try:
        path = os.path.join(gemini_dir(), ERROR_LOG)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.isfile(path) and os.path.getsize(path) > _ERROR_LOG_MAX_BYTES:
            with open(path, "rb") as f:
                f.seek(-_ERROR_LOG_MAX_BYTES // 2, os.SEEK_END)
                tail = f.read()
            with open(path, "wb") as f:
                f.write(tail)
        stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with open(path, "a", encoding="utf-8") as f:
            f.write("--- %s %s\n%s\n" % (stamp, event, traceback.format_exc()))
    except Exception:
        pass


def allow(event):
    return {"decision": "allow"} if event == "PreToolUse" else {}


def first_arg(args, keys):
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


# --- session binding --------------------------------------------------------------------


def _read_registry():
    import workflow_policy as wp
    return wp.read_json(os.path.join(gemini_dir(), REGISTRY)) or {}


def _write_registry(registry):
    path = os.path.join(gemini_dir(), REGISTRY)
    items = sorted(registry.items(), key=lambda kv: (kv[1] or {}).get("bound_at", ""), reverse=True)[:50]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Replaced, not rewritten in place: a half-written registry reads as empty to every hook.
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(items), f, indent=2)
    os.replace(tmp, path)


def workflow_root(paths):
    """The first workspace path that is an Exoma workspace, resolved; None without one."""
    import workflow_policy as wp
    for path in paths or []:
        try:
            root = os.path.realpath(str(path))
        except Exception:
            continue
        if wp.is_workspace(root):
            return root
    return None


def bound(cid):
    """(main_id, root) already bound to this conversation, or None."""
    import workflow_policy as wp
    entry = _read_registry().get(cid) if cid else None
    if not entry or not entry.get("main_session_id") or not entry.get("cwd"):
        return None
    if not wp.is_workspace(str(entry["cwd"])):
        return None
    return str(entry["main_session_id"]), str(entry["cwd"])


def bind(cid, paths):
    """(main_id, root, reused) for this conversation, binding it on first sight.

    Agy keeps the conversationId across `--conversation` resumes and never says which kind
    of start it is, so the registry decides: a known id is a resume, an unknown one is new.
    """
    known = bound(cid)
    if known:
        return known[0], known[1], True
    root = workflow_root(paths)
    if not cid or not root:
        return None
    now = datetime.datetime.now()
    ts = now.strftime("%Y%m%d_%H%M%S") + "%03d" % (now.microsecond // 1000)
    rand = "".join(random.choice("0123456789abcdef") for _ in range(4))
    slug = os.path.basename(root.rstrip("/\\")) or "root"
    main_id = "main_%s_%s_%s" % (slug, ts, rand)
    registry = _read_registry()
    registry[cid] = {
        "main_session_id": main_id,
        "cwd": root,
        "bound_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "host": "agy",
    }
    _write_registry(registry)
    return main_id, root, False


# --- events -----------------------------------------------------------------------------


def pre_invocation(payload, cid, prompt):
    import workflow_policy as wp
    if int(payload.get("invocationNum") or 0) != 0:
        return {}  # the turn already started; its binding and hint were injected then
    binding = bind(cid, payload.get("workspacePaths"))
    if not binding:
        return {}
    main_id, root, reused = binding
    rt = wp.runtime_dir(root, main_id)
    text = wp.user_text(prompt)
    provenance = {"host": "agy", "conversation_id": cid}
    wp.record_approvals(text, rt, False, provenance)
    lines = [wp.session_binding(main_id, root, "resume" if reused else "startup", reused)]
    mp = wp.load_intent_map(HERE)
    if isinstance(mp, dict):
        resolved = wp.explicit_command(text, mp.get("prefix_regex"))
        hinted = None if resolved else wp.nl_command(text, mp)
        if hinted:
            lines.append(wp.intent_hint(hinted, root, main_id, wp.runner_command(root, host_profile())))
        notice = wp.missing_runner_notice(root, host_profile()) if resolved else None
        if notice:
            lines.append(notice)
        wp.set_delegated_marker(None if notice else resolved, rt, {**provenance, "prompt_excerpt": prompt[:160]})
    else:
        wp.set_delegated_marker(None, rt, provenance)
    return {"injectSteps": [{"ephemeralMessage": "\n\n".join(lines)}]}


def host_profile():
    """host-profile.json beside this hook (written at install from exoma/config/hosts.py)."""
    import workflow_policy as wp
    return wp.load_host_profile(HERE)


def runner_prefix():
    """The runner's bash as the contract spells it: the host profile's, one source for the
    contract, the hint and a refusal (workflow_policy.runner_prefix)."""
    import workflow_policy as wp
    return wp.runner_prefix(host_profile())


def _is_bash(word):
    """A bash this runner may start under: the profile's, this machine's, or `bash` off Windows."""
    import workflow_policy as wp
    return wp.is_bash(word, host_profile())


def shell_command(command):
    """The command line as the shared tokeniser reads it: PowerShell's call operator in front
    of a quoted executable (`& '<bash>' ...`) is how Agy on Windows starts the runner, and it
    is dropped before the words are judged; everything else is unchanged."""
    text = (command or "").strip()
    return text[2:].lstrip() if text.startswith("& ") else text


def host_read(target):
    """What an Agy session may always read: a skill definition or the contract, an .md under
    Agy's skills or Exoma's own Agy directory, where the host instructions point."""
    import workflow_policy as wp
    cli = os.path.join(gemini_dir(), "antigravity-cli")
    return wp.skill_read(target, os.path.expanduser("~"),
                         [os.path.join(cli, "skills"), os.path.join(cli, "exoma")])


# The file-reading tools are reads (a precision read may pass); listing and searching are
# not, like Grep and Glob under Claude Code.
READ_TOOLS = ("read_file", "view_file", "view_file_outline", "view_code_item")


def kind_of(tool):
    """The shared policy's kind for an Agy tool, or None for a tool the gate never sees."""
    if tool in SHELL_TOOLS:
        return "shell"
    if tool in WRITE_TOOLS or _WRITE_SHAPE.search(tool):
        return "write"
    if tool in READ_TOOLS:
        return "read"
    if tool in GATHER_TOOLS or tool.startswith("mcp_"):
        return "other"
    return None


def pre_tool_use(payload, cid):
    import workflow_policy as wp
    known = bound(cid)
    if not known:
        return allow("PreToolUse")
    main_id, root = known
    pol = wp.policies(root)
    mode = str(pol.get("enforcement") or "hybrid")
    if mode == "off":
        return allow("PreToolUse")
    rt = wp.runtime_dir(root, main_id)
    call = payload.get("toolCall") or {}
    tool = str(call.get("name") or "")
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    kind = kind_of(tool)
    is_shell = kind == "shell"
    is_write = kind == "write"
    target = first_arg(args, PATH_KEYS)
    command = first_arg(args, COMMAND_KEYS)
    marker_path = os.path.join(rt, "delegated.marker")
    profile = host_profile()
    runner = wp.runner_command(root, profile)

    refusal = None
    # The runner scripts are never written by hand, marker or not (workflow_policy,
    # "pre-flight gate"): the runner is the one command the gate lets through.
    if is_write and wp.runner_file(target, root):
        refusal = ("runner_write", (
            "%s targets a runner script: %s. The runner is never rewritten by hand; "
            "/.upgrade regenerates it." % (tool, target)))
    # The escape files are the user's switch: an agent writing one turns its own gate off.
    if refusal is None and is_write and wp.escape_file(target, root):
        refusal = ("escape_write", wp.escape_write_message(tool, target))
    marker = wp.delegation_marker(rt)
    env_local = os.environ.get("WORKFLOW_LOCAL_MODE") == "1"
    flag_local = os.path.isfile(os.path.join(root, ".workflow", "local_mode.flag"))
    if marker and (env_local or flag_local):
        wp.log_gate_skip(rt, "agy-host", "env_local_mode" if env_local else "local_mode_flag",
                         root=root, key=str(marker.get("set_at") or ""))
    if refusal is None and kind and marker and not env_local and not flag_local:
        cmd = marker.get("command") or "?"
        ctx = {
            "root": root,
            "home": os.path.expanduser("~"),
            "rt_dir": rt,
            "is_bash": _is_bash,
            "host_read": host_read,
            # Agy's line range under its own argument names (host-profile.json); unknown
            # names leave it None and the whole file is measured, as before.
            "limit": wp.read_limit(args, profile),
            "expected_session": main_id,
        }
        rule = wp.preflight_refusal(kind, target, shell_command(command), marker, ctx)
        if rule == "runner_malformed":
            refusal = (rule, (
                ".workflow/run.sh was called in a disallowed shell form "
                "(pipe, redirect, chaining, double quotes, or shell expansion outside single quotes).\n"
                "Run it plainly as ONE standalone command without |, >, ;, &&, python, head, or double quotes:\n"
                "  %s %s --session '%s' --task '<task>'  (sandbox bypassed: on Windows the sandbox stops Git Bash)\n"
                "For verify-prepare, omit --task and inspect its compact single-line JSON directly."
            ) % (runner, cmd, main_id))
        elif rule == "session_binding":
            refusal = (rule, (
                "Use exactly --session '%s' from [SESSION BINDING]; "
                "missing, default, duplicate, or different session arguments are refused.\n"
                "Run: %s %s --session '%s' --task '<task>'  (sandbox bypassed: on Windows the sandbox stops Git Bash)"
            ) % (main_id, runner, cmd, main_id))
        elif rule == "verify_readonly":
            refusal = (rule, wp.VERIFY_READONLY_MESSAGE)
        elif rule and marker.get("generation"):
            refusal = (rule, wp.collection_guidance(marker, runner, main_id))
        elif rule:
            refusal = (rule, (
                "/.%s is a delegated command: the next step is the runner, not %s.\n"
                "%s"
                "Run: %s %s --session '%s' --task '<task>'  (sandbox bypassed: on Windows the sandbox stops Git Bash)\n"
                "False positive? Stop and tell the user which call was refused. The escapes are "
                "the user's: WORKFLOW_LOCAL_MODE=1, .workflow/local_mode.flag, or deleting %s."
            ) % (cmd, tool,
                 ("The %d precision reads this delegation allows are used.\n" % wp.PRECISION_READS_PER_MARKER)
                 if rule == "preflight_quota" else "",
                 runner, cmd, main_id, marker_path))
    if refusal is None and is_shell:
        shell_ctx = {"root": root, "home": os.path.expanduser("~"), "is_bash": _is_bash}
        refusal = (wp.verify_turn_refusal(command, rt, shell_ctx)
                   or wp.commit_refusal(command, rt, shell_ctx)
                   or wp.verify_shell_refusal(command, rt, shell_ctx)
                   or wp.execute_test_refusal(command, rt, shell_ctx))
    if refusal is None and is_write and target:
        home = os.path.expanduser("~")
        refusal = wp.write_refusal(tool, target, root, root, pol, rt,
                                   host_dirs=(gemini_dir(), os.path.join(home, ".claude")))
    if refusal is None:
        return allow("PreToolUse")
    rule, message = refusal
    blocked = mode != "warn"
    plan_id = (wp.read_json(os.path.join(rt, "execution.json")) or {}).get("plan_id")
    wp.log_refusal(rt, "agy-host", rule, tool, mode, blocked, plan_id)
    if blocked:
        return {"decision": "deny", "reason": "[EXECUTION GATE] " + message}
    return {"decision": "allow", "reason": "[EXECUTION GATE: warn] " + message}


def last_model_text(payload):
    """The last model response in Agy's transcript (`source: MODEL`, PLANNER_RESPONSE)."""
    path = payload.get("transcriptPath")
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-200:]
    except Exception:
        return ""
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("source") == "MODEL" and row.get("type") == "PLANNER_RESPONSE":
            content = row.get("content")
            if isinstance(content, str) and content.strip():
                return content
    return ""


def stop(payload, cid):
    import workflow_policy as wp
    known = bound(cid)
    if not known:
        return {}
    main_id, root = known
    if str(wp.policies(root).get("enforcement") or "hybrid") == "off":
        return {}
    rt = wp.runtime_dir(root, main_id)
    execution = wp.read_json(os.path.join(rt, "execution.json"))
    if not execution or execution.get("verification") != "not_run":
        return {}
    word = wp.claims_completion(last_model_text(payload))
    if not word:
        return {}
    # One correction per turn: `continue` keeps the agent running, and asking twice for the
    # same fix would loop on a reply that keeps its wording.
    flag = os.path.join(rt, "status-guard.agy")
    turn = "%s:%s" % (cid, payload.get("executionNum"))
    try:
        with open(flag, "r", encoding="utf-8") as f:
            if f.read().strip() == turn:
                return {}
    except Exception:
        pass
    os.makedirs(rt, exist_ok=True)
    with open(flag, "w", encoding="utf-8") as f:
        f.write(turn)
    return {
        "decision": "continue",
        "reason": (
            "[STATUS GUARD] the [EXECUTION RESULT] says %r, but plan %s has verification: not_run. "
            "Implemented is not verified: restate the result as implemented, not yet verified, "
            "and offer /.verify."
        ) % (word, execution.get("plan_id")),
    }


def handle(event, payload, environ):
    import workflow_policy as wp
    if wp.is_second_agent_turn(environ):
        return allow(event)
    prompt = str(payload.get("lastUserInput") or "")
    cid = str(payload.get("conversationId") or environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")
    if event == "PreInvocation":
        return pre_invocation(payload, cid, prompt)
    if event == "PreToolUse":
        return pre_tool_use(payload, cid)
    if event == "Stop":
        return stop(payload, cid)
    return allow(event)


def main(argv):
    event = argv[1] if len(argv) > 1 else ""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace").lstrip("﻿")
        payload = json.loads(raw) if raw.strip() else {}
        out = handle(event, payload if isinstance(payload, dict) else {}, os.environ)
    except Exception:
        log_error(event)
        out = allow(event)
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
