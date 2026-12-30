"""Dedicated units for the installer's four concern modules.

Until now the installer was covered only where provider.py happened to pass through it,
which left its most consequential code — the atomic rollback, the drift detection, the
cross-platform hook rewrite — proven by nothing. These checks pin the behaviours a
release actually leans on: an install must be undoable, a check must notice drift, and
a POSIX install must not ship PowerShell commands.

Each check builds its own temp fixture and patches module globals (HOME, _MODE_FILE)
rather than the process environment, so nothing here can touch the real ~/.claude.
"""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from exoma.installer import rollback as rollback_mod
from exoma.installer import settings as settings_mod
from exoma.installer.base import (
    _apply_intent_mode,
    _file_sha256,
    _merge_managed,
    _read_text_lenient,
)
from exoma.installer.check import _settings_would_change
from exoma.installer.rollback import _run_rollback
from exoma.installer.base import Plan
from exoma.installer.settings import (
    _install_settings,
    _merge_hook_entries,
    _render_hook_commands,
    hook_bash_command,
)
from unittest.mock import patch

from tests.checks.support import assert_true, no_console


def _test_installer_settings_are_additive() -> None:
    """A key the user already set survives the install. Driven through the real merge.

    The badge is the first thing this installer ships that a user plausibly already has —
    `statusLine` is an obvious name to have configured by hand — and silently replacing it
    would swap out something they look at on every prompt. `hooks` is exercised beside it
    because it takes a different path (entry-level merge) and must stay additive too.

    Written against `_install_settings` rather than against a restatement of its rule: a
    check that reimplements the logic proves the reimplementation.
    """
    root = Path(tempfile.mkdtemp(prefix="aw-inst-additive-"))
    try:
        theirs = {"type": "command", "command": "my-own-statusline --fancy"}
        their_hook = {
            "hooks": [{"type": "command", "command": "echo user-owned"}]
        }
        dest = root / "settings.json"
        dest.write_text(
            json.dumps(
                {
                    "statusLine": json.loads(json.dumps(theirs)),
                    "model": "their-model",
                    "hooks": {"SessionStart": [json.loads(json.dumps(their_hook))]},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        src = root / "template.json"
        src.write_text(
            json.dumps(
                {
                    "statusLine": {
                        "type": "command",
                        "command": (
                            "powershell -NoProfile -ExecutionPolicy Bypass -File "
                            '"/tmp/.claude/hooks/workflow-statusline.ps1"'
                        ),
                    },
                    "model": "shipped-model",
                    "brandNewKey": {"added": True},
                    "hooks": {
                        "SessionStart": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": (
                                            "powershell -NoProfile -ExecutionPolicy "
                                            'Bypass -File "/tmp/.claude/hooks/'
                                            'session-bind.ps1"'
                                        ),
                                    }
                                ]
                            }
                        ]
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        plan = Plan()
        with contextlib.redirect_stdout(io.StringIO()):
            _install_settings(src, dest, plan, True, root / "backup")
        merged = json.loads(dest.read_text(encoding="utf-8"))

        assert_true(
            merged["statusLine"] == theirs,
            "the user's own statusLine must survive verbatim; the installer adds the key "
            f"only when it is missing: {merged['statusLine']}",
        )
        assert_true(
            merged["model"] == "their-model",
            "and every other value they set stays theirs too",
        )
        assert_true(
            merged.get("brandNewKey") == {"added": True},
            "a key they do NOT have must still arrive — additive means adding, not "
            "declining to touch the file",
        )
        commands = [
            hook["command"]
            for entry in merged["hooks"]["SessionStart"]
            for hook in entry.get("hooks", [])
        ]
        assert_true(
            "echo user-owned" in commands
            and any("session-bind" in c for c in commands),
            f"a foreign hook must survive alongside the shipped one: {commands}",
        )
        assert_true(
            any("statusLine" in w for w in plan.warnings),
            f"and the collision must be reported, not silently passed over: {plan.warnings}",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _test_installer_text_merging() -> None:
    root = Path(tempfile.mkdtemp(prefix="aw-inst-base-"))
    try:
        # _read_text_lenient: every encoding an install has actually met in the field.
        bom = root / "bom.md"
        bom.write_bytes(b"\xef\xbb\xbfhello")
        assert_true(
            _read_text_lenient(bom) == "hello",
            "a UTF-8 BOM must be stripped, not surface as \\ufeff in the merged doc",
        )
        cp1252 = root / "cp1252.md"
        cp1252.write_bytes(b"caf\x97e")  # 0x97 = cp1252 em dash, invalid UTF-8 start
        assert_true(
            _read_text_lenient(cp1252) == "caf\u2014e",
            "a cp1252 em dash must decode as an em dash, not crash strict UTF-8",
        )
        stray = root / "stray.md"
        stray.write_bytes(b"\x81abc")  # undefined in cp1252; only latin-1 maps it
        assert_true(
            _read_text_lenient(stray) == "\x81abc",
            "a byte no preferred encoding accepts must fall back to latin-1, never raise",
        )
        crlf = root / "crlf.md"
        crlf.write_bytes(b"a\r\nb\rc")
        assert_true(
            _read_text_lenient(crlf) == "a\nb\nc",
            "line endings must be normalised, or every merge diff is whitespace noise",
        )

        # _apply_intent_mode: exactly one stanza survives, and no selector markers ship.
        both = (
            "<!-- AUTO-INTENT:START -->\nauto stanza\n<!-- AUTO-INTENT:END -->\n"
            "<!-- COMMAND-ONLY:START -->\ncommand stanza\n<!-- COMMAND-ONLY:END -->\n"
            "shared tail"
        )
        command_only = _apply_intent_mode(both, True)
        assert_true(
            "auto stanza" not in command_only and "command stanza" in command_only,
            "only_command must keep the COMMAND-ONLY stanza and drop AUTO-INTENT",
        )
        auto = _apply_intent_mode(both, False)
        assert_true(
            "auto stanza" in auto and "command stanza" not in auto,
            "auto-intent must keep the AUTO-INTENT stanza and drop COMMAND-ONLY",
        )
        assert_true(
            "<!--" not in command_only and "<!--" not in auto,
            "the surviving stanza's own markers are selector plumbing and must not ship",
        )
        assert_true(
            "shared tail" in command_only and "shared tail" in auto,
            "content outside both stanzas must survive either mode",
        )

        # _merge_managed: replace in place, append when absent, accept a bare incoming.
        managed = "<!-- M:START v2 -->\nnew body\n<!-- M:END -->"
        existing = f"user prose\n\n<!-- M:START v1 -->\nold body\n<!-- M:END -->\nmore prose"
        merged, how = _merge_managed(existing, managed, "M:START", "M:END")
        assert_true(
            how == "replaced managed block"
            and "new body" in merged
            and "old body" not in merged
            and "user prose" in merged
            and "more prose" in merged,
            "an existing managed block must be replaced without touching the user's prose",
        )
        appended, how = _merge_managed("user prose", managed, "M:START", "M:END")
        assert_true(
            how == "appended managed block" and appended.startswith("user prose\n\n"),
            "a file with no managed block must gain one after the user's content",
        )
        bare, _how = _merge_managed("", "  no markers here  ", "M:START", "M:END")
        assert_true(
            "no markers here" in bare,
            "incoming text without markers must be spliced as-is, not dropped",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _test_installer_settings_merge() -> None:
    shipped = {
        "hooks": [
            {
                "type": "command",
                "command": 'powershell -NoProfile -ExecutionPolicy Bypass -File '
                '"C:\\Users\\x\\.claude\\hooks\\session-bind.ps1"',
            }
        ]
    }
    shipped_v2 = json.loads(json.dumps(shipped))
    shipped_v2["hooks"][0]["command"] += " -Refreshed"
    foreign = {"hooks": [{"type": "command", "command": 'python "C:\\mine\\my-hook.py"'}]}
    new_shipped = {
        "hooks": [
            {
                "type": "command",
                "command": 'powershell -NoProfile -ExecutionPolicy Bypass -File '
                '"C:\\Users\\x\\.claude\\hooks\\intent-gate-set.ps1"',
            }
        ]
    }

    merged, updated = _merge_hook_entries(
        [foreign, shipped], [shipped_v2, new_shipped]
    )
    assert_true(
        foreign in merged,
        "a user hook that runs none of our scripts must never be modified",
    )
    assert_true(
        shipped_v2 in merged and shipped not in merged,
        "a shipped entry must be refreshed to the template's version, not duplicated",
    )
    assert_true(
        new_shipped in merged and updated == 2,
        "a shipped entry we don't yet have must be appended and counted",
    )

    # An entry mixing our hook with the user's own: ours refreshes, theirs survives.
    mixed = {
        "hooks": [
            dict(shipped["hooks"][0]),
            {"type": "command", "command": "echo user-owned"},
        ]
    }
    merged, _updated = _merge_hook_entries([mixed], [shipped_v2])
    survivors = [
        hook["command"]
        for entry in merged
        for hook in entry.get("hooks", [])
    ]
    assert_true(
        "echo user-owned" in survivors,
        "a user hook sharing an entry with ours must survive the refresh",
    )
    assert_true(
        shipped_v2["hooks"][0]["command"] in survivors
        and shipped["hooks"][0]["command"] not in survivors,
        "the shipped half of a mixed entry must still be refreshed",
    )

    shipped_cmd = {"type": "command", "command": '{{HOOK_BASH}} "C:\\Users\\x/.claude/hooks/session-bind.sh"'}
    template = {
        "statusLine": {"type": "command", "command": '{{HOOK_BASH}} "C:\\Users\\x/.claude/hooks/workflow-statusline.sh"'},
        "hooks": {"SessionStart": [{"hooks": [shipped_cmd]}, json.loads(json.dumps(foreign))]},
    }
    for bash in ("bash", '"C:/Program Files/Git/bin/bash.exe"'):
        rendered = _render_hook_commands(json.loads(json.dumps(template)), bash)
        assert_true(
            rendered["statusLine"]["command"] == f'{bash} "C:/Users/x/.claude/hooks/workflow-statusline.sh"',
            "statusLine sits BESIDE hooks, so a renderer that walks only `hooks` leaves the "
            "statusline naming no interpreter. Claude Code renders a broken statusline as an "
            f"empty one: got {rendered['statusLine']['command']!r}",
        )
        ours = rendered["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        theirs = rendered["hooks"]["SessionStart"][1]["hooks"][0]["command"]
        assert_true(
            ours == f'{bash} "C:/Users/x/.claude/hooks/session-bind.sh"',
            f"a shipped command gets its bash and forward slashes; got {ours!r}",
        )
        assert_true(
            theirs == foreign["hooks"][0]["command"],
            "a foreign hook must keep its command verbatim, backslashes included",
        )
    real_windows, real_find = settings_mod.osutil.IS_WINDOWS, settings_mod.osutil.find_bash
    try:
        settings_mod.osutil.IS_WINDOWS = False
        settings_mod.osutil.find_bash = lambda: "/usr/bin/bash"
        assert_true(hook_bash_command() == "bash", "POSIX names plain bash")
        settings_mod.osutil.find_bash = lambda: None
        assert_true(
            hook_bash_command() is None,
            "POSIX without bash on PATH has no command, like Windows without Git Bash; install refuses --apply",
        )
        settings_mod.osutil.IS_WINDOWS = True
        settings_mod.osutil.find_bash = lambda: "C:\\Program Files\\Git\\bin\\bash.exe"
        assert_true(
            hook_bash_command() == '"C:/Program Files/Git/bin/bash.exe"',
            f"Windows names Git Bash by absolute, quoted path, never a bare bash (WSL's): {hook_bash_command()!r}",
        )
        settings_mod.osutil.find_bash = lambda: None
        assert_true(hook_bash_command() is None, "Windows without Git Bash has no command; install refuses --apply")
    finally:
        settings_mod.osutil.IS_WINDOWS, settings_mod.osutil.find_bash = real_windows, real_find

    _check_hook_ownership_is_by_directory()
    _check_only_command_keeps_approval_hook()
    _check_incomplete_install()


def _check_incomplete_install() -> None:
    """The public command distinguishes a refused merge from a user preference."""
    with tempfile.TemporaryDirectory(prefix="exoma-required-config-") as tmp:
        home = Path(tmp)
        env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, AGENT_HOME=tmp, EXOMA_HOME=str(home / "data"),
                   PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"), PYTHONUTF8="1",
                   EXOMA_MODEL_CATALOG="static", AGENT_ENV_FILE=str(home / "no-env"))
        for key in ("PI_CONFIG_DIR", "PI_CODING_AGENT_DIR", "OMP_PROFILE", "CLAUDE_CONFIG_DIR",
                    "WORKFLOW_AGENT_ROLE", "WORKFLOW_UPDATE_OWNER"):
            env.pop(key, None)

        def install(*flags):
            return subprocess.run([sys.executable, "-m", "exoma", "install", "claude", "--no-input", *flags],
                                  cwd=home, env=env, capture_output=True, encoding="utf-8",
                                  stdin=subprocess.DEVNULL, timeout=60, **no_console())

        settings = home / ".claude/settings.json"
        provider = home / ".config/opencode/opencode.jsonc"
        for path, content in ((settings, b'{"hooks":'), (provider, b'// my config\r\n[]')):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            if path == settings:
                preview = install("--dry-run")
                assert_true(preview.returncode == 0 and "refused" in preview.stdout and not provider.parent.exists()
                            and settings.read_bytes() == content,
                            f"a preview reports the refusal without applying it: {preview.stdout[-500:]}{preview.stderr}")
            result = install()
            assert_true(result.returncode == 1 and "INCOMPLETE" in result.stdout and str(path) in result.stdout
                        and path.read_bytes() == content,
                        f"a refused {path.name} must survive and fail install: {result.stdout[-600:]}{result.stderr}")
            path.write_text("{}", encoding="utf-8")

        settings.write_text('{"hooks":{"SessionStart":"mine"}}', encoding="utf-8")
        result = install()
        assert_true(result.returncode == 1 and "hooks.SessionStart" in result.stdout
                    and json.loads(settings.read_text(encoding="utf-8"))["hooks"]["SessionStart"] == "mine",
                    "an unmergeable required event stays intact and fails the install")
        settings.write_text('{"statusLine":{"command":"mine"}}', encoding="utf-8")
        result = install()
        assert_true(result.returncode == 0 and "settings.json[statusLine]" in result.stdout
                    and json.loads(settings.read_text(encoding="utf-8"))["statusLine"]["command"] == "mine",
                    f"a custom status line only warns: {result.stdout[-500:]}{result.stderr}")


def _prompt_hook_scripts(settings: dict) -> list[str]:
    return [
        hook.get("command", "")
        for entry in settings.get("hooks", {}).get("UserPromptSubmit", [])
        for hook in entry.get("hooks", [])
    ]


def _check_only_command_keeps_approval_hook() -> None:
    """Issue #2: intent-gate-set is the only Claude hook that records commit.marker and
    execute.token, so --only-command must register it like auto-intent does, restore it
    where an earlier command-only install removed it, and --check must see it missing."""
    src = (Path(__file__).resolve().parents[2] / "src" / "exoma" / "_bundle" / "config"
           / "hosts" / "claude" / "settings.template.json")
    root = Path(tempfile.mkdtemp(prefix="installer-only-command-"))
    try:
        dest = root / ".claude" / "settings.json"
        with contextlib.redirect_stdout(io.StringIO()):
            _install_settings(src, dest, Plan(), True, root / "backup", only_command=True)
        installed = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(any("intent-gate-set" in c for c in _prompt_hook_scripts(installed)),
                    f"a fresh command-only install registers intent-gate-set: {_prompt_hook_scripts(installed)}")

        # What an earlier command-only install left: the entry gone, the user's own hook kept.
        stripped = json.loads(json.dumps(installed))
        stripped["hooks"]["UserPromptSubmit"] = [
            entry for entry in stripped["hooks"]["UserPromptSubmit"]
            if not any("intent-gate-set" in h.get("command", "") for h in entry.get("hooks", []))
        ] + [{"hooks": [{"type": "command", "command": "echo user-owned-prompt-hook"}]}]
        dest.write_text(json.dumps(stripped, indent=2), encoding="utf-8")
        assert_true(_settings_would_change(src, dest, True),
                    "--check reports a command-only settings.json without intent-gate-set as drift")
        with contextlib.redirect_stdout(io.StringIO()):
            _install_settings(src, dest, Plan(), True, root / "backup", only_command=True)
        commands = _prompt_hook_scripts(json.loads(dest.read_text(encoding="utf-8")))
        assert_true(any("intent-gate-set" in c for c in commands),
                    f"a command-only reinstall restores intent-gate-set: {commands}")
        assert_true("echo user-owned-prompt-hook" in commands,
                    f"the user's own UserPromptSubmit hook survives: {commands}")
        assert_true(not _settings_would_change(src, dest, True),
                    "after the reinstall --check reports no drift")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _check_hook_ownership_is_by_directory() -> None:
    """A shipped stem is ours only inside the installed hooks dir.

    Ownership used to be the script's stem alone, so a user's own `~/tools/task-events.sh`
    was refreshed, relocated and stripped as if the workflow had written it.
    """
    from exoma.installer.settings import _hook_script_ids

    def ids(command: str) -> set[str]:
        return _hook_script_ids({"hooks": [{"type": "command", "command": command}]})

    original_home = settings_mod.HOME
    # Deliberately not home-shaped (an AGENT_HOME sandbox): only equality with HOME, or an
    # alias for it, can make these ours.
    settings_mod.HOME = Path("D:\\sandbox\\agent-home")
    try:
        ours = [
            'powershell -NoProfile -ExecutionPolicy Bypass -File "D:\\sandbox\\agent-home\\.claude\\hooks\\session-bind.ps1"',
            'bash "D:/sandbox/agent-home/.claude/hooks/session-bind.sh"',
            "bash 'd:/Sandbox/Agent-Home//.claude/hooks/session-bind.sh'",
            "bash ~/.claude/hooks/session-bind.sh",
            'bash "$HOME/.claude/hooks/session-bind.sh"',
            'bash "${HOME}/.claude/hooks/session-bind.sh"',
            'powershell -File "%USERPROFILE%\\.claude\\hooks\\session-bind.ps1"',
            'powershell -File "$env:USERPROFILE\\.claude\\hooks\\session-bind.ps1"',
            # Rendered by an older install, or synced from another machine: a user's home.
            'powershell -NoProfile -ExecutionPolicy Bypass -File "C:\\Users\\x\\.claude\\hooks\\session-bind.ps1"',
            'bash "/home/old/.claude/hooks/session-bind.sh"',
            'bash "/Users/me/.claude/hooks/session-bind.sh"',
        ]
        for command in ours:
            assert_true(ids(command) == {"session-bind"}, f"a shipped form must stay ours: {command!r} -> {ids(command)}")
        assert_true(
            ids('powershell -NoProfile -ExecutionPolicy Bypass -File "C:\\Users\\x\\.claude\\hooks\\statusline.ps1"')
            == {"statusline"},
            "the statusLine an older release shipped is still recognised (as a retired stem)",
        )
        theirs = [
            'bash "/home/u/tools/task-events.sh"',
            "bash ~/tools/task-events.sh",
            'powershell -File "C:\\tools\\session-bind.ps1"',
            'bash "$CLAUDE_PROJECT_DIR/.claude/hooks/session-bind.sh"',
            'bash "/srv/app/.claude/hooks/session-bind.sh"',
            'bash "D:/sandbox/agent-home/.claude/hooks/extra/session-bind.sh"',
            # Their composition around our script: refreshing or stripping it takes their half.
            "bash ~/.claude/hooks/session-bind.sh && bash ~/tools/notify.sh",
            "my-tool --config session-bind.shell",
        ]
        for command in theirs:
            assert_true(not ids(command), f"a user's command must not read as ours: {command!r} -> {ids(command)}")

        # Through the merge: the user's same-stem hook stays verbatim, ours is added beside it.
        user_entry = {"hooks": [{"type": "command", "command": "bash ~/tools/session-bind.sh"}]}
        shipped = {"hooks": [{"type": "command", "command": 'bash "D:/sandbox/agent-home/.claude/hooks/session-bind.sh"'}]}
        merged, updated = _merge_hook_entries([json.loads(json.dumps(user_entry))], [shipped])
        assert_true(
            merged == [user_entry, shipped] and updated == 1,
            f"a user hook sharing a shipped stem is not refreshed into ours: {merged}",
        )
        relocated, removed = settings_mod._drop_relocated_hooks(
            {"PreToolUse": [json.loads(json.dumps(user_entry))]}, {"PostToolUse": [shipped]}
        )
        assert_true(
            removed == 0 and relocated == {"PreToolUse": [user_entry]},
            f"nor relocated off an event the template no longer uses: {relocated}",
        )
    finally:
        settings_mod.HOME = original_home


def _rollback_fixture(root: Path) -> tuple[Path, Path, Path]:
    """A fake HOME holding one receipted install: one restorable file, one created file."""
    home = root / "home"
    dest_root = root / "dest"
    backup_dir = home / ".claude" / "backups" / "install_20260101_000000"
    (backup_dir / "claude").mkdir(parents=True)
    dest_root.mkdir()

    restored_dest = dest_root / "CLAUDE.md"
    restored_dest.write_text("installed content", encoding="utf-8")
    backup_file = backup_dir / "claude" / "CLAUDE.md"
    backup_file.write_text("original content", encoding="utf-8")

    created_dest = dest_root / "created.md"
    created_dest.write_text("created by install", encoding="utf-8")

    receipt = {
        "schema_version": 2,
        "entries": [
            {
                "action": "replace",
                "key": "claude/CLAUDE.md",
                "dest": str(restored_dest),
                "backup": str(backup_file),
                "pre_sha256": _file_sha256(backup_file),
                "post_sha256": _file_sha256(restored_dest),
            },
            {
                "action": "create",
                "key": "claude/created.md",
                "dest": str(created_dest),
                "backup": None,
                "pre_sha256": None,
                "post_sha256": _file_sha256(created_dest),
            },
        ],
    }
    (backup_dir / "install_receipt.json").write_text(
        json.dumps(receipt, indent=2), encoding="utf-8"
    )
    return home, restored_dest, created_dest


def _run_quiet(which, apply) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = _run_rollback(which, apply)
    return code, out.getvalue()


def _check_rollback_recovery(root):
    # Kill a separate interpreter after an actual filesystem mutation. Exception
    # injection would run finally blocks and conceal the interrupted state.
    script = """
import os, sys
from pathlib import Path
from exoma.installer import rollback as rb
rb.HOME = Path(sys.argv[1])
if sys.argv[2] == 'restore':
    swap = rb.osutil.replace_preserving_displaced
    def interrupt(*args):
        swap(*args)
        os._exit(29)
    rb.osutil.replace_preserving_displaced = interrupt
elif sys.argv[2] == 'copy':
    def interrupt(source, target):
        target.write(source.read(3))
        target.flush()
        os._exit(29)
    rb.shutil.copyfileobj = interrupt
else:
    rename = Path.rename
    def interrupt(src, dst):
        result = rename(src, dst)
        if str(dst).endswith('.rollback-delete'):
            os._exit(29)
        return result
    Path.rename = interrupt
rb._run_rollback(None, True)
"""
    for step in ("restore", "delete", "copy"):
        home, restored, created = _rollback_fixture(root / step)
        rollback_mod.HOME = home
        result = subprocess.run([sys.executable, "-c", script, str(home), step],
                                capture_output=True, timeout=30, **no_console())
        assert result.returncode == 29, result.stderr
        receipt, = (home / ".claude/backups").glob("*/install_receipt.json")
        recorded = receipt.read_bytes()
        ops = json.loads(recorded)["rollback"]["operations"]
        capture = Path(ops[0 if step == "restore" else 1]["capture"])
        if step == "copy":
            capture = Path(ops[0]["staging"]).with_suffix(".rollback.partial")
            assert capture.read_bytes() == b"ori"
        assert capture.is_file()
        assert _run_quiet(None, False)[0] == 0
        assert receipt.read_bytes() == recorded and capture.is_file()
        assert _run_quiet(None, True)[0] == 0
        assert restored.read_text() == "original content" and not created.exists()
        assert not capture.exists() and "rollback" not in json.loads(receipt.read_bytes())

    home, restored, created = _rollback_fixture(root / "cleanup")
    rollback_mod.HOME = home
    real_unlink = Path.unlink
    def locked_stage(path, *args, **kwargs):
        if path.name.endswith(".rollback"):
            raise PermissionError("locked staging path")
        return real_unlink(path, *args, **kwargs)
    with patch.object(Path, "unlink", locked_stage):
        code, output = _run_quiet(None, True)
    assert code == 2 and "PARTIAL" in output and ".rollback" in output
    assert restored.read_text() == "original content" and not created.exists()
    created.write_text("created by install", encoding="utf-8")
    code, output = _run_quiet(None, True)
    assert code == 2 and "changed after its rollback completed" in output and created.is_file()
    created.unlink()
    assert _run_quiet(None, True)[0] == 0

    for user_deleted in (False, True):
        home, restored, _ = _rollback_fixture(root / f"remove-receipt-{user_deleted}")
        rollback_mod.HOME = home
        receipt, = (home / ".claude/backups").glob("*/install_receipt.json")
        payload = json.loads(receipt.read_bytes())
        entry = payload["entries"][0]
        entry.update(action="remove", post_sha256=None)
        payload["entries"] = [entry]
        receipt.write_text(json.dumps(payload), encoding="utf-8")
        restored.unlink()
        persist = rollback_mod.atomic_write_text
        def fail_completion(path, contents, **kwargs):
            if json.loads(contents).get("rollback", {}).get("completed"):
                raise OSError("completion receipt unavailable")
            return persist(path, contents, **kwargs)
        with patch.object(rollback_mod, "atomic_write_text", fail_completion):
            assert _run_quiet(None, True)[0] == 2
        capture = Path(json.loads(receipt.read_bytes())["rollback"]["operations"][0]["capture"])
        assert capture.samefile(restored)
        if user_deleted:
            restored.unlink()
            assert _run_quiet(None, False)[0] == _run_quiet(None, True)[0] == 2
            assert not restored.exists() and capture.read_text() == "original content"
        else:
            assert _run_quiet(None, True)[0] == 0
            assert restored.read_text() == "original content" and not capture.exists()

    home, restored, created = _rollback_fixture(root / "changed-backup")
    rollback_mod.HOME = home
    def mutate_backup(source, target):
        target.write(b"contents that differ from the receipt")
    with patch.object(shutil, "copyfileobj", mutate_backup):
        code, output = _run_quiet(None, True)
    assert code == 2 and "staged copy differs" in output
    assert restored.read_text() == "installed content" and created.exists()


def _check_generated_rollback(root: Path) -> None:
    from exoma.installer import base, stale

    for existing in (False, True):
        home = root / f"generated-{existing}"
        claude = home / ".claude"
        pin = claude / "hooks" / "python.path"
        ledger = claude / ".workflow-installed.json"
        mode = claude / ".workflow-install-mode.json"
        backup = claude / "backups" / "install_20260101_000000"
        original = {pin: b"old-python\r\n", ledger: b'{"files":{}}\r\n', mode: b'{}\r\n'}
        if existing:
            pin.parent.mkdir(parents=True)
            for path, data in original.items():
                path.write_bytes(data)
        with patch.object(stale, "LEDGER", ledger), patch.object(rollback_mod, "HOME", home), \
                patch.object(rollback_mod, "_MODE_FILE", mode):
            def install():
                plan = Plan()
                settings_mod._pin_python(claude / "settings.json", plan, True, backup)
                stale.write_ledger([], plan, True, backup)
                rollback_mod._store_install_mode(False, ("claude",), False, [], False, plan, True, backup)

            base._reset_receipt()
            try:
                base._begin_receipt(backup / "install_receipt.json", {})
                install()
                base._flush_receipt(complete=True)
                base._reset_receipt()
                install()
                assert_true(not base._RECEIPT, "unchanged generated files leave no new receipt")
                installed = {p: p.read_bytes() for p in original}
                windows_mode = installed[mode].replace(b"\n", b"\r\n")
                mode.write_bytes(windows_mode)
                install()
                assert_true(not base._RECEIPT and mode.read_bytes() == windows_mode,
                            "a Windows mode file stays byte-identical on reinstall")
                mode.write_bytes(b"\xef\xbb\xbf" + installed[mode])
                rollback_mod._store_install_mode(False, ("claude",), False, [], False, Plan(), True, home / "repair")
                assert_true(rollback_mod._stored_mode().get("hosts") == ["claude"] and base._RECEIPT,
                            "reinstall repairs a BOM the strict mode reader cannot load")
                base._reset_receipt()
                ledger.write_bytes(b"edited")
                assert_true(_run_quiet(None, True)[0] == 2 and pin.read_bytes() == installed[pin],
                            "a ledger edit stops the entire rollback before touching the pin")
                ledger.write_bytes(installed[ledger])
                assert_true(_run_quiet(None, True)[0] == 0, "generated state rolls back together")
                for path, data in original.items():
                    assert_true(path.read_bytes() == data if existing else not path.exists(),
                                f"rollback restores exact prior bytes or removes a new {path.name}")
            finally:
                base._reset_receipt()


def _check_uninstall_undo(root: Path) -> None:
    home = root / "uninstall"
    mode = home / ".claude" / ".workflow-install-mode.json"
    mode.parent.mkdir(parents=True)
    mode.write_bytes(b'{}\n')
    env = dict(os.environ, AGENT_HOME=str(home), EXOMA_HOME=str(home / "data"),
               PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"), PYTHONUTF8="1")
    for name in ("OMP_PROFILE", "PI_CONFIG_DIR", "PI_CODING_AGENT_DIR", "CLAUDE_CONFIG_DIR"):
        env.pop(name, None)

    def uninstall():
        return subprocess.run([sys.executable, "-m", "exoma.install", "--uninstall", "--apply"],
                              cwd=home, env=env, capture_output=True, encoding="utf-8", check=True,
                              stdin=subprocess.DEVNULL, timeout=30, **no_console()).stdout

    report = uninstall()
    backups = mode.parent / "backups"
    receipt, = backups.glob("*/install_receipt.json")
    undo = f"exoma install --rollback {receipt.parent.name} --apply"
    assert_true(not mode.exists() and undo in report, f"uninstall names its own receipt: {report}")
    empty = uninstall()
    assert_true("--rollback" not in empty and list(backups.iterdir()) == [receipt.parent],
                f"an empty uninstall must not offer to undo the previous one: {empty}")
    with patch.object(rollback_mod, "HOME", home):
        assert_true(_run_quiet(receipt.parent.name, True)[0] == 0 and mode.read_bytes() == b'{}\n',
                    "the advertised rollback restores the uninstalled mode file")


def _check_provider_journal_rollback(root: Path) -> None:
    from exoma.installer.provider_update import write_journal

    home, restored, created = _rollback_fixture(root / "provider-journal")
    backups = home / ".claude" / "backups"
    newer = backups / "install_20260102_000000"
    journal = write_journal([{"action": "update"}], newer)
    with patch.object(rollback_mod, "HOME", home):
        code, output = _run_quiet(newer.name, True)
        assert_true(code == 1 and journal.name in output and "older build" not in output and created.exists(),
                    f"an explicit journal ID must not undo an older install: {output}")
        legacy = newer / "old-backup"
        legacy.write_bytes(b"original")
        code, output = _run_quiet(None, True)
        assert_true(code == 1 and "by hand" in output and created.exists(),
                    f"a journal alongside unknown backups must not be skipped: {output}")
        legacy.unlink()
        code, output = _run_quiet(None, True)
        assert_true(code == 0 and journal.name in output and journal.is_file() and not created.exists()
                    and restored.read_bytes() == b"original content",
                    f"default rollback skips only the provider journal and restores the install: {output}")


def _test_installer_rollback_receipt() -> None:
    original_home = rollback_mod.HOME
    original_mode_file = rollback_mod._MODE_FILE
    root = Path(tempfile.mkdtemp(prefix="aw-inst-rb-"))
    try:
        _check_rollback_recovery(root)
        _check_generated_rollback(root)
        _check_uninstall_undo(root)
        _check_provider_journal_rollback(root)
        # Dry run: report everything, write nothing.
        home, restored, created = _rollback_fixture(root / "dry")
        rollback_mod.HOME = home
        code, _output = _run_quiet(None, False)
        assert_true(
            code == 0
            and restored.read_text(encoding="utf-8") == "installed content"
            and created.exists(),
            "a dry-run rollback must report cleanly and change nothing",
        )

        # Apply: the backed-up file comes back, the created file goes away.
        code, _output = _run_quiet(None, True)
        assert_true(
            code == 0
            and restored.read_text(encoding="utf-8") == "original content"
            and not created.exists(),
            "an applied rollback must restore backups and delete created files",
        )

        # A destination edited since the install must abort the WHOLE rollback.
        home, restored, created = _rollback_fixture(root / "edited")
        rollback_mod.HOME = home
        restored.write_text("hand edited after install", encoding="utf-8")
        code, output = _run_quiet(None, True)
        assert_true(
            code == 2 and "ABORTED" in output,
            "an edited destination must refuse the rollback, not overwrite the edit",
        )
        assert_true(
            restored.read_text(encoding="utf-8") == "hand edited after install"
            and created.exists(),
            "a refused rollback must leave every file exactly as it found it",
        )

        # An unknown receipt schema is refused rather than replayed unverified.
        home, _restored, _created = _rollback_fixture(root / "schema")
        receipt_path = (
            home / ".claude" / "backups" / "install_20260101_000000" / "install_receipt.json"
        )
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["schema_version"] = 1
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        rollback_mod.HOME = home
        code, output = _run_quiet(None, True)
        assert_true(
            code == 1 and "unsupported receipt schema" in output,
            "an unsupported schema must be refused, never guessed at",
        )

        for invalid in (None, [], {"schema_version": 2}, {"schema_version": 2, "entries": {}},
                        {"schema_version": 2, "entries": [{"dest": str(_restored), "backup": [1]}]}):
            receipt_path.write_text(json.dumps(invalid), encoding="utf-8")
            code, output = _run_quiet(None, True)
            assert_true(code != 0 and "receipt" in output and _created.exists()
                        and _restored.read_text(encoding="utf-8") == "installed content",
                        f"invalid receipt refused without changing targets: {output}")

        # A pre-receipt backup dir can only be restored by hand; say so.
        home, _restored, _created = _rollback_fixture(root / "noreceipt")
        (
            home / ".claude" / "backups" / "install_20260101_000000" / "install_receipt.json"
        ).unlink()
        rollback_mod.HOME = home
        code, output = _run_quiet(None, True)
        assert_true(
            code == 1 and "no install_receipt.json" in output,
            "a backup dir without a receipt must be refused with manual instructions",
        )

        # _stored_only_command: the persisted intent mode, with a safe default.
        mode_file = root / "mode.json"
        rollback_mod._MODE_FILE = mode_file
        assert_true(
            rollback_mod._stored_only_command() is False,
            "no stored mode must read as auto-intent, the shipped default",
        )
        mode_file.write_text(json.dumps({"only_command": True}), encoding="utf-8")
        assert_true(
            rollback_mod._stored_only_command() is True,
            "a stored only_command=true must be honoured by later upgrades",
        )
        mode_file.write_text("not json", encoding="utf-8")
        assert_true(
            rollback_mod._stored_only_command() is False,
            "a corrupt mode file must fall back to the default, not crash the install",
        )
    finally:
        rollback_mod.HOME = original_home
        rollback_mod._MODE_FILE = original_mode_file
        shutil.rmtree(root, ignore_errors=True)


def _test_installer_drift_check() -> None:
    root = Path(tempfile.mkdtemp(prefix="aw-inst-check-"))
    try:
        template = {
            "model": "workflow-default",
            "hooks": {
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": 'powershell -NoProfile -ExecutionPolicy Bypass '
                                '-File "C:\\Users\\x\\.claude\\hooks\\session-bind.ps1"',
                            }
                        ]
                    }
                ]
            },
        }
        src = root / "settings.template.json"
        src.write_text(json.dumps(template, indent=2), encoding="utf-8")

        missing_dest = root / "missing" / "settings.json"
        assert_true(
            _settings_would_change(src, missing_dest, False) is True,
            "a missing settings.json is drift — an install would create it",
        )

        # A dest already matching the template. This template carries no {{HOOK_BASH}}, so
        # the renderer leaves it as written on every OS.
        current_dest = root / "settings.json"
        current_dest.write_text(json.dumps(template, indent=2), encoding="utf-8")
        assert_true(
            _settings_would_change(src, current_dest, False) is False,
            "a settings.json already carrying the shipped keys and hooks is not drift",
        )

        for hooks in (["user-hook"], None, "legacy"):
            current_dest.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
            plan = Plan()
            _install_settings(src, current_dest, plan, True, root / "backup")
            merged = json.loads(current_dest.read_text(encoding="utf-8"))
            assert_true(merged == {"hooks": hooks, "model": "workflow-default"},
                        f"keep unfamiliar hooks while merging unrelated settings: {merged}")
            assert_true(any("hooks" in warning for warning in plan.warnings)
                        and _settings_would_change(src, current_dest, False),
                        "hooks that cannot be registered must warn and count as drift")

        broken_dest = root / "broken.json"
        broken_dest.write_text("{not json", encoding="utf-8")
        assert_true(
            _settings_would_change(src, broken_dest, False) is True,
            "an unparseable settings.json must count as drift, not as clean",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _seed_fixture(root: Path) -> Path:
    """A data dir with no seed yet, beside a copy of the shipped example."""
    from exoma.config.settings import PROVIDER_EXAMPLE_FILE

    (root / "config").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(PROVIDER_EXAMPLE_FILE, root / "config" / "second_agent.example.json")
    return root / "config" / "second_agent.seed.json"


def _point_seed_at(install_mod, root: Path):
    """Point the installer's seed and example at `root`; returns the originals."""
    original = install_mod.SEED_DIR, install_mod.EXAMPLE_FILE
    install_mod.SEED_DIR = root / "config"
    install_mod.EXAMPLE_FILE = root / "config" / "second_agent.example.json"
    return original


@contextlib.contextmanager
def _seed_repo(stdin_text: str | None = None):
    """install's seed location pointed at a temp dir, with stdin optionally a fake tty.

    The globals are patched rather than EXOMA_HOME because `_seed_second_agent_config`
    reads them at call time, and a test that relied on the environment instead would seed
    the real data directory the first time that resolution changed.
    """
    import sys

    from exoma import install as install_mod

    root = Path(tempfile.mkdtemp()) / "repo"
    dest = _seed_fixture(root)
    original_root, original_stdin = _point_seed_at(install_mod, root), sys.stdin
    if stdin_text is not None:

        class _Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        sys.stdin = _Tty(stdin_text)
    from exoma.core.provider import model_catalog

    # The model menu is the live catalog; a test reads the bundled shortlist, the same on
    # every machine whatever provider CLIs are installed.
    live, model_catalog.LIVE_ENABLED = model_catalog.LIVE_ENABLED, False
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            yield install_mod, dest
    finally:
        model_catalog.LIVE_ENABLED = live
        install_mod.SEED_DIR, install_mod.EXAMPLE_FILE = original_root
        sys.stdin = original_stdin
        shutil.rmtree(root.parent, ignore_errors=True)


def _test_installer_seeds_second_agent_config() -> None:
    """The seed is rebuilt every run; the selection is kept, the rest follows the example."""
    with _seed_repo() as (install_mod, dest):
        plan = Plan()
        install_mod._seed_second_agent_config(plan, True, "codex", "gpt-5.6-sol")
        written = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(
            written["provider"] == "codex"
            and written["default_model"] == "gpt-5.6-sol"
            and written["provider_command"] == "codex",
            "--provider/--model must land in the seeded config",
        )
        assert_true(
            written["routes"]["explore"]["model"] == "gpt-5.6-sol"
            and written["routes"]["sweep"]["model"] is None,
            "the pin follows the selectable routes and leaves sweep alone",
        )
        assert_true(
            "probe_timeout_seconds" in written,
            "the seed is built on the example, so its other keys are inherited",
        )

    with _seed_repo() as (install_mod, dest):
        # A previous seed from an older release: its selection survives, its other keys do not.
        dest.write_text(
            '{"provider": "codex", "default_model": "mine", "stale_knob": 1, '
            '"routes": {"plan": {"model": "planner"}}}',
            "utf-8",
        )
        install_mod._seed_second_agent_config(Plan(), True, None, None)
        written = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(
            written["provider"] == "codex"
            and written["default_model"] == "mine"
            and written["routes"]["plan"]["model"] == "planner"
            and written["routes"]["explore"]["model"] == "mine",
            f"the previous seed's selection is carried onto the new example: {written}",
        )
        assert_true(
            "stale_knob" not in written and "probe_timeout_seconds" in written,
            "everything but the selection is rebuilt from the example, so nothing stale survives",
        )
        install_mod._seed_second_agent_config(Plan(), True, "codex", "gpt-5.6-sol")
        assert_true(
            json.loads(dest.read_text(encoding="utf-8"))["default_model"] == "gpt-5.6-sol",
            "flags override the previous selection",
        )

    with _seed_repo() as (install_mod, dest):
        # The retired tool-level file: renamed aside, never read into the seed.
        legacy = dest.parent / "second_agent.json"
        legacy.write_text('{"provider": "opencode", "default_model": "opencode/mimo-v2.5-free"}', "utf-8")
        plan = Plan()
        install_mod._seed_second_agent_config(plan, True, None, None)
        assert_true(
            not legacy.exists() and (dest.parent / "second_agent.json.retired").exists(),
            "the old config/second_agent.json is retired by --apply",
        )
        assert_true(
            "mimo" not in dest.read_text(encoding="utf-8"),
            "the retired selection must not be carried into the seed — it is the stale state",
        )
        assert_true(
            any("mimo" in warning and "retired" in warning for warning in plan.warnings),
            f"and the user is told what was not carried over: {plan.warnings}",
        )

    with _seed_repo() as (install_mod, dest):
        plan = Plan()
        install_mod._seed_second_agent_config(plan, False, "codex", None)
        assert_true(not dest.exists(), "a dry run plans the seed but writes nothing")

    _check_omp_seed_models()


def _check_omp_seed_models() -> None:
    with _seed_repo() as (install_mod, dest):
        plan = Plan()
        with patch("exoma.core.provider.model_catalog.lookup") as lookup:
            install_mod._seed_second_agent_config(plan, False, "omp", "fixture/preview", host="claude")
            lookup.assert_not_called()
        seed = dest.parent / install_mod.seed_name("claude")
        assert_true(not seed.exists() and any(Path(target) == seed and "fixture/preview" in detail
                                             for _, target, detail in plan.actions),
                    "a dry run previews the explicit OMP model without writing its seed")

    with _seed_repo() as (install_mod, dest):
        original = {
            "provider": "omp", "default_model": "fixture/original", "effort": "high",
            "routes": {"plan": {"model": "fixture/planner"}},
        }
        dest.write_text(json.dumps(original), encoding="utf-8")
        legacy = dest.parent / "second_agent.json"
        legacy.write_text('{"provider": "codex", "default_model": "old"}', encoding="utf-8")
        before = {p.name: p.read_bytes() for p in dest.parent.iterdir()}
        for apply in (False, True):
            for model in (None, "", " \t "):
                try:
                    install_mod._seed_second_agent_config(Plan(), apply, "omp", model)
                except ValueError as exc:
                    assert_true("--model" in str(exc), "a missing OMP model names the fixing flag")
                else:
                    raise AssertionError("an explicit OMP provider must not inherit an omitted model")
                assert_true(before == {p.name: p.read_bytes() for p in dest.parent.iterdir()},
                            "an invalid selection neither replaces the seed nor retires the legacy file")
        try:
            install_mod._seed_second_agent_config(Plan(), True, asked=("omp", " ", None))
        except ValueError:
            pass
        else:
            raise AssertionError("a blank OMP prompt answer must not be saved")
        assert_true(before == {p.name: p.read_bytes() for p in dest.parent.iterdir()},
                    "a rejected prompt answer makes no partial seed or retirement write")

        install_mod._seed_second_agent_config(Plan(), True, None, None, host="claude")
        host_seed = dest.parent / install_mod.seed_name("claude")
        written = json.loads(host_seed.read_text(encoding="utf-8"))
        assert_true(written["provider"] == "omp" and written["default_model"] == "fixture/original"
                    and written["effort"] == "high"
                    and written["routes"]["plan"]["model"] == "fixture/planner",
                    "an unchanged OMP choice inherits the shared model, effort and route picks")
        install_mod._seed_second_agent_config(Plan(), True, "omp", "fixture/replacement", host="claude")
        written = json.loads(host_seed.read_text(encoding="utf-8"))
        assert_true(written["default_model"] == "fixture/replacement"
                    and written["routes"]["plan"]["model"] == "fixture/replacement",
                    "an explicit OMP model replaces the old model and its route overrides")


def _test_installer_seed_is_non_interactive_without_a_tty() -> None:
    """CI and tools/e2e run install.py with no stdin; a prompt there would hang the run."""
    import sys

    from exoma import install as install_mod

    root = Path(tempfile.mkdtemp()) / "repo"
    dest = _seed_fixture(root)
    original_root, original_stdin = _point_seed_at(install_mod, root), sys.stdin
    sys.stdin = io.StringIO("2\n1\n")  # readable, but isatty() is False
    try:
        plan = Plan()
        with contextlib.redirect_stdout(io.StringIO()):
            install_mod._seed_second_agent_config(plan, True, None, None)
        assert_true(
            dest.read_text(encoding="utf-8")
            == (root / "config" / "second_agent.example.json").read_text("utf-8"),
            "without a tty the example is copied verbatim, and stdin is not consumed",
        )
        # The second run reads that verbatim copy back as a previous selection and rebuilds
        # it through _second_agent_config. An example that has fallen behind the canonical
        # shape (a route or key the rebuild adds) turns every re-install into a `replace`.
        plan = Plan()
        with contextlib.redirect_stdout(io.StringIO()):
            install_mod._seed_second_agent_config(plan, True, None, None)
        verbs = [verb for verb, target, _ in plan.actions if Path(target) == dest]
        assert_true(
            verbs == ["same"],
            f"re-seeding from the verbatim example is a no-op, so re-install stays idempotent: {verbs}",
        )
    finally:
        install_mod.SEED_DIR, install_mod.EXAMPLE_FILE = original_root
        sys.stdin = original_stdin
        shutil.rmtree(root.parent, ignore_errors=True)


def _provider_menu_choice(provider: str) -> int:
    from exoma.config.providers import bundled_providers

    return sorted(bundled_providers()).index(provider) + 1


def _seed_from_answers(install_mod, previous=None, plan=None):
    """What main() does from a terminal: ask, then seed with the answer."""
    asked = install_mod._prompt_second_agent(None, previous)
    install_mod._seed_second_agent_config(plan or Plan(), True, None, None, asked=asked)
    return asked


def _test_installer_seed_prompt_answers() -> None:
    """Every answer the picker accepts, including the two ways of declining."""
    with _seed_repo(f"{_provider_menu_choice('codex')}\n1\n\n") as (install_mod, dest):
        _seed_from_answers(install_mod)
        written = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(
            written["provider"] == "codex" and written["default_model"] == "gpt-5.6-sol",
            "picking a provider then a model writes both",
        )

    with _seed_repo(f"{_provider_menu_choice('opencode')}\n\n") as (install_mod, dest):
        _seed_from_answers(install_mod)
        written = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(
            written["provider"] == "opencode" and written["default_model"] is None,
            "a blank model leaves the pin unset so the CLI keeps its own default",
        )

    with _seed_repo(f"{_provider_menu_choice('opencode')}\nopencode/not-on-the-menu\n") as (install_mod, dest):
        plan = Plan()
        _seed_from_answers(install_mod, plan=plan)
        assert_true(
            json.loads(dest.read_text(encoding="utf-8"))["default_model"]
            == "opencode/not-on-the-menu",
            "the shortlist is a picker, not the set of models that exist",
        )
        assert_true(
            any("model catalog" in warning for warning in plan.warnings),
            "an unlisted pin is accepted with a warning, not silently",
        )

    for answer, label in (("\n", "a blank provider"), ("", "stdin ending mid-prompt")):
        with _seed_repo(answer) as (install_mod, dest):
            _seed_from_answers(install_mod)
            assert_true(
                dest.read_text(encoding="utf-8")
                == (dest.parent / "second_agent.example.json").read_text("utf-8"),
                f"{label} declines the question and falls back to the example",
            )

    # Asked on every terminal install: the previous selection is each step's default.
    from exoma.core.provider.model_catalog import catalog_static

    codex_models = catalog_static("codex")["models"]
    with_effort = next(m for m in codex_models if m.get("efforts"))
    effort = with_effort["efforts"][-1]
    index = codex_models.index(with_effort) + 1
    with _seed_repo(f"{_provider_menu_choice('codex')}\n{index}\n{len(with_effort['efforts'])}\n") as (install_mod, dest):
        _seed_from_answers(install_mod)
        written = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(written["default_model"] == with_effort["id"] and written["effort"] == effort,
                    f"a picked effort is written into the seed: {written.get('effort')}")
        previous = install_mod._seed_selection(dest)
        assert_true(previous["effort"] == effort, "the seed's effort is part of its selection")
    with _seed_repo("\n\n\n") as (install_mod, dest):
        asked = install_mod._prompt_second_agent(None, previous)
        assert_true(asked == ("codex", with_effort["id"], effort),
                    f"Enter at every step keeps provider, model and effort: {asked}")
    with _seed_repo(f"{_provider_menu_choice('opencode')}\n\n") as (install_mod, dest):
        asked = install_mod._prompt_second_agent(None, previous)
        assert_true(asked == ("opencode", None, None),
                    f"another provider does not inherit the old model or effort: {asked}")

    # A pin the catalog does not list has no effort menu: Enter keeps its stored effort,
    # as --no-input does; changing the model drops it.
    custom = {"provider": "codex", "model": "codex-custom-unlisted", "effort": "high", "routes": {}}
    with _seed_repo("\n\n") as (install_mod, dest):
        asked = install_mod._prompt_second_agent(None, custom)
        assert_true(asked == ("codex", "codex-custom-unlisted", "high"),
                    f"Enter keeps an unlisted model's effort: {asked}")
    with _seed_repo("\nanother-unlisted\n") as (install_mod, dest):
        asked = install_mod._prompt_second_agent(None, custom)
        assert_true(asked == ("codex", "another-unlisted", None),
                    f"a different unlisted model starts without the old effort: {asked}")

    # Ctrl+C at a question stops the install; it is not an empty answer.
    with _seed_repo() as (install_mod, dest), patch("builtins.input", side_effect=KeyboardInterrupt):
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                install_mod._prompt_second_agent(None, custom)
        except install_mod.InstallInterrupted:
            pass
        else:
            raise AssertionError("Ctrl+C at a question raises InstallInterrupted")

    _check_omp_prompt_models()
    _check_second_agent_asked_once()


def _check_omp_prompt_models() -> None:
    from exoma.core.provider import model_catalog

    omp = _provider_menu_choice("omp")
    with _seed_repo(f"{omp}\nfixture/manual\n") as (install_mod, dest):
        _seed_from_answers(install_mod)
        written = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(written["provider"] == "omp" and written["default_model"] == "fixture/manual",
                    "an empty OMP catalog still accepts a manually typed model")

    for answer in (f"{omp}\n\n", f"{omp}\n \t \n", f"{omp}\n"):
        with _seed_repo(answer) as (install_mod, dest):
            try:
                _seed_from_answers(install_mod)
            except ValueError as exc:
                assert_true("--model" in str(exc), "a blank OMP model gives an actionable error")
            else:
                raise AssertionError("blank input or EOF must not select OMP without a model")
            assert_true(not dest.exists(), "declining the required OMP model writes no seed")

    previous = {"provider": "omp", "model": "fixture/kept", "effort": "high", "routes": {}}
    with _seed_repo("\n\n") as (install_mod, _dest):
        answer = install_mod._prompt_second_agent(None, previous)
        assert_true(answer == ("omp", "fixture/kept", "high"),
                    "an empty catalog can keep an existing OMP model and effort")

    entry = {"id": "fixture/live", "efforts": ["off", "high"]}
    listing = {"models": [entry], "source": "live"}
    with _seed_repo(f"{omp}\n1\n2\n") as (install_mod, dest), \
            patch.object(model_catalog, "catalog", return_value=listing), \
            patch.object(model_catalog, "lookup", return_value=entry):
        _seed_from_answers(install_mod)
        written = json.loads(dest.read_text(encoding="utf-8"))
        assert_true(written["default_model"] == "fixture/live" and written["effort"] == "high",
                    "the live OMP model menu saves its model and selected thinking level")


def _check_second_agent_asked_once() -> None:
    """Several hosts get one second-agent question, and its answer seeds every one of them;
    a warning the seeds share is reported once."""
    hosts = ("claude", "codex", "opencode")
    args = SimpleNamespace(only_command=False, with_e2e=True, agy_permissions=True,
                           update_providers=True, provider=None, model=None)
    with _seed_repo(f"{_provider_menu_choice('codex')}\n1\n\n") as (install_mod, dest):
        real_prompt = install_mod._prompt_second_agent
        calls = []

        def counted(host=None, previous=None):
            calls.append(host)
            return real_prompt(host, previous)

        with patch.object(install_mod, "_resolve_hosts", lambda *a, **k: hosts), \
                patch.object(install_mod, "_prompt_second_agent", counted):
            chosen, asked = install_mod._ask_choices(args, None, True, Plan(), True, True)
        assert_true(len(calls) == 1 and calls[0] == "claude/codex/opencode",
                    f"one question for every chosen host: {calls}")
        answers = {asked.get(host) for host in chosen}
        assert_true(len(answers) == 1 and next(iter(answers))[0] == "codex",
                    f"every host gets the same answer: {asked}")

        plan = Plan()
        for host in chosen:
            install_mod._seed_second_agent_config(plan, True, None, None, host=host, asked=asked[host])
        seeded = {host: json.loads((install_mod.SEED_DIR / install_mod.seed_name(host)).read_text(encoding="utf-8"))
                  for host in chosen}
        assert_true({(s["provider"], s["default_model"]) for s in seeded.values()}
                    == {(answers.pop()[0], seeded["claude"]["default_model"])},
                    f"each host's seed holds that answer: {seeded}")
        assert_true(len(plan.warnings) == len(set(plan.warnings)),
                    f"a warning the seeds share is reported once: {plan.warnings}")


def _test_installer_asks_every_choice() -> None:
    """From a terminal the host picker takes any combination and keeps the last choice on
    Enter; a stored choice no longer skips it. --no-input asks nothing."""
    import os
    import subprocess
    import sys

    from exoma import install as install_mod

    for answer, default, expected in (
        ("1,3\n", ("claude",), ("claude", "codex")),
        ("codex opencode\n", ("claude",), ("codex", "opencode")),
        ("5\n", ("claude",), ("omp",)),
        ("6\n", ("claude",), install_mod.HOSTS),
        ("\n", ("claude", "codex"), ("claude", "codex")),
        ("9\n", ("agy",), ("agy",)),
    ):
        with _seed_repo(answer):
            got = install_mod._prompt_hosts(default)
        assert_true(got == expected, f"host answer {answer!r}: {got} != {expected}")

    with _seed_repo("3\n"), patch.object(install_mod, "_stored_hosts", return_value=("claude",)):
        assert_true(install_mod._resolve_hosts(None, True, Plan(), ask=True) == ("codex",),
                    "a stored host choice is offered, not silently reused")
    with patch.object(install_mod, "_stored_hosts", return_value=("claude", "codex")):
        assert_true(install_mod._resolve_hosts(None, True, Plan(), ask=False) == ("claude", "codex"),
                    "without asking, the stored choice stands")
    for answer, default, expected in (("\n", True, True), ("n\n", True, False), ("y\n", False, True)):
        with _seed_repo(answer):
            assert_true(install_mod._ask_yes_no("q?", default) is expected, f"yes/no {answer!r}")

    with tempfile.TemporaryDirectory(prefix="exoma-no-input-") as tmp:
        root = Path(tmp)
        env = dict(os.environ, AGENT_HOME=tmp, EXOMA_HOME=str(root / "data"),
                   EXOMA_MODEL_CATALOG="static",
                   PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))

        def run_install(*flags):
            return subprocess.run([sys.executable, "-m", "exoma.install", "claude", "--no-input", *flags],
                                  cwd=tmp, env=env, text=True, capture_output=True,
                                  stdin=subprocess.DEVNULL, timeout=120, **no_console())

        def files():
            return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

        result = run_install()
        assert_true(result.returncode == 0 and "Which" not in result.stdout,
                    f"--no-input installs without asking: {result.stdout[-400:]}{result.stderr[-400:]}")

        seed = root / "data/config" / install_mod.seed_name("claude")
        seed.parent.mkdir(parents=True, exist_ok=True)
        seed.write_text('{"provider": "omp", "default_model": "fixture/previous"}', encoding="utf-8")
        legacy = seed.parent / "second_agent.json"
        legacy.write_text('{"provider": "codex", "default_model": "old"}', encoding="utf-8")
        for model_flag in ((), ("--model", ""), ("--model", " \t ")):
            before = files()
            result = run_install("--provider", "omp", *model_flag)
            assert_true(result.returncode == 2 and "--model" in result.stdout and "omp models" in result.stdout,
                        f"missing OMP model explains how to find and supply a selector: {result.stdout}")
            assert_true(files() == before, "invalid OMP flags write no config, receipt or retired seed")

        # A stored invalid choice must also fail before the install touches any files.
        # A shared seed matters only when the host has no seed of its own.
        seed.write_text('{"provider": "omp", "default_model": " "}', encoding="utf-8")
        before = files()
        result = run_install()
        assert_true(result.returncode == 2 and "--model" in result.stdout and files() == before,
                    f"an invalid stored OMP choice aborts without partial writes: {result.stdout}")
        seed.unlink()
        shared = seed.parent / "second_agent.seed.json"
        shared.write_text('{"provider": "omp", "default_model": null}', encoding="utf-8")
        before = files()
        result = run_install()
        assert_true(result.returncode == 2 and "--model" in result.stdout and files() == before,
                    f"an invalid inherited OMP choice aborts before writes: {result.stdout}")

        result = run_install("--provider", "omp", "--model", "fixture/explicit")
        assert_true(result.returncode == 0 and "Which" not in result.stdout,
                    f"--no-input installs without asking: {result.stdout[-400:]}{result.stderr[-400:]}")
        written = json.loads(seed.read_text(encoding="utf-8"))
        assert_true(written["provider"] == "omp" and written["default_model"] == "fixture/explicit",
                    "an explicit OMP model overrides an invalid inherited seed and installs successfully")

        _check_claude_config_dir_warning(Path(tmp), env)


def _check_claude_config_dir_warning(home: Path, env: dict) -> None:
    """#15: Claude Code reads CLAUDE_CONFIG_DIR, Exoma installs into <home>/.claude. `home` holds
    a claude install. Every surface warns, and no status or exit code changes."""
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch

    from exoma.installer.method import claude_config_dir_notice

    installed, other = home / ".claude", home / "claude-work"
    with patch.dict(os.environ):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        assert_true(claude_config_dir_notice(home) is None, "unset is the default folder")
        same = ["", "  ", str(installed), str(installed) + os.sep, str(home / "x" / ".." / ".claude")]
        if os.name == "nt":
            same += [str(installed).upper(), installed.as_posix()]
        link = home / "claude-link"
        try:
            link.symlink_to(installed, target_is_directory=True)
            same.append(str(link))
        except OSError:
            pass  # Windows without the symlink privilege
        for value in same:
            os.environ["CLAUDE_CONFIG_DIR"] = value
            assert_true(claude_config_dir_notice(home) is None, f"{value!r} is the installed folder")
        for value in (str(other), "~/.claude"):
            os.environ["CLAUDE_CONFIG_DIR"] = value
            notice = claude_config_dir_notice(home) or ""
            assert_true(value in notice and str(installed) in notice, f"{value!r} names both folders: {notice!r}")
        os.environ.update(CLAUDE_CONFIG_DIR=str(installed), AGENT_HOME=str(home / "elsewhere"))
        assert_true(claude_config_dir_notice() is not None, "compared with the folder AGENT_HOME installs into")

    project = home / "project"
    project.mkdir()
    commands = {
        "dry run": ["exoma.install", "claude", "--no-input", "--dry-run"],
        "check": ["exoma.install", "--check"],
        "doctor": ["exoma", "doctor", "--work-dir", str(project)],
        "other host": ["exoma.install", "codex", "--no-input", "--dry-run"],
    }

    def run(job: tuple[str, bool]) -> tuple[int, str]:
        name, custom = job
        child = {key: value for key, value in env.items() if key != "CLAUDE_CONFIG_DIR"}
        if custom:
            child["CLAUDE_CONFIG_DIR"] = str(other)
        done = subprocess.run([sys.executable, "-m", *commands[name]], cwd=project, env=child, text=True,
                              encoding="utf-8", errors="replace", capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=120, **no_console())
        return done.returncode, done.stdout

    jobs = [(name, custom) for name in commands for custom in (False, True)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        seen = dict(zip(jobs, pool.map(run, jobs)))
    for name in commands:
        (plain_code, plain), (code, output) = seen[name, False], seen[name, True]
        assert_true("CLAUDE_CONFIG_DIR" not in plain, f"{name}: no warning when unset")
        assert_true(("CLAUDE_CONFIG_DIR is" in output) is (name != "other host"), f"{name}: {output[-600:]}")
        assert_true(code == plain_code, f"{name}: the exit code is unchanged ({plain_code} to {code})")
    before, after = (json.loads(seen["doctor", custom][1]) for custom in (False, True))
    before, after = (report.get("meta") or report for report in (before, after))
    assert_true(before["status"] == after["status"], "doctor's status is unchanged")
    assert_true(not other.exists(), "nothing is written to the other folder")


def _test_installer_seed_reports_unenforced_provider() -> None:
    """Choosing a provider with no read-only boundary has to say so at selection time."""
    from exoma.config.providers import bundled_providers, provider_boundary

    unenforced = [p for p in bundled_providers() if provider_boundary(p)["reads"] == "unbounded"]
    assert_true(
        bool(unenforced),
        "fixture assumption: at least one bundled provider enforces no read boundary",
    )
    with _seed_repo() as (install_mod, _dest):
        plan = Plan()
        install_mod._seed_second_agent_config(plan, True, unenforced[0], None)
        assert_true(
            any("enforces no read-only boundary" in warning for warning in plan.warnings),
            f"the missing boundary must be named while the choice is being made: {plan.warnings}",
        )
        assert_true(
            not any("OPT_IN" in warning for warning in plan.warnings),
            f"no opt-in variable is asked for: {plan.warnings}",
        )


def _check_uv_refresh_chromium() -> None:
    from exoma.core.evidence.e2e import preflight
    from exoma.core.evidence.e2e.runner import _AGENT_ROOT, _child_env
    from exoma.core.jobs import job_manager

    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp).resolve()
        jobs = data / "jobs"
        jobs.mkdir()
        reservation = jobs / ".update-reservation.json"
        operation = data / "updates" / "installation" / "operation"
        operation.mkdir(parents=True)
        request = {"token": "fixture-owner", "operation_id": operation.name,
                   "reservation": str(reservation), "prefix": sys.prefix,
                   "package": ["/bin/uv", "tool", "upgrade", "exoma"]}
        reservation.write_text(json.dumps({"token": request["token"], "operation": str(operation)}))
        state = {"operation_id": operation.name, "phase": "install"}
        (operation / "state.json").write_text(json.dumps(state))
        path = operation / "request.json"
        path.write_text(json.dumps(request))
        with patch.object(job_manager, "JOB_DIR", jobs), patch.object(job_manager, "DATA_DIR", data), \
             patch.dict(os.environ, WORKFLOW_UPDATE_OWNER="fixture-owner", PLAYWRIGHT_BROWSERS_PATH="cache"), \
             patch.object(preflight, "installed_playwright", return_value="1.65.2") as driver, \
             patch.object(settings_mod, "_probe_update_chromium") as probe, \
             patch.object(settings_mod, "_install_chromium", return_value=None) as provision:
            for change in ({"token": "unrelated"}, {"prefix": tmp}, {"operation_id": "other"},
                           {"package": ["/bin/pipx", "upgrade", "exoma"]}):
                path.write_text(json.dumps({**request, **change}))
                assert_true(settings_mod._refresh_uv_chromium(Plan()) is None, "only the active uv target qualifies")
            path.write_text(json.dumps(request))
            (operation / "state.json").write_text(json.dumps({**state, "phase": "check"}))
            settings_mod._refresh_uv_chromium(Plan())
            (operation / "state.json").write_text(json.dumps(state))
            driver.return_value = None
            settings_mod._refresh_uv_chromium(Plan())
            probe.assert_not_called()
            provision.assert_not_called()

            driver.return_value = "1.60.0"
            probe.return_value = (0, "")
            settings_mod._refresh_uv_chromium(Plan())
            provision.assert_not_called()
            driver.return_value = "1.65.2"
            probe.side_effect = [(2, "missing shell"), (0, "")]
            assert_true(settings_mod._refresh_uv_chromium(Plan()) is None, "cold cache repaired then probed")
            assert_true(provision.call_count == 1 and provision.call_args.kwargs["update_env"]["PLAYWRIGHT_BROWSERS_PATH"]
                        == str((_AGENT_ROOT / "cache").resolve()), "repair uses the player's relative cache")
            probe.side_effect = [(1, "system library unavailable")]
            assert_true("system library unavailable" in settings_mod._refresh_uv_chromium(Plan())
                        and provision.call_count == 1, "other launch faults do not trigger another download")
            provision.return_value = "offline"
            probe.side_effect = [(2, "missing"), (2, "missing"), (0, "")]
            assert_true(settings_mod._refresh_uv_chromium(Plan()) == "offline", "failed download fails refresh")
            provision.return_value = None
            assert_true(settings_mod._refresh_uv_chromium(Plan()) is None, "download can be retried")

            with patch.dict(os.environ, XDG_CACHE_HOME=str(data / "xdg-cache")):
                os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
                probe.side_effect = [(2, "missing shell"), (0, "")]
                assert_true(settings_mod._refresh_uv_chromium(Plan()) is None, "cold XDG cache repaired")
                repair_env = provision.call_args.kwargs["update_env"]
                player_env = _child_env(str(_AGENT_ROOT))
                for env in (repair_env, player_env):
                    assert_true("PLAYWRIGHT_BROWSERS_PATH" not in env
                                and env.get("XDG_CACHE_HOME") == str(data / "xdg-cache"),
                                "refresh and playback share the Linux default cache location")


def _test_installer_e2e_deps_are_opt_in() -> None:
    """--with-e2e installs the Playwright extra then its browser; without it, nothing runs.

    `subprocess` is replaced on the settings module only, so no pip or browser download can
    happen whatever the assertions decide.
    """
    _check_uv_refresh_chromium()
    shipped = settings_mod.E2E_REQUIREMENTS_FILE
    body = [line for line in shipped.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    assert_true(
        len(body) == 1 and re.match(r"^playwright==\d+\.\d+\.\d+$", body[0]),
        f"the shipped extra pins exactly one playwright version: {body}",
    )

    root = Path(tempfile.mkdtemp(prefix="aw-inst-e2e-"))
    calls: list[list[str]] = []
    failing: set[str] = set()

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        code = 1 if any(tool in argv for tool in failing) else 0
        return SimpleNamespace(returncode=code, stdout="", stderr="simulated failure" if code else "")

    original_root, original_subprocess = settings_mod.E2E_REQUIREMENTS_FILE, settings_mod.subprocess
    original_detect = settings_mod._detect_method
    settings_mod.E2E_REQUIREMENTS_FILE = root / "requirements-e2e.txt"
    settings_mod.subprocess = SimpleNamespace(run=fake_run)
    method = ["pip", None]
    settings_mod._detect_method = lambda: tuple(method)
    requirements = root / "requirements-e2e.txt"
    pip = [sys.executable, "-m", "pip", "install", "-r", str(requirements)]
    browser = [sys.executable, "-m", "playwright", "install", "chromium"]
    try:
        requirements.write_text("playwright==1.60.0\n", encoding="utf-8")

        plan = Plan()
        assert_true(settings_mod._install_deps(plan, True) is None, "no flag, no failure")
        assert_true(calls == [] and plan.actions == [], f"no flag, no extra: {calls} {plan.actions}")

        plan = Plan()
        settings_mod._install_deps(plan, False, True)
        targets = [target for verb, target, _ in plan.actions if verb == "run"]
        assert_true(calls == [], "a dry run executes nothing")
        assert_true(
            len(targets) == 2 and "requirements-e2e.txt" in targets[0] and targets[1].endswith("playwright install chromium"),
            f"a dry run plans pip, then the browser: {targets}",
        )

        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [pip, browser] and not plan.warnings and failure is None,
                    f"apply runs pip then the browser, same interpreter: {calls}")

        calls.clear()
        failing = {"pip"}
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [pip], f"a failed pip install skips the browser download: {calls}")
        assert_true(any("download skipped" in w for w in plan.warnings), f"and says so: {plan.warnings}")
        assert_true(failure and "simulated failure" in failure and "-m pip install playwright==1.60.0" in failure,
                    f"and returns the failure with the command that fixes it (the install exits 1): {failure}")

        calls.clear()
        failing = {"playwright"}
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [pip, browser] and any("playwright install chromium failed" in w for w in plan.warnings),
                    "a failed browser install is reported")
        assert_true(failure and "playwright install chromium failed" in failure, f"and fails the install: {failure}")

        # Field report: uv and pipx environments carry no pip, so `python -m pip` failed with
        # `No module named pip`. The package goes in through the manager that built the env.
        failing = set()
        calls.clear()
        method[:] = ["uv", "/bin/uv"]
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        uv_pip = ["/bin/uv", "pip", "install", "--python", sys.executable, "-r", str(requirements)]
        assert_true(calls == [uv_pip, browser] and failure is None, f"a uv tool install adds playwright with uv pip: {calls}")
        assert_true(any("uv tool install --reinstall --with playwright==1.60.0 exoma" in w for w in plan.warnings),
                    f"and names the command that keeps it across uv tool upgrade: {plan.warnings}")

        calls.clear()
        method[:] = ["pipx", "/bin/pipx"]
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [["/bin/pipx", "inject", "exoma", "playwright==1.60.0"], browser] and failure is None,
                    f"a pipx install injects playwright into Exoma's venv: {calls}")

        calls.clear()
        method[:] = ["pipx", None]
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [] and failure and "pipx is not on PATH" in failure and "pipx inject exoma" in failure,
                    f"a pipx env without pipx on PATH fails with the command to run: {failure}")

        calls.clear()
        method[:] = ["unknown", None]
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [] and failure and "ensurepip" in failure,
                    f"no pip, uv tool or pipx env fails with a way out: {failure}")

        # A dry run reports what would fail without failing (the install exits 0).
        plan = Plan()
        failure = settings_mod._install_deps(plan, False, True)
        assert_true(calls == [] and failure is None
                    and any("would fail" in w and "ensurepip" in w for w in plan.warnings),
                    f"a dry run warns that the install would fail, and does not fail: {failure} {plan.warnings}")
        assert_true(not any(t.endswith("playwright install chromium") for v, t, _ in plan.actions if v == "run"),
                    f"and plans no browser download behind a package that cannot install: {plan.actions}")

        # An empty pin file asks for nothing: a warning, not a failure.
        method[:] = ["pip", None]
        requirements.write_text("# nothing pinned\n", encoding="utf-8")
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [] and failure is None and plan.warnings,
                    f"an empty requirements file installs nothing and does not fail: {failure}")
        requirements.write_text("playwright==1.60.0\n", encoding="utf-8")

        method[:] = ["pip", None]
        calls.clear()
        requirements.unlink()
        plan = Plan()
        failure = settings_mod._install_deps(plan, True, True)
        assert_true(calls == [] and any("missing" in w for w in plan.warnings) and failure,
                    "a checkout without the file installs nothing and fails")
    finally:
        settings_mod.E2E_REQUIREMENTS_FILE = original_root
        settings_mod.subprocess = original_subprocess
        settings_mod._detect_method = original_detect
        shutil.rmtree(root, ignore_errors=True)


