"""Native omp lifecycle adapter for Exoma. Standalone stdlib only."""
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

EVENTS = {"SessionStart", "UserPromptSubmit", "System", "PreToolUse"}
_PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)
SHELL_TOOLS = {"bash", "shell"}
READ_TOOLS = {"read", "grep", "glob", "find"}
WRITE_TOOLS = {"write", "edit", "multiedit", "apply_patch", "patch", "ast_edit"}


def _home():
    override = os.environ.get("PI_CODING_AGENT_DIR")
    if override:
        return Path(override)
    config = Path(os.environ.get("PI_CONFIG_DIR") or (Path.home() / ".omp"))
    profile = os.environ.get("OMP_PROFILE")
    return config / "profiles" / profile / "agent" if profile and profile != "default" else config / "agent"


def _root(cwd):
    if not cwd:
        return None
    path = Path(cwd).resolve()
    for candidate in (path, *path.parents):
        if (candidate / ".workflow").is_dir():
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
    return data if (Path(data["cwd"]) / ".workflow").is_dir() else None


def _bind(session_id, cwd):
    known = _bound(session_id)
    if known:
        return known, True
    root = _root(cwd)
    if not session_id or root is None:
        return None, False
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S%f")[:17]
    entry = {"main_session_id": "main_%s_%s_%04x" % (root.name or "root", stamp, random.getrandbits(16)),
             "cwd": str(root), "host": "omp", "hint": None}
    path = _entry_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".%d.tmp" % os.getpid())
    temp.write_text(json.dumps(entry), encoding="utf-8")
    os.replace(temp, path)
    return entry, False


def _profile():
    return wp.load_host_profile(str(HERE))


def _is_bash(word):
    # omp's native bash tool uses POSIX syntax on Windows too.
    return word in ("bash", "bash.exe") or wp.is_bash(word, _profile())


def _host_read(path):
    return wp.skill_read(path, str(Path.home()), [str(_home() / "skills"), str(_home() / "exoma")])


def _binding(entry, reused):
    text = wp.session_binding(entry["main_session_id"], entry["cwd"], "omp", reused, _profile())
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
    root, main_id = entry["cwd"], entry["main_session_id"]
    raw = str(payload.get("prompt") or "")
    text = _normalize_skill_command(raw)
    rt = wp.runtime_dir(root, main_id)
    provenance = {"host": "omp", "session_id": sid}
    wp.record_approvals(text, rt, True, provenance)
    intent = wp.load_intent_map(str(HERE))
    resolved = wp.explicit_command(text, intent.get("prefix_regex")) if isinstance(intent, dict) else None
    hinted = (wp.nl_command(text, intent) if not resolved and isinstance(intent, dict)
              and _profile().get("auto_intent") is not False else None)
    wp.set_delegated_marker(resolved, rt, {**provenance, "prompt_excerpt": raw[:160]})
    entry["hint"] = wp.intent_hint(hinted, root, main_id, wp.runner_command(root, _profile()), _profile()) if hinted else None
    path = _entry_path(sid)
    path.write_text(json.dumps(entry), encoding="utf-8")
    return {"context": _binding(entry, reused)}


def system(payload):
    entry = _bound(payload.get("session_id"))
    if not entry:
        return {}
    try:
        contract = (_home() / "exoma" / "CONTRACT.md").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        contract = ""
    text = _binding(entry, True)
    return {"context": "\n\n".join(part for part in (text, contract, entry.get("hint")) if part)}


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
    if tool in {"apply_patch", "patch"}:
        paths = [p.strip() for p in _PATCH_PATH.findall(str(args.get("patchText") or args.get("patch") or ""))]
    elif tool in WRITE_TOOLS:
        target = args.get("filePath") or args.get("file_path") or args.get("path")
        paths = [str(target)] if target else []
    else:
        paths = []
    read_target = str(args.get("filePath") or args.get("file_path") or args.get("path") or "")
    kind = ("shell" if tool in SHELL_TOOLS else "write" if paths else "read" if tool in READ_TOOLS else "other")
    rt = wp.runtime_dir(root, main_id)
    marker = wp.delegation_marker(rt)
    refusal = None
    if kind == "shell":
        refusal = wp.runner_session_refusal(command, {"root": root, "home": str(Path.home()), "is_bash": _is_bash, "expected_session": main_id})
    if refusal is None and marker:
        profile = _profile()
        ctx = {"root": root, "home": str(Path.home()), "rt_dir": rt, "is_bash": _is_bash,
               "host_read": _host_read, "limit": wp.read_limit(args, profile), "expected_session": main_id}
        target = read_target if kind == "read" else (paths[0] if paths else "")
        refusal_key = wp.preflight_refusal(kind, target, command.strip(), marker, ctx)
        if refusal_key:
            refusal = refusal_key
    if refusal is None and tool in SHELL_TOOLS:
        shell_ctx = {"root": root, "home": str(Path.home()), "is_bash": _is_bash}
        refusal = (wp.verify_turn_refusal(command, rt, shell_ctx) or wp.commit_refusal(command, rt, shell_ctx)
                   or wp.verify_shell_refusal(command, rt, shell_ctx))
    if refusal is None:
        for target in paths:
            refusal = wp.write_refusal(tool, target, cwd, root, policy, rt, host_dirs=(str(_home()),))
            if refusal:
                break
    if refusal is None:
        return {}
    rule, message = refusal if isinstance(refusal, tuple) else (str(refusal), "Exoma host gate refused this tool call")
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
        payload = json.load(sys.stdin)
        out = handle(event[0], payload if isinstance(payload, dict) else {})
    except Exception:
        try:
            path = _home() / "exoma" / "hook-errors.log"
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
