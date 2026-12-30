"""Native omp lifecycle adapter for Exoma. Standalone stdlib only."""
import json
import os
import re
import secrets
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Installed at <agent>/exoma/hooks. Do not re-resolve the profile from the caller's environment.
AGENT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import workflow_policy as wp  # noqa: E402

EVENTS = {"SessionStart", "UserPromptSubmit", "System", "PreToolUse"}
_PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)
SHELL_TOOLS = {"bash", "shell"}
READ_TOOLS = {"read", "grep", "glob", "find"}
WRITE_TOOLS = {"write", "edit", "multiedit", "apply_patch", "patch", "ast_edit"}


def _root(cwd):
    if not cwd:
        return None
    path = Path(cwd).resolve()
    for candidate in (path, *path.parents):
        if wp.is_workspace(candidate):
            return candidate
    return None


def _entry_path(session_id):
    return AGENT / "exoma" / "sessions" / (wp._session_component(session_id) + ".json") if session_id else None


def _bound(session_id):
    path = _entry_path(session_id)
    data = wp.read_json(str(path)) if path else None
    if not isinstance(data, dict) or not data.get("main_session_id") or not data.get("cwd"):
        return None
    return data if wp.is_workspace(data["cwd"]) else None


def _bind(session_id, cwd):
    known = _bound(session_id)
    if known:
        return known, True
    root = _root(cwd)
    if not session_id or root is None:
        return None, False
    entry = {"main_session_id": "main_omp_" + secrets.token_hex(12),
             "cwd": str(root), "host": "omp", "hint": None}
    _write_entry(_entry_path(session_id), entry)
    return entry, False


def _write_entry(path, entry):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".%d.tmp" % os.getpid())
    temp.write_text(json.dumps(entry), encoding="utf-8")
    os.replace(temp, path)


def _profile():
    return wp.load_host_profile(str(HERE))


def _is_bash(word):
    # Like Claude's Bash tool, omp uses POSIX syntax on Windows too.
    return wp.claude_is_bash(word, _profile())


def _host_read(path):
    if path.startswith("skill://exoma-"):
        skill = path.removeprefix("skill://")
        path = str(AGENT / "skills" / skill / ("" if "/" in skill else "SKILL.md"))
    return wp.skill_read(path, str(Path.home()), [str(AGENT / "skills"), str(AGENT / "exoma")])


def _binding(entry, reused):
    profile = _profile()
    text = wp.session_binding(entry["main_session_id"], entry["cwd"], "omp", reused, profile)
    if entry.get("notice") and wp.missing_runner_notice(entry["cwd"], profile):
        text += "\n" + entry["notice"]
    return text + ("\n[EXOMA OMP HOST] Use /skill:exoma-<command>. "
                   "The Exoma extension gates native tool calls; skills alone do not grant approval.")


def session_start(payload):
    entry, reused = _bind(payload.get("session_id"), payload.get("cwd"))
    return {"context": _binding(entry, reused)} if entry else {}


def _normalize_skill_command(prompt):
    text = wp.user_text(prompt)
    mention = re.match(r"^\s*/skill:exoma-([a-z][a-z0-9-]*)(?=\s|$)", text, re.I)
    if mention:
        return "/." + mention.group(1).lower() + text[mention.end():]
    return text


def user_prompt_submit(payload):
    sid = payload.get("session_id")
    entry, reused = _bind(sid, payload.get("cwd"))
    if not entry:
        return {}
    _start_turn(entry, sid, str(payload.get("prompt") or ""))
    return {"context": _binding(entry, reused)}


def _start_turn(entry, sid, raw="", print_skill=None):
    root, main_id = entry["cwd"], entry["main_session_id"]
    text = _normalize_skill_command(raw)
    rt = wp.runtime_dir(root, main_id)
    provenance = {"host": "omp", "session_id": sid}
    wp.record_approvals(text, rt, True, provenance)
    intent = wp.load_intent_map(str(HERE)) or {}
    profile = _profile()
    if print_skill:
        resolved = print_skill if print_skill in intent.get("delegated", []) else None
    else:
        resolved = wp.explicit_command(text, intent.get("prefix_regex")) if intent else None
    hinted = wp.nl_command(text, intent) if text and not resolved and profile.get("auto_intent") is not False else None
    entry["notice"] = wp.missing_runner_notice(root, profile) if resolved else None
    wp.set_delegated_marker(None if entry["notice"] else resolved, rt, {**provenance, "prompt_excerpt": raw[:160]})
    entry["hint"] = wp.intent_hint(hinted, root, main_id, wp.runner_command(root, profile), profile) if hinted else None
    _write_entry(_entry_path(sid), entry)


def system(payload):
    entry = _bound(payload.get("session_id"))
    if not entry:
        return {}
    if "print_skill" in payload:
        _start_turn(entry, payload["session_id"], print_skill=payload["print_skill"])
    try:
        contract = (AGENT / "exoma" / "CONTRACT.md").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        contract = ""
    text = _binding(entry, True)
    root, main_id = entry["cwd"], entry["main_session_id"]
    state = wp.collection_state(wp.runtime_dir(root, main_id))
    if state.get("phase") in {"selected", "running", "returned"} and (
            state.get("session") == main_id and state.get("root") == root):
        text += "\n" + wp.collection_guidance(state, wp.runner_command(root, _profile()), main_id)
    return {"context": "\n\n".join(part for part in (text, contract, entry.get("hint")) if part)}


