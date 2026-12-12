"""One contract source rendered per host, one runner call per host, rules held to the code.

The contract used to be Claude's text rewritten per host by regex; the Claude-only parts
(`run_in_background`, AskUserQuestion, Claude's skill path) leaked into the Codex, OpenCode
and Agy contracts, and the contract, the [INTENT HINT] and a gate refusal named three
different runner calls. These checks hold the render (config/hosts.py), the rule registry
(config/rules.py) and the hooks to one another.
"""

import importlib
import importlib.util
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from tests.checks.support import assert_true

REPO = Path(__file__).resolve().parents[2]
BUNDLE = REPO / "src" / "exoma" / "_bundle" / "config"
HOOKS = BUNDLE / "hosts" / "claude" / "hooks"

# Text that names a Claude Code mechanism and means nothing (or something wrong) elsewhere.
CLAUDE_ONLY = ("run_in_background", "AskUserQuestion", "~/.claude/skills", "background-task tool",
               "background task", "task ID", "intent-gate-set", "intent-gate-check", "status-guard")
_LABEL = re.compile(r"<!-- rule:(?P<id>[a-z0-9_.-]+) \| (?P<host>[a-z]+): (?P<level>[a-z]+) -->")


def _contract_keys():
    from exoma.installer import base

    return {
        "claude": base.CLAUDE_INSTRUCTIONS,
        "agy": base.AGY_CONTRACT,
        "codex": base.CODEX_CONTRACT,
        "opencode": base.OPENCODE_CONTRACT,
        "omp": base.OMP_CONTRACT,
    }

def _render(host, only_command=False):
    from exoma.installer import base

    source = base.DIST_CONFIG / base.CLAUDE_INSTRUCTIONS
    return base._render_text(source, _contract_keys()[host], None, only_command)


