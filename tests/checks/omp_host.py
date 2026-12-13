"""OMP native command gates through an isolated real installer and standalone hook."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.checks.support import assert_true, no_console

REPO = Path(__file__).resolve().parents[2]


def _test_omp_host_contract():
    with tempfile.TemporaryDirectory(prefix="exoma-omp-host-") as tmp:
        home = Path(tmp)
        root = home / "project"
        (root / ".workflow").mkdir(parents=True)
        env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp, "AGENT_HOME": tmp,
               "EXOMA_HOME": str(home / "data"), "PI_CONFIG_DIR": str(home / ".omp"),
               "PI_CODING_AGENT_DIR": str(home / ".omp" / "agent"), "PYTHONPATH": str(REPO / "src")}
        for name in ("OMP_PROFILE", "WORKFLOW_AGENT_ROLE"):
            env.pop(name, None)

        def install(*args):
            proc = subprocess.run([sys.executable, "-m", "exoma.install", *args, "--no-input"],
                                  cwd=home, env=env, text=True, capture_output=True,
                                  timeout=30, **no_console())
            assert_true(proc.returncode == 0, f"OMP installer {args}: {proc.stdout} {proc.stderr}")
            return proc.stdout

        install("omp", "--provider", "omp")
        agent = home / ".omp" / "agent"
        script = agent / "exoma" / "hooks" / "omp-host.py"
        assert_true(script.is_file() and (agent / "extensions" / "exoma.js").is_file(),
                    "OMP installation reaches its standalone hook and native extension")
        assert_true("READY" in install("--check"), "the isolated installation is drift-free")
        audit = subprocess.run([sys.executable, "-c",
            "from exoma.core.audit.bundle_integrity import _bundle_integrity; "
            "from exoma.config.settings import BUNDLE_CONFIG_DIR, BUNDLE_MANIFEST; "
            "import json; print(json.dumps(_bundle_integrity(BUNDLE_CONFIG_DIR, BUNDLE_MANIFEST)))"],
            cwd=home, env=env, text=True, capture_output=True, timeout=10, **no_console())
        assert_true(audit.returncode == 0, f"OMP bundle audit runs: {audit.stderr}")
        integrity = json.loads(audit.stdout)
        assert_true(integrity.get("hooks_installed") is not False,
                    "an OMP-only installation does not require absent Claude hook scripts")
        sid = "omp-host-test"

        def hook(event, role=None, **payload):
            proc = subprocess.run([sys.executable, str(script), event], input=json.dumps(
                {"session_id": sid, "cwd": str(root), **payload}), text=True, capture_output=True,
                env={**env, **({"WORKFLOW_AGENT_ROLE": role} if role else {})}, cwd=root,
                timeout=10, **no_console())
            assert_true(proc.returncode == 0, f"OMP hook {event}: {proc.stderr}")
            return json.loads(proc.stdout)

        first = hook("SessionStart")["context"]
        main = first.split("MAIN_SESSION_ID=")[1].splitlines()[0]
        assert_true(main in hook("SessionStart")["context"], "resume retains the main session")
        assert_true("Workflow Main Agent" in hook("System")["context"], "system context loads the installed contract")
        target = root / "app.py"
        for command in ("explore", "verify-browser", "verify"):
            hook("UserPromptSubmit", prompt=f"/skill:exoma-{command} inspect entry point")
            denied = hook("PreToolUse", tool_name="read", tool_input={"path": str(target)})
            assert_true(bool(denied.get("deny")), f"native {command} arms the project-read gate: {denied}")
            denied = hook("PreToolUse", tool_name="edit", tool_input={"path": str(target)})
            assert_true(bool(denied.get("deny")) == (command != "explore"),
                        f"native {command} preserves shared verification-only write protection: {denied}")
        hook("UserPromptSubmit", prompt="/skill:exoma-explore inspect entry point")
        runner = f"bash '{(root / '.workflow' / 'run.sh').as_posix()}' explore --session '{main}' --task 'entry point'"
        assert_true(hook("PreToolUse", tool_name="bash", tool_input={"command": runner}) == {},
                    "the correctly bound runner passes the native command gate")
        assert_true(bool(hook("PreToolUse", tool_name="bash", tool_input={"command": "rg main ."}).get("deny")),
                    "native shell gathering waits for delegation")
        assert_true(hook("PreToolUse", role="second_agent", tool_name="read", tool_input={"path": str(target)}) == {},
                    "the secondary provider does not inherit host gates")
        hook("UserPromptSubmit", prompt="ordinary question")
        assert_true(hook("PreToolUse", tool_name="read", tool_input={"path": str(target)}) == {},
                    "ordinary turns clear the explicit delegation marker")
        hook("UserPromptSubmit", prompt="di mana letak entry point")
        assert_true("[INTENT HINT]" in hook("System")["context"], "natural-language intent reaches model context")
        profile = agent / "exoma" / "hooks" / "host-profile.json"
        data = json.loads(profile.read_text(encoding="utf-8"))
        data["auto_intent"] = False
        profile.write_text(json.dumps(data), encoding="utf-8")
        hook("UserPromptSubmit", prompt="di mana letak entry point")
        assert_true("[INTENT HINT]" not in hook("System")["context"], "command-only mode emits no natural-language hint")
        profile.write_text(json.dumps({**data, "auto_intent": True}), encoding="utf-8")
        install("--uninstall", "--apply")
        assert_true(not script.exists() and not (agent / "extensions" / "exoma.js").exists(),
                    "uninstall removes the managed OMP hook and extension")