def _targets(tool, args):
    if tool in {"apply_patch", "patch"}:
        return _PATCH_PATH.findall(str(args.get("patchText") or args.get("patch") or ""))
    if tool == "edit" and args.get("input"):
        # Native omp edits can open more than one file. Escaped headers are literal text.
        return re.findall(r"^@@:open[ \t]+(.+)$", str(args["input"]), re.M)
    target = args.get("filePath") or args.get("file_path") or args.get("path")
    return [target] if target else []


def _resolve(target, cwd):
    path = wp.local_path(str(target).strip(), str(Path.home()))
    return path if os.path.isabs(path) else os.path.join(cwd, path)


def pre_tool_use(payload):
    entry = _bound(payload.get("session_id"))
    if not entry:
        return {}
    root, main_id = entry["cwd"], entry["main_session_id"]
    policy = wp.policies(root)
    mode = str(policy.get("enforcement") or "hybrid")
    if mode == "off":
        return {}
    tool = str(payload.get("tool_name") or "").lower()
    args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd = str(payload.get("cwd") or root)
    command = str(args.get("command") or args.get("cmd") or "")
    kind = ("shell" if tool in SHELL_TOOLS else "write" if tool in WRITE_TOOLS
            else "read" if tool in READ_TOOLS else "other")
    paths = [_resolve(p, cwd) for p in _targets(tool, args)] if kind == "write" else []
    rt = wp.runtime_dir(root, main_id)
    marker = wp.delegation_marker(rt)
    ctx = {"root": root, "home": str(Path.home()), "rt_dir": rt, "is_bash": _is_bash,
           "host_read": _host_read, "expected_session": main_id}
    refusal = None
    if kind == "shell":
        error = wp.runner_session_refusal(command, ctx)
        if error == "runner_malformed":
            refusal = (error, "Call %s as one standalone command with single-quoted arguments." %
                       wp.runner_command(root, _profile()))
        elif error:
            refusal = (error, "Use exactly --session '%s' from the authoritative binding." % main_id)
    if kind == "write" and not paths:
        refusal = ("write_target", "Use an explicit file path so Exoma can check the write scope.")
    for path in paths:
        if wp.runner_file(path, root):
            refusal = ("runner_write", "Regenerate runner scripts with /skill:exoma-upgrade, not direct edits.")
            break
        if wp.escape_file(path, root):
            refusal = ("escape_write", wp.escape_write_message(tool, path))
            break
    if marker and refusal is None:
        if os.environ.get("WORKFLOW_LOCAL_MODE") == "1" or (Path(root) / ".workflow/local_mode.flag").is_file():
            reason = "env_local_mode" if os.environ.get("WORKFLOW_LOCAL_MODE") == "1" else "local_mode_flag"
            wp.log_gate_skip(rt, "omp-host", reason, root=root, key=str(marker.get("set_at") or ""))
        elif (tool == "wait" and args.keys() <= {"i"} and marker.get("phase") == "running"
              and marker.get("job_id") and marker.get("session") == main_id and marker.get("root") == root):
            # Native wait watches this omp session's background jobs; it takes no job selector.
            return {}
        else:
            profile = _profile()
            ctx["limit"] = wp.read_limit(args, profile)
            target = ""
            if kind == "read":
                target = str(args.get("filePath") or args.get("file_path") or args.get("path") or "")
                if target and not target.startswith("skill://"):
                    target = _resolve(target, cwd)
            for candidate in paths or [target]:
                rule = wp.preflight_refusal(kind, candidate, command.strip(), marker, ctx)
                if rule:
                    guidance = (wp.collection_guidance(marker, wp.runner_command(root, profile), main_id)
                                if marker.get("generation") else "Delegate the current request before gathering.")
                    refusal = (rule, guidance)
                    break
    if refusal is None and kind == "shell":
        refusal = (wp.verify_turn_refusal(command, rt, ctx) or wp.commit_refusal(command, rt, ctx)
                   or wp.verify_shell_refusal(command, rt, ctx) or wp.execute_test_refusal(command, rt, ctx))
    if refusal is None:
        for path in paths:
            refusal = wp.write_refusal(tool, path, cwd, root, policy, rt, host_dirs=(str(AGENT),))
            if refusal:
                break
    if refusal is None:
        return {}
    rule, message = refusal
    message = wp.format_guidance(message, _profile())
    blocked = mode != "warn"
    execution = wp.read_json(os.path.join(rt, "execution.json")) or {}
    wp.log_refusal(rt, "omp-host", rule, tool, mode, blocked, execution.get("plan_id"))
    return {"deny": "[EXECUTION GATE] " + message} if blocked else {"warn": "[EXECUTION GATE: warn] " + message}


def handle(event, payload):
    if wp.is_second_agent_turn():
        return {}
    if event == "SessionStart":
        return session_start(payload)
    if event == "UserPromptSubmit":
        return user_prompt_submit(payload)
    if event == "System":
        return system(payload)
    if event == "PreToolUse":
        return pre_tool_use(payload)
    return {}


def main(argv=None):
    event = (sys.argv if argv is None else argv)[1:] or [""]
    if event[0] not in EVENTS:
        sys.stdout.write("{}")
        return 0
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        out = handle(event[0], payload if isinstance(payload, dict) else {})
    except Exception:
        try:
            path = AGENT / "exoma" / "hook-errors.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(event[0] + "\n" + traceback.format_exc() + "\n")
        except OSError:
            pass
        out = {}
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
