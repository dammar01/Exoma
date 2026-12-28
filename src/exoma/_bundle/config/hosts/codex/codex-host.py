"""Codex lifecycle hooks for the Exoma main-agent host. Standalone stdlib only."""

import datetime
import json
import os
import random
import re
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import workflow_policy as wp  # noqa: E402

EVENTS = {"SessionStart", "UserPromptSubmit", "PreToolUse", "Stop"}
_PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)


def _home():
    return Path(os.environ.get("AGENT_HOME") or Path.home()) / ".codex"


def _root(cwd):
    if not cwd:
        return None
    path = Path(cwd).resolve()
    for candidate in (path, *path.parents):
        if wp.is_workspace(str(candidate)):
            return candidate
    return None


def _entry_path(session_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id or ""))
    return _home() / "exoma" / "sessions" / (safe + ".json") if safe else None


def _bound(session_id):
    path = _entry_path(session_id)
    data = wp.read_json(str(path)) if path else None
    if not isinstance(data, dict) or not data.get("main_session_id") or not data.get("cwd"):
        return None
    if not wp.is_workspace(data["cwd"]):
        return None
    return data


def _context(message, event):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}}


def _bind(sid, cwd, source="startup"):
    root = _root(cwd)
    if not sid or root is None:
        return None, False
    known = _bound(sid)
    reused = source in {"resume", "compact"} and known is not None and Path(known["cwd"]).resolve() == root
    if reused:
        return known, True
    if source == "lazy" and known is not None and Path(known["cwd"]).resolve() == root:
        return known, True
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S%f")[:17]
    main_id = "main_%s_%s_%04x" % (root.name or "root", stamp, random.getrandbits(16))
    entry = {"main_session_id": main_id, "cwd": str(root), "host": "codex"}
    path = _entry_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".%d.tmp" % os.getpid())
    temp.write_text(json.dumps(entry), encoding="utf-8")
    os.replace(temp, path)
    return entry, False


def session_start(payload):
    sid = payload.get("session_id")
    source = str(payload.get("source") or "startup")
    entry, reused = _bind(sid, payload.get("cwd"), source=source)
    if not entry:
        return {}
    context = wp.session_binding(entry["main_session_id"], entry["cwd"], source, reused, _profile())
    context += ("\n[EXOMA CODEX HOST] Read ~/.codex/exoma/CONTRACT.md before workflow work. "
                "Use $exoma-<command> skills for workflow commands.")
    return _context(context, "SessionStart")


def _normalize_skill_mentions(prompt):
    text = wp.user_text(prompt)
    text = re.sub(r"<skill\b[^>]*>.*?(?:</skill>|\Z)", " ", text, flags=re.I | re.S)
    # Codex has no Claude slash-command payload provenance: XML examples are data.
    text = re.sub(r"<command-name>.*?(?:</command-name>|\Z)", " ", text, flags=re.I | re.S)
    text = re.sub(r"(?ms)^[ \t]*(?:```|~~~).*?(?:^[ \t]*(?:```|~~~)[^\n]*(?:\n|$)|\Z)", " ", text)
    text = re.sub(r"(?m)^[ \t]*>[^\n]*", " ", text).lstrip()
    mention = re.match(r"^(?:\[(\$exoma-[a-z][a-z0-9-]*)\]\([^\n)]+\)|(\$exoma-[a-z][a-z0-9-]*))(?=\s|$)", text, re.I)
    if mention:
        name = (mention.group(1) or mention.group(2))[len("$exoma-"):].lower()
        if name in {"explore", "plan", "analyze", "verify-browser", "verify", "execute", "commit"}:
            return "/." + name + text[mention.end():]
    return text


def user_prompt_submit(payload):
    sid = payload.get("session_id")
    entry = _bound(sid)
    lazy_context = None
    if not entry:
        entry, reused = _bind(sid, payload.get("cwd"), source="lazy")
        if not entry:
            return {}
        if not reused:
            lazy_context = (
                wp.session_binding(entry["main_session_id"], entry["cwd"], "lazy", False, _profile())
                + "\n[EXOMA CODEX HOST] Read ~/.codex/exoma/CONTRACT.md before workflow work. "
                "Use $exoma-<command> skills for workflow commands."
            )
    root, main_id = entry["cwd"], entry["main_session_id"]
    raw = str(payload.get("prompt") or "")
    text = _normalize_skill_mentions(raw)
    rt = wp.runtime_dir(root, main_id)
    wp.clear_verify_turn(rt)
    provenance = {"host": "codex", "session_id": payload.get("session_id"), "turn_id": payload.get("turn_id")}
    # Without a prompt source, execute stays anchored; commit accepts direct requests too.
    wp.record_approvals(text, rt, True, provenance)
    intent = wp.load_intent_map(str(HERE))
    if not isinstance(intent, dict):
        # A missing or broken map must not keep a previous turn's delegation armed.
        wp.set_delegated_marker(None, rt, provenance)
        return _context(lazy_context, "UserPromptSubmit") if lazy_context else {}
    resolved = wp.explicit_command(text, intent.get("prefix_regex"))
    hinted = None if resolved or _profile().get("auto_intent") is False else wp.nl_command(text, intent)
    notice = wp.missing_runner_notice(root, _profile()) if resolved else None
    wp.set_delegated_marker(None if notice else resolved, rt, {**provenance, "prompt_excerpt": raw[:160]})
    hint = wp.intent_hint(hinted, root, main_id, wp.runner_command(root, _profile()), _profile()) if hinted else None
    combined = "\n\n".join(part for part in (lazy_context, notice or hint) if part)
    return _context(combined, "UserPromptSubmit") if combined else {}


