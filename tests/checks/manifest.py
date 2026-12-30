"""`src/exoma/_bundle/manifest.json` must describe the dist/ tree that ships.

CI ran `gen_manifest --check` and the local suite did not, so a manifest left stale by an
in-repo edit to dist/ stayed green on the maintainer's machine and only failed after push.
This runs the tool's real entry point, the same way the stamp_version check does: a check
that reimplements the hashing would prove its own copy.
"""

from __future__ import annotations

import contextlib
import io
import sys
from pathlib import Path

from tests.checks.support import assert_true

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
    sys.path.insert(0, str(REPO_ROOT / "src"))


def _test_manifest_matches_dist() -> None:
    from tools.maintain import gen_manifest

    buffer = io.StringIO()
    original_argv = sys.argv
    sys.argv = ["gen_manifest.py", "--check"]
    try:
        with contextlib.redirect_stdout(buffer):
            code = gen_manifest.main()
    finally:
        sys.argv = original_argv
    assert_true(
        code == 0,
        f"src/exoma/_bundle/manifest.json is stale:\n{buffer.getvalue().strip()}\n"
        "Run: python tools/maintain/gen_manifest.py",
    )


def _run_package_artifacts() -> None:
    """Explicit opt-in callback; ordinary manifest/default checks never build artifacts."""
    _test_manifest_matches_dist()
    _check_package_artifacts()


def _test_package_artifacts_dispatch() -> None:
    """Exercise the real CLI dispatch without building or accessing the network."""
    import runpy
    from unittest.mock import Mock, patch

    # A non-main name loads the real parser/registry without starting the scenario.
    # Restore the entrypoint's environment/path setup after this nested import.
    import os
    with patch.dict(os.environ), patch.object(sys, "path", list(sys.path)):
        runner = runpy.run_path(str(REPO_ROOT / "tests/run.py"), run_name="_artifact_dispatch_regression")

    def invoke(arguments, *, smoke_error=None, manifest_code=0):
        smoke = Mock(side_effect=smoke_error)
        scenario = Mock(side_effect=_test_manifest_matches_dist)
        output = io.StringIO()
        with patch.object(sys, "argv", ["tests/run.py", *arguments]), \
                patch.object(sys.modules[__name__], "_check_package_artifacts", smoke), \
                patch("tools.maintain.gen_manifest.main", return_value=manifest_code), \
                patch.dict(runner["SUITES"], {"scenario": (scenario, "default dispatch control")}), \
                contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            code = runner["main"]()
        return code, smoke, scenario, output.getvalue()

    for arguments in (["--only=package-artifacts"], ["--only", "package-artifacts"]):
        code, smoke, _, output = invoke(arguments)
        assert_true(code == 0 and smoke.call_count == 1,
                    f"{arguments} must run exactly one artifact smoke, got {smoke.call_count}: {output}")
        code, smoke, _, output = invoke(arguments, smoke_error=RuntimeError("injected smoke failure"))
        assert_true(code == 1 and smoke.call_count == 1 and "FAIL  package-artifacts" in output
                    and "PASS  package-artifacts" not in output,
                    f"a failed smoke must not pass for {arguments}: {output}")
        code, smoke, _, output = invoke(arguments, manifest_code=1)
        assert_true(code == 1 and smoke.call_count == 0,
                    f"a failed manifest must stop before artifact smoke: {output}")
    for arguments in (["--only", "manifest"], []):
        code, smoke, scenario, output = invoke(arguments)
        assert_true(code == 0 and smoke.call_count == 0 and scenario.call_count == (not arguments),
                    f"manifest/default dispatch must not build artifacts: {output}")