def _policy(hook_dir):
    """workflow_policy loaded from `hook_dir`, as a hook loads it beside itself."""
    spec = importlib.util.spec_from_file_location(f"wp_{abs(hash(str(hook_dir)))}", hook_dir / "workflow_policy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _test_contract_renders_per_host():
    from exoma.config import hosts
    from exoma.installer import base

    for only_command in (False, True):
        for host in hosts.HOSTS:
            text = _render(host, only_command)
            for leftover in ("{{RUNNER}}", "{{SHELL_TOOL}}", "{{DELEGATED_RUN}}", "{{ASK_USER}}", "{{SKILL_PATH}}"):
                assert_true(leftover not in text, f"{host}: {leftover} left unrendered")
            assert_true(not re.search(r"<!--\s*HOST:", text), f"{host}: a HOST section marker shipped")
            assert_true(hosts.runner_call(host) in text,
                        f"{host}: the contract names the profile's runner call {hosts.runner_call(host)!r}")
            assert_true(f"Verify preparation is a local runner call: `{hosts.runner_call(host)} verify-prepare" in text,
                        f"{host}: preparation uses the configured runner prefix in the shared contract")
            assert_true("HAS the same access" not in text and "load no MCP servers" in text,
                        f"{host}: host choice never promises provider MCP capability")
            assert_true("meta.generation" in text and "same-session, same-command `delegate-select`" in text
                        and "Only a terminal receipt can be acknowledged" in text,
                        f"{host}: rendered contract explains how to recover a lost first dispatch")
            source = BUNDLE / "hosts" / "claude" / "skills" / "execute.md"
            key = next(key for src, _dest, key in base._targets((host,))
                       if src == source)
            execute = base._render_text(source, key, None, only_command)
            verify_source = source.with_name("verify.md")
            verify_key = next(k for src, _dest, k in base._targets((host,)) if src == verify_source)
            verify = base._render_text(verify_source, verify_key, None, only_command)
            assert_true("selection_version" in execute and "integration" in execute
                        and "selection_input" in verify and "meta.request.path" in verify,
                        f"{host}: both rendered skills carry the risk-based selection contract")
            assert_true("it owns the single" in execute and "→ call the local `verify-prepare`" not in execute,
                        f"{host}: execute hands preparation to verify once")
            assert_true("not returned yet)" in text and "the call killed)" in text
                        and "orthe" not in text and ",the call" not in text,
                        f"{host}: an inline HOST section keeps the space before the text after it")
            if host == "claude":
                assert_true("still registered, or the call not returned yet" in text
                            and "its background task gone, the call killed" in text,
                            "the Claude inline sections render with their spaces")
                assert_true("run_in_background: true" in text and "AskUserQuestion" in text
                            and "~/.claude/skills/<name>.md" in text and "intent-gate-set" in text,
                            "the Claude contract keeps Claude's mechanics")
            else:
                leaks = [word for word in CLAUDE_ONLY if word in text]
                assert_true(not leaks, f"{host}: Claude-only text in its contract: {leaks}")
                assert_true(hosts.PROFILES[host].skill_path in text, f"{host}: the contract names its skill path")
                assert_true(hosts.PROFILES[host].delegated_run in text, f"{host}: the contract says how to wait here")
            if host == "codex":
                assert_true("If the runner is allowed normally, omit escalation arguments" in text
                            and "approval_policy=never" in text and "Exoma cannot override host review" in text,
                            "Codex guidance respects current permissions and cannot promise approval")
                assert_true("$exoma-plan" in text and "[NEXT] $exoma-" in text,
                            "Codex contract and next steps use native skill invocation")
                assert_true("long timeout (10 minutes)" not in text and "write_stdin" in text,
                            "Codex waits through the available session transport")

    from exoma.installer import base
    for only_command in (False, True):
        from exoma.config.hosts import present_result
        evidence = {"ok": True, "content": "[EVIDENCE] example /.plan", "digest": {"summary": "try /.verify"},
                    "meta": {"command": "verify", "next_action": "Run /.local", "verdict": "incomplete"}}
        shown = present_result(evidence, "codex", "verify")
        assert_true(shown["content"] == evidence["content"] and shown["digest"] == evidence["digest"]
                    and shown["meta"]["command"] == "verify" and shown["meta"]["verdict"] == "incomplete",
                    "presentation preserves evidence, digest and machine identities")
        assert_true(shown["meta"]["next_action"] == "Run $exoma-local"
                    and evidence["meta"]["next_action"] == "Run /.local", "only authored guidance is copied/formatted")
        opaque = {"ok": False, "content": "[TESTS]\npython check.py --expect /.plan\ntail: {{CMD:unknown}} /.plan",
                  "meta": {"outcomes": [{"command": "python check.py --expect /.plan {{CMD:unknown}}"}],
                           "next_action": "Retry /.verify; preserve {{CMD:unknown}}"}}
        for command in ("test", "plan-record", "execute-begin", "doctor", "upgrade"):
            displayed = present_result(opaque, "codex", command)
            assert_true(displayed["content"] == opaque["content"]
                        and displayed["meta"]["outcomes"] == opaque["meta"]["outcomes"],
                        f"{command}: local content and commands remain opaque without a digest")
            assert_true(displayed["meta"]["next_action"] == "Retry $exoma-verify; preserve {{CMD:unknown}}",
                        "runtime guidance never expands template-like data")
        for source, _, key in base._codex_targets():
            if not key.startswith(base.CODEX_SKILLS_PREFIX):
                continue
            text = base._render_text(source, key, None, only_command)
            leaks = [word for word in ("AskUserQuestion", "run_in_background", "~/.claude/skills",
                                      "Claude only", "task ID", "{{CMD:", "{{CMD_PREFIX}}") if word in text]
            assert_true(not leaks, f"{key}: unresolved host mechanics or command tokens: {leaks}")
            assert_true(not re.search(r"\{\{(?:CMD|HOST_CONFIG|MAIN_HOST_OPTION|QUESTION_TOOL|MULTI_CHOICE|ASK_USER|DELEGATED_RUN|SHELL_TOOL|RUNNER|SKILL_PATH|SKILL_REF)", text),
                        f"{key}: host template placeholder left unresolved")
            legacy = r"/\.(?:" + "|".join(re.escape(name) for name in hosts.COMMAND_IDS) + r")\b"
            assert_true(not re.search(legacy, text), f"{key}: actionable legacy invocation leaked")
            if base._is_skill_entry(key):
                assert_true("$exoma-" in text, f"{key}: native invocation missing from skill body")
            else:
                assert_true(not text.startswith("---\n"), f"{key}: reference doc must not carry entry frontmatter")
                assert_true("Codex host: `$exoma-<command>`" not in text,
                            f"{key}: reference doc must not carry Codex entry banner")
            if source.stem == "help" and only_command:
                assert_true("auto-detected and runs directly" not in text,
                            "command-only help does not advertise auto routing")

    # W1 invariants: 4-host verify-browser reference rendering + core safety preservation.
    vb_src = BUNDLE / "hosts" / "claude" / "skills" / "verify-browser.md"
    for host in hosts.HOSTS:
        targets = base._targets((host,))
        vb_key = next(k for src, _d, k in targets if src == vb_src)
        vb_text = base._render_text(vb_src, vb_key, None)
        expected_interview = hosts.skill_ref_path(host, "verify-browser", "interview.md")
        expected_tags = hosts.skill_ref_path(host, "verify-browser", "interactive-and-tags.md")
        assert_true(expected_interview in vb_text and expected_tags in vb_text,
                    f"{host}: verify-browser core names its host-specific reference target")
        assert_true("{{SKILL_REF:" not in vb_text, f"{host}: unresolved SKILL_REF token in verify-browser")
        for invariant in ("CONFIG_ONLY_SETTINGS", "E2E_USER", "permissions.json", "allow_side_effects: true", "blocked_requests"):
            assert_true(invariant in vb_text, f"{host}: safety invariant {invariant!r} missing from verify-browser")
        assert_true(len(vb_text) < 15000, f"{host}: verify-browser core exceeds 15k characters")
        if host == "opencode":
            slash = next((s, k) for s, _, k in targets if k.endswith("/commands/exoma-verify-browser.md"))
            command = base._render_text(slash[0], slash[1], None)
            assert_true("CONFIG_ONLY_SETTINGS" in command and "Load the `exoma-verify-browser` skill" not in command,
                        "armed browser command carries its own core")
            assert_true("missing, denied, or shadowed" in command and "plugin checks the selected directory" in command,
                        "host handles unavailable and duplicate native references explicitly")
        for ref_name in ("interview.md", "interactive-and-tags.md"):
            ref_src = vb_src.parent / "verify-browser" / ref_name
            entries = [(s, d, k) for s, d, k in targets if s == ref_src]
            assert_true(len(entries) == 1, f"{host}: one managed target for {ref_name}")
            _, dest, key = entries[0]
            ref_text = base._render_text(ref_src, key, None)
            assert_true(ref_src.read_text(encoding="utf-8").splitlines()[0] not in vb_text,
                        f"{host}: ready path excludes {ref_name} body")
            assert_true("{{SKILL_REF:" not in ref_text and "{{CMD:" not in ref_text, f"{host}: unresolved ref")
            assert_true(ref_text.startswith("---\n") == (host == "opencode"), f"{host}: reference frontmatter")
            if host == "opencode":
                name = hosts.skill_ref_path(host, "verify-browser", ref_name)
                assert_true(dest.parent.name == name and f"name: {name}\n" in ref_text, "native ref name")
            if host != "claude":
                assert_true(not any(word in ref_text or word in vb_text for word in CLAUDE_ONLY),
                            f"{host}: Claude-only text leaked")
        contract_text = _render(host, False)
        assert_true(len(contract_text) < 35000,
                    f"{host}: rendered contract should stay well below 35k chars, got {len(contract_text)}")
        assert_true("Existing read exemptions remain" not in contract_text,
                    f"{host}: contract must not advertise legacy direct config/tests reads")


def _test_host_sections_whitespace():
    """HOST sections, block and inline, render without joined words, stray blank lines or
    leftover indentation, kept or dropped."""
    from exoma.config.hosts import select_host_sections

    cases = (
        # (text, host, expected)
        ("a <!-- HOST:claude:START -->x<!-- HOST:claude:END --> b", "agy", "a b"),
        ("a <!-- HOST:claude:START -->x<!-- HOST:claude:END --> b", "claude", "a x b"),
        ("x <!-- HOST:claude:START -->y<!-- HOST:claude:END -->, z", "agy", "x, z"),
        ("(<!-- HOST:claude:START -->its task, or <!-- HOST:claude:END -->the call)", "claude", "(its task, or the call)"),
        ("(<!-- HOST:claude:START -->its task, or <!-- HOST:claude:END -->the call)", "agy", "(the call)"),
        ("one\n<!-- HOST:claude:START -->\nbody\n<!-- HOST:claude:END -->\ntwo\n", "claude", "one\nbody\ntwo\n"),
        ("one\n<!-- HOST:claude:START -->\nbody\n<!-- HOST:claude:END -->\ntwo\n", "agy", "one\ntwo\n"),
        ("one\n<!-- HOST:claude:START -->\nbody\n    <!-- HOST:claude:END -->\ntwo\n", "claude", "one\nbody\ntwo\n"),
    )
    for text, host, want in cases:
        got = select_host_sections(text, host)
        assert_true(got == want, f"{host}: {text!r} -> {got!r}, want {want!r}")


def _test_rule_registry_parity():
    from exoma.config import hosts, rules

    source = (BUNDLE / "hosts" / "claude" / "CLAUDE.md").read_text(encoding="utf-8")
    marked = set(hosts.RULE_MARKER.findall(source))
    assert_true(marked == set(rules.BY_ID),
                f"every contract rule is registered and every registered rule is in the contract: "
                f"unregistered {sorted(marked - set(rules.BY_ID))}, unmarked {sorted(set(rules.BY_ID) - marked)}")
    for rule in rules.RULES:
        assert_true(set(rule.levels) == set(hosts.HOSTS) and set(rule.levels.values()) <= set(rules.LEVELS),
                    f"{rule.id}: one known level per host: {rule.levels}")
    for only_command in (False, True):
        for host in hosts.HOSTS:
            labels = [(m.group("id"), m.group("host"), m.group("level")) for m in _LABEL.finditer(_render(host, only_command))]
            ids = [label[0] for label in labels]
            assert_true(sorted(ids) == sorted(set(ids)) and set(ids) == set(rules.BY_ID),
                        f"{host}: each rule labelled exactly once: {sorted(ids)}")
            for rule_id, label_host, level in labels:
                assert_true(label_host == host and level == rules.level_of(rule_id, host),
                            f"{host}: {rule_id} labelled {label_host}: {level}")

    # A level above `advised` is backed by the code; `advised` is not claimed where the
    # host's hooks do call the check (that would understate what the host does).
    for rule in rules.RULES:
        if rule.runtime:
            module, attribute = rule.runtime
            assert_true(hasattr(importlib.import_module(module), attribute),
                        f"{rule.id}: runtime check {module}.{attribute} exists")
        for host, level in rule.levels.items():
            calls = rule.hook_symbol and any(
                re.search(r"\b%s\(" % re.escape(rule.hook_symbol), (BUNDLE / path).read_text(encoding="utf-8"))
                for path in rules.HOOK_FILES[host])
            if level == "advised":
                assert_true(not calls, f"{rule.id} is advised on {host}, yet its hooks call {rule.hook_symbol}")
            else:
                assert_true(calls or rule.runtime,
                            f"{rule.id} is {level} on {host}: nothing backs it (hook {rule.hook_symbol}, runtime {rule.runtime})")


def _check_claude_gates_share_bash():
    """Windows, after a failed verify: both Claude gates accept the same runner call.

    The execution gate judged `bash` with `is_bash` alone, which on Windows takes only the
    full Git Bash path, while the preflight gate took only the bare `bash`: no runner call
    passed both, so delegate-ack, plan-record, execute-begin and verify were all refused
    and the session stayed read-only for good.

    Windows is simulated for the policy module alone: patching `os.name` itself would make
    pathlib build a WindowsPath on Linux and macOS, which cannot be instantiated there."""
    from unittest import mock

    class _NtOs:
        """`os` as the policy module sees it on Windows; everything but `name` is the real one."""
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    wp = _policy(HOOKS)
    git_bash = "C:/Program Files/Git/bin/bash.exe"
    profile = {"host": "claude", "runner_prefix": "bash"}
    with tempfile.TemporaryDirectory(prefix="exoma-claude-bash-") as tmp, \
            mock.patch.object(wp, "os", _NtOs()), mock.patch.object(wp, "find_bash", lambda: git_bash):
        root = (Path(tmp) / "project").resolve()
        rt_dir = Path(tmp) / "runtime"
        (root / ".workflow").mkdir(parents=True)
        rt_dir.mkdir()
        (rt_dir / "execution.json").write_text(
            '{"status": "implemented", "verification": "fail"}', encoding="utf-8")
        root = root.as_posix()
        home = str(Path.home())
        shared = {"root": root, "home": home, "rt_dir": str(rt_dir), "expected_session": "main_x",
                  "host_read": lambda path: False,
                  "is_bash": lambda word: wp.claude_is_bash(word, profile)}
        assert_true(not wp.is_bash("bash", profile),
                    "precondition: on Windows the profile-only predicate rejects the bare bash")
        for launcher in ("bash", "bash.exe", f"'{git_bash}'"):
            assert_true(wp.claude_is_bash(launcher.strip("'"), profile),
                        f"claude predicate accepts {launcher}")
            for command in ("delegate-ack", "delegate-select", "delegate-result", "plan-record",
                            "execute-begin", "verify-prepare", "verify"):
                call = f"{launcher} '{root}/.workflow/run.sh' {command} --session 'main_x' --task 'x'"
                assert_true(wp.verify_shell_refusal(call, str(rt_dir), shared) is None,
                            f"execution gate lets the recovery call through after a failed verify: {call}")
            prepare = f"{launcher} '{root}/.workflow/run.sh' verify-prepare --session 'main_x'"
            assert_true(wp.preflight_refusal("shell", "", prepare, {"command": "verify"}, shared) is None,
                        f"preflight gate accepts the same runner call: {prepare}")
        refusal = wp.verify_shell_refusal("rm -f notes.txt", str(rt_dir), shared)
        assert_true(refusal and refusal[0] == "verify_failed_readonly"
                    and "re-verify" in refusal[1] and "delegate-select --task 'verify'" in refusal[1],
                    f"the refusal names the re-verify path beside a new execution: {refusal}")
        write = wp.write_refusal("Edit", f"{root}/src/a.py", root, root, {}, str(rt_dir))
        assert_true(write and write[0] == "verify_failed_readonly" and "re-verify" in write[1],
                    f"the write refusal names the re-verify path too: {write}")
    for name in ("execution-gate.py", "intent-gate-check.py"):
        text = (HOOKS / name).read_text(encoding="utf-8")
        assert_true("claude_is_bash(" in text and 'word in ("bash", "bash.exe")' not in text,
                    f"{name}: judges bash with the shared Claude predicate")
    gate = (HOOKS / "intent-gate-check.py").read_text(encoding="utf-8")
    assert_true("collection_guidance(marker_obj, runner," in gate
                and "\"  bash .workflow/run.sh %s" not in gate,
                "intent gate refusals name the profile's runner call, not a hardcoded one")


def _test_runner_call_single_source():
    """Contract, [INTENT HINT] and refusal name the same runner call on every host."""
    from exoma.config import hosts
    from exoma.installer import base

    _check_claude_gates_share_bash()

    with tempfile.TemporaryDirectory(prefix="exoma-host-profile-") as tmp:
        root = (Path(tmp) / "project space-\u00e9").resolve().as_posix()
        for host in hosts.HOSTS:
            hook_dir = Path(tmp) / host
            hook_dir.mkdir()
            shutil.copyfile(HOOKS / "workflow_policy.py", hook_dir / "workflow_policy.py")
            key = f"hosts/{host}/exoma/hooks/host-profile.json" if host != "claude" else "hosts/claude/hooks/host-profile.json"
            rendered = base._render_text(HOOKS / "host-profile.json", key, None)
            (hook_dir / "host-profile.json").write_text(rendered, encoding="utf-8")
            wp = _policy(hook_dir)
            from exoma.core.runtime.scripts import SESSION_REQUIRED
            assert_true(wp.SESSION_COMMANDS == frozenset(SESSION_REQUIRED), "standalone session policy matches runtime")
            prepare_call = f"'{root}/.workflow/run.sh' verify-prepare --session 'main_x'"
            context = {"root": root, "home": str(Path.home()), "rt_dir": str(hook_dir),
                       "is_bash": lambda word: wp.is_bash(word, wp.load_host_profile(str(hook_dir))),
                       "expected_session": "main_x", "host_read": lambda path: False}
            assert_true(wp.preflight_refusal("shell", "", prepare_call, {"command": "verify"}, context) is None,
                        f"{host}: armed gate accepts local prepare as a plain runner call")
            assert_true(wp.runner_session_refusal(prepare_call.replace("'main_x'", "'other'"), context)
                        and wp.runner_session_refusal(prepare_call.split(" --session")[0], context),
                        f"{host}: prepare rejects wrong or missing authoritative session")
            for invalid_call in (prepare_call.replace("'main_x'", "'other'"), prepare_call.split(" --session")[0]):
                assert_true(wp.preflight_refusal("shell", "", invalid_call, {"command": "verify"}, context)
                            == "session_binding", f"{host}: shared preflight validates the authoritative session")
            for malformed_call in (
                prepare_call + " | python -c 'import json'",
                prepare_call + " | head -c 500",
                prepare_call + " > out.json",
            ):
                assert_true(wp.preflight_refusal("shell", "", malformed_call, {"command": "verify"}, context)
                            == "runner_malformed", f"{host}: malformed runner classifies as runner_malformed: {malformed_call}")
                assert_true(wp.runner_session_refusal(malformed_call, context) == "runner_malformed",
                            f"{host}: runner_session_refusal classifies malformed syntax as runner_malformed: {malformed_call}")
            dq_prepare = f'"{root}/.workflow/run.sh" verify-prepare --session "main_x"'
            assert_true(wp.preflight_refusal("shell", "", dq_prepare, {"command": "verify"}, context)
                        == "runner_malformed", f"{host}: armed preflight refuses double-quoted runner as runner_malformed")
            assert_true(wp.runner_session_refusal(dq_prepare, context) is None,
                        f"{host}: unarmed early check preserves baseline acceptance for double-quoted runner path")
            assert_true(wp.preflight_refusal("shell", "", "cat README.md | head", {"command": "verify"}, context)
                        == "preflight", f"{host}: ordinary shell pipe stays generic preflight")
            verify_src = BUNDLE / "hosts" / "claude" / "skills" / "verify.md"
            verify_key = f"hosts/{host}/skills/verify.md"
            rendered_verify = base._render_text(verify_src, verify_key, None)
            assert_true("no pipe" in rendered_verify and "single-line JSON" in rendered_verify,
                        f"{host}: rendered verify skill states standalone no-pipe guidance")
            profile = wp.load_host_profile(str(hook_dir))
            assert_true(profile.get("host") == host and profile.get("runner_prefix") == hosts.runner_prefix(host),
                        f"{host}: host-profile.json is the profile: {profile}")
            call = wp.runner_command(root, profile)
            assert_true(call == hosts.runner_call(host, root), f"{host}: hook runner call {call!r}")
            hint = wp.intent_hint("plan", root, "main_x", call if host != "claude" else None)
            assert_true(f"{hosts.runner_call(host, root)} delegate-select --session 'main_x' --task 'plan'" in hint,
                        f"{host}: the hint names the contract's runner call: {hint}")
            prefix = hosts.runner_prefix(host)
            quoted = re.fullmatch(r"(?:&\s*)?'([^']+)'", prefix)
            if quoted:
                assert_true(wp.is_bash(quoted.group(1), profile), f"{host}: the profile's bash may start the runner")
        # The adapters build their refusals and hints from the profile, not from their own
        # bash discovery (the three copies of find_bash are gone).
        for script in (HOOKS / "agy-host.py", BUNDLE / "hosts" / "codex" / "codex-host.py",
                       BUNDLE / "hosts" / "opencode" / "opencode-host.py",
                       BUNDLE / "hosts" / "omp" / "omp-host.py"):
            text = script.read_text(encoding="utf-8")
            assert_true(("runner_command(" in text and "load_host_profile(" in text)
                        or script.name == "omp-host.py",
                        f"{script.name}: host hook uses the shared host profile when applicable")
            assert_true("def find_bash" not in text and "def _bash_path" not in text,
                        f"{script.name}: host hook does not carry a private bash resolver")
    for host in ("agy", "codex", "opencode", "omp"):
        assert_true(any(name == "host-profile.json" for name in hosts.HOOK_DATA_FILES)
                    and any(key.endswith(f"/hooks/{hosts.HOST_PROFILE_FILE}") and key.startswith(f"hosts/{host}/")
                            for _src, _dest, key in base._targets((host,))),
                    f"{host}: the install writes host-profile.json beside its hooks")


def _test_read_limit_from_host_keys():
    from exoma.config import hosts

    wp = _policy(HOOKS)
    agy = hosts.hook_profile("agy")
    cases = (
        ({"Path": "a.py", "StartLine": 10, "EndLine": 60}, agy, 51),
        ({"AbsolutePath": "a.py", "StartLine": "1", "EndLine": "200"}, agy, 200),
        ({"Path": "a.py", "StartLine": 5}, agy, None),
        ({"Path": "a.py"}, agy, None),
        ({"file_path": "a.py", "limit": 150}, None, 150),
        ({"file_path": "a.py", "limit": True}, None, None),
        ({"file_path": "a.py", "offset": 10}, None, None),
        # The larger span counts: a small limit beside a long range is a long read.
        ({"Path": "a.py", "limit": 5, "StartLine": 1, "EndLine": 5000}, agy, 5000),
        ({"Path": "a.py", "StartLine": 60, "EndLine": 10}, agy, None),
        ({"Path": "a.py", "EndLine": 10}, agy, None),
        # Non-ASCII digits and absurd lengths are not numbers (int("²") raises: fail-open).
        ({"file_path": "a.py", "limit": "²"}, None, None),
        ({"file_path": "a.py", "limit": "9" * 5000}, None, None),
        ({"file_path": "a.py", "limit": 50.0}, None, 50),
        ({"file_path": "a.py", "limit": 50.5}, None, None),
    )
    for args, profile, want in cases:
        got = wp.read_limit(args, profile)
        assert_true(got == want, f"read_limit({args}) = {got}, want {want}")


def _test_agy_precision_read_slice():
    """A 60-line slice of a long file passes the Agy gate as a precision read; before, Agy's
    reads carried no limit at all, so only a whole file of at most 200 lines could pass."""
    import json
    import os

    from exoma.config import hosts

    with tempfile.TemporaryDirectory(prefix="exoma-agy-slice-") as tmp:
        root = Path(tmp) / "proj"
        rt = root / ".workflow" / "data" / "sessions" / "main_x" / "runtime"
        rt.mkdir(parents=True)
        big = root / "big.py"
        big.write_text("x = 1\n" * 900, encoding="utf-8")
        wp = _policy(HOOKS)
        profile = hosts.hook_profile("agy")
        marker = {"command": "verify", "set_at": "2026-11-02T00:00:00+00:00"}
        ctx = {"root": str(root), "home": tmp, "rt_dir": str(rt), "is_bash": lambda w: False,
               "host_read": lambda p: False}
        sliced = {**ctx, "limit": wp.read_limit({"Path": str(big), "StartLine": 100, "EndLine": 159}, profile)}
        whole = {**ctx, "limit": wp.read_limit({"Path": str(big)}, profile)}
        assert_true(wp.preflight_refusal("read", str(big), "", marker, whole) == "preflight",
                    "a whole 900-line file is still gathering")
        assert_true(wp.preflight_refusal("read", str(big), "", marker, sliced) is None,
                    "a 60-line Agy slice is a precision read")
        counter = json.loads((rt / "delegated.reads").read_text(encoding="utf-8"))
        assert_true(counter.get("count") == 1 and os.path.isfile(rt / "delegated.reads"),
                    "the slice used one of the precision reads")
        long_res = rt.parent / "logs" / "p1" / "result.json"
        long_res.parent.mkdir(parents=True, exist_ok=True)
        long_res.write_text("x\n" * 500, encoding="utf-8")
        assert_true(
            wp.preflight_refusal("read", str(long_res), "", {"command": "analyze", "phase": "returned", "generation": "g1"}, whole) is None
            and wp.preflight_refusal("read", str(long_res), "", {"command": "analyze", "phase": "running", "generation": "g1"}, whole) == "preflight",
            "completed session result.json (>200 lines) passes shared preflight_refusal while active running stays gated",
        )


def _test_codex_grant():
    """The install writes the job store grant into ~/.codex/config.toml, leaves a table of
    the user's own alone, and uninstall takes only its block out."""
    from exoma.installer import base, uninstall

    block_start = base.CODEX_GRANT_MARKERS[0]
    user_text = 'model = "gpt-6"\n\n[profiles.fast]\nmodel = "mini"\n'
    merged = base.codex_grant_text(user_text)
    assert_true(merged.startswith(user_text) and block_start in merged and "[sandbox_workspace_write]" in merged
                and base.codex_grant_state(merged) == "managed", f"the grant is appended: {merged!r}")
    assert_true(base.codex_grant_text(merged) == merged, "writing the grant again changes nothing")
    stale = merged.replace(base.codex_grant_fix()["writable_root"], "C:/old/storage")
    assert_true(base.codex_grant_text(stale) == merged, "a stale grant is replaced in place")
    assert_true(base.strip_codex_grant(merged) == user_text, "uninstall restores the user's text exactly")
    own = user_text + "\n[sandbox_workspace_write]\nwritable_roots = ['D:/x']\n"
    assert_true(base.codex_grant_state(own) == "user_table" and base.codex_grant_text(own) is None,
                "a sandbox table of the user's own is never touched")
    dotted = 'sandbox_workspace_write.network_access = true\n'
    assert_true(base.codex_grant_text(dotted) is None, "a dotted key for that table counts as the user's own")
    # The user adds their own table after Exoma's block: two tables of one name are invalid
    # TOML; the block goes and theirs governs, and --check reports it until an install runs.
    both = merged + "\n[sandbox_workspace_write]\nwritable_roots = ['D:/x']\n"
    assert_true(base.codex_grant_state(both) == "conflict", "Exoma's block beside the user's table is a conflict")
    cleaned = base.codex_grant_text(both)
    assert_true(block_start not in cleaned and "writable_roots = ['D:/x']" in cleaned
                and cleaned.count("[sandbox_workspace_write]") == 1,
                f"the conflict resolves to the user's table alone: {cleaned!r}")
    half = user_text + block_start + " — managed by Exoma\n[sandbox_workspace_write]\n"
    assert_true(base.codex_grant_state(half) == "broken" and base.codex_grant_text(half) is None,
                "a START without its END is not appended to or rewritten")
    import tomllib

    parsed = tomllib.loads(merged)
    assert_true(parsed["sandbox_workspace_write"]["writable_roots"] == [base.codex_grant_fix()["writable_root"]]
                and parsed["model"] == "gpt-6", f"the result is valid TOML: {parsed}")

    with tempfile.TemporaryDirectory(prefix="exoma-codex-grant-") as tmp:
        home = Path(tmp)
        saved = base.HOME, uninstall.HOME
        base.HOME = uninstall.HOME = home
        try:
            config = home / ".codex" / "config.toml"
            config.parent.mkdir(parents=True)
            config.write_text(user_text, encoding="utf-8")
            plan = base.Plan()
            base._install_codex_grant(plan, True, home / "backup")
            assert_true(base.codex_grant_state(config.read_text(encoding="utf-8")) == "managed"
                        and any(verb == "merge" for verb, _t, _d in plan.actions), f"install merges: {plan.actions}")
            again = base.Plan()
            base._install_codex_grant(again, True, home / "backup2")
            assert_true([a[0] for a in again.actions] == ["unchanged"], f"reinstall is idempotent: {again.actions}")
            uninstall._uninstall_codex_grant(base.Plan(), True, home / "backup3")
            assert_true(config.read_text(encoding="utf-8") == user_text, "uninstall keeps the user's settings")
            config.write_text(own, encoding="utf-8")
            refused = base.Plan()
            base._install_codex_grant(refused, True, home / "backup4")
            assert_true(config.read_text(encoding="utf-8") == own
                        and any("writable_roots" in w for w in refused.warnings),
                        f"the user's table is kept and the snippet printed: {refused.warnings}")
            config.write_text(both, encoding="utf-8")
            resolved = base.Plan()
            base._install_codex_grant(resolved, True, home / "backup4b")
            after = config.read_text(encoding="utf-8")
            assert_true(block_start not in after and after.count("[sandbox_workspace_write]") == 1
                        and any("invalid TOML" in w for w in resolved.warnings),
                        f"install takes Exoma's block out of a conflict and says why: {resolved.warnings}")
            config.write_text(half, encoding="utf-8")
            broken = base.Plan()
            base._install_codex_grant(broken, True, home / "backup4c")
            assert_true(config.read_text(encoding="utf-8") == half
                        and any(verb == "refused" for verb, _t, _d in broken.actions),
                        f"unpaired grant markers: the file is left alone: {broken.actions}")
            config.unlink()
            fresh = base.Plan()
            base._install_codex_grant(fresh, True, home / "backup5")
            assert_true(config.is_file() and any(verb == "create" for verb, _t, _d in fresh.actions),
                        "no config.toml yet: the install creates one holding the grant")
            uninstall._uninstall_codex_grant(base.Plan(), True, home / "backup6")
            assert_true(not config.exists(), "a config.toml holding only the grant is removed")
        finally:
            base.HOME, uninstall.HOME = saved