def _profile():
    """host-profile.json beside this hook (written at install from exoma/config/hosts.py)."""
    return {**wp.load_host_profile(str(HERE)), "host": "codex"}


def _is_bash(word):
    return wp.is_bash(word, _profile())


def _host_read(path):
    home = str(Path.home())
    return wp.skill_read(path, home, [str(_home() / "skills"), str(_home() / "exoma")])


def _patch_paths(command):
    return [line.strip() for line in _PATCH_PATH.findall(command or "")]


def _shell_precision_read(command):
    """One plain file read, optionally restricted to at most 200 output lines."""
    one = wp.shell_read_one(command)
    if one is not None:
        return one, None
    words = wp.plain_words(command)
    if not words:
        return None
    # ASCII digits only, as workflow_policy._int_arg reads them: `"²".isdigit()` is true and
    # int("²") raises, which this hook answers by failing open.
    if len(words) == 4 and words[:2] == ["Get-Content", "-TotalCount"] and wp._int_arg(words[2]) is not None:
        return words[3], wp._int_arg(words[2])
    if (len(words) == 4 and words[:2] == ["sed", "-n"]
            # At most 9 digits each, like _int_arg: int() on 4300+ digits raises (fail-open).
            and (span := re.fullmatch(r"([1-9][0-9]{0,8}),([1-9][0-9]{0,8})p", words[2]))):
        first, last = int(span.group(1)), int(span.group(2))
        if first <= last:
            return words[3], last - first + 1
    return None