def _check_package_artifacts() -> None:
    """Explicit opt-in: build the snapshot and exercise both installed artifacts."""
    import os
    import shutil
    import subprocess
    import tempfile
    import venv
    from exoma.config.settings import TOOL_VERSION
    from tests.checks.support import no_console

    uv = shutil.which("uv")
    assert_true(uv is not None, "package-artifacts requires the existing uv build tool")
    with tempfile.TemporaryDirectory(prefix="exoma-package-artifacts-") as tmp:
        root = Path(tmp)
        source = root / "source"
        source.mkdir()
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copy2(REPO_ROOT / name, source / name)
        shutil.copytree(REPO_ROOT / "src/exoma", source / "src/exoma",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        home = root / "home"
        home.mkdir()
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), AGENT_HOME=str(home),
                   EXOMA_HOME=str(home / "exoma"), CODEX_HOME=str(home / ".codex"),
                   AGENT_ENV_FILE=str(home / "absent.env"), UV_CACHE_DIR=str(root / "uv-cache"),
                   PIP_CACHE_DIR=str(root / "pip-cache"))
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        for key in ("AGENT_PATH", "EXOMA_AGENT_PATH", "WORKFLOW_AGENT_ROLE"):
            env.pop(key, None)
        def run(args, cwd=source):
            result = subprocess.run(args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace", timeout=180, **no_console())
            assert_true(result.returncode == 0, f"artifact smoke failed: {result.stdout[-1800:]}")
            return result
        run([uv, "build"])
        artifacts = list((source / "dist").glob("*.whl")) + list((source / "dist").glob("*.tar.gz"))
        assert_true(len(artifacts) == 2, "current snapshot produces one wheel and one sdist")
        check_bundle = (
            "import hashlib,json,pathlib,exoma; b=pathlib.Path(exoma.__file__).parent/'_bundle'; "
            "m=json.loads((b/'manifest.json').read_text(encoding='utf-8')); "
            f"assert m['version']=={TOOL_VERSION!r}; "
            "assert all(hashlib.sha256((b/'config'/e['path']).read_text(encoding='utf-8').encode()).hexdigest()==e['sha256'] for e in m['files'])"
        )
        for index, artifact in enumerate(artifacts):
            target = root / f"venv-{index}"
            venv.EnvBuilder(with_pip=True).create(target)
            python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            run([str(python), "-I", "-m", "pip", "install", "--no-deps", str(artifact)], root)
            run([str(python), "-I", "-c", check_bundle], root)
            run([str(python), "-I", "-m", "exoma", "--version"], root)
            project = root / f"project-{index}"
            run([str(python), "-I", "-m", "exoma", "init", "--work-dir", str(project)], root)
            run([str(python), "-I", "-m", "exoma", "--command", "inspect", "--work-dir", str(project),
                 "--session", "package-artifacts"], root)


def _test_malformed_manifest_entry_fails_closed() -> None:
    """A manifest entry doctor cannot read is a broken manifest, not an edited install.

    A non-dict entry raised straight out of doctor; an entry without a hash compared
    unequal and was reported as local drift. Both now stop the check with a named error,
    which doctor turns into an issue."""
    import json
    import shutil
    import tempfile

    from exoma.core.audit.bundle_integrity import _bundle_integrity

    root = Path(tempfile.mkdtemp(prefix="bundle-malformed-"))
    try:
        from unittest.mock import patch
        from exoma import install
        from exoma.installer.check import _run_check
        for body in (b"{broken", b"[]", b"null", b'{"files": null}',
                     b'{"files": [null]}', b"\xff\xfe"):
            manifest = root / "invalid.json"
            manifest.write_bytes(body)
            with patch.object(install, "MANIFEST", manifest), \
                    patch.object(sys, "argv", ["exoma.install", "--check", "--no-input"]), \
                    patch.object(install, "_begin_receipt", side_effect=AssertionError("must not write")), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = install.main()
            assert_true(code == 1 and manifest.read_bytes() == body,
                        "invalid manifests must return a controlled error before any write")
        with contextlib.redirect_stdout(io.StringIO()):
            assert_true(_run_check({"files": None}) == 1,
                        "direct install check rejects malformed manifest shape")
        for label, bad in (
            ("a bare string", "claude/skills/plan.md"),
            ("an entry without a hash", {"path": "claude/skills/plan.md"}),
            ("an entry with an empty path", {"path": "", "sha256": "0" * 64}),
            ("an entry whose hash is not 64 hex characters", {"path": "claude/skills/plan.md", "sha256": "not-a-hash"}),
        ):
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps({"targets": {}, "files": [{"path": "claude/CLAUDE.md", "sha256": "0" * 64}, bad]}),
                encoding="utf-8",
            )
            result = _bundle_integrity(REPO_ROOT / "src" / "exoma" / "_bundle" / "config", manifest)
            assert_true(
                result.get("malformed") == [1] and "malformed" in str(result.get("error")),
                f"{label}: a malformed entry fails the check by name: {result}",
            )
            assert_true(result.get("checked") == 0, f"{label}: nothing is vouched for from a broken manifest: {result}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _test_doctor_agrees_with_install_check() -> None:
    """Doctor's bundle integrity judges a clean 1.0 install clean.

    A skill rendered with its host (`{{HOST}}`) never matches the manifest hash, and a
    codex project has no opencode.json because init installs only the selected provider's
    boundary. Doctor reported both as drift while `exoma install --check` said READY.
    """
    import hashlib
    import json
    import shutil
    import tempfile
    from unittest.mock import patch

    from exoma.core.audit.bundle_integrity import _bundle_integrity
    from exoma.installer import base, check
    from exoma.installer.base import _render_text

    dist = REPO_ROOT / "src" / "exoma" / "_bundle" / "config"
    skill = "hosts/claude/skills/init.md"
    boundary = "providers/opencode/opencode.project.json"
    root = Path(tempfile.mkdtemp(prefix="bundle-rendered-"))
    try:
        project = root / "project"
        (project / ".workflow").mkdir(parents=True)
        (project / ".workflow" / "second_agent.json").write_text(
            json.dumps({"provider": "codex"}), encoding="utf-8"
        )
        installed = root / "skills"
        installed.mkdir()
        rendered = _render_text(dist / skill, skill, project)
        assert_true("{{HOST}}" not in rendered and rendered != (dist / skill).read_text(encoding="utf-8"),
                    "the fixture skill is one the installer renders")
        (installed / "init.md").write_text(rendered, encoding="utf-8")

        def digest(rel: str) -> str:
            return hashlib.sha256((dist / rel).read_text(encoding="utf-8").encode("utf-8")).hexdigest()

        manifest = root / "manifest.json"
        manifest.write_text(json.dumps({
            "targets": {"hosts/claude/skills": installed.as_posix(), boundary: "{{PROJECT_ROOT}}/opencode.json"},
            "files": [{"path": skill, "sha256": digest(skill)},
                      {"path": boundary, "sha256": digest(boundary), "merge": "merge"}],
        }), encoding="utf-8")
        with (
            patch("exoma.core.audit.bundle_integrity._installed_hosts", return_value={"claude"}),
            patch("exoma.core.audit.bundle_integrity._installed_intent_mode", return_value=False),
        ):
            result = _bundle_integrity(dist, manifest, project)
            assert_true(result["drift"] == [], f"a rendered skill and an unselected provider's boundary are not drift: {result}")
            assert_true({"path": boundary, "reason": "provider_not_selected"} in result["skipped"],
                        f"the unselected boundary is reported as skipped: {result}")

            (installed / "init.md").write_text(rendered + "\nlocal edit\n", encoding="utf-8")
            result = _bundle_integrity(dist, manifest, project)
            assert_true({"path": skill, "reason": "content_differs"} in result["drift"],
                        f"a real edit to a rendered file is still drift: {result}")
        from exoma.config.providers import PROVIDER_BUNDLES
        from exoma.config.verification_policy import render_verification_routing
        from exoma.installer.base import MARKERS

        shipped_entries = {item["path"]: item for item in json.loads(
            (REPO_ROOT / "src" / "exoma" / "_bundle" / "manifest.json").read_text(encoding="utf-8")
        )["files"]}
        overlay = "providers/omp/second-agent.json"
        package = root / "package"
        (package / overlay).parent.mkdir(parents=True)
        shutil.copyfile(dist / overlay, package / overlay)
        stamp = {"targets": {}, "files": [shipped_entries[overlay]]}
        manifest.write_text(json.dumps(stamp), encoding="utf-8")
        with (
            patch.object(base, "DIST_CONFIG", package),
            patch.object(check, "DIST_CONFIG", package),
            patch.object(check, "_installed_hosts", return_value=("omp",)),
            patch("exoma.installer.stale.previously_installed", return_value={}),
            patch("exoma.core.audit.bundle_integrity._installed_hosts", return_value={"omp"}),
        ):
            for fresh in (True, False):
                if not fresh:
                    (package / overlay).write_text("{}", encoding="utf-8")
                result = _bundle_integrity(package, manifest, project)
                assert_true(result["manifest_fresh"] is fresh and not result["drift"],
                            f"doctor checks the packaged overlay, not an installed copy: {result}")
                assert_true(check._bundle_stale(stamp) == ([] if fresh else [overlay]),
                            "install must refuse a changed OMP overlay")
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    code = check._run_check(stamp)
                assert_true(code == (0 if fresh else 1) and "installed (host config vs dist): READY" in output.getvalue()
                            and (fresh or f"    - {overlay}" in output.getvalue()),
                            f"--check must distinguish overlay integrity from installed drift: {output.getvalue()}")

        instruction_cases = [
            (f"providers/{name}/{bundle['instructions'][0]}", bundle.get("instructions_whole", False))
            for name, bundle in PROVIDER_BUNDLES.items()
        ] + [(rel, False) for rel in MARKERS if rel.startswith("hosts/")]
        for only_command in (False, True):
            for index, (rel, whole) in enumerate(instruction_cases):
                rendered = _render_text(dist / rel, rel, project, only_command)
                if rel.startswith("providers/"):
                    assert_true(render_verification_routing() in rendered,
                                f"{rel}: the installed fixture has rendered routing")
                target = root / f"instructions-{index}.md"
                target.write_text(rendered if whole else "user prose before\n" + rendered + "\nuser prose after\n",
                                  encoding="utf-8")
                manifest.write_text(json.dumps({
                    "targets": {rel: target.as_posix()},
                    "files": [shipped_entries[rel]],
                }), encoding="utf-8")
                with (
                    patch("exoma.core.audit.bundle_integrity._installed_intent_mode", return_value=only_command),
                    # This manifest installs just one instruction file, not every host's rendered copies.
                    patch("exoma.core.audit.bundle_integrity._installed_hosts",
                          return_value={rel.split("/")[1]} if rel.startswith("hosts/") else {"claude"}),
                    patch("exoma.core.audit.bundle_integrity._agy_refusal", return_value=None),
                ):
                    result = _bundle_integrity(dist, manifest, project)
                    assert_true(result["drift"] == [], f"{rel}: rendered instructions are clean: {result}")
                    if not whole:
                        target.write_text("changed user prose\n" + rendered + "\nmore user prose\n", encoding="utf-8")
                        result = _bundle_integrity(dist, manifest, project)
                        assert_true(result["drift"] == [], f"{rel}: user prose is outside the managed block")
                    target.write_text(rendered.replace("-->", "-->\nlocal edit", 1), encoding="utf-8")
                    result = _bundle_integrity(dist, manifest, project)
                    assert_true(any(item["path"] == rel and item["reason"] in ("locally_edited", "content_differs")
                                    for item in result["drift"]),
                                f"{rel}: edits inside rendered instructions remain drift: {result}")
                    target.write_text("user prose only\n", encoding="utf-8")
                    result = _bundle_integrity(dist, manifest, project)
                    expected = "content_differs" if whole else "managed_block_absent"
                    assert_true({"path": rel, "reason": expected} in result["drift"],
                                f"{rel}: removed instructions are detected: {result}")
                    raw = (dist / rel).read_text(encoding="utf-8")
                    if rendered != raw:
                        target.write_text(raw, encoding="utf-8")
                        result = _bundle_integrity(dist, manifest, project)
                        expected = "content_differs" if whole else "locally_edited"
                        assert_true({"path": rel, "reason": expected} in result["drift"],
                                    f"{rel}: a raw template is not an installed rendered contract: {result}")

        ref = "hosts/claude/skills/verify-browser/interview.md"
        manifest.write_text(json.dumps({"targets": {}, "files": [shipped_entries[ref]]}), encoding="utf-8")
        for host, targets_func in (("agy", base._agy_targets), ("codex", base._codex_targets)):
            with patch.object(base, "HOME", root), patch(
                "exoma.core.audit.bundle_integrity._installed_hosts", return_value={host}
            ):
                source, dest, key = next(item for item in targets_func() if item[0] == dist / ref)
                assert key in _bundle_integrity(dist, manifest, project)["missing"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(_render_text(source, key, project), encoding="utf-8")
                assert not _bundle_integrity(dist, manifest, project)["drift"]
                dest.write_text("local edit", encoding="utf-8")
                assert key in _bundle_integrity(dist, manifest, project)["mismatched"]

        merged_config = root / "merged-config.json"
        merged_config.write_text('{"user_setting": true}\n', encoding="utf-8")
        manifest.write_text(json.dumps({
            "targets": {boundary: merged_config.as_posix()},
            "files": [shipped_entries[boundary]],
        }), encoding="utf-8")
        result = _bundle_integrity(dist, manifest, project)
        assert_true(result["drift"] == [] and result["checked"] == 1,
                    f"merged configuration still preserves user settings: {result}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    _check_doctor_sees_unregistered_prompt_hook()
    _check_bundle_audit_follows_agent_home()


def _check_bundle_audit_follows_agent_home() -> None:
    """#16: doctor inspects the install AGENT_HOME names, as `install --check` does."""
    import json
    import os
    import tempfile
    from unittest.mock import patch

    from exoma.core.audit import bundle_integrity

    with tempfile.TemporaryDirectory() as temp:
        real, isolated = Path(temp) / "real", Path(temp) / "isolated"
        for home, hosts in ((real, ["agy"]), (isolated, ["codex"])):
            (home / ".claude").mkdir(parents=True)
            (home / ".claude" / ".workflow-install-mode.json").write_text(
                json.dumps({"hosts": hosts, "only_command": home == isolated}), encoding="utf-8")
        with patch.dict(os.environ, {"HOME": str(real), "USERPROFILE": str(real), "AGENT_HOME": str(isolated)}):
            assert_true(bundle_integrity._installed_hosts() == {"codex"} and bundle_integrity._installed_intent_mode(),
                        "the install mode is read from AGENT_HOME")
            for template in ("{{HOME}}/x", "{{PROJECT_ROOT}}/x"):
                assert_true(bundle_integrity._expand_home(template) == f"{isolated}/x", f"{template} follows AGENT_HOME")
            os.environ.pop("AGENT_HOME")
            assert_true(bundle_integrity._installed_hosts() == {"agy"}, "without the override it is the user's home")


def _check_doctor_sees_unregistered_prompt_hook() -> None:
    """Issue #2: hook files on disk said READY while settings.json no longer ran
    intent-gate-set, so no commit or `/.execute -y` could be approved. Doctor reads the
    registration too."""
    import json
    import shutil
    import tempfile
    from unittest.mock import patch

    from exoma.core.audit.bundle_integrity import _bundle_integrity

    dist = REPO_ROOT / "src" / "exoma" / "_bundle" / "config"
    root = Path(tempfile.mkdtemp(prefix="bundle-prompt-hook-"))
    try:
        claude = root / ".claude"
        hooks = claude / "hooks"
        hooks.mkdir(parents=True)
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps({"targets": {"hosts/claude/hooks": hooks.as_posix()}, "files": []}),
                            encoding="utf-8")
        settings = claude / "settings.json"
        ours = {"type": "command", "command": f'bash "{hooks.as_posix()}/intent-gate-set.sh"'}
        mine = {"type": "command", "command": "echo mine"}

        def registered(hosts=("claude",)):
            with patch("exoma.core.audit.bundle_integrity._installed_hosts", return_value=set(hosts)):
                return _bundle_integrity(dist, manifest, root / "project")["hooks_registered"]

        assert_true(registered() is None, "no settings.json: registration is unknown, not a failure")
        settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [mine, ours]}]}}), encoding="utf-8")
        assert_true(registered() is True, "intent-gate-set on UserPromptSubmit is registered")
        settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [mine]}]}}), encoding="utf-8")
        assert_true(registered() is False, "a UserPromptSubmit without intent-gate-set is reported")
        settings.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
        assert_true(registered() is False, "no UserPromptSubmit at all is reported")
        assert_true(registered(hosts=("codex",)) is None, "a Claude-less install is not judged")
    finally:
        shutil.rmtree(root, ignore_errors=True)