def _test_install_method_detection() -> None:
    """method.detect names the manager of the environment Exoma runs in, nothing else."""
    from unittest.mock import patch

    from exoma.installer import method as install_method

    root = Path(tempfile.mkdtemp(prefix="aw-inst-method-"))
    try:
        pipx_env = root / "pipx" / "venvs" / "exoma"
        pipx_env.mkdir(parents=True)
        (pipx_env / install_method.PIPX_METADATA).write_text("{}", encoding="utf-8")
        plain_env = root / "plain"
        plain_env.mkdir()
        with patch.object(install_method, "uv_tool", return_value=None), \
             patch.object(install_method.shutil, "which", return_value="/bin/pipx"):
            with patch.object(install_method.sys, "prefix", str(pipx_env)):
                assert_true(install_method.detect() == ("pipx", "/bin/pipx"), "a pipx env is pipx")
            with patch.object(install_method.sys, "prefix", str(plain_env)), \
                 patch.object(install_method, "has_pip", return_value=True):
                assert_true(install_method.detect() == ("pip", None), "pipx on PATH does not make a plain env pipx")
            with patch.object(install_method.sys, "prefix", str(plain_env)), \
                 patch.object(install_method, "has_pip", return_value=False):
                assert_true(install_method.detect() == ("unknown", None), "no pip and no manager is unknown")
        with patch.object(install_method, "uv_tool", return_value="/bin/uv"), \
             patch.object(install_method.sys, "prefix", str(pipx_env)):
            assert_true(install_method.detect() == ("uv", "/bin/uv"), "uv answers first")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _test_installer_check_reports_second_agent_default() -> None:
    """--check describes the seed without counting its absence as drift."""
    import exoma.installer.check as check_mod

    root = Path(tempfile.mkdtemp()) / "repo"
    dest = _seed_fixture(root)
    original_root = check_mod.SEED_DIR
    check_mod.SEED_DIR = root / "config"
    try:
        assert_true(
            check_mod._second_agent_state().startswith("NOT SET"),
            "a checkout that has never been seeded reports NOT SET",
        )
        dest.write_text('{"provider": "codex", "default_model": "gpt-5.5"}', "utf-8")
        assert_true(
            check_mod._second_agent_state() == "codex, model=gpt-5.5",
            "a seeded checkout reports the provider and model it selected",
        )
        dest.write_text("{not json", encoding="utf-8")
        assert_true(
            check_mod._second_agent_state().startswith("UNREADABLE"),
            "a config that no longer parses is the case this line exists to catch",
        )
    finally:
        check_mod.SEED_DIR = original_root
        shutil.rmtree(root.parent, ignore_errors=True)