def pre_tool_use(payload):
    sid = payload.get("session_id")
    entry = _bound(sid)
    if not entry:
        entry, _ = _bind(sid, payload.get("cwd"), source="lazy")
    if not entry:
        return {}
    root, main_id = entry["cwd"], entry["main_session_id"]
    policy = wp.policies(root)
    mode = str(policy.get("enforcement") or "hybrid")
    if mode == "off":
        return {}
    tool = str(payload.get("tool_name") or "")
    args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    rt = wp.runtime_dir(root, main_id)
    command = str(args.get("command") or args.get("cmd") or args.get("patch") or "")
    paths = _patch_paths(command) if tool in {"apply_patch", "Edit", "Write"} else []
    if tool in {"Edit", "Write"} and not paths:
        target = args.get("file_path") or args.get("path")
        paths = [str(target)] if target else []
    read_tools = {"Read", "read_file", "view_file", "view_file_outline", "view_code_item"}
    read_target = str(args.get("file_path") or args.get("path") or args.get("Path") or "")
    kind = ("shell" if tool in {"Bash", "exec_command", "functions.exec_command"}
            else "write" if paths else "read" if tool in read_tools else "other")
    # Code mode's outer exec delegates to nested tools, whose hooks inspect the real call.
    if tool in {"functions.exec", "exec"}:
        return {}
    # Polling an existing transport yields its output; only delegate-ack releases the request.
    if tool in {"wait", "functions.wait", "write_stdin", "functions.write_stdin"} and not args.get("chars"):
        return {}
    marker = wp.delegation_marker(rt)
    local = os.environ.get("WORKFLOW_LOCAL_MODE") == "1" or os.path.isfile(os.path.join(root, ".workflow", "local_mode.flag"))
    refusal = None
    if kind == "shell":
        session_error = wp.runner_session_refusal(command, {
            "root": root, "home": str(Path.home()), "is_bash": _is_bash, "expected_session": main_id})
        if session_error == "runner_malformed":
            refusal = (session_error,
                       "Call %s plainly as one standalone command without pipes, redirects, chaining, or double quotes; "
                       "use single quotes for arguments and inspect verify-prepare's compact JSON directly."
                       % wp.runner_command(root, _profile()))
        elif session_error:
            refusal = (session_error, "Use exactly --session '%s' from the authoritative binding; "
                       "missing, default, duplicate or different session arguments are refused." % main_id)
    for target in paths:
        resolved = target if os.path.isabs(target) else os.path.join(str(payload.get("cwd") or root), target)
        if wp.runner_file(resolved, root):
            refusal = ("runner_write", "Runner scripts must be regenerated by %s, not edited directly: "
                       % wp.format_command("upgrade", _profile()) + target)
            break
        # The escape files are the user's switch: an agent writing one turns its own gate off.
        if wp.escape_file(resolved, root):
            refusal = ("escape_write", wp.escape_write_message(tool, target))
            break
    if marker and local:
        wp.log_gate_skip(rt, "codex-host", "env_local_mode" if os.environ.get("WORKFLOW_LOCAL_MODE") == "1"
                         else "local_mode_flag", root=root, key=str(marker.get("set_at") or ""))
    if refusal is None and marker and not local:
        limit = wp.read_limit(args, _profile())
        ctx = {"root": root, "home": str(Path.home()), "rt_dir": rt, "is_bash": _is_bash,
               "host_read": _host_read, "limit": limit, "expected_session": main_id}
        line = command.strip()
        if line.startswith("& "):
            line = line[2:].lstrip()
        if kind == "shell":
            precision = _shell_precision_read(line)
            if precision is not None and not _host_read(precision[0]):
                kind, read_target = "read", precision[0]
                ctx["limit"] = precision[1]
        if kind == "read" and read_target and not os.path.isabs(read_target):
            read_target = os.path.join(str(payload.get("cwd") or root), read_target)
        # A patch names several files; each is judged, from the directory the patch runs in.
        targets = ([read_target] if kind == "read" else
                   [os.path.join(str(payload.get("cwd") or root), path) for path in paths] or [""])
        refusal_key = next(filter(None, (wp.preflight_refusal(kind, target, line, marker, ctx)
                                         for target in targets)), None)
        if refusal_key == "runner_malformed":
            refusal = (refusal_key,
                       "Call %s plainly as one standalone command without pipes, redirects, chaining, or double quotes; "
                       "use single quotes for arguments and inspect verify-prepare's compact JSON directly."
                       % wp.runner_command(root, _profile()))
        elif refusal_key == "session_binding":
            refusal = (refusal_key, "Use exactly --session '%s' from the authoritative binding; "
                       "missing, default, duplicate or different session arguments are refused." % main_id)
        elif refusal_key == "verify_readonly":
            refusal = (refusal_key, wp.VERIFY_READONLY_MESSAGE)
        elif refusal_key and marker.get("generation"):
            refusal = (refusal_key, wp.collection_guidance(marker, wp.runner_command(root, _profile()), main_id))
        elif refusal_key:
            refusal = (refusal_key, "Delegate %s first: %s %s --main-host codex --session '%s' --task '<task>'"
                       % (wp.format_command(marker.get("command"), _profile()), wp.runner_command(root, _profile()),
                          marker.get("command"), main_id))
    if refusal is None and tool in {"Bash", "exec_command", "functions.exec_command"}:
        refusal = wp.verify_turn_refusal(command, rt, {"root": root, "home": str(Path.home()), "is_bash": _is_bash})
    if refusal is None and tool in {"Bash", "exec_command", "functions.exec_command"}:
        refusal = wp.commit_refusal(command, rt, {"root": root, "home": str(Path.home()), "is_bash": _is_bash})
    if refusal is None and tool in {"Bash", "exec_command", "functions.exec_command"}:
        refusal = wp.verify_shell_refusal(command, rt, {"root": root, "home": str(Path.home()), "is_bash": _is_bash})
    if refusal is None and tool in {"Bash", "exec_command", "functions.exec_command"}:
        refusal = wp.execute_test_refusal(command, rt, {"root": root, "home": str(Path.home()), "is_bash": _is_bash})
    if refusal is None:
        for target in paths:
            refusal = wp.write_refusal(tool, target, str(payload.get("cwd") or root), root, policy, rt,
                                       host_dirs=(str(_home()),))
            if refusal:
                break
    if refusal is None:
        return {}
    rule, message = refusal
    message = wp.format_guidance(message, _profile())
    blocked = mode != "warn"
    execution = wp.read_json(os.path.join(rt, "execution.json")) or {}
    wp.log_refusal(rt, "codex-host", rule, tool, mode, blocked, execution.get("plan_id"))
    if not blocked:
        return {"systemMessage": "[EXECUTION GATE: warn] " + message}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": "[EXECUTION GATE] " + message}}


def stop(payload):
    entry = _bound(payload.get("session_id"))
    if not entry or payload.get("stop_hook_active"):
        return {}
    rt = wp.runtime_dir(entry["cwd"], entry["main_session_id"])
    execution = wp.read_json(os.path.join(rt, "execution.json")) or {}
    if execution.get("verification") != "not_run":
        return {}
    word = wp.claims_completion(str(payload.get("last_assistant_message") or ""))
    if not word:
        return {}
    return {"systemMessage": "[STATUS GUARD] Verification has not run; describe this as implemented, not verified."}


def handle(event, payload):
    if wp.is_second_agent_turn():
        return {}
    if event == "SessionStart":
        return session_start(payload)
    if event == "UserPromptSubmit":
        return user_prompt_submit(payload)
    if event == "PreToolUse":
        return pre_tool_use(payload)
    if event == "Stop":
        return stop(payload)
    return {}


def main(argv=None):
    argv = sys.argv if argv is None else argv
    event = argv[1] if len(argv) > 1 else ""
    if event not in EVENTS:
        return 0
    try:
        payload = json.load(sys.stdin)
        out = handle(event, payload if isinstance(payload, dict) else {})
    except Exception:
        try:
            path = _home() / "exoma" / "hook-errors.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(event + "\n" + traceback.format_exc() + "\n")
        except OSError:
            pass
        out = {}
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