def _test_provider_update() -> None:
    """--update-providers (DEC-057): to the stable release only, npm-global installs only,
    nothing changed while planning, each update verified, a failure named with its pin-back."""
    from exoma.core.provider import model_catalog, versions
    from exoma.installer import provider_update as pu

    with tempfile.TemporaryDirectory() as tmp:
        prefix = Path(tmp) / "npm"
        modules = prefix / "node_modules"
        (modules / "@openai" / "codex").mkdir(parents=True)
        (modules / "opencode-ai").mkdir()
        foreign = Path(tmp) / "brew" / "opencode"
        foreign.parent.mkdir()
        paths = {
            "codex": str(prefix / "codex.cmd"),
            "opencode": str(foreign),
            "npm": str(prefix / "npm.cmd"),
        }
        installed = {"codex": "codex-cli 0.150.0", "opencode": "1.10.0"}
        registry_has = {"@openai/codex@0.173.0", "opencode-ai@1.19.6"}
        calls: list[list[str]] = []
        forgotten: list[str] = []

        def run(args, timeout):
            calls.append(args)
            if args[1:] == ["root", "-g"]:
                return 0, f"{modules}\n", ""
            if args[1] == "view":
                return (0, args[2].rsplit("@", 1)[1] + "\n", "") if args[2] in registry_has else (1, "", "E404")
            if args[1] == "install" and "codex" in args[3]:
                installed["codex"] = "codex-cli 0.173.0"
                return 0, "", ""
            if args[1] == "install":
                return 1, "", "npm error EACCES: permission denied"
            raise AssertionError(f"unexpected call {args}")

        real = (pu.osutil.provider_callable, pu.osutil.resolve_exe, versions.read_version, versions.forget, model_catalog.forget, pu.osutil.IS_WINDOWS)
        try:
            # The Windows layout: <prefix>/node_modules, shims in <prefix>.
            pu.osutil.IS_WINDOWS = True
            pu.osutil.provider_callable = lambda name: (name in paths, paths.get(name, "missing"))
            pu.osutil.resolve_exe = lambda name: paths.get(name, name)
            fresh_reads: list[str] = []

            def read_version(command, fresh=False):
                if fresh:
                    fresh_reads.append(command)
                return installed.get(command)

            versions.read_version = read_version
            versions.forget = lambda command: forgotten.append(command)
            model_catalog.forget = lambda provider: forgotten.append(f"catalog:{provider}")

            def plan():
                return {e["provider"]: e for e in pu.plan_updates(run=run, getenv=lambda _k, d: d)}

            entries = plan()
            assert_true(entries["agy"]["action"] == "unsupported", f"agy declares no installer: {entries['agy']}")
            codex = entries["codex"]
            assert_true(
                codex["action"] == "update" and codex["argv"][1:] == ["install", "-g", "@openai/codex@0.173.0"],
                f"codex goes to its stable release, never latest: {codex}",
            )
            assert_true(codex["pin_back"] == "npm install -g @openai/codex@0.150.0", f"pin-back names the release before: {codex}")
            assert_true(
                entries["opencode"]["action"] == "skip" and "not npm's global" in entries["opencode"]["reason"],
                f"a CLI npm did not install is left to whoever did: {entries['opencode']}",
            )
            assert_true(not any(a[1] == "install" for a in calls), "planning installs nothing")
            assert_true(not forgotten, f"planning drops no cache, on disk or in memory: {forgotten}")
            assert_true(
                set(fresh_reads) == {"codex", "opencode"},
                f"planning reads each CLI on PATH fresh, past a day-old cached version: {fresh_reads}",
            )

            registry_has.discard("@openai/codex@0.173.0")
            assert_true(plan()["codex"]["action"] == "skip", "no stable release on the registry, no update")
            registry_has.add("@openai/codex@0.173.0")

            paths["opencode"] = str(prefix / "opencode.cmd")
            entries = plan()
            assert_true(entries["opencode"]["action"] == "update", f"an npm-global opencode is updated: {entries['opencode']}")
            forgotten.clear()
            done = {e["provider"]: e for e in pu.apply_updates(list(entries.values()), run=run)}
            assert_true(done["codex"]["result"] == "updated" and done["codex"]["after"] == "0.173.0", f"verified by --version: {done['codex']}")
            assert_true(
                done["opencode"]["result"] == "failed" and "EACCES" in done["opencode"]["error"]
                and done["opencode"]["pin_back"] == "npm install -g opencode-ai@1.10.0",
                f"a failed update is named with npm's error and its pin-back, the other still ran: {done['opencode']}",
            )
            assert_true(
                {"codex", "catalog:codex", "opencode", "catalog:opencode"} <= set(forgotten),
                f"each update drops the cached version and model listing: {forgotten}",
            )
            assert_true("result" not in done["agy"], "an unsupported provider is never run")
            assert_true(plan()["codex"]["action"] == "current", "a CLI on its stable release is current")

            from exoma.config.providers import PROVIDER_BUNDLES

            journal = pu.write_journal(list(done.values()), Path(tmp) / "backup")
            data = json.loads(journal.read_text(encoding="utf-8"))
            assert_true(len(data["providers"]) == len(PROVIDER_BUNDLES), f"the journal holds every provider: {data}")

            # POSIX: <prefix>/lib/node_modules, shims in <prefix>/bin; <prefix>/lib is no bin.
            pu.osutil.IS_WINDOWS = False
            modules = prefix / "lib" / "node_modules"
            (modules / "@openai" / "codex").mkdir(parents=True)
            (modules / "opencode-ai").mkdir()
            (prefix / "bin").mkdir()
            paths["codex"] = str(prefix / "bin" / "codex")
            paths["opencode"] = str(prefix / "lib" / "opencode")
            installed.update(codex="codex-cli 0.150.0", opencode="1.10.0")
            entries = plan()
            assert_true(entries["codex"]["action"] == "update", f"a shim in <prefix>/bin is npm's: {entries['codex']}")
            assert_true(
                entries["opencode"]["action"] == "skip",
                f"a CLI in <prefix>/lib is not npm's global bin: {entries['opencode']}",
            )
        finally:
            pu.osutil.provider_callable, pu.osutil.resolve_exe, versions.read_version, versions.forget, model_catalog.forget, pu.osutil.IS_WINDOWS = real
