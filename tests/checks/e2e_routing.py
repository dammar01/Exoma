"""/.verify-browser end to end, without a browser.

What these prove: the executor dispatches `verify-browser` to the request-driven runner;
a draft runs stage 1 only (the internal `e2e_spec` route) and hands back a validated spec
without starting a browser or recording a run; a run executes the confirmed scenario and
always ends in stage 3 (`verify` with the compact evidence), both reached through
`_run_delegated` under the ONE lock; the result is a canonical `[VERIFICATION]` the shared
validator agrees with; every way the run can fail short ends `incomplete` with a named
reason; config.json's `e2e` section supplies the defaults a request may override, alone
holds the config-only policy a request may not name, and is never written by a run; an environmental incomplete is retried and an application failure
is not; and `/.verify` itself is back to delegated | syntax.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from exoma.core.evidence.contract import validate_verification_contract
from exoma.core.evidence.e2e import preflight as e2e_preflight
from exoma.core.evidence.e2e import runner as e2e_runner
from exoma.core.evidence.e2e import redact as e2e_redact
from exoma.core.evidence.e2e.request import CONFIG_ONLY_SETTINGS, config_settings, draft_path, load_request, ensure_secrets_template, load_secrets, request_path, secrets_path, settings_from
from exoma.core.evidence.e2e.runner import FAKE_ENV
from exoma.core.evidence.e2e.spec import parse_spec
from exoma.cli import _browser_run_reached
from exoma.core.evidence.result_shaping import _finalize_verify_result, _verify_exit_code
from exoma.core.provider.executor import Executor
from exoma.core.runtime.state import ensure_workflow_workspace
from exoma.core.workspace.workspace_paths import read_json_file, workflow_paths
from exoma.utils.redact import redact_value
from tests.checks.support import assert_true
from tests.checks.support import no_console

_SOURCE_MARKER = "SOURCE-MARKER-e2e-7f3a"
_SESSION_ID = "e2e-session"
_TASK = "verify the login change"
_SPEC_REPLY = """[EVIDENCE]
confidence: high

entry_points:
- src/pages/Login.tsx:12

grounded:
- login form posts to /api/login and redirects to /dashboard [src/routes/auth.ts:40]

assumptions:
- none

scope_covered:
- src/pages, src/routes

scope_not_covered:
- none

uncertainties:
- none

[E2E SPEC]
claims:
- id: login-valid-user | severity: blocking | description: valid login opens dashboard | source_refs: src/pages/Login.tsx:12

existing_tests:
- none

coverage_gap:
- login-valid-user

scenario_json:
```json
{"version": 1, "feature": "login",
 "claims": [{"id": "login-valid-user", "severity": "blocking", "description": "valid login opens dashboard"}],
 "steps": [
   {"id": "open-login", "action": "goto", "url": "/login"},
   {"id": "fill-email", "action": "fill", "selector": {"role": "textbox", "name": "Email"}, "selector_provenance": {"type": "source"}, "value": "${E2E_USER}"},
   {"id": "submit", "action": "click", "selector": {"role": "button", "name": "Masuk"}, "selector_provenance": {"type": "source"}},
   {"id": "assert-dashboard", "action": "expect_url", "contains": "/dashboard", "claim_id": "login-valid-user"}
 ]}
```

spec_uncertainties:
- none

[DIGEST]
summary: one blocking claim, no existing coverage.
key_findings:
- login redirect must be proven at runtime
risk_level: medium
confidence: high
"""

_EVIDENCE_ONLY = _SPEC_REPLY.split("[E2E SPEC]")[0] + "[DIGEST]\nsummary: evidence without a spec.\nconfidence: high\n"
_SPEC_ONLY = (
    "[E2E SPEC]"
    + _SPEC_REPLY.split("[E2E SPEC]")[1].split("[DIGEST]")[0]
    + "[DIGEST]\nsummary: one claim, no existing coverage.\nconfidence: high\n"
)

_REVIEW_CLEAN = """[VERIFICATION]
verdict: DONE

blocking_findings:
- none

escalations:
- none

notes:
- none

checks_run:
- read src/pages/Login.tsx and src/routes/auth.ts against the runtime claims

not_verified:
- none

confidence: high — claims cover the change and the assertions are strong
"""

_REVIEW_PASS_DESPITE_FAIL = _REVIEW_CLEAN  # a reviewer that ignores the browser fail

_REVIEW_BLOCKING = """[VERIFICATION]
verdict: NEEDS FIX

blocking_findings:
- severity: high | origin: introduced | scope_relation: in_scope
  problem: the redirect target is hard-coded to /dashboard for every role [src/routes/auth.ts:44]
  trigger: an admin logs in
  impact: admins land on the user dashboard
  fix: branch on role

escalations:
- none

notes:
- none

checks_run:
- read src/routes/auth.ts

not_verified:
- none

confidence: high — reproduced by reading the code
"""


class _StageAdapter:
    """Answers stage 1 with a spec and stage 3 with a review; records every call.

    Sets `last_call_meta` with a `returncode` like the real adapters do, so the executor
    treats each call as one that reached a provider and snapshots it for usage rows.
    """

    def __init__(self, replies: dict[str, list[str]], fail: set[str] | None = None) -> None:
        self.replies = {k: list(v) for k, v in replies.items()}
        self.calls: list[dict] = []
        self.fail = set(fail or ())
        self.last_call_meta = None

    def run(self, prompt, session, model=None, work_dir=None) -> dict:
        command = "e2e_spec" if "command: e2e_spec" in prompt else ("verify" if "command: verify" in prompt else "continuation")
        if command == "continuation":
            command = "e2e_spec" if "[E2E SPEC]" in prompt else "verify"
        self.calls.append({"command": command, "prompt": prompt, "session": dict(session)})
        if command in self.fail:
            self.last_call_meta = {"returncode": 1, "duration_seconds": 0.01}
            return {"ok": False, "content": "simulated provider failure", "meta": {"error_type": "streaming_failed", "next_action": "retry"}}
        self.last_call_meta = {"returncode": 0, "duration_seconds": 0.01}
        queue = self.replies.get(command) or [""]
        content = queue.pop(0) if len(queue) > 1 else queue[0]
        return {"ok": True, "content": content, "meta": {"provider_session_id": "ses_e2e"}}


def _adapter(spec: str | list[str] = _SPEC_REPLY, review: str = _REVIEW_CLEAN, fail: set[str] | None = None) -> _StageAdapter:
    return _StageAdapter({"e2e_spec": spec if isinstance(spec, list) else [spec], "verify": [review]}, fail=fail)


def _commands(adapter: _StageAdapter) -> list[str]:
    return [c["command"] for c in adapter.calls]


def _e2e_rows(root: Path) -> list[dict]:
    path = workflow_paths(root)["data_dir"] / "quality.jsonl"
    if not path.is_file():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row for row in rows if row.get("kind") == "e2e_run"]


def _quality_rows(root: Path) -> list[dict]:
    path = workflow_paths(root)["data_dir"] / "quality.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _usage_rows(root: Path) -> list[dict]:
    path = workflow_paths(root)["data_dir"] / "usage.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _workspace(prefix: str, *, mode: str | None = None) -> Path:
    root = Path(tempfile.mkdtemp(prefix=prefix))
    ensure_workflow_workspace(root, os.getenv("AGENT_PATH"))
    if mode:
        config_path = workflow_paths(root)["config"]
        config = read_json_file(config_path)
        config.setdefault("commands", {})["verify_mode"] = mode
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    # The file the stage-1 fixture cites: grounding refuses a spec whose references do not
    # exist. Its first line is a marker no prompt, payload, or artifact may ever carry.
    source = root / "src" / "pages" / "Login.tsx"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("\n".join([f"// {_SOURCE_MARKER}", *(f"export const line{n} = {n};" for n in range(2, 21))]) + "\n", encoding="utf-8")
    return root


def _session(session_id: str = _SESSION_ID) -> dict:
    return {"session_id": session_id, "provider_session_id": "ses_e2e"}


def _pin_config_only(root: Path, settings: dict) -> dict:
    """Split CONFIG_ONLY_SETTINGS out of a fixture's settings into config.json's e2e section.

    A request may no longer carry them, so the checks that exercise remote origins and the
    project's test command pin them where the user would. The pinned set is exactly the
    one given — keys not given are unpinned — so one call's policy never leaks into the
    next call on a shared workspace, the way a per-request value never did. config.json is
    written only when that set changes."""
    config_path = workflow_paths(root)["config"]
    config = read_json_file(config_path)
    section = dict(config.get("e2e") or {})
    wanted = {key: settings[key] for key in CONFIG_ONLY_SETTINGS if key in settings}
    updated = {key: value for key, value in section.items() if key not in CONFIG_ONLY_SETTINGS}
    updated.update(wanted)
    if updated != section:
        if updated:
            config["e2e"] = updated
        else:
            config.pop("e2e", None)
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return {key: value for key, value in settings.items() if key not in CONFIG_ONLY_SETTINGS}


def _write_request(root: Path, phase: str, *, settings: dict | None = None, scenario=None, existing_tests=None, spec_notes=None, raw=None, session_id: str = _SESSION_ID) -> Path:
    path = request_path(root, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = raw
    if body is None:
        body = {"version": 1, "phase": phase, "settings": _pin_config_only(root, settings or {})}
        for key, value in (("scenario", scenario), ("existing_tests", existing_tests), ("spec_notes", spec_notes)):
            if value is not None:
                body[key] = value
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


@contextlib.contextmanager
def _env(fake: str | None, env: dict | None):
    saved = {k: os.environ.get(k) for k in [FAKE_ENV, *(env or {})]}
    try:
        if fake:
            os.environ[FAKE_ENV] = fake
        else:
            os.environ.pop(FAKE_ENV, None)
        for key, value in (env or {}).items():
            os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _execute(root: Path, adapter, command: str, *, fake: str | None = "pass", env: dict | None = None, task: str = _TASK, session_id: str = _SESSION_ID) -> dict:
    with _env(fake, env):
        result = Executor(adapter=adapter).execute(command, task, _session(session_id), str(root))
    # main.run finalises a browser result under the command the runner stamped on it.
    return _finalize_verify_result(str((result.get("meta") or {}).get("command") or command), result)


def _draft(root: Path, adapter, *, fake: str | None = "pass", env: dict | None = None, settings: dict | None = None, task: str = _TASK) -> dict:
    _write_request(root, "draft", settings=settings)
    return _execute(root, adapter, "verify-browser", fake=fake, env=env, task=task)


def _draft_info(result: dict) -> dict:
    return ((result.get("meta") or {}).get("e2e") or {}).get("draft") or {}


def _run(root: Path, adapter, scenario, *, fake: str | None = "pass", env: dict | None = None, settings: dict | None = None, existing_tests=None, spec_notes=None, task: str = _TASK) -> dict:
    _write_request(root, "run", settings=settings, scenario=scenario, existing_tests=existing_tests, spec_notes=spec_notes)
    return _execute(root, adapter, "verify-browser", fake=fake, env=env, task=task)


def _flow(root: Path, adapter, fake: str | None, env: dict | None = None, *, settings: dict | None = None, task: str = _TASK) -> tuple[dict, dict]:
    """draft → the user confirms the draft as-is → run. Returns (draft, run or draft)."""
    draft = _draft(root, adapter, fake=fake, env=env, settings=settings, task=task)
    info = _draft_info(draft)
    if not draft.get("ok") or info.get("status") != "ready":
        return draft, draft
    result = _run(
        root, adapter, info["scenario"], fake=fake, env=env, settings=settings,
        existing_tests=info["existing_tests"], spec_notes=info["spec_notes"], task=task,
    )
    return draft, result


def _failure_context(root: Path, result: dict, env: dict | None = None) -> str:
    """Bounded, scrubbed diagnostic before the fixture deletes its artifacts."""
    allowed = {"ok", "phase", "verdict", "error_type", "reason", "status", "errors", "not_verified",
               "preflight", "attempts", "stages", "stage", "draft", "reviewer_error", "detail",
               "returncode", "timed_out", "stalled", "events", "attempt", "duration_seconds",
               "browser_verdict", "stderr_tail", "malformed", "diagnosis", "bucket",
               "blocking_findings", "warnings", "kind", "cleanup", "groups", "cleans"}
    nodes = 256
    def selected(value, depth=0):
        nonlocal nodes
        nodes -= 1
        if nodes < 0 or depth > 6:
            return "[context budget]"
        if isinstance(value, str):
            clean = e2e_redact.scrub_resolved(value, env or {})
            return redact_value(clean)[0][:4000]
        if value is None or type(value) in (bool, int):
            return value
        if type(value) is float:
            return value if math.isfinite(value) else "[nonfinite number]"
        if isinstance(value, dict):
            return {key: selected(child, depth + 1) for key, child in value.items() if key in allowed}
        if isinstance(value, list):
            return [selected(child, depth + 1) for child in value[:12]]
        return "[unsupported type]"
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    e2e = meta.get("e2e") if isinstance(meta.get("e2e"), dict) else {}
    context = {"result": selected({"ok": result.get("ok"), **meta}), "e2e": selected(e2e)}
    # Canonical gaps are text, not necessarily fields in meta. Keep only the
    # failure sections, never the complete provider response or checks/prompts.
    sections, active = {}, None
    content = result.get("content")
    if isinstance(content, str):
        content = redact_value(e2e_redact.scrub_resolved(content, env or {}))[0]
        for line in content[:32768].splitlines()[:256]:
            stripped = line.strip()
            if stripped.endswith(":") and not stripped.startswith("-"):
                active = stripped[:-1] if stripped[:-1] in ("not_verified", "blocking_findings") else None
            elif active and stripped.startswith("-"):
                sections.setdefault(active, []).append(stripped)
    context["verification"] = selected(sections)
    artifact = e2e.get("artifacts")
    context["report_status"] = "missing"
    if isinstance(artifact, str):
        try:
            directory = Path(artifact)
            report = (directory if directory.is_absolute() else root / directory) / "report.json"
            if not report.resolve().is_relative_to(root.resolve()):
                context["report_status"] = "outside_root"
            else:
                with report.open("rb") as stream:
                    raw = stream.read(32769)
                if len(raw) > 32768:
                    context["report_status"] = "oversized"
                else:
                    value = json.loads(raw)
                    context["report_status"] = "parsed" if isinstance(value, dict) else "malformed"
                    if isinstance(value, dict):
                        context["report"] = selected(value)
        except FileNotFoundError:
            context["report_status"] = "missing"
        except (OSError, ValueError):
            context["report_status"] = "unreadable_or_malformed"
    text = json.dumps(context, ensure_ascii=True)
    return text if len(text) <= 12000 else text[:11950] + " [truncated]"


def _check_failure_context():
    with tempfile.TemporaryDirectory(prefix="e2e-diagnostic-") as tmp, tempfile.TemporaryDirectory(prefix="e2e-foreign-") as other:
        root, foreign = Path(tmp), Path(other)
        sentinel = "fixture-credential-sentinel"
        result = {"ok": False, "content": "[VERIFICATION]\nnot_verified:\n- hybrid review unavailable\nchecks_run:\n- withheld prompt",
                  "meta": {"phase": "run", "verdict": "incomplete",
                  "not_verified": ["review unavailable"], "stages": [{"stage": 2, "returncode": 1, "stalled": True}],
                  "e2e": {"artifacts": str(root), "reviewer_error": "provider_failure",
                          "draft": {"status": "ready", "scenario": {"password": sentinel}}}}}
        report = root / "report.json"
        report.write_text(json.dumps({"browser_verdict": "incomplete", "stderr_tail": "child error " + sentinel,
                                     "malformed": ["protocol error"], "env": {"secret": sentinel}}), encoding="utf-8")
        text = _failure_context(root, result, {"E2E_PASSWORD": sentinel})
        assert_true(all(word in text for word in ("stalled", "provider_failure", "protocol error", "parsed", "hybrid review unavailable"))
                    and sentinel not in text and '"scenario"' not in text and '"env"' not in text and "withheld prompt" not in text,
                    "failure context names player/review failures while withholding inputs and resolved secrets")
        report.write_text("{", encoding="utf-8")
        assert_true("unreadable_or_malformed" in _failure_context(root, result), "malformed report cannot mask the assertion")
        report.write_bytes(b"x" * 32769)
        assert_true("oversized" in _failure_context(root, result), "oversized report is not dumped")
        report.unlink()
        assert_true("missing" in _failure_context(root, result), "missing report is a named gap")
        (foreign / "report.json").write_text(json.dumps({"stderr_tail": sentinel}), encoding="utf-8")
        result["meta"]["e2e"]["artifacts"] = str(foreign)
        text = _failure_context(root, result)
        assert_true("outside_root" in text and sentinel not in text, "diagnostics cannot read an arbitrary external path")
        result["meta"]["not_verified"] = ["\U0001f600" * 10000] * 20
        assert_true(len(_failure_context(root, result).encode("utf-8")) <= 12000, "Unicode failure context has a final byte budget")
        draft = {"ok": False, "meta": {"phase": "draft", "e2e": {"draft": {"status": "invalid", "errors": ["spec_invalid"]}}}}
        assert_true("spec_invalid" in _failure_context(root, draft), "an unrecovered draft is distinguishable from a run failure")
        header = "\nnot_verified:\n- "
        prefix = "#" * (32768 - len(header) - len(sentinel) // 2)
        cut = {"content": prefix + header + sentinel, "meta": {}}
        assert_true(sentinel[:len(sentinel) // 2] not in _failure_context(root, cut, {"E2E_PASSWORD": sentinel}),
                    "resolved secrets are scrubbed before the canonical section read budget can split them")


def _scenario(reply: str = _SPEC_REPLY) -> dict:
    return parse_spec(reply)["scenario"]


def _check_strategy_retry(workspace) -> None:
    from exoma.core.runtime.state import E2E_REPEAT_LIMIT

    root = workspace("e2e-strategy-")
    adapter = _adapter()
    env = {"E2E_USER": "private-fixture@example.test"}
    malformed = _SPEC_REPLY.replace('"contains": "/dashboard"', '"equals": "http://["')
    invalid_run = _run(root, adapter, _scenario(malformed), env=env)
    _write_request(root, "auto")
    invalid_auto = _execute(root, _adapter(spec=[malformed, malformed]), "verify-browser", env=env)
    for result in (invalid_run, invalid_auto):
        assert_true(result["meta"]["e2e"].get("reason") == "spec_invalid" and
                    not result["meta"]["e2e"].get("artifacts") and "expect_url.equals" in result["content"],
                    "malformed URL expectation is diagnosed before playback")
    original = _scenario()
    sibling = {"id": "title", "action": "expect_title", "equals": "Dashboard", "claim_id": "login-valid-user"}
    original["steps"].append(sibling)
    for _ in range(E2E_REPEAT_LIMIT):
        _run(root, adapter, original, fake="app_fail", env=env)
    state_path = workflow_paths(root, _SESSION_ID)["state"]
    state_text = state_path.read_text(encoding="utf-8")
    legacy_repeat = json.loads(state_text)["e2e_repeat"]
    assert_true(env["E2E_USER"] not in state_text and "/dashboard" not in json.dumps(
        json.loads(state_text)["e2e_repeat"]["strategy"]), "snapshot persists fingerprints rather than input values")
    edited = _scenario()
    edited["steps"][-1]["id"] = "rename-only"
    edited["steps"].append(dict(sibling, equals="Unreached"))
    held = _run(root, adapter, edited, env=env)
    assert_true(held["meta"]["e2e"]["reason"] == "repeat_failure", "IDs and the unreached tail cannot open a retry")
    # An auto draft is generated under this invocation, and an identical failing prefix
    # is refused before playback despite the validated draft and its different tail.
    _write_request(root, "auto")
    auto = _execute(root, _adapter(), "verify-browser", env=env)
    assert_true(auto["meta"]["e2e"]["reason"] == "repeat_failure" and not auto["meta"]["e2e"].get("artifacts"),
                "auto compares its fresh draft before opening the browser")
    invalid = _scenario()
    invalid["steps"].pop()
    assert_true(_run(root, adapter, invalid, env=env)["meta"]["e2e"]["reason"] == "spec_invalid",
                "a retry never admits an invalid candidate")
    # A second assertion covers the same claim. The new player run can really pass
    # without ever exercising the old condition.
    shortened = _scenario()
    shortened["steps"][-1] = sibling
    start = _SPEC_REPLY.index('{"version": 1')
    end = _SPEC_REPLY.index("\n```", start)
    shortened_spec = _SPEC_REPLY[:start] + json.dumps(shortened) + _SPEC_REPLY[end:]
    prepared = _draft(root, _adapter(spec=shortened_spec), env=env)
    assert_true(_draft_info(prepared)["status"] == "ready", "draft alone does not spend the retry")
    _write_request(root, "auto")
    material_auto = _execute(root, _adapter(spec=shortened_spec), "verify-browser", env=env)
    for invocation, result in enumerate([material_auto, _run(root, adapter, shortened, env=env)]):
        meta = result["meta"]["e2e"]
        if invocation == 0:
            assert_true(meta["repeat_released"]["by"] == "strategy_changed" and
                        "assert-dashboard" in meta["repeat_released"]["changes"][0]["previous"], "removed failed assertion admits retry")
        gap = meta["coverage_gaps"][0]
        assert_true(gap["step"] == "assert-dashboard" and meta["browser_verdict"] == "pass" and
                    result["meta"]["verdict"] == "incomplete" and "assert-dashboard" in result["content"],
                    "a current browser pass retains the prior assertion in verification")
        directory = Path(meta["artifacts"])
        assert_true(read_json_file(directory / "report.json")["coverage_gaps"] == [gap] and
                    gap["run"] in (directory / "evidence.md").read_text(encoding="utf-8"), "reviewer receives the original receipt")
        assert_true("repeat_failures_resolved" not in meta, "a partial pass cannot retire the failure hint")
    fake_player = e2e_runner.run_player
    def pass_url_predicate(*args, **kwargs):
        playback = fake_player(*args, **kwargs)
        # Supply the sample Chromium's URL predicate returns. The generic fake
        # only reports the end-of-step URL, which cannot stand in for that sample.
        base = json.loads(kwargs["stdin_payload"])["config"]["base_url"]
        for event in playback["events"]:
            if event.get("action") == "expect_url" and event.get("status") == "passed":
                event["actual"] = {"url": base.rstrip("/") + "/dashboard"}
        return playback

    with patch.object(e2e_runner, "run_player", side_effect=pass_url_predicate):
        restored = _run(root, adapter, original, env=env)["meta"]["e2e"]
    assert_true(restored["coverage_gaps"] == [] and restored.get("repeat_failures_resolved"),
                "an observed equivalent pass discharges the gap")
    state_text = workflow_paths(root, _SESSION_ID)["state"].read_text(encoding="utf-8")
    assert_true(env["E2E_USER"] not in state_text, "retry state cannot contain a resolved credential")

    # A v2 receipt identifies the target but did not bind the preceding dynamic fill.
    prior = legacy_repeat["strategy"]
    prior["version"] = 2
    for row in prior["steps"]:
        row.pop("input_token", None)
    state = read_json_file(state_path)
    state["e2e_repeat"] = legacy_repeat
    state_path.write_text(json.dumps(state), encoding="utf-8")
    with patch.object(e2e_runner, "run_player", side_effect=pass_url_predicate):
        legacy = _run(root, adapter, original, env=env, settings={"ignore_repeat_brake": True})
    assert_true(legacy["meta"]["verdict"] == "incomplete" and
                any(g["step"] == "assert-dashboard" for g in legacy["meta"]["e2e"]["coverage_gaps"]),
                "legacy evidence without the required input binding cannot discharge a known target")

    root = workspace("e2e-interrupted-strategy-")
    baseline = _scenario()
    baseline["steps"][-1] = dict(sibling, contains=404)
    del baseline["steps"][-1]["equals"]
    baseline["steps"].append(_scenario()["steps"][-1])
    for _ in range(E2E_REPEAT_LIMIT):
        _run(root, adapter, baseline, fake="app_fail", env=env)
    baseline["steps"][-2]["contains"] = "404"
    held = _run(root, adapter, baseline, env=env)["meta"]["e2e"]
    assert_true(held["reason"] == "repeat_failure" and not held.get("artifacts"),
                "numeric and string predicates with identical player behavior remain blocked")
    # Lose the outcome after dispatch. Cleanup releases the invocation lock, while
    # the next worker must still remember every candidate that may have acted.
    class Interrupted(BaseException):
        pass

    for predicate, tail, dispatch in (("A", "/a", True), ("A", "/other", False),
                                      ("B", "/b", True), ("A", "/a", False)):
        candidate = json.loads(json.dumps(baseline))
        candidate["steps"][-2]["contains"] = predicate
        candidate["steps"][-1]["contains"] = tail
        with patch.object(e2e_runner, "run_player", side_effect=Interrupted) as player:
            try:
                outcome = _run(root, adapter, candidate, env=env)
            except Interrupted:
                assert_true(dispatch, f"duplicate dispatch for {predicate}, {tail}")
            else:
                assert_true(not dispatch and outcome["meta"]["e2e"]["reason"] == "repeat_failure",
                            "an interrupted candidate must be refused before playback")
            assert_true(player.call_count == int(dispatch), "only material new candidates reach the player")
    baseline["steps"][0]["ready"] = [{"url": "/login"}]
    interrupted = _run(root, adapter, baseline, fake="launch_fail", env=env)["meta"]["e2e"]
    assert_true(interrupted["repeat_released"]["by"] == "strategy_changed" and interrupted["browser_verdict"] == "incomplete",
                "a material attempt with the retained assertion can stop before any step")
    del baseline["steps"][-2]
    reduced = _run(root, adapter, baseline, env=env)
    assert_true(reduced["meta"]["verdict"] == "incomplete" and
                any(g["step"] == "title" for g in reduced["meta"]["e2e"]["coverage_gaps"]),
                "a harness outcome does not erase the unexercised assertion's receipt")
    state_path = workflow_paths(root, _SESSION_ID)["state"]
    state = read_json_file(state_path)
    retained = next(iter(state["e2e_coverage_gaps"].values()))
    retained[0]["target"] = []
    state_path.write_text(json.dumps(state), encoding="utf-8")
    broken = _run(root, adapter, baseline, env=env)["meta"]["e2e"]
    assert_true(broken["reason"] == "harness_error" and not broken.get("artifacts"),
                "malformed stored target stops with a structured history error before playback")

    root = workspace("e2e-interrupted-project-tests-")
    marker = root / ".workflow" / "dispatch-count"
    script = "from pathlib import Path\nwith Path('.workflow/dispatch-count').open('a') as out: out.write('x')\n"
    for path in ("one.py", "two.py"):
        (root / path).write_text(script, encoding="utf-8")
    url_log = root / ".workflow" / "url-arguments"
    (root / "receive_url.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "with Path('.workflow/url-arguments').open('a') as out: print(sys.argv[1], file=out)\n",
        encoding="utf-8",
    )
    settings = {"existing_test_command": [sys.executable, "{files}"], "existing_test_allowlist": ["*.py"],
                "base_url": "http://localhost:8000/a"}
    other_url = "http://localhost:8000/b"
    original = _scenario()
    for _ in range(E2E_REPEAT_LIMIT):
        _run(root, adapter, original, fake="app_fail", env=env, settings=settings)
    first = [{"path": "one.py", "covers": ["login-valid-user"]}]
    second = [{"path": "two.py", "covers": ["login-valid-user"]}]
    run_tests = e2e_runner.e2e_existing.run

    def interrupt_after_tests(*args, **kwargs):
        assert_true(run_tests(*args, **kwargs)["status"] == "passed", "real command reached the fixture")
        raise Interrupted

    original["steps"][-1]["contains"] = "/changed"
    with patch.object(e2e_runner.e2e_existing, "run", side_effect=interrupt_after_tests), \
            patch.object(e2e_runner, "run_player") as player:
        try:
            _run(root, adapter, original, env=env, settings=settings, existing_tests=first)
        except Interrupted:
            pass
        assert_true(marker.read_text() == "x" and not player.called, "interruption falls between the two stages")
    original["steps"][-1]["contains"] = "/different"
    held = _run(root, adapter, original, env=env, settings=settings, existing_tests=first)
    assert_true(held["meta"]["e2e"].get("reason") == "repeat_failure" and marker.read_text() == "x",
                "changing the browser predicate cannot rerun an interrupted project command")
    held = _run(root, adapter, original, env=env, settings=dict(settings, base_url=other_url), existing_tests=first)
    assert_true(held["meta"]["e2e"].get("reason") == "repeat_failure" and marker.read_text() == "x",
                "a different base path that never reaches the command cannot replay the same subprocess")
    held = _run(root, adapter, original, env=env, settings=settings, existing_tests=second + first)
    assert_true(held["meta"]["e2e"].get("reason") == "repeat_failure" and marker.read_text() == "x",
                "adding or reordering files cannot rerun a reserved test")
    with patch.object(e2e_runner.e2e_existing, "run", side_effect=interrupt_after_tests):
        try:
            _run(root, adapter, original, env=dict(env, E2E_USER="alternate-fixture"),
                 settings=settings, existing_tests=first)
        except Interrupted:
            pass
    assert_true(marker.read_text() == "xx", "a distinct project-test input has its own reservation")
    held = _run(root, adapter, original, env=env, settings=settings, existing_tests=first)
    state_text = workflow_paths(root, _SESSION_ID)["state"].read_text(encoding="utf-8")
    assert_true(held["meta"]["e2e"].get("reason") == "repeat_failure" and
                all(value not in state_text for value in (env["E2E_USER"], "alternate-fixture")),
                "the first reservation survives the second without persisting either input")
    url_test = [{"path": "receive_url.py", "covers": ["login-valid-user"]}]
    url_settings = dict(settings, existing_test_command=[sys.executable, "{files}", "--target={base_url}"])
    with patch.object(e2e_runner.e2e_existing, "run", side_effect=interrupt_after_tests):
        for url in (settings["base_url"], other_url):
            try:
                _run(root, adapter, original, env=env, settings=dict(url_settings, base_url=url), existing_tests=url_test)
            except Interrupted:
                pass
    expected_args = ["--target=" + url for url in (settings["base_url"], other_url)]
    held = _run(root, adapter, original, env=env, settings=url_settings, existing_tests=url_test)
    assert_true(held["meta"]["e2e"].get("reason") == "repeat_failure" and url_log.read_text().splitlines() == expected_args,
                "each distinct expanded URL argument reaches the subprocess once, including after interruption")
    original["steps"][-1]["contains"] = "/changed"
    fresh = _run(root, adapter, original, env=env, settings=settings, existing_tests=second)
    assert_true(fresh["meta"]["e2e"]["existing_tests"]["status"] == "passed" and marker.read_text() == "xxx",
                "a disjoint project test and the never-dispatched browser prefix can run")


def _check_origin_alias_history(workspace):
    from exoma.core.evidence.e2e.spec import assertion_observations, dispatch_prefix, strategy_steps
    from exoma.core.runtime.state import browser_receipt_key, load_workspace_state

    for before, after in (("http://localhost:80", "http://localhost"),
                          ("https://localhost", "https://localhost:443")):
        root = workspace("e2e-browser-alias-")
        adapter, original = _adapter(), _scenario()
        values = {"E2E_USER": "alias-fixture"}
        loaded = load_workspace_state(root, _SESSION_ID)
        path = loaded["paths"]["state"]
        key = browser_receipt_key(root)
        scope = (str(root.resolve()), _SESSION_ID, before)
        rows = strategy_steps(original, before, values=values, receipt_key=key,
                              receipt_scope=scope, legacy=True)
        row = rows[-1]
        sample = {"type": "progress", "status": "failed", "error": {"kind": "assertion"},
                  "step_id": row["id"], "actual": {"url": before + "/login"}}
        target = assertion_observations(rows, [sample], before, legacy=True)[row["proof"]]["target"]
        gap = {"step": row["id"], "claim": row["claim"], "proof": row["proof"], "target": target,
               "input_token": row["input_token"], "attempt": 1, "run": "original"}
        state = loaded["state"]
        state["e2e_coverage_gaps"] = {before: [dict(gap, removed=True)], after: [gap]}
        path.write_text(json.dumps(state), encoding="utf-8")
        reduced = dict(original, steps=[*original["steps"][:-1], {
            "id": "title", "action": "expect_title", "equals": "Dashboard", "claim_id": row["claim"]}])
        def run(scenario, base):
            return _run(root, adapter, scenario, env=values, settings={"base_url": base})

        partial = run(reduced, after)
        gaps = partial["meta"]["e2e"]["coverage_gaps"]
        assert_true(_verify_exit_code("verify", partial) == 2 and len(gaps) == 1 and gaps[0]["removed"]
                    and gaps[0]["step"] == "assert-dashboard", "both spellings retain the stricter old gap")
        other = run(reduced, "http://localhost:8080")
        assert_true(_verify_exit_code("verify", other) == 0, "the other port has independent obligations")
        player = e2e_runner.run_player
        def passed(*args, **kwargs):
            playback = player(*args, **kwargs)
            for event in playback["events"]:
                if event.get("action") == "expect_url" and event.get("status") == "passed":
                    event["actual"] = {"url": after + "/dashboard"}
            return playback
        with patch.object(e2e_runner, "run_player", side_effect=passed):
            restored = run(original, after)
        assert_true(_verify_exit_code("verify", restored) == 0 and not restored["meta"]["e2e"]["coverage_gaps"],
                    "the matching observation under the other spelling retires the original receipt")

        # An older executable reserved the changed prefix, then stopped. Neither
        # a new base spelling nor release of its runtime streak proves it finished.
        basis = {"version": 3, "steps": rows, "failed": len(rows) - 1, "run": "prior", "attempt": 1,
                 "observations": {row["proof"]: {"target": target, "status": "failed"}}}
        candidate = _scenario()
        candidate["steps"][-1]["contains"] = "/repair"
        prior_rows = strategy_steps(candidate, before, legacy=True)
        state = read_json_file(path)
        state["e2e_repeat"] = {"strategy": basis, "admitted": [dispatch_prefix(basis, prior_rows)],
                               "origin": before, "bucket": "app", "streak": 3, "signature": "historical",
                               "test_dispatches": [], "runtime": "older"}
        path.write_text(json.dumps(state), encoding="utf-8")
        with patch.object(e2e_runner, "run_player") as player:
            for _ in range(2):
                held = run(candidate, after)
                assert_true(held["meta"]["e2e"]["reason"] == "repeat_failure" and not player.called,
                            "legacy dispatch stays reserved across the default port and runtime change")


def _check_padded_dispatch_history(workspace):
    from exoma.core.evidence.e2e.spec import dispatch_prefix, strategy_steps
    from exoma.core.runtime.state import load_workspace_state

    for scheme, port in (("http", "80"), ("https", "443")):
        host = f"{scheme}://localhost:"
        standard, padded, pinned, old_base = [host + zeros + port for zeros in ("", "0", "000", "00000")]
        other_port = host + "8080"
        root = workspace("e2e-padded-reservation-")
        loaded = load_workspace_state(root, _SESSION_ID)
        state, path = loaded["state"], loaded["paths"]["state"]
        adapter = _adapter()
        settings = {"base_url": standard, "allowed_origins": [pinned, other_port]}

        number = 0 if scheme == "http" else 123

        def scenario(urls, equals, assertion_id="check-url"):
            navigation = [{"action": "goto", "id": f"open-{n}", "url": url} for n, url in enumerate(urls)]
            navigation.insert(1, {"action": "expect_url", "id": assertion_id, "equals": equals,
                                  "claim_id": "login-valid-user"})
            return dict(_scenario(), steps=[*navigation, {
                "action": "expect_title", "id": "title", "equals": "Ready", "claim_id": "login-valid-user"}])

        suffix = "/replacement?q=1#top"
        failed = scenario(["/first", "/second", "/old"], "/old-predicate")
        basis = {"version": 3, "steps": strategy_steps(failed, old_base, legacy=True),
                 "failed": 3, "observations": {}, "run": "legacy", "attempt": 1}
        replacement = scenario([padded + "/first", pinned + "/second", old_base + suffix], str(number))
        reserved = dispatch_prefix(basis, strategy_steps(replacement, old_base, legacy=True))
        state["e2e_repeat"] = {"origin": old_base, "bucket": "app", "streak": 3, "runtime": "older",
                               "signature": "legacy", "strategy": basis, "admitted": [reserved]}
        path.write_text(json.dumps(state), encoding="utf-8")

        def retry(last, equals=number, assertion_id="check-url"):
            steps = scenario([standard + "/first", standard + "/second", last], equals, assertion_id)
            return _run(root, adapter, steps, settings=settings)

        with patch.object(e2e_runner, "run_player", side_effect=AssertionError("reserved prefix reached playback")):
            for _ in range(2):
                assert_true(retry(standard + suffix)["meta"]["e2e"].get("reason") == "repeat_failure",
                            "reloading a mixed padded prefix must still refuse an equivalent dispatch")
            assert_true(retry(standard + suffix, assertion_id="renamed")["meta"]["e2e"].get("reason") == "repeat_failure",
                        "renaming a numeric URL assertion still matches the reserved string operand")
            assert_true(retry(padded + suffix)["meta"]["e2e"].get("reason") == "spec_invalid",
                        "a legacy key alternative cannot authorize navigation to an unlisted literal origin")

        for distinct in (standard + "/different?q=1#top", standard + "/replacement?q=2#top",
                         standard + "/replacement?q=1#other", other_port + suffix):
            path.write_text(json.dumps(state), encoding="utf-8")
            with patch.object(e2e_runner, "run_player", wraps=e2e_runner.run_player) as player:
                retry(distinct)
            player.assert_called_once()

        path.write_text(json.dumps(state), encoding="utf-8")
        with patch.object(e2e_runner, "run_player", wraps=e2e_runner.run_player) as player:
            retry(standard + suffix, equals=number + 1)
        player.assert_called_once()


def _check_legacy_occurrences_and_operands(workspace):
    from exoma.core.evidence.e2e.spec import assertion_observations, dispatch_prefix, strategy_steps
    from exoma.core.runtime.state import load_workspace_state

    implicit, explicit = "http://localhost", "http://localhost:80"
    root = workspace("e2e-legacy-occurrences-")
    adapter = _adapter()
    loaded = load_workspace_state(root, _SESSION_ID)
    state, path = loaded["state"], loaded["paths"]["state"]
    start = {"action": "goto", "id": "start", "url": "/start"}
    absolute = {"action": "goto", "id": "open", "url": explicit + "/account"}
    more = {"action": "goto", "id": "details", "url": implicit + "/details"}
    first = {"action": "expect_url", "id": "first", "equals": explicit + "/dashboard", "claim_id": "login-valid-user"}
    second = dict(first, id="second", equals=implicit + "/dashboard")
    original = dict(_scenario(), steps=[start, absolute, more, first, second])
    rows = strategy_steps(original, implicit, legacy=True)
    sample = {"type": "progress", "status": "failed", "error": {"kind": "assertion"},
              "step_id": "first", "actual": {"url": implicit + "/details"}}
    observations = assertion_observations(rows, [sample], implicit, legacy=True)
    basis = {"version": 3, "steps": rows, "failed": 3, "run": "old-run", "attempt": 1, "observations": observations}
    state["e2e_repeat"] = {"strategy": basis, "admitted": [], "origin": implicit, "bucket": "app",
                           "test_dispatches": [], "streak": 3, "signature": "old-signature", "runtime": "older"}
    current = [start, dict(absolute, url=implicit + "/account"), dict(more, url=explicit + "/details")]
    changed = dict(first, equals=implicit + "/repaired")
    old_candidate = dict(original, steps=[start, absolute, more, dict(changed, equals=explicit + "/repaired")])
    reserved = dispatch_prefix(basis, strategy_steps(old_candidate, implicit, legacy=True))
    state["e2e_repeat"]["admitted"] = [reserved]
    path.write_text(json.dumps(state), encoding="utf-8")
    padded = "http://localhost:080"
    def run(steps):
        return _run(root, adapter, dict(original, steps=steps),
                    settings={"base_url": explicit, "allowed_origins": [implicit, explicit, padded]})

    with patch.object(e2e_runner, "run_player") as player:
        held = run([*current, changed])
        assert_true(held["meta"]["e2e"]["reason"] == "repeat_failure" and not player.called,
                    f"mixed-prefix reservation should block dispatch: {held['content']}")

    # The reservation contains a replacement URL absent from the failed basis.
    replacement = dict(absolute, url=explicit + "/replaced")
    reserved_steps = [start, replacement, more, changed]
    state["e2e_repeat"]["admitted"] = [dispatch_prefix(
        basis, strategy_steps(dict(original, steps=reserved_steps), implicit, legacy=True))]
    path.write_text(json.dumps(state), encoding="utf-8")
    with patch.object(e2e_runner, "run_player", side_effect=AssertionError("reserved prefix reached playback")) as player:
        held = run([start, dict(replacement, url=padded + "/replaced"), more, changed])
        assert_true(held["meta"]["e2e"].get("reason") == "repeat_failure" and not player.called,
                    "a padded default port must match the persisted standard-port reservation before playback")
    path.write_text(json.dumps(state), encoding="utf-8")
    with patch.object(e2e_runner, "run_player", wraps=e2e_runner.run_player) as player:
        distinct = run([start, dict(replacement, url=padded + "/different"), more, changed])
        release = distinct["meta"]["e2e"]["repeat_released"]
        assert_true(player.call_count == 1 and release["by"] == "runtime_changed" and release["changes"],
                    "a different replacement path can run and report its strategy changes after upgrade")

    state["e2e_repeat"]["admitted"] = []
    def reset():
        path.write_text(json.dumps(state), encoding="utf-8")
    reset()
    actual_player = e2e_runner.run_player
    def passed(*args, **kwargs):
        playback = actual_player(*args, **kwargs)
        for event in playback["events"]:
            if event.get("action") == "expect_url" and event.get("status") == "passed":
                event["actual"] = {"url": implicit + "/dashboard"}
        return playback
    with patch.object(e2e_runner, "run_player", side_effect=passed):
        partial = run([*current, first])
        gaps = partial["meta"]["e2e"]["coverage_gaps"]
        assert_true(_verify_exit_code("verify", partial) == 2 and [g["step"] for g in gaps] == ["second"]
                    and gaps[0]["removed"], "one observed occurrence leaves the other removed and outstanding")
        again = run([*current, first])
        assert_true(_verify_exit_code("verify", again) == 2, "repeating a reduced run cannot reuse its witness")
        reset()
        restored = run([*current, first, second])
        assert_true(_verify_exit_code("verify", restored) == 0 and not restored["meta"]["e2e"]["coverage_gaps"],
                    "two observed occurrences close the two receipts on the original mixed-spelling flow")
        # Both original targets are known when the later assertion failed. A
        # repeated single observation must still be insufficient, even after a
        # fresh invocation reloads the gap. Restoring both must allow recovery.
        basis["failed"] = 4
        basis["observations"] = assertion_observations(rows, [
            dict(sample, status="passed", error=None),
            dict(sample, step_id="second")], implicit, legacy=True)
        reset()
        for _ in range(2):
            reduced = run([*current, first])
            assert_true(_verify_exit_code("verify", reduced) == 2, "a known target cannot reuse a spent occurrence")
        restored = run([*current, first, second])
        assert_true(_verify_exit_code("verify", restored) == 0, "restoring the second known target closes the ledger")

        # Write an explicit-base history whose field order differs from ID
        # sort order. The restored operands both use the implicit spelling.
        first = dict(first, id="z-first", equals=implicit + "/dashboard")
        second = dict(second, id="a-second", equals=explicit + "/dashboard")
        rows = strategy_steps(dict(original, steps=[start, absolute, more, first, second]), explicit, legacy=True)
        basis.update(steps=rows, observations=assertion_observations(rows, [
            dict(sample, step_id=first["id"], status="passed", error=None),
            dict(sample, step_id=second["id"])], explicit, legacy=True))
        state["e2e_repeat"]["origin"] = explicit
        reset()
        partial = run([*current, first])
        assert_true(_verify_exit_code("verify", partial) == 2, "the reduced run persists one outstanding receipt")
        renamed = dict(first, id="renamed-first", equals=implicit + "/dashboard")
        partial = run([*current, renamed])
        assert_true(_verify_exit_code("verify", partial) == 2, "renaming one occurrence cannot spend it twice")
        renamed_second = dict(renamed, id="renamed-second")
        wrong = run([*current, renamed, dict(renamed_second, equals=implicit + "/other")])
        assert_true(_verify_exit_code("verify", wrong) == 2, "a different URL predicate cannot retire the receipt")
        restored = run([*current, renamed, renamed_second])
        assert_true(_verify_exit_code("verify", restored) == 0 and not restored["meta"]["e2e"]["coverage_gaps"],
                    "two renamed equivalent assertions recover both known legacy targets after reload")


def _check_interrupted_test_upgrade(workspace) -> None:
    from exoma.core.runtime.state import E2E_REPEAT_LIMIT

    class Interrupted(BaseException):
        pass

    run_tests = e2e_runner.e2e_existing.run
    def stop_after_command(*args, **kwargs):
        assert_true(run_tests(*args, **kwargs)["status"] == "passed", "the subprocess ran before interruption")
        raise Interrupted

    for layout, before, after in (
        ("embedded-v1", "http://localhost:80", "http://localhost"),
        ("embedded-v2", "https://localhost:443", "https://localhost"),
        ("legacy-map", "http://localhost", "http://localhost:80"),
        ("current", "https://localhost", "https://localhost:443"),
        ("legacy-map", "http://localhost:80", "http://localhost"),
        ("current", "http://localhost:8000", "http://localhost:8000"),
    ):
        root = workspace("e2e-test-upgrade-")
        settings = {"base_url": before + "/a", "existing_test_command": [sys.executable, "{files}"],
                    "existing_test_allowlist": ["*.py"]}
        script = ("from pathlib import Path\n"
                  "with Path('.workflow/calls').open('a') as f: print(Path(__file__).name, file=f)\n")
        for name in ("original.py", "unrelated.py"):
            (root / name).write_text(script, encoding="utf-8")
        selected = [{"path": "original.py", "covers": ["login-valid-user"]}]
        unrelated = [{"path": "unrelated.py", "covers": ["login-valid-user"]}]
        adapter, scenario = _adapter(), _scenario()
        env = {"E2E_USER": "upgrade-fixture"}
        with patch.object(e2e_runner, "runtime_identity", return_value="prior-build"):
            for _ in range(E2E_REPEAT_LIMIT):
                _run(root, adapter, scenario, settings=settings, env=env, fake="app_fail")
            scenario["steps"][-1]["contains"] = "/repair"
            origin_key = e2e_runner.reservation_origin if layout == "current" else str
            with patch.object(e2e_runner, "reservation_origin", origin_key), \
                    patch.object(e2e_runner.e2e_existing, "run", side_effect=stop_after_command):
                try:
                    _run(root, adapter, scenario, settings=settings, env=env, existing_tests=selected)
                except Interrupted:
                    pass
        calls = root / ".workflow" / "calls"
        assert_true(calls.read_text().splitlines() == ["original.py"], "old build dispatched exactly once")
        other = dict(settings, base_url="http://localhost:8001/a")
        if layout.startswith("embedded-"):
            # Both candidate builds originally kept receipts inside the streak.
            # The v1 key is incomparable; an embedded v2 receipt still identifies the file.
            path = workflow_paths(root, _SESSION_ID)["state"]
            state = read_json_file(path)
            state["e2e_repeat"]["origin"] = before
            receipts = state.pop("e2e_pending_tests")[before]
            if layout == "embedded-v1":
                receipts = [{"key": "a" * 64, "files": ["b" * 64]}]
            state["e2e_repeat"]["test_dispatches"] = receipts
            path.write_text(json.dumps(state), encoding="utf-8")
        if layout == "embedded-v2":
            # Visiting a different origin first can replace the old streak too.
            _run(root, adapter, scenario, settings=other, env=env)
        settings["base_url"] = after + "/a"
        held = _run(root, adapter, scenario, settings=settings, env=env, existing_tests=selected)["meta"]["e2e"]
        if before == after:
            assert_true(held.get("repeat_released", {}).get("by") == "runtime_changed", "runtime change releases the old streak")
        assert_true(held.get("reason") == "repeat_failure" and calls.read_text().splitlines() == ["original.py"],
                    "releasing an old runtime streak must preserve its interrupted subprocess")
        _run(root, adapter, scenario, settings=other, env=env, existing_tests=selected)
        _run(root, adapter, scenario, settings=settings, env=env)
        if layout != "embedded-v1":
            for _ in range(2):
                _run(root, adapter, scenario, settings=settings, env=env, existing_tests=unrelated)
        held = _run(root, adapter, scenario, settings=dict(settings, ignore_repeat_brake=True),
                    env=env, existing_tests=selected)["meta"]["e2e"]
        expected = ["original.py", "original.py"] + ([] if layout == "embedded-v1" else ["unrelated.py"] * 2)
        assert_true(held.get("reason") == "repeat_failure" and calls.read_text().splitlines() == expected,
                    "other outcomes clear only their own reservation; the interrupted command stays held")
        if layout == "current" and before != after:
            settings["existing_test_command"] = [sys.executable, "{files}", "{base_url}"]
            with patch.object(e2e_runner.e2e_existing, "run", side_effect=stop_after_command):
                for spelling in (before, after):
                    try:
                        _run(root, adapter, scenario, env=env, existing_tests=selected,
                             settings=dict(settings, base_url=spelling + "/a", ignore_repeat_brake=True))
                    except Interrupted:
                        pass
            assert_true(calls.read_text().splitlines() == expected + ["original.py"] * 2,
                        "canonical origins preserve differences in actual expanded argv")


def _check_corrupt_history_and_timeout(workspace):
    from exoma.core.runtime.state import load_workspace_state

    root = workspace("e2e-corrupt-history-")
    loaded = load_workspace_state(root, _SESSION_ID)
    path = loaded["paths"]["state"]
    for field in ("e2e_pending_tests", "e2e_coverage_gaps"):
        path.write_text(json.dumps({**loaded["state"], field: "broken"}))
        for phase in ("draft", "auto", "run"):
            _write_request(root, phase, scenario=_scenario() if phase == "run" else None)
            with patch.object(e2e_runner, "run_player") as player, patch.object(e2e_runner, "_draft") as provider:
                meta = _execute(root, _adapter(), "verify-browser")["meta"]
            assert_true(meta["e2e"]["reason"] == "harness_error" and not player.called and not provider.called
                        and read_json_file(path)[field] == "broken", "invalid history is preserved before dispatch")
            if phase == "run":
                assert_true(meta["verdict"] == "incomplete", "run retains its verification envelope")
            else:
                assert_true(meta["phase"] == "draft" and "verdict" not in meta
                            and meta["e2e"]["draft"]["status"] == "blocked", "preparation returns a blocked draft")

    root = workspace("e2e-timeout-reservation-")
    (root / "sample.py").write_text("pass")
    selected = [{"path": "sample.py", "covers": ["login-valid-user"]}]
    settings = {"existing_test_command": [sys.executable, "{files}"], "existing_test_allowlist": ["*.py"]}
    kwargs = dict(settings=settings, env={"E2E_USER": "fixture"}, existing_tests=selected)
    timeout = {"status": "timeout", "returncode": None, "duration_seconds": 1, "files": ["sample.py"],
               "covers": ["login-valid-user"], "output_tail": "", "cleanup_confirmed": False}
    with patch.object(e2e_runner.e2e_existing, "run", return_value=timeout) as command:
        with patch.object(e2e_runner, "run_player", wraps=e2e_runner.run_player) as player:
            interrupted = _run(root, _adapter(), _scenario(), **kwargs)
        player.assert_not_called()
        meta = interrupted["meta"]
        details = meta["e2e"]
        report = read_json_file(Path(details["artifacts"]) / "report.json")
        stage = next(s for s in details["stages"] if s["stage"] == 2)
        assert_true(meta["verdict"] == "incomplete" and report["reason"] == "timeout"
                    and not report["finished"] and report["steps"]["total"] == 0
                    and report["existing_tests"][0]["cleanup_confirmed"] is False
                    and stage["status"] == "skipped" and stage["attempts"] == 0,
                    "an uncertain project timeout produces a durable incomplete report before any browser attempt")
        _run(root, _adapter(), _scenario(), settings=settings, env=kwargs["env"])
        settings["ignore_repeat_brake"] = True
        held = _run(root, _adapter(), _scenario(), **kwargs)
        assert_true(command.call_count == 1 and held["meta"]["e2e"]["reason"] == "repeat_failure",
                    "even a durable timeout report cannot release a possibly live subprocess")

    (root / "second.py").write_text("from pathlib import Path\nwith Path('.workflow/effects').open('a') as f: f.write('x')\n")
    selected[0] = dict(selected[0], path="second.py")
    write_json = e2e_runner.e2e_redact.write_json
    def fail_report(path, payload):
        if path.name == "report.json":
            raise OSError("report unavailable")
        return write_json(path, payload)

    with patch.object(e2e_runner.e2e_redact, "write_json", side_effect=fail_report):
        try:
            _run(root, _adapter(), _scenario(), **kwargs)
        except OSError:
            pass
    held = _run(root, _adapter(), _scenario(), **kwargs)
    assert_true(held["meta"]["e2e"]["reason"] == "repeat_failure" and (root / ".workflow/effects").read_text() == "x",
                "a command whose report could not be stored stays reserved")


def _check_history_failure_after_browser_spends_the_turn(workspace) -> None:
    """The one harness_error that comes AFTER a browser ran still spends the turn's verify."""
    root = workspace("e2e-history-after-browser-")
    (root / "one.py").write_text("print('ok')\n", encoding="utf-8")
    settings = {"existing_test_command": [sys.executable, "{files}"], "existing_test_allowlist": ["*.py"],
                "base_url": "http://localhost:8000/a"}
    real_record = e2e_runner.record_e2e_test_dispatch

    def fail_completion(*args, **kwargs):
        if kwargs.get("completed"):
            raise OSError("fixture: history not writable")
        return real_record(*args, **kwargs)

    with patch.object(e2e_runner, "record_e2e_test_dispatch", side_effect=fail_completion):
        result = _run(root, _adapter(), _scenario(), env={"E2E_USER": "user@example.test"}, settings=settings,
                      existing_tests=[{"path": "one.py", "covers": ["login-valid-user"]}])
    e2e = result["meta"]["e2e"]
    assert_true(e2e.get("reason") == "harness_error" and result["meta"].get("verdict") == "incomplete",
                f"a lost history after the browser is still a harness error: {e2e.get('reason')}")
    assert_true("browser_verdict" in e2e and _browser_run_reached("verify-browser", result),
                "the browser ran, so the result spends the turn and a same-turn replay stays refused")


def _check_auto_browser_flow(workspace) -> None:
    """One invocation owns preparation, gates, player and review, without file handoff."""
    root = workspace("e2e-auto-current-")
    adapter = _adapter(spec=_SPEC_REPLY.replace('"/login"', '"/current-login"'))
    _write_request(root, "auto", settings={"base_url": "http://app.test"})
    request_before = request_path(root, _SESSION_ID).read_bytes()
    config_before = workflow_paths(root)["config"].read_bytes()
    stale = {"status": "ready", "scenario": _scenario(), "existing_tests": [], "spec_notes": []}
    other_draft = draft_path(root, "other-session")
    other_draft.parent.mkdir(parents=True, exist_ok=True)
    other_draft.write_text(json.dumps(stale), encoding="utf-8")
    other_before = other_draft.read_bytes()
    saved_draft = draft_path(root, _SESSION_ID)
    saved_draft.write_text(json.dumps(stale), encoding="utf-8")
    original_draft = e2e_runner._draft
    original_delegate = Executor._run_delegated
    tokens = []

    def prepare_then_replace_artifact(*args, **kwargs):
        prepared = original_draft(*args, **kwargs)
        # Stronger than seeding an old file: even a file replaced AFTER preparation
        # cannot change the scenario that this invocation sends to the player.
        saved_draft.write_text(json.dumps(stale), encoding="utf-8")
        return prepared

    def observe_lock(executor, *args, **kwargs):
        tokens.append((kwargs.get("lock_claim") or {}).get("token"))
        return original_delegate(executor, *args, **kwargs)

    network = {"hosts": ["app.test"], "write_hosts": ["app.test"], "pins": {"app.test": "127.0.0.1"}}
    with patch.object(e2e_runner, "_draft", side_effect=prepare_then_replace_artifact), \
            patch.object(Executor, "_run_delegated", observe_lock), \
            patch.object(e2e_runner, "preflight", return_value={"ok": True, "checks": [], "network": network}), \
            patch.object(e2e_runner, "run_player", wraps=e2e_runner.run_player) as player:
        result = _execute(root, adapter, "verify-browser", env={"E2E_USER": "operator@example.test"})
    meta = result["meta"]
    assert_true(meta.get("command") == "verify" and meta.get("phase") == "run" and meta.get("verdict") == "pass",
                f"auto returns the final verification, not its draft: {meta}")
    assert_true(_verify_exit_code("verify", result) == 0 and player.call_count == 1, "one auto invocation starts one player on a clean pass")
    payload = json.loads(player.call_args.kwargs["stdin_payload"])
    assert_true(payload["scenario"]["steps"][0]["url"] == "/current-login", "the player uses this invocation's preparation, never stale disk state")
    assert_true(payload["config"]["host_pins"] == network["pins"] and payload["config"]["write_hosts"] == network["write_hosts"],
                "auto keeps the preflight decision and resolver pins")
    assert_true(_commands(adapter) == ["e2e_spec", "verify"] and len(tokens) == 2 and tokens[0] and tokens[0] == tokens[1],
                "preparation and review share one runtime lock")
    assert_true([stage.get("stage") for stage in meta["e2e"]["stages"]] == [1, 2, 3], "auto retains all three stages")
    assert_true(request_path(root, _SESSION_ID).read_bytes() == request_before and workflow_paths(root)["config"].read_bytes() == config_before,
                "auto never rewrites the request into a run or changes project settings")
    assert_true(other_draft.read_bytes() == other_before, "another session's preparation is untouched")
    assert_true(len(_e2e_rows(root)) == 1 and _e2e_rows(root)[0]["spec_source"] == "e2e_spec", "one auto execution records one run with its actual spec source")

    proposal = _SPEC_REPLY.replace(
        "coverage_gap:\n- login-valid-user\n",
        "coverage_gap:\n- login-valid-user\n\nread_only_requests:\n- method: POST | endpoint: /api/search | source_refs: src/pages/Login.tsx:3 | reason: reads only\n",
    )
    for kind, spec, reason in (
        ("invalid", _SPEC_REPLY.replace('"role": "textbox", "name": "Email"', '"testid": "email"'), "spec_invalid"),
        ("credentials", _SPEC_REPLY, "env_missing"),
        ("approval", proposal, "read_only_approval_required"),
        ("proposal-port", proposal.replace("endpoint: /api/search", "endpoint: http://localhost:bad/api/search"), "spec_invalid"),
        ("secrets", _SPEC_REPLY, "secrets_invalid"),
        ("preflight", _SPEC_REPLY, "base_url_unreachable"),
        ("provider", _SPEC_REPLY, None),
    ):
        root = workspace(f"e2e-auto-{kind}-")
        _write_request(root, "auto")
        if kind == "secrets":
            target = secrets_path(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('{"profiles": "invalid"}', encoding="utf-8")
        adapter = _adapter(spec=spec, fail={"e2e_spec"} if kind == "provider" else None)
        with patch.dict(os.environ), patch.object(e2e_runner, "run_player") as player:
            os.environ.pop("E2E_USER", None)
            preflight_patch = patch.object(e2e_runner, "preflight", return_value={"ok": False, "checks": [], "reason": reason, "detail": "fixture"}) if kind == "preflight" else contextlib.nullcontext()
            with preflight_patch:
                result = _execute(root, adapter, "verify-browser", env=None if kind == "credentials" else {"E2E_USER": "operator@example.test"})
        assert_true(player.call_count == 0 and "verify" not in _commands(adapter), f"{kind} stops before player and review")
        assert_true(not _e2e_rows(root) and "verdict" not in result["meta"], f"{kind} preparation never records a completed verification")
        assert_true(not _browser_run_reached("verify-browser", result),
                    f"{kind} preparation leaves the turn's verification unspent, so the interview's re-dispatch is not a replay")
        if reason:
            assert_true(result["meta"]["e2e"].get("reason") == reason and _draft_info(result).get("status") != "ready",
                        f"{kind} names the pending material or invalid preparation: {result['meta']}")
        else:
            assert_true(not result.get("ok") and len(_usage_rows(root)) == 1, "failed preparation is returned and billed once")
        if kind == "approval":
            assert_true(result["meta"]["e2e"]["read_only_pending"][0]["endpoint"] == "/api/search", "pending endpoint remains an explicit user decision")
            assert_true("allowed_read_only_requests" not in json.loads(request_path(root, _SESSION_ID).read_text(encoding="utf-8"))["settings"], "auto never approves a proposal")

    root = workspace("e2e-auto-standing-approval-")
    config_path = workflow_paths(root)["config"]
    config = read_json_file(config_path)
    config["e2e"] = {"allowed_read_only_requests": ["POST http://LOCALHOST:8000/api/search"]}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    _write_request(root, "auto")
    result = _execute(root, _adapter(spec=proposal), "verify-browser", env={"E2E_USER": "operator@example.test"})
    assert_true(result["meta"].get("verdict") == "pass" and not result["meta"]["e2e"].get("read_only_pending"),
                "a relative proposal covered by a normalized absolute config approval runs without asking again")

    # Malformed ports are rejected at the request boundary, rather than crashing auto.
    for endpoint in ("http://localhost:bad/api/search", "http://localhost:70000/api/search", "http://[invalid/api/search"):
        root = workspace("e2e-auto-invalid-approval-")
        _write_request(root, "auto", settings={"allowed_read_only_requests": [f"POST {endpoint}"]})
        with patch.object(e2e_runner, "run_player") as player:
            result = _execute(root, _adapter(), "verify-browser", env={"E2E_USER": "operator@example.test"})
        assert_true(result["meta"]["e2e"].get("reason") == "request_invalid" and player.call_count == 0,
                    "malformed endpoint URLs return a request diagnosis before preparation/player")

    root = workspace("e2e-auto-invalid-standing-approval-")
    config_path = workflow_paths(root)["config"]
    config = read_json_file(config_path)
    config["e2e"] = {"allowed_read_only_requests": ["POST http://localhost:bad/api/search"]}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    _write_request(root, "auto")
    result = _execute(root, _adapter(spec=proposal), "verify-browser", env={"E2E_USER": "operator@example.test"})
    assert_true(result["meta"]["e2e"].get("reason") == "read_only_approval_required"
                and any("allowed_read_only_requests" in warning for warning in result["meta"]["e2e"].get("config_warnings") or []),
                "a malformed config approval is warned and dropped; it neither crashes nor approves the proposal")

    # A missing review produces DONE + an explicit verification gap: the existing
    # contract keeps exit 0 for that incomplete result, while fail/INCOMPLETE exit 2.
    for fake, fail, verdict, exit_code in (("app_fail", None, "fail", 2), ("pass", {"verify"}, "incomplete", 0), ("harness_fail", None, "incomplete", 2)):
        root = workspace("e2e-auto-verdict-")
        _write_request(root, "auto", settings={"max_retries": 0})
        adapter = _adapter(fail=fail)
        result = _execute(root, adapter, "verify-browser", fake=fake, env={"E2E_USER": "operator@example.test"})
        assert_true(result["meta"].get("command") == "verify" and result["meta"].get("verdict") == verdict and _verify_exit_code("verify", result) == exit_code,
                    f"auto preserves {fake}/{fail} verdict and exit: {result['meta'].get('verdict')} / {_verify_exit_code('verify', result)}")
        assert_true(len(_usage_rows(root)) == len(adapter.calls), "auto bills failed reviews once and never bills a review that did not run")

    root = workspace("e2e-auto-usage-")
    adapter = _MeteredAdapter({"e2e_spec": [_EVIDENCE_ONLY, _SPEC_ONLY.replace("```json\n", "").replace("\n```", ""), _SPEC_ONLY], "verify": [_REVIEW_CLEAN]})
    _write_request(root, "auto")
    result = _execute(root, adapter, "verify-browser", env={"E2E_USER": "operator@example.test"})
    rows = _usage_rows(root)
    assert_true(result["meta"].get("verdict") == "pass" and result["meta"]["e2e"]["repair"]["recovered"], "auto continues after bounded preparation repair")
    assert_true(len(rows) == len(adapter.calls) and [row.get("actual_input_tokens") for row in rows] == [usage["input_tokens"] for usage in adapter.usage],
                "auto retains every preparation, repair and review usage record exactly once")
    assert_true([row.get("e2e_stage") for row in rows] == ["draft", "draft", "draft", "run"],
                f"auto retains the stage of each usage record: {[row.get('e2e_stage') for row in rows]}")
    assert_true(len(_e2e_rows(root)) == 1 and sum(row.get("browser_seconds") is not None for row in rows) == 1,
                "auto records run and browser duration once")
    from exoma.core.audit.telemetry import e2e_metrics

    tokens = e2e_metrics(root)["by_run_kind"]["fake"]["tokens_per_run"]
    expected_tokens = sum(usage["input_tokens"] + usage["output_tokens"] for usage in adapter.usage)
    assert_true(tokens["mean"] == expected_tokens and tokens["measured_runs"] == 1 and tokens["unmeasured_runs"] == 0,
                f"the run cost includes preparation, continuation, repair and review exactly once: {tokens} vs {expected_tokens}")

    _write_request(root, "auto", scenario=_scenario())
    loaded, reason, errors = load_request(root, _SESSION_ID)
    assert_true(loaded is None and reason == "request_invalid" and any("prepares its own" in error for error in errors),
                "auto refuses a scenario supplied by an old manual handoff")


class _MeteredAdapter(_StageAdapter):
    """A `_StageAdapter` whose every invocation reports its own provider token counts.

    Distinct numbers per call, so a row that took another call's counts — or two rows that
    took the same one — shows up as a wrong sum rather than a coincidentally right one.
    """

    def __init__(self, replies: dict[str, list[str]]) -> None:
        super().__init__(replies)
        self.usage: list[dict] = []

    def run(self, prompt, session, model=None, work_dir=None) -> dict:
        result = super().run(prompt, session, model, work_dir)
        n = len(self.calls)
        usage = {"input_tokens": 1000 * n + 1, "output_tokens": 100 * n + 3, "reasoning_tokens": 10 * n, "cached_input_tokens": 500 * n}
        self.usage.append(usage)
        self.last_call_meta = {**(self.last_call_meta or {}), "provider_usage": usage}
        return result


def _check_browser_usage_is_one_row_per_invocation(root: Path) -> None:
    """Audit: a draft that needed a continuation AND a repair, then a run whose review needed
    the executor's own continuation. Every provider invocation is one usage row with its own
    tokens and its stage; the browser's time is on the run's final row only; and the call
    count the report and the statusline print is commands, not invocations."""
    from exoma.core.audit import telemetry

    spec_only_unfenced = _SPEC_ONLY.replace("```json\n", "").replace("\n```", "")
    review_cut = _REVIEW_CLEAN.split("not_verified:")[0]
    adapter = _MeteredAdapter({"e2e_spec": [_EVIDENCE_ONLY, spec_only_unfenced, _SPEC_ONLY], "verify": [review_cut, _REVIEW_CLEAN]})
    draft, result = _flow(root, adapter, "pass", {"E2E_USER": "u"})
    repair = draft["meta"]["e2e"].get("repair") or {}
    assert_true(
        _draft_info(draft).get("status") == "ready" and repair.get("attempted") and repair.get("recovered"),
        f"fixture: the draft recovers through continuation + repair: {_draft_info(draft).get('errors')} {repair}",
    )
    commands = _commands(adapter)
    assert_true(commands[:3] == ["e2e_spec"] * 3 and set(commands[3:]) == {"verify"}, f"fixture: first + continuation + repair, then review: {commands}")
    rows = _usage_rows(root)
    assert_true(len(rows) == len(adapter.calls), f"one usage row per provider invocation: rows={len(rows)} calls={len(adapter.calls)}")
    draft_rows = [r for r in rows if r.get("command") == "verify-browser"]
    run_rows = [r for r in rows if r.get("command") == "verify"]
    assert_true(len(draft_rows) == 3 and len(run_rows) == len(adapter.calls) - 3, f"rows split by command: {[r.get('command') for r in rows]}")
    assert_true(
        all(r.get("e2e_stage") == "draft" for r in draft_rows) and all(r.get("e2e_stage") == "run" for r in run_rows),
        f"every row names its stage: {[(r.get('command'), r.get('e2e_stage')) for r in rows]}",
    )
    for key, field in (("input_tokens", "actual_input_tokens"), ("output_tokens", "actual_output_tokens"),
                       ("reasoning_tokens", "actual_reasoning_tokens"), ("cached_input_tokens", "actual_cached_input_tokens")):
        reported = [u[key] for u in adapter.usage]
        recorded = [r.get(field) for r in rows]
        assert_true(recorded == reported, f"{field}: each row carries its own invocation's count, none doubled or lost: {recorded} vs {reported}")
    timed = [i for i, r in enumerate(rows) if r.get("browser_seconds") is not None]
    assert_true(timed == [len(rows) - 1], f"browser_seconds only on the run's final row: {[r.get('browser_seconds') for r in rows]}")
    assert_true(
        all(r.get("provider") for r in rows) and all(r.get("prompt_id") for r in rows),
        f"every row names a provider and a prompt: {[(r.get('provider'), r.get('prompt_id')) for r in rows]}",
    )
    report = telemetry.report(root)
    assert_true(report["provider_calls"] == len(adapter.calls), f"report: provider_calls is invocations: {report['provider_calls']}")
    assert_true(report["calls"] == 2, f"report: calls is commands, draft + run: {report['calls']}")
    assert_true(
        report["cost"]["input_tokens"] == sum(u["input_tokens"] for u in adapter.usage)
        and report["cost"]["output_tokens"] == sum(u["output_tokens"] for u in adapter.usage),
        f"report: token totals equal what the provider reported: {report['cost']}",
    )
    # The statusline's rule (workflow-statusline: distinct prompt_id, an id-less row is its own).
    ids = [r.get("prompt_id") for r in rows]
    statusline_calls = len({i for i in ids if i}) + sum(1 for i in ids if not i)
    assert_true(statusline_calls == report["calls"], f"statusline and report agree on second-agent calls: {statusline_calls} vs {report['calls']}")


def _check_withheld_repeat_routes(workspace) -> None:
    from exoma.core.runtime.state import e2e_repeat_state

    scenario = _scenario()
    adapter = _adapter()
    play = e2e_runner.run_player
    for routes, expected in (
        (["alpha", "beta", "gamma", "delta"], [1, 1, 1, 1]),
        (["alpha/12?q=1", "alpha/34?q=2", "alpha/56?q=3"], [1, 2, 3]),
        (["items/12?q=a", "items/34?q=z", "items/56?q=a"], [1, 2, 3]),
    ):
        root = workspace("e2e-private-repeat-")
        for route, streak in zip(routes, expected):
            url = "http://127.0.0.1/" + route

            def redirected(*args, **kwargs):
                run = play(*args, **kwargs)
                for event in run["events"]:
                    if event.get("type") == "progress" and event.get("status") == "failed":
                        event["url_after"] = url
                return run

            with patch.object(e2e_runner, "run_player", side_effect=redirected) as player:
                result = _run(root, adapter, scenario, fake="app_fail", env={"E2E_USER": "a"})
            meta = result["meta"]["e2e"]
            if player.call_count != 1 or meta.get("browser_verdict") != "fail":
                detail = _failure_context(root, result, {"E2E_USER": "a"})
                raise AssertionError(f"failed route {route} expected one playback, got {player.call_count}: {detail}")
            record = e2e_repeat_state(root, _SESSION_ID)
            assert_true(record["streak"] == streak, f"expected streak {streak} after {route}, got {record['streak']}")
            prefix = "v1:" if route.startswith("items/") else "private-v1:"
            assert_true(record["signature"].startswith(prefix), "only a private normalized route requires a keyed signature")
            failure = read_json_file(Path(meta["artifacts"]) / "report.json")["failures"][0]
            if "a" in route:
                assert_true(failure["url_after"] == "[withheld]" and url not in json.dumps(record),
                            "a private route stays out of the report and repeat state")
        if expected[-1] == 3:
            with patch.object(e2e_runner, "run_player") as player:
                result = _run(root, adapter, scenario, fake="app_fail", env={"E2E_USER": "a"})
            assert_true(not player.called and result["meta"]["e2e"]["reason"] == "repeat_failure",
                        "three failures on the same normalized route block a fourth playback")

    raw = {"type": "progress", "status": "failed", "step_id": "assert-dashboard", "url_after": "http://127.0.0.1/alpha"}
    report = {"browser_verdict": "fail", "failures": [{**raw, "url_after": "[withheld]"}]}
    assert_true(e2e_runner._repeat_signature(report, scenario, [raw], {"E2E_USER": "a"}, None, ()) is None,
                "a missing private key cannot turn a hidden route into a shared signature")


def _test_e2e_routing() -> None:
    roots: list[Path] = []

    def workspace(prefix: str, **kwargs) -> Path:
        root = _workspace(prefix, **kwargs)
        roots.append(root)
        return root

    # These checks read `headless` back out of the run's meta. On a Linux box with no
    # X11/Wayland (CI) the runner forces headless and rewrites that value, which would make
    # them assert against the machine instead of the config. The no-display fallback has
    # its own coverage in e2e_hardening.
    real_display = e2e_runner.display_available
    e2e_runner.display_available = lambda: True
    try:
        _check_failure_context()
        _check_withheld_repeat_routes(workspace)
        _check_strategy_retry(workspace)
        _check_origin_alias_history(workspace)
        _check_legacy_occurrences_and_operands(workspace)
        _check_padded_dispatch_history(workspace)
        _check_interrupted_test_upgrade(workspace)
        _check_corrupt_history_and_timeout(workspace)
        _check_auto_browser_flow(workspace)
        _check_history_failure_after_browser_spends_the_turn(workspace)
        # --- pass: draft (stage 1) → confirmed run → fake player → stage 3 clean → pass ---
        root = workspace("e2e-pass-")
        config_before = workflow_paths(root)["config"].read_bytes()
        adapter = _adapter()
        draft, result = _flow(root, adapter, "pass", {"E2E_USER": "user@example.test"})
        info = _draft_info(draft)
        dmeta = draft.get("meta") or {}
        assert_true(dmeta.get("command") == "verify-browser" and dmeta.get("phase") == "draft" and "verdict" not in dmeta, f"a draft is not a verification: {dmeta}")
        assert_true(draft["content"].startswith("[E2E DRAFT]") and info.get("status") == "ready", f"a usable spec drafts ready: {draft['content'][:200]}")
        assert_true(_verify_exit_code("verify-browser", draft) == 0, "a draft exits like a non-verify command")
        assert_true(not _browser_run_reached("verify-browser", draft), "a draft does not spend the turn's verification")
        assert_true(_browser_run_reached("verify-browser", result), "a run the browser reported on spends it")
        assert_true(_browser_run_reached("verify", {"meta": {}}), "plain verify always spends it")
        saved_draft = draft_path(root, _SESSION_ID)
        assert_true(saved_draft.is_file() and "${E2E_USER}" in saved_draft.read_text(encoding="utf-8"), "draft.json keeps placeholders for the run to copy")
        assert_true(info.get("env") == ["E2E_USER"] and info.get("missing_env") == [], f"the draft names its placeholders: {info.get('env')} {info.get('missing_env')}")
        meta = result.get("meta") or {}
        # G14: source reaches no stage as content — the reviewer gets evidence, the player a
        # scenario, the artifacts neither. Only the second agent reads code, by itself.
        assert_true(all(_SOURCE_MARKER not in call["prompt"] for call in adapter.calls), "no prompt carries source content")
        leaked = [p.name for p in Path(meta["e2e"]["artifacts"]).iterdir() if _SOURCE_MARKER in p.read_text(encoding="utf-8", errors="ignore")]
        assert_true(not leaked, f"no artifact carries source content: {leaked}")
        runs = _e2e_rows(root)
        assert_true(len(runs) == 1, f"one e2e_run row per run, none for the draft: {len(runs)}")
        row = runs[0]
        assert_true(
            row["run_kind"] == "fake" and row["verdict"] == "pass" and row["spec_source"] == "request" and row["claims"] == {"total": 1, "proven": 1, "failed": 0, "unproven": 0},
            f"the row describes the run: {row}",
        )
        verify_prompts = {u.get("prompt_id") for u in _usage_rows(root) if u.get("command") == "verify"}
        assert_true(
            len(row["provider_prompt_ids"]) == 1 and verify_prompts and verify_prompts <= set(row["provider_prompt_ids"]) and row["browser_runs"] == 1,
            f"the run's usage row joins through its review prompt id: {row['provider_prompt_ids']} vs {verify_prompts}",
        )
        assert_true(row["scenario_hash"] and row["screenshots_sent_to_model"] == 0, "scenario hash for reproducibility; no screenshot reaches a model")
        assert_true(result.get("ok"), f"a pass run must succeed: {result}")
        assert_true(meta.get("command") == "verify" and meta.get("invocation") == "verify-browser" and meta.get("phase") == "run", f"a run is judged as a verification: {meta}")
        assert_true(_commands(adapter) == ["e2e_spec", "verify"], f"draft asks for the spec, run for the review, nothing else: {_commands(adapter)}")
        assert_true("[E2E EVIDENCE]" in adapter.calls[1]["prompt"], "stage 3 prompt must carry the compact evidence block")
        assert_true("browser_verdict: pass" in adapter.calls[1]["prompt"], "stage 3 prompt must state the browser verdict")
        assert_true("user@example.test" not in adapter.calls[1]["prompt"], "resolved env values must never reach a prompt")
        assert_true(meta.get("verdict") == "pass", f"effective verdict must be pass: {meta.get('verdict')}")
        assessment = validate_verification_contract(result.get("content") or "")
        assert_true(assessment["verdict"] == "pass", f"the shared validator must agree: {assessment}")
        assert_true(_verify_exit_code("verify", result) == 0, "a clean browser pass exits 0")
        assert_true("e2e:login-valid-user: pass" in result["content"], "proven claims are listed under checks_run")
        e2e_dir = Path(meta["e2e"]["artifacts"])
        assert_true((e2e_dir / "events.jsonl").is_file() and (e2e_dir / "spec.json").is_file(), "player artifacts are archived under the run")
        assert_true("user@example.test" not in (e2e_dir / "spec.json").read_text(encoding="utf-8"), "archived spec keeps placeholders, not values")
        assert_true("[omitted]" in (e2e_dir / "events.jsonl").read_text(encoding="utf-8") or "E2E_USER" not in (e2e_dir / "events.jsonl").read_text(encoding="utf-8"), "typed values are not archived")
        stage_cmds = [s.get("command") for s in meta["e2e"]["stages"]]
        assert_true(stage_cmds == [None, None, "verify"], f"run stage trace is request/player/review: {stage_cmds}")
        assert_true(
            _finalize_verify_result("verify", json.loads(json.dumps(result))).get("meta", {}).get("verdict") == "pass",
            "finalising twice (worker + await) must not change the verdict",
        )
        assert_true(workflow_paths(root)["config"].read_bytes() == config_before, "a run never writes config.json")

        # --- config.json e2e section: the project's pinned defaults ---------------------
        root = workspace("e2e-config-")
        config_path = workflow_paths(root)["config"]
        shipped = json.loads(config_path.read_text(encoding="utf-8"))
        assert_true(
            "e2e" not in shipped,
            f"config.json holds overrides only: a fresh workspace pins nothing for the browser: {shipped.get('e2e')}",
        )
        from exoma.core.runtime.config_defaults import effective_section

        effective = effective_section(shipped, "e2e")
        assert_true(
            effective["headless"] is False and effective["max_retries"] == 2,
            f"and the shipped defaults it runs on are headed with a retry budget: {effective}",
        )

        def _pin(**values) -> None:
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["e2e"] = {**config.get("e2e", {}), **values}
            config_path.write_text(json.dumps(config), encoding="utf-8")

        _pin(headless=True, slow_mo_ms=250)
        result = _run(root, _adapter(), _scenario(), env={"E2E_USER": "u"})
        pinned = result["meta"]["e2e"]["config"]
        assert_true(
            pinned["headless"] is True and pinned["slow_mo_ms"] == 250,
            f"a request with no settings inherits the pinned section: {pinned}",
        )
        result = _run(root, _adapter(), _scenario(), settings={"headless": False}, env={"E2E_USER": "u"})
        pinned = result["meta"]["e2e"]["config"]
        assert_true(
            pinned["headless"] is False and pinned["slow_mo_ms"] == 250,
            f"the request overrides one knob without discarding the rest: {pinned}",
        )
        # A bad knob in config.json warns and falls back; the same knob in a request is an
        # error. config.json is shared by every command, so one typo here must not be able
        # to stop work that never reads it.
        _pin(headless="no", nope=1)
        result = _run(root, _adapter(), _scenario(), env={"E2E_USER": "u"})
        warnings = result["meta"]["e2e"].get("config_warnings") or []
        assert_true(
            result["meta"].get("verdict") == "pass" and result["meta"]["e2e"]["config"]["headless"] is False,
            f"a malformed pinned value falls back to the shipped default instead of failing the run: {result['meta']['e2e']['config']}",
        )
        assert_true(
            any("e2e.headless: str, expected bool" in w for w in warnings) and any("e2e.nope: unknown key" in w for w in warnings),
            f"and both the wrong type and the unknown key are named, not silent: {warnings}",
        )
        _pin(headless=True, nope=None, allowed_read_only_requests=["PUT /api/items"])
        config = json.loads(config_path.read_text(encoding="utf-8"))
        del config["e2e"]["nope"]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        result = _run(root, _adapter(), _scenario(), env={"E2E_USER": "u"})
        warnings = result["meta"]["e2e"].get("config_warnings") or []
        assert_true(
            any("e2e.allowed_read_only_requests" in w for w in warnings),
            f"a structurally wrong pinned list is dropped with its reason: {warnings}",
        )

        # --- tag proposals: recorded by the run, applied by nobody -----------------------
        root = workspace("e2e-tags-")
        template = root / "templates" / "login.html"
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text('<form>\n  <input name="email">\n</form>\n', encoding="utf-8")
        cited = _scenario()
        cited["steps"][1]["selector_provenance"] = {"type": "source", "ref": "templates/login.html:2"}
        result = _run(root, _adapter(), cited, env={"E2E_USER": "u"})
        tags = result["meta"]["e2e"].get("tags") or {}
        assert_true(tags.get("ready") == 1, f"a step whose selector the draft cited becomes one ready proposal: {tags}")
        events = (Path(result["meta"]["e2e"]["artifacts"]) / "events.jsonl").read_text(encoding="utf-8")
        assert_true(
            '"selector_keys"' in events and '"selector":' not in events,
            "the event stream records which KIND of selector won, never its values — a value can be a credential too short to scrub",
        )
        recorded = json.loads(Path(tags["file"]).read_text(encoding="utf-8"))
        entry = next(e for e in recorded if e["status"] == "ready")
        assert_true(
            entry["path"] == "templates/login.html" and entry["line"] == 2 and 'data-e2e="fill-email"' in entry["new_line"],
            f"the plan names the exact line and the exact replacement: {entry}",
        )
        assert_true(
            template.read_text(encoding="utf-8") == '<form>\n  <input name="email">\n</form>\n',
            "and the runner changes nothing: the user has not been asked yet",
        )
        uncited = _run(workspace("e2e-tags-none-"), _adapter(), _scenario(), env={"E2E_USER": "u"})
        assert_true(
            not (uncited["meta"]["e2e"].get("tags") or {}).get("ready"),
            "a scenario that cites no line proposes no tag rather than guessing one",
        )

        # --- retry: environmental incomplete only, never an app failure -----------------
        root = workspace("e2e-retry-")
        result = _run(root, _adapter(), _scenario(), fake="harness_fail", env={"E2E_USER": "u"})
        meta = result["meta"]["e2e"]
        attempts = meta.get("attempts") or []
        assert_true(
            result["meta"].get("verdict") == "incomplete" and len(attempts) == 2 and attempts[-1].get("stable") is True,
            f"a harness incomplete is retried once and stops when it repeats step for step: {attempts}",
        )
        assert_true(
            Path(attempts[1]["artifacts"]).name == "retry1" and Path(attempts[0]["artifacts"]) == Path(meta["artifacts"]),
            f"the retry gets its own directory instead of overwriting what it is retrying: {attempts}",
        )
        result = _run(root, _adapter(review=_REVIEW_PASS_DESPITE_FAIL), _scenario(), fake="app_fail", env={"E2E_USER": "u"})
        assert_true(
            result["meta"].get("verdict") == "fail" and not (result["meta"]["e2e"].get("attempts") or []),
            f"an application failure is never re-rolled: {result['meta']['e2e'].get('attempts')}",
        )
        result = _run(root, _adapter(), _scenario(), fake="launch_fail", env={"E2E_USER": "u"})
        assert_true(
            result["meta"]["e2e"].get("reason") == "browser_missing" and not (result["meta"]["e2e"].get("attempts") or []),
            f"a missing browser is not a flake: rerunning it changes nothing: {result['meta']['e2e'].get('attempts')}",
        )
        result = _run(root, _adapter(), _scenario(), fake="harness_fail", settings={"max_retries": 0}, env={"E2E_USER": "u"})
        assert_true(not (result["meta"]["e2e"].get("attempts") or []), "max_retries 0 turns retries off")
        writes = _run(
            workspace("e2e-retry-writes-"), _adapter(), _scenario(), fake="harness_fail",
            settings={"base_url": "http://127.0.0.1:8000", "allow_side_effects": True, "max_retries": 2},
            env={"E2E_USER": "u"},
        )
        assert_true(
            not (writes["meta"]["e2e"].get("attempts") or []),
            "allow_side_effects turns retries off outright: the first attempt's write may already have landed",
        )

        # --- app fail: browser fail outranks a reviewer that says DONE -------------------
        root = workspace("e2e-fail-")
        _, result = _flow(root, _adapter(review=_REVIEW_PASS_DESPITE_FAIL), "app_fail", {"E2E_USER": "u"})
        meta = result.get("meta") or {}
        assert_true(meta.get("verdict") == "fail", f"app failure must be fail: {meta.get('verdict')}")
        assert_true("verdict: NEEDS FIX" in result["content"], "declared verdict must be NEEDS FIX")
        assert_true("evidence_source: e2e_runtime" in result["content"], "runtime findings carry evidence_source")
        assert_true("origin: unknown" in result["content"] and "origin: app" not in result["content"], "app/harness never enters the origin tag")
        assert_true(validate_verification_contract(result["content"])["verdict"] == "fail", "validator must see the fail")
        assert_true(_verify_exit_code("verify", result) == 2, "a browser fail exits non-zero")
        assert_true(
            any(w.get("kind") == "reviewer_verdict_overridden" for w in meta.get("contract_warnings") or []),
            "a reviewer pass over a browser fail is recorded as overridden",
        )

        # --- browser pass, reviewer blocking → fail ---------------------------------------
        root = workspace("e2e-review-")
        _, result = _flow(root, _adapter(review=_REVIEW_BLOCKING), "pass", {"E2E_USER": "u"})
        assert_true(result["meta"].get("verdict") == "fail", "a reviewer blocking finding fails a browser pass")
        assert_true("hard-coded to /dashboard" in result["content"], "the reviewer's finding is carried verbatim")

        # --- harness: heuristic selector missing → incomplete, no reviewer call ------------
        root = workspace("e2e-harness-")
        adapter = _adapter()
        _, result = _flow(root, adapter, "harness_fail", {"E2E_USER": "u"})
        assert_true(result["meta"].get("verdict") == "incomplete", f"harness failure is incomplete: {result['meta'].get('verdict')}")
        assert_true(_commands(adapter) == ["e2e_spec"], "no reviewer call when the browser could not finish")
        assert_true("harness origin" in result["content"], "harness origin is stated under not_verified")
        assert_true(_verify_exit_code("verify", result) == 2, "incomplete declared INCOMPLETE exits non-zero")

        # --- unknown origin stays unknown, never promoted -----------------------------------
        root = workspace("e2e-unknown-")
        _, result = _flow(root, _adapter(), "unknown", {"E2E_USER": "u"})
        assert_true(result["meta"].get("verdict") == "incomplete" and "unknown origin" in result["content"], "unknown origin is incomplete, not harness")

        # --- scenario: a guessed selector missed → scenario_error, not retried, not counted -----
        from exoma.core.evidence.e2e import knowledge as e2e_knowledge_store
        from exoma.core.runtime.state import e2e_repeat_state as _repeat_state, note_e2e_outcome as _note

        root = workspace("e2e-scenario-")
        # A harness streak already standing: a scenario typo must neither add to it nor clear it.
        origin = e2e_knowledge_store.origin_of("http://localhost:8000")
        _note(root, _SESSION_ID, origin, "harness", "harness_error")
        _note(root, _SESSION_ID, origin, "harness", "harness_error")
        result = _run(root, _adapter(), _scenario(), fake="scenario_fail", env={"E2E_USER": "u"})
        meta = result["meta"]["e2e"]
        assert_true(result["meta"].get("verdict") == "incomplete" and meta.get("reason") == "scenario_error", f"a draft's own selector miss is scenario_error: {meta.get('reason')}")
        assert_true(not (meta.get("attempts") or []), "rerunning the same scenario cannot fix it, so it is not retried")
        standing = _repeat_state(root, _SESSION_ID)
        assert_true(standing.get("streak") == 2 and standing.get("bucket") == "harness" and meta.get("repeat_not_counted") == "scenario_error", f"the brake neither counts nor clears it: {standing}")
        diagnosis = meta.get("diagnosis") or {}
        assert_true(
            diagnosis.get("cause") == "scenario_selector" and diagnosis.get("next_step") == "fix_scenario" and diagnosis.get("failed", {}).get("step_id"),
            f"why, what, and what next travel in meta: {diagnosis}",
        )
        report_json = json.loads((Path(meta["artifacts"]) / "report.json").read_text(encoding="utf-8"))
        assert_true((report_json.get("diagnosis") or {}).get("cause") == "scenario_selector", "and in report.json")
        hints = [e for e in e2e_knowledge_store.load(root) if e.get("kind") == e2e_knowledge_store.FAILURE_HINT]
        assert_true(len(hints) == 1 and hints[0]["cause"] == "scenario_selector" and hints[0]["step"].get("selector"), f"the next draft is told which selector did not fit: {hints}")
        row = _e2e_rows(root)[-1]
        assert_true(row["failure_origins"].get("scenario") == 1 and row["diagnosis"] == {"cause": "scenario_selector", "next_step": "fix_scenario"}, f"the quality row counts it: {row['failure_origins']} {row.get('diagnosis')}")
        _run(root, _adapter(), _scenario(), fake="pass", env={"E2E_USER": "u"})
        assert_true(all(e.get("stale") for e in e2e_knowledge_store.load(root) if e.get("kind") == e2e_knowledge_store.FAILURE_HINT), "a passing run retires the hint")

        # --- launch failure from the player → browser_missing -------------------------------
        root = workspace("e2e-launch-")
        _, result = _flow(root, _adapter(), "launch_fail", {"E2E_USER": "u"})
        assert_true(result["meta"]["e2e"].get("reason") == "browser_missing", f"player harness reason must surface: {result['meta']['e2e'].get('reason')}")

        # --- Playwright absent (no fake): draft blocked, run incomplete, no provider call ----
        root = workspace("e2e-nodep-")
        adapter = _adapter()
        # The machine running this check may well have Playwright installed; the case
        # under test is the machine that does not, so the probe is pinned to "absent".
        real_probe = e2e_preflight.playwright_available
        e2e_preflight.playwright_available = lambda: (False, "pinned absent for the test")
        try:
            draft = _draft(root, adapter, fake=None)
            result = _run(root, adapter, _scenario(), fake=None, env={"E2E_USER": "u"})
        finally:
            e2e_preflight.playwright_available = real_probe
        assert_true(_draft_info(draft).get("status") == "blocked" and draft["meta"]["e2e"].get("reason") == "playwright_missing", f"a draft stops at preflight: {_draft_info(draft)}")
        meta = result.get("meta") or {}
        assert_true(meta.get("verdict") == "incomplete" and meta["e2e"].get("reason") == "playwright_missing", f"missing dependency is incomplete: {meta}")
        assert_true("playwright_missing" in result["content"] and "verdict: INCOMPLETE" in result["content"], "the reason reaches the contract")
        assert_true(adapter.calls == [], "no provider call is spent when preflight fails")

        # --- and the preflight gate feeds the repeat brake ----------------------------------
        # An outcome used to be written only after a browser report, which a run refused at
        # preflight never reaches. So the counter stayed at zero however many times the same
        # missing dependency stopped the same run, and the brake — built for exactly that
        # loop — had nothing to fire on.
        e2e_preflight.playwright_available = lambda: (False, "pinned absent for the test")
        try:
            # The first run above counted one; the brake reads the streak before adding to
            # it, so the limit is reached on the run after the one that reaches it.
            repeated = [_run(root, adapter, _scenario(), fake=None, env={"E2E_USER": "u"}) for _ in range(3)]
        finally:
            e2e_preflight.playwright_available = real_probe
        reasons = [r["meta"]["e2e"].get("reason") for r in repeated]
        assert_true(
            reasons[-1] == "repeat_failure" and "playwright_missing" in (repeated[-1]["meta"]["e2e"].get("next_action") or ""),
            f"repeating a preflight failure reaches the brake, quoting what to fix: {reasons}",
        )
        braked = repeated[-1]["meta"]["e2e"].get("diagnosis") or {}
        assert_true(
            braked.get("cause") == "environment_setup" and braked.get("next_step") == "fix_environment" and braked.get("reason") == "repeat_failure" and braked.get("fix_hint"),
            f"the brake answers with a diagnosis, not only a sentence: {braked}",
        )

        # --- and installing what was missing gets past it -----------------------------------
        # The other half of the brake, and the half it used to be missing. The streak is
        # cleared by a run that passes; the brake stood in front of that run, so a fixed
        # environment answered `repeat_failure` forever and a new session was the only way
        # out. Now the check sits past preflight, and a preflight that passes retires the
        # environment streak that preflight itself wrote.
        recovered = _run(root, adapter, _scenario(), env={"E2E_USER": "u"})
        assert_true(
            (recovered["meta"]["e2e"].get("reason") or "") != "repeat_failure",
            f"a fixed environment is not still refused for the runs that were broken: {recovered['meta']['e2e']}",
        )

        # --- ignore_repeat_brake: the one way past an `app` streak, end to end -------------
        # Request parsing alone proved the setting exists, not that the runner honours it.
        # An `app` streak is not preflight's to clear, so without the setting it holds; with
        # it the run goes ahead. A run whose preflight fails under the setting still reports
        # the environment and leaves the record as it found it — stepping past the brake is
        # not spending it.
        from exoma.core.runtime.state import E2E_REPEAT_LIMIT, e2e_repeat_state, note_e2e_outcome

        root = workspace("e2e-bypass-")
        adapter = _adapter()
        e2e_preflight.playwright_available = lambda: (False, "pinned absent for the test")
        try:
            _run(root, adapter, _scenario(), fake=None, env={"E2E_USER": "u"})
        finally:
            e2e_preflight.playwright_available = real_probe
        origin = e2e_repeat_state(root, _SESSION_ID).get("origin")
        assert_true(origin, "a counted preflight failure names the origin it was counted against")
        note_e2e_outcome(root, _SESSION_ID, origin, None)
        for _ in range(E2E_REPEAT_LIMIT):
            note_e2e_outcome(root, _SESSION_ID, origin, "app", None, source="browser", signature="v1:same")

        held = _run(root, adapter, _scenario(), env={"E2E_USER": "u"})
        assert_true(
            held["meta"]["e2e"].get("reason") == "repeat_failure",
            f"a passing preflight does not retire an app streak: {held['meta']['e2e']}",
        )
        assert_true((held["meta"]["e2e"].get("diagnosis") or {}).get("next_step") == "fix_app", "an app streak's next step is the app")

        e2e_preflight.playwright_available = lambda: (False, "pinned absent for the test")
        try:
            still_broken = _run(
                root, adapter, _scenario(), fake=None, env={"E2E_USER": "u"},
                settings={"ignore_repeat_brake": True},
            )
        finally:
            e2e_preflight.playwright_available = real_probe
        kept = e2e_repeat_state(root, _SESSION_ID)
        assert_true(
            still_broken["meta"]["e2e"].get("reason") == "playwright_missing",
            f"with the brake ignored, a failing preflight reports the environment: {still_broken['meta']['e2e']}",
        )
        assert_true(
            kept.get("bucket") == "app" and kept.get("streak") == E2E_REPEAT_LIMIT,
            f"and the streak it stepped past is left as it was, not spent: {kept}",
        )

        bypassed = _run(root, adapter, _scenario(), env={"E2E_USER": "u"}, settings={"ignore_repeat_brake": True})
        assert_true(
            (bypassed["meta"]["e2e"].get("reason") or "") != "repeat_failure"
            and bypassed["meta"].get("verdict") == "pass"
            and bypassed["meta"]["e2e"]["config"].get("ignore_repeat_brake") is True,
            f"the setting lets a run past an app streak, and says so in its config: {bypassed['meta']}",
        )

        # --- a change to the runtime releases the brake too ---------------------------------
        # The project fingerprint cannot see the runtime. A streak built on a runtime bug
        # (a poll that held the page's events back) survived the runtime fix and refused the
        # run that would have shown it. A record written by another runtime is let go.
        from exoma.core.evidence.e2e.runner import runtime_identity

        note_e2e_outcome(root, _SESSION_ID, origin, None)
        for _ in range(E2E_REPEAT_LIMIT):
            note_e2e_outcome(root, _SESSION_ID, origin, "app", None, source="browser", signature="v1:same", runtime="3.7.3+000000000000")
        released = _run(root, adapter, _scenario(), env={"E2E_USER": "u"})
        assert_true(
            (released["meta"]["e2e"].get("repeat_released") or {}).get("by") == "runtime_changed"
            and released["meta"].get("verdict") == "pass",
            f"a streak written by another runtime is released: {released['meta']['e2e'].get('repeat_released')}",
        )
        for _ in range(E2E_REPEAT_LIMIT):
            note_e2e_outcome(root, _SESSION_ID, origin, "app", None, source="browser", signature="v1:same", runtime=runtime_identity())
        same_runtime = _run(root, adapter, _scenario(), env={"E2E_USER": "u"})
        assert_true(
            same_runtime["meta"]["e2e"].get("reason") == "repeat_failure",
            f"and one written by this runtime still brakes: {same_runtime['meta']['e2e']}",
        )
        note_e2e_outcome(root, _SESSION_ID, origin, None)

        # The runner signs a real app failure and the same failure continues its streak.
        for expected_streak in (1, 2):
            _run(root, adapter, _scenario(), fake="app_fail", env={"E2E_USER": "u"})
            signed = e2e_repeat_state(root, _SESSION_ID)
            assert_true(
                signed.get("bucket") == "app"
                and str(signed.get("signature") or "").startswith("v1:")
                and signed.get("streak") == expected_streak
                and signed.get("runtime") == runtime_identity(),
                f"an app failure is recorded with its signature and runtime, streak {expected_streak}: {signed}",
            )
        note_e2e_outcome(root, _SESSION_ID, origin, None)

        # --- a change to the project releases the brake; a scenario edit does not ----------
        # The loop the brake stops is scenario edits against an unchanged environment. A
        # person who changed the application answered the brake, and used to need a new
        # session anyway. The streak also becomes knowledge the next draft reads, and a pass
        # retires it.
        import subprocess

        from exoma.core.evidence.e2e import knowledge as e2e_knowledge
        from exoma.core.evidence.e2e.fingerprint import project_fingerprint

        root = workspace("e2e-release-")
        git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q"], check=True, **no_console())
        subprocess.run([*git, "add", "src"], check=True, **no_console())
        subprocess.run([*git, "commit", "-q", "-m", "app"], check=True, **no_console())
        before = project_fingerprint(root)
        assert_true(bool(before), "a Git project has a fingerprint")
        adapter = _adapter()
        e2e_preflight.playwright_available = lambda: (False, "pinned absent for the test")
        try:
            _run(root, adapter, _scenario(), fake=None, env={"E2E_USER": "u"})
        finally:
            e2e_preflight.playwright_available = real_probe
        origin = e2e_repeat_state(root, _SESSION_ID).get("origin")
        note_e2e_outcome(root, _SESSION_ID, origin, None)
        for _ in range(E2E_REPEAT_LIMIT):
            note_e2e_outcome(root, _SESSION_ID, origin, "app", None, source="browser", fingerprint=before, signature="v1:same")
        assert_true(project_fingerprint(root) == before, f"runs and requests under .workflow/ leave the fingerprint alone: {project_fingerprint(root)} != {before}")

        held = _run(root, adapter, _scenario(), env={"E2E_USER": "u"})
        assert_true(held["meta"]["e2e"].get("reason") == "repeat_failure", "an unchanged project is still braked")
        remembered = [e for e in e2e_knowledge.load(root) if e.get("kind") == e2e_knowledge.REPEAT_FAILURE]
        assert_true(
            len(remembered) == 1 and remembered[0].get("bucket") == "app" and not remembered[0].get("stale"),
            f"the brake is recorded as knowledge for the next draft: {remembered}",
        )
        assert_true(
            any(e.get("kind") == e2e_knowledge.REPEAT_FAILURE for e in e2e_knowledge.relevant(root, origin)),
            "and offered to the next draft",
        )
        edited = json.loads(json.dumps(_scenario()))
        edited["steps"][0]["id"] = "open-login-again"
        still = _run(root, adapter, edited, env={"E2E_USER": "u"})
        assert_true(still["meta"]["e2e"].get("reason") == "repeat_failure", "a scenario edit is not a change to the project")

        (root / "src" / "pages" / "Login.tsx").write_text(
            (root / "src" / "pages" / "Login.tsx").read_text(encoding="utf-8") + "export const fixed = true;\n", encoding="utf-8"
        )
        released = _run(root, adapter, _scenario(), env={"E2E_USER": "u"})
        assert_true(
            (released["meta"]["e2e"].get("reason") or "") != "repeat_failure"
            and released["meta"].get("verdict") == "pass"
            and (released["meta"]["e2e"].get("repeat_released") or {}).get("by") == "change_detected",
            f"a changed project releases the brake without a new session: {released['meta']['e2e']}",
        )
        assert_true(
            all(e.get("stale") for e in e2e_knowledge.load(root) if e.get("kind") == e2e_knowledge.REPEAT_FAILURE),
            "and the pass retires the recorded repeat failure",
        )

        # --- spec section missing → one targeted continuation, then an invalid draft --------
        root = workspace("e2e-nospec-")
        adapter = _adapter(spec=[_EVIDENCE_ONLY, _EVIDENCE_ONLY])
        draft = _draft(root, adapter)
        assert_true(_draft_info(draft).get("status") == "invalid" and draft["meta"]["e2e"].get("reason") == "spec_invalid", "evidence without a spec is an invalid draft")
        assert_true(len(adapter.calls) == 2 and "[E2E SPEC]" in adapter.calls[1]["prompt"], f"exactly one targeted continuation: {len(adapter.calls)}")
        assert_true(_e2e_rows(root) == [], "an invalid draft records no run")

        # --- continuation that supplies the section recovers the draft ------------------------
        root = workspace("e2e-recover-")
        _, result = _flow(root, _adapter(spec=[_EVIDENCE_ONLY, _SPEC_ONLY]), "pass", {"E2E_USER": "u"})
        if result["meta"].get("verdict") != "pass":
            raise AssertionError("a recovered spec runs to a verdict:\n" +
                                 _failure_context(root, result, {"E2E_USER": "u"}))

        # --- section present but unparsed (no fence) → one repair quoting the parser ---------
        unfenced = _SPEC_REPLY.replace("```json\n", "").replace("\n```", "")
        assert_true(unfenced != _SPEC_REPLY and "```" not in unfenced.split("[E2E SPEC]")[1], "fixture assumption: the scenario fence is removable")
        root = workspace("e2e-repair-fence-")
        adapter = _adapter(spec=[unfenced, _SPEC_ONLY])
        draft = _draft(root, adapter)
        repair = draft["meta"]["e2e"].get("repair") or {}
        assert_true(_draft_info(draft).get("status") == "ready", f"a draft whose scenario lost its fence is repaired, not refused: {_draft_info(draft).get('errors')}")
        assert_true(repair.get("attempted") is True and repair.get("recovered") is True, f"the repair is recorded as recovered: {repair}")
        assert_true(
            len(adapter.calls) == 2 and "no JSON code fence" in adapter.calls[1]["prompt"],
            "exactly one repair, quoting the parser's own message",
        )

        # --- a retired selector key → repaired to `e2e` in one continuation -------------------
        retired = _SPEC_REPLY.replace('{"role": "button", "name": "Masuk"}', '{"testid": "login-submit"}')
        assert_true(retired != _SPEC_REPLY, "fixture assumption: the submit selector is where the replace expects it")
        root = workspace("e2e-repair-testid-")
        adapter = _adapter(spec=[retired, _SPEC_ONLY])
        draft = _draft(root, adapter)
        assert_true(_draft_info(draft).get("status") == "ready", f"a testid selector is repaired, not a dead draft: {_draft_info(draft).get('errors')}")
        assert_true("use 'e2e'" in adapter.calls[1]["prompt"], "the repair names the key to use instead")

        # --- still invalid after the repair: one repair only, then spec_invalid ---------------
        root = workspace("e2e-repair-twice-")
        adapter = _adapter(spec=[retired, retired, retired])
        draft = _draft(root, adapter)
        assert_true(
            _draft_info(draft).get("status") == "invalid" and len(adapter.calls) == 2 and (draft["meta"]["e2e"].get("repair") or {}).get("recovered") is False,
            f"a repair that did not fix it ends the draft; no second repair: {len(adapter.calls)}",
        )
        failed_draft = draft["meta"]["e2e"].get("diagnosis") or {}
        assert_true(
            failed_draft.get("cause") == "draft_invalid" and failed_draft.get("next_step") == "fix_scenario"
            and failed_draft.get("first_error") == "selector_shape" and failed_draft.get("categories", {}).get("selector_shape")
            and failed_draft.get("repair") == {"attempted": True, "recovered": False},
            f"an invalid draft says why, by category, and what the repair did: {failed_draft}",
        )
        draft_rows = [row for row in _quality_rows(root) if row.get("kind") == "e2e_draft"]
        assert_true(
            len(draft_rows) == 1 and draft_rows[0]["status"] == "invalid" and draft_rows[0]["first_error"] == "selector_shape"
            and draft_rows[0]["repair_attempted"] and not draft_rows[0]["repair_recovered"] and not _e2e_rows(root),
            f"a draft is a quality row of its own, never an e2e_run: {draft_rows}",
        )

        # --- env placeholder unset: named in the draft, env_missing at run --------------------
        root = workspace("e2e-env-")
        os.environ.pop("E2E_USER", None)
        draft, result = _flow(root, _adapter(), "pass")
        assert_true(_draft_info(draft).get("missing_env") == ["E2E_USER"] and "E2E_USER (not set)" in draft["content"], "an unset placeholder is flagged in the draft, not refused")
        assert_true(result["meta"]["e2e"].get("reason") == "env_missing" and "secrets.json" in result["content"], f"an unset ${{ENV}} is env_missing: {result['meta']['e2e'].get('reason')}")
        # Nothing used to create the file the user was told to fill. The draft now does.
        template = json.loads(secrets_path(root).read_text(encoding="utf-8"))
        assert_true(
            template == {"default": "default", "profiles": [{"name": "default", "credentials": {"E2E_USER": "", "E2E_PASS": ""}}]},
            f"the draft writes the registry's shape and names, whatever the scenario referenced: {template}",
        )
        assert_true("created now with empty slots" in draft["content"] and draft["meta"]["e2e"]["secrets"].get("template_created") is True, "and says so in the draft")
        assert_true(_draft(root, _adapter())["meta"]["e2e"]["secrets"].get("template_created") is None, "an existing file is never rewritten")
        assert_true(_draft_info(_draft(root, _adapter())).get("missing_env") == ["E2E_USER"], "an empty slot is unfilled, not an empty credential")

        # --- secrets.json supplies one profile's values, which never leave the run --------------
        root = workspace("e2e-secrets-")
        from_file = "file.operator@internal.example"
        other = "admin.operator@internal.example"
        target = secrets_path(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"default": "qa", "profiles": [
            {"name": "qa", "credentials": {"E2E_USER": from_file, "E2E_PASS": ""}},
            {"name": "admin", "credentials": {"E2E_USER": other}},
        ]}), encoding="utf-8")
        adapter = _adapter()
        draft, result = _flow(root, adapter, "pass")
        assert_true(_draft_info(draft).get("missing_env") == [], "a key in the default profile counts as set")
        assert_true(result["meta"].get("verdict") == "pass" and result["meta"]["e2e"]["secrets"].get("profile") == "qa", f"the run resolves from the default profile: {result['meta']['e2e'].get('secrets')}")
        dumped = json.dumps(result)
        assert_true(from_file not in dumped and other not in dumped and all(from_file not in c["prompt"] and other not in c["prompt"] for c in adapter.calls), "no profile's value reaches a prompt or the result")
        _, chosen = _flow(root, _adapter(), "pass", settings={"secrets_profile": "admin"})
        assert_true(chosen["meta"]["e2e"]["secrets"].get("profile") == "admin" and chosen["meta"].get("verdict") == "pass", f"the request picks another account by name: {chosen['meta']['e2e'].get('secrets')}")
        absent = _run(root, _adapter(), _scenario(), settings={"secrets_profile": "nobody"})
        assert_true(absent["meta"]["e2e"].get("reason") == "secrets_invalid" and "no profile 'nobody'" in absent["content"], f"an unknown profile is refused by name: {absent['content'][:400]}")
        # --- a credential typed out literally: found by value, replaced, flagged, never stored ---
        # The generic scanner cannot see an email or a plain password; only the lookup can.
        literal_reply = _SPEC_REPLY.replace('"value": "${E2E_USER}"', f'"value": "{from_file}"')
        adapter = _adapter(spec=[literal_reply])
        literal_task = f"verify the login change as {from_file}"
        literal_draft = _draft(root, adapter, task=literal_task)
        info = _draft_info(literal_draft)
        saved = draft_path(root, _SESSION_ID).read_text(encoding="utf-8")
        assert_true(info.get("status") == "ready" and from_file not in saved and "${E2E_USER}" in saved, f"draft.json holds the placeholder, not the value: {saved[:300]}")
        assert_true(from_file not in json.dumps(literal_draft), "nor does the draft result")
        assert_true(all(from_file not in c["prompt"] for c in adapter.calls), "a value in the task never reaches the stage-1 prompt")
        literal_meta = literal_draft["meta"]["e2e"].get("secret_literals") or {}
        assert_true(literal_meta.get("draft") == ["E2E_USER"] and literal_meta.get("task") == ["E2E_USER"], f"flagged by name, where it was found: {literal_meta}")
        # The request the main agent copies from the draft by hand, value and all.
        literal_scenario = json.loads(json.dumps(_scenario()).replace("${E2E_USER}", from_file))
        adapter = _adapter()
        literal_run = _run(root, adapter, literal_scenario)
        on_disk = request_path(root, _SESSION_ID).read_text(encoding="utf-8")
        assert_true(from_file not in on_disk and "${E2E_USER}" in on_disk, f"request.json is rewritten in place: {on_disk[:300]}")
        assert_true(literal_run["meta"].get("verdict") == "pass", f"the same run, with the value restored for the player: {literal_run['meta'].get('verdict')}")
        assert_true((literal_run["meta"]["e2e"].get("secret_literals") or {}).get("request") == ["E2E_USER"], "and flagged")
        assert_true(from_file not in json.dumps(literal_run) and all(from_file not in c["prompt"] for c in adapter.calls), "no prompt, no result")
        artifacts = Path(literal_run["meta"]["e2e"]["artifacts"])
        assert_true(all(from_file not in p.read_text(encoding="utf-8", errors="ignore") for p in artifacts.rglob("*") if p.is_file()), "no artifact")
        # A password the lookup does not know yet is refused by the field it is typed into.
        invented = _SPEC_REPLY.replace(
            '{"id": "submit"',
            '{"id": "fill-pass", "action": "fill", "selector": {"role": "textbox", "name": "Password"}, "selector_provenance": {"type": "source"}, "value": "hunter2-invented"},\n   {"id": "submit"',
        )
        refused = _draft(root, _adapter(spec=[invented, invented]))
        assert_true(
            _draft_info(refused).get("status") == "invalid" and any("password field needs a placeholder" in e for e in _draft_info(refused).get("errors") or []),
            f"a literal password is a validation error: {_draft_info(refused).get('errors')}",
        )

        bad_name = settings_from({"secrets_profile": "a b"})[1]
        assert_true(bad_name and "secrets_profile" in bad_name[0], f"a profile name is validated as a name: {bad_name}")

        # --- read-only POSTs: validated as settings, proposed by the draft, confirmed by the user ----
        bad_reads = settings_from({"allowed_read_only_requests": ["PUT /api/items", "POST /api/*", "POST"]})[1]
        assert_true(len(bad_reads) == 3 and all("allowed_read_only_requests" in e for e in bad_reads), f"each malformed read-only entry is named: {bad_reads}")
        assert_true(
            settings_from({"allowed_read_only_requests": ["POST /api/search", "POST http://localhost:9000/graphql"]})[1] == [],
            "a POST to an exact endpoint, on base_url or another origin, validates",
        )
        root = workspace("e2e-readonly-")
        proposal = _SPEC_REPLY.replace(
            "coverage_gap:\n- login-valid-user\n",
            "coverage_gap:\n- login-valid-user\n\nread_only_requests:\n- method: POST | endpoint: /api/search | source_refs: src/pages/Login.tsx:3 | reason: the search handler only reads\n",
        )
        assert_true(proposal != _SPEC_REPLY, "fixture assumption: coverage_gap is where the replace expects it")
        draft = _draft(root, _adapter(spec=proposal))
        info = _draft_info(draft)
        assert_true(
            info.get("status") == "ready"
            and info.get("read_only_requests") == [{"method": "POST", "endpoint": "/api/search", "source_refs": ["src/pages/Login.tsx:3"], "reason": "the search handler only reads"}],
            f"a grounded proposal reaches the draft: {info.get('status')} {info.get('errors')} {info.get('read_only_requests')}",
        )
        assert_true("- POST /api/search | source_refs: src/pages/Login.tsx:3" in draft["content"] and "confirm each" in draft["content"], "and is listed for the user to confirm")
        request_settings = json.loads(request_path(root, _SESSION_ID).read_text(encoding="utf-8")).get("settings") or {}
        assert_true("allowed_read_only_requests" not in request_settings, "a proposal never writes itself into the request settings")
        draft = _draft(root, _adapter(spec=proposal.replace("src/pages/Login.tsx:3 | reason", "src/routes/gone.ts:3 | reason")))
        assert_true(
            _draft_info(draft).get("status") == "invalid" and draft["meta"]["e2e"].get("reason") == "spec_invalid"
            and any(e.startswith("read_only_requests[0]") for e in _draft_info(draft).get("errors") or []),
            f"an ungrounded proposal makes the draft invalid: {_draft_info(draft).get('errors')}",
        )

        root = workspace("e2e-secrets-bad-")
        target = secrets_path(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"profiles": [{"name": "qa", "credentials": {"E2E_USER": 12345, "hunter2-secret as key": "x", "e2e_pass": "y"}}]}), encoding="utf-8")
        result = _run(root, _adapter(), _scenario())
        assert_true(
            result["meta"]["e2e"].get("reason") == "secrets_invalid" and "profile 'qa': E2E_USER must be a string" in result["content"]
            and "credential #2: not a registered name" in result["content"],
            f"a malformed entry is named by location: {result['content'][:600]}",
        )
        assert_true(
            any("credential #3" in e and "did you mean E2E_PASS" in e for e in load_secrets(root)[1]),
            f"a mis-cased name is pointed at its registered spelling: {load_secrets(root)[1]}",
        )
        assert_true("hunter2-secret" not in json.dumps(result), "and neither a value nor a mistyped key is ever echoed")
        target.write_text('{"profiles": [{"name": "qa", "credentials": {"E2E_USER": "hunter2-secret",}}]}', encoding="utf-8")
        result = _run(root, _adapter(), _scenario())
        assert_true("not valid JSON (line 1)" in result["content"] and "hunter2-secret" not in json.dumps(result), f"broken JSON is named by line only: {result['content'][:400]}")
        target.write_text(json.dumps({"profiles": [{"name": "qa", "credentials": {"E2E_USER": "a"}}, {"name": "admin", "credentials": {"E2E_USER": "b"}}]}), encoding="utf-8")
        result = _run(root, _adapter(), _scenario())
        assert_true(result["meta"]["e2e"].get("reason") == "secrets_invalid" and "set settings.secrets_profile" in result["content"], "two profiles and no default must be chosen explicitly, never guessed")
        old_format = json.dumps({"default": "qa", "profiles": {"qa": {"E2E_USER": "hunter2-secret"}}})
        target.write_text(old_format, encoding="utf-8")
        result = _run(root, _adapter(), _scenario())
        assert_true(
            result["meta"]["e2e"].get("reason") == "secrets_invalid" and "the old format" in result["content"] and '"credentials"' in result["content"]
            and "hunter2-secret" not in json.dumps(result),
            f"the old object format is refused with the new shape, never read: {result['content'][:500]}",
        )
        assert_true(target.read_text(encoding="utf-8") == old_format, "and the file is left exactly as the user wrote it")
        for body, fragment in (
            ({"profiles": [{"name": "qa", "credentials": {}}, {"name": "qa", "credentials": {}}]}, "duplicate profile name 'qa'"),
            ({"default": "prod", "profiles": [{"name": "qa", "credentials": {}}]}, "default names no profile"),
            ({"profiles": [{"name": "q a", "credentials": {}}]}, "name must match"),
            ({"profiles": [{"name": "qa", "credentials": ["E2E_USER"]}]}, "credentials must be an object"),
            ({"profiles": "qa"}, "must be a list"),
        ):
            target.write_text(json.dumps(body), encoding="utf-8")
            values, errors, _ = load_secrets(root)
            assert_true(values == {} and any(fragment in e for e in errors), f"{fragment}: {errors}")

        # The generator: registry shape, profile names from the settings, never a second writer.
        root = workspace("e2e-secrets-template-")
        target = secrets_path(root)
        assert_true(ensure_secrets_template(root, ["qa", "admin"]) is True, "a missing file is created")
        written = json.loads(target.read_text(encoding="utf-8"))
        assert_true(
            written["default"] == "qa" and [p["name"] for p in written["profiles"]] == ["qa", "admin"]
            and all(p["credentials"] == {"E2E_USER": "", "E2E_PASS": ""} for p in written["profiles"]),
            f"one profile per requested name, first is default, every registered name empty: {written}",
        )
        target.write_text("user's own file", encoding="utf-8")
        assert_true(ensure_secrets_template(root, ["other"]) is False and target.read_text(encoding="utf-8") == "user's own file", "an existing file is never rewritten")
        assert_true(not [p for p in target.parent.iterdir() if p.suffix == ".tmp"], "no temporary file is left behind")
        target.unlink()
        import threading

        outcomes: list[bool] = []
        barrier = threading.Barrier(8)

        def race(name: str) -> None:
            barrier.wait()
            outcomes.append(ensure_secrets_template(root, [name]))

        threads = [threading.Thread(target=race, args=(f"p{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        survivor = json.loads(target.read_text(encoding="utf-8"))
        assert_true(
            outcomes.count(True) == 1 and len(survivor["profiles"]) == 1 and survivor["default"] == survivor["profiles"][0]["name"],
            f"eight concurrent drafts: exactly one creates the file, the rest leave it alone: {outcomes} {survivor}",
        )
        assert_true(not [p for p in target.parent.iterdir() if p.suffix == ".tmp"], "and none leaves a temporary file")
        assert_true(
            settings_from({"secrets_template_profiles": ["qa", "qa", "a b"]})[1] == [
                "settings.secrets_template_profiles[1]: duplicate profile 'qa'",
                "settings.secrets_template_profiles[2]: a profile name, [A-Za-z0-9_-], at most 64 characters",
            ],
            "template profile names are validated as names",
        )
        from exoma.core.evidence.e2e.request import template_profiles

        assert_true(
            template_profiles({"secrets_profile": "admin", "secrets_template_profiles": ["qa"]}) == ["admin", "qa"] and template_profiles({}) == ["default"],
            "the selected profile leads the template; with nothing named, one `default`",
        )

        # --- request missing, malformed, or for another session -------------------------------
        root = workspace("e2e-norequest-")
        adapter = _adapter()
        result = _execute(root, adapter, "verify-browser")
        assert_true(result["meta"]["e2e"].get("reason") == "request_missing" and result["meta"].get("verdict") == "incomplete", f"no request is incomplete: {result['meta']}")
        assert_true(adapter.calls == [] and _e2e_rows(root) == [] and _verify_exit_code("verify", result) == 2, "nothing spent, nothing recorded, non-zero exit")
        assert_true(not _browser_run_reached("verify-browser", result),
                    "a missing request carries meta.command verify yet never reached a browser, so the turn stays open")

        _write_request(root, "draft", settings={"spec_path": ".workflow/e2e/spec.json", "headless": "no"})
        result = _execute(root, adapter, "verify-browser")
        assert_true(
            result["meta"]["e2e"].get("reason") == "request_invalid" and "settings.spec_path: unknown key" in result["content"] and "settings.headless: str, expected bool" in result["content"],
            f"a typo or a wrong type stops the run: {result['content'][:400]}",
        )
        settings, errors = settings_from({"allowed_mutation_paths": ["/login"]})
        assert_true(
            len(errors) == 1 and "settings.allowed_mutation_paths: removed" in errors[0] and "loopback" in errors[0] and "allowed_read_only_requests" in errors[0],
            f"the removed allow-list is a migration error naming the way forward, not a silent no-op: {errors}",
        )
        assert_true("allowed_mutation_paths" not in settings_from(None)[0], "and it is gone from the defaults")
        _write_request(root, "draft", settings={"allowed_mutation_paths": ["/login"]})
        result = _execute(root, adapter, "verify-browser")
        assert_true(result["meta"]["e2e"].get("reason") == "request_invalid" and "allowed_mutation_paths: removed" in result["content"], "a request still using it stops before anything runs")
        # Config-only policy: a request that could set the command the runtime executes, or
        # the origins it may reach, would authorise itself. Each such key is refused by name
        # with the way forward, never dropped in silence.
        for key in CONFIG_ONLY_SETTINGS:
            value = settings_from(None)[0][key]
            errors = settings_from({key: value})[1]
            assert_true(
                len(errors) == 1 and f"settings.{key}: config-only" in errors[0] and ".workflow/config.json" in errors[0],
                f"{key} in a request is an error naming config.json: {errors}",
            )
        calls_before = len(adapter.calls)
        smuggled = {"existing_test_command": [sys.executable, "-c", "print('ran')", "{files}"], "allow_remote": True, "allowed_origins": ["http://169.254.169.254"]}
        _write_request(root, "draft", raw={"version": 1, "phase": "draft", "settings": smuggled})
        _, reason, load_errors = load_request(root, _SESSION_ID)
        assert_true(
            reason == "request_invalid" and all(any(f"settings.{key}: config-only" in e for e in load_errors) for key in smuggled),
            f"every smuggled policy key is named, none dropped: {load_errors}",
        )
        result = _execute(root, adapter, "verify-browser")
        assert_true(
            result["meta"]["e2e"].get("reason") == "request_invalid"
            and "config-only" in result["content"]
            and len(adapter.calls) == calls_before,
            f"a request carrying policy stops before any call: {result['content'][:400]}",
        )
        config_path = workflow_paths(root)["config"]
        config = read_json_file(config_path)
        config["e2e"] = {"allow_remote": True, "allowed_origins": ["http://staging.example.com"]}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        pinned_settings, pinned_errors = settings_from({"base_url": "http://other.example.com"}, base=config_settings(root)[0])
        assert_true(
            pinned_errors == [] and pinned_settings["allow_remote"] is True and pinned_settings["allowed_origins"] == ["http://staging.example.com"],
            f"the same policy pinned in config.json is read, and a request may still pick base_url: {pinned_errors}",
        )
        ok, detail = e2e_preflight.safe_base_url(pinned_settings["base_url"], pinned_settings)
        assert_true(not ok and "not in config.json e2e.allowed_origins" in detail, f"and that base_url is judged by the config's origins: {detail}")
        # Persistence: policy pinned once in config.json holds for every later request that
        # says nothing about it — the production shape, which the fixture helper's per-call
        # reset does not exercise. Written raw so no helper touches config.json in between.
        for _ in range(2):
            _write_request(root, "draft", raw={"version": 1, "phase": "draft", "settings": {"base_url": "http://staging.example.com"}})
            # its own adapter: the checks after this one assert the shared adapter was never called
            persisted = _execute(root, _adapter(), "verify-browser")
            policy = next((c for c in persisted["meta"]["e2e"].get("preflight") or [] if c["name"] == "base_url_policy"), {})
            assert_true(
                policy.get("detail") == "remote origin allow-listed",
                f"a request without policy keys runs on the policy config.json pinned: {policy} {persisted['content'][:300]}",
            )
        del config["e2e"]
        config_path.write_text(json.dumps(config), encoding="utf-8")
        _write_request(root, "run")
        result = _execute(root, adapter, "verify-browser")
        assert_true(result["meta"]["e2e"].get("reason") == "request_invalid" and "needs the confirmed scenario" in result["content"], "a run without a scenario is refused")
        _write_request(root, "draft")
        result = _execute(root, adapter, "verify-browser", session_id="another-session")
        assert_true(result["meta"]["e2e"].get("reason") == "request_missing" and adapter.calls == [], "one session never reads another session's request")

        # --- base_url policy: a real domain needs the opt-in, a .test name does not --------------
        root = workspace("e2e-remote-")
        adapter = _adapter()
        draft = _draft(root, adapter, settings={"base_url": "http://staging.example.com"})
        assert_true(draft["meta"]["e2e"].get("reason") == "spec_invalid" and adapter.calls == [], "a real domain is refused before any call")
        draft = _draft(root, adapter, settings={"base_url": "http://staging.example.com", "allow_remote": True})
        assert_true(draft["meta"]["e2e"].get("reason") == "spec_invalid" and adapter.calls == [], "allow_remote alone is not enough")
        remote = {"base_url": "http://staging.example.com", "allow_remote": True, "allowed_origins": ["http://staging.example.com"]}
        draft = _draft(root, adapter, settings=remote)
        policy = next(c for c in draft["meta"]["e2e"]["preflight"] if c["name"] == "base_url_policy")
        assert_true(_draft_info(draft).get("status") == "ready" and policy["detail"] == "remote origin allow-listed", f"a confirmed remote origin is admitted: {policy}")
        virtual = _draft(root, adapter, settings={"base_url": "http://app.test"})
        policy = next(c for c in virtual["meta"]["e2e"]["preflight"] if c["name"] == "base_url_policy")
        assert_true(
            _draft_info(virtual).get("status") == "ready" and policy["detail"] == "virtual dev host",
            f"a .test name is admitted on its own: {policy}",
        )

        # --- writes: loopback and .test by name, every other host by ADDRESS, pinned -------
        import exoma.core.evidence.e2e.preflight as _pf

        saved_resolver = _pf.host_addresses
        try:
            # `.test` is local development by definition, exactly like localhost: it takes
            # writes with no lookup and no pin. The resolver raising proves nothing asked it.
            _pf.host_addresses = lambda host: (_ for _ in ()).throw(AssertionError(f"looked up {host}"))
            dev = _draft(root, adapter, settings={"base_url": "http://app.test", "allow_side_effects": True})
            dev_network = dev["meta"]["e2e"].get("network") or {}
            assert_true(
                _draft_info(dev).get("status") == "ready"
                and dev_network.get("write_hosts") == ["app.test"]
                and not dev_network.get("pins"),
                f"a .test app takes writes like localhost, without a lookup or a pin: {_draft_info(dev).get('errors')} {dev_network}",
            )
            dev_firefox = _draft(root, adapter, settings={"base_url": "http://app.test", "allow_side_effects": True, "browser": "firefox"})
            assert_true(
                _draft_info(dev_firefox).get("status") == "ready",
                "and with nothing to pin, any browser may write to it",
            )

            # Every other name is judged by what it resolves to.
            calls_before = len(adapter.calls)
            _pf.host_addresses = lambda host: ["93.184.216.34"]
            writes = {
                "base_url": "http://devbox.lan",
                "allow_remote": True,
                "allowed_origins": ["http://devbox.lan"],
                "allow_side_effects": True,
            }
            draft = _draft(root, adapter, settings=writes)
            assert_true(
                draft["meta"]["e2e"].get("reason") == "spec_invalid"
                and "resolves to public address 93.184.216.34" in draft["content"]
                and len(adapter.calls) == calls_before,
                f"a write host that resolves to a public address is refused before any call: {draft['content'][:300]}",
            )
            _pf.host_addresses = lambda host: ["192.168.1.40", "8.8.8.8"]
            draft = _draft(root, adapter, settings=writes)
            assert_true(
                draft["meta"]["e2e"].get("reason") == "spec_invalid" and "public address 8.8.8.8" in draft["content"],
                "one public address among private ones still refuses the whole name",
            )
            _pf.host_addresses = lambda host: ["169.254.169.254"]
            draft = _draft(root, adapter, settings=writes)
            assert_true(
                draft["meta"]["e2e"].get("reason") == "spec_invalid" and "169.254.169.254" in draft["content"],
                "link-local is not 'private enough': that address is the cloud metadata service",
            )
            _pf.host_addresses = lambda host: ["192.168.1.40"]
            draft = _draft(root, adapter, settings=writes)
            assert_true(_draft_info(draft).get("status") == "ready", f"a private address admits the write: {_draft_info(draft).get('errors')}")
            network = draft["meta"]["e2e"].get("network") or {}
            assert_true(
                network.get("pins") == {"devbox.lan": "192.168.1.40"} and network.get("write_hosts") == ["devbox.lan"],
                f"and the decision travels as a pin, so the guard never asks DNS again: {network}",
            )
            # A name that resolves to loopback TODAY is still a name its owner can repoint:
            # it is pinned, unlike a loopback name, which resolves nowhere else.
            _pf.host_addresses = lambda host: ["127.0.0.1"]
            rebinding = {**writes, "base_url": "http://127.0.0.1.nip.io", "allowed_origins": ["http://127.0.0.1.nip.io"]}
            draft = _draft(root, adapter, settings=rebinding)
            assert_true(
                _draft_info(draft).get("status") == "ready"
                and (draft["meta"]["e2e"].get("network") or {}).get("pins") == {"127.0.0.1.nip.io": "127.0.0.1"},
                f"a name resolving to loopback is pinned, so it cannot rebind mid-run: {draft['meta']['e2e'].get('network')}",
            )
            _pf.host_addresses = lambda host: ["192.168.1.40"]
            draft = _draft(root, adapter, settings={**writes, "browser": "firefox"})
            assert_true(
                draft["meta"]["e2e"].get("reason") == "spec_invalid" and "resolver pinned" in draft["content"],
                f"a browser whose resolver cannot be pinned may not write off loopback: {draft['content'][:300]}",
            )
            _pf.host_addresses = lambda host: (_ for _ in ()).throw(OSError("Name or service not known"))
            draft = _draft(root, adapter, settings=writes)
            assert_true(draft["meta"]["e2e"].get("reason") == "spec_invalid" and "OSError" in draft["content"], "a name that does not resolve is not approved by default")
        finally:
            _pf.host_addresses = saved_resolver

        _pf.host_addresses = lambda host: ["93.184.216.34"]
        try:
            result = _run(
                root,
                adapter,
                _scenario(),
                settings={"base_url": "http://devbox.lan", "allow_remote": True, "allowed_origins": ["http://devbox.lan"], "allow_side_effects": True},
                env={"E2E_USER": "u"},
            )
        finally:
            _pf.host_addresses = saved_resolver
        assert_true(result["meta"].get("verdict") == "incomplete" and result["meta"]["e2e"].get("reason") == "spec_invalid", "a run is judged by the same check")
        local_writes = _draft(workspace("e2e-local-writes-"), _adapter(), settings={"base_url": "http://127.0.0.1:8000", "allow_side_effects": True})
        assert_true(_draft_info(local_writes).get("status") == "ready", f"a loopback app may take writes: {_draft_info(local_writes).get('errors')}")
        assert_true(
            not ((local_writes["meta"]["e2e"].get("network") or {}).get("pins")),
            "and a loopback name needs no lookup and no pin",
        )

        # --- a stage-1 spec that navigates off-origin: invalid draft, refused run -------------------
        root = workspace("e2e-offorigin-")
        off_origin = _SPEC_REPLY.replace('{"id": "open-login", "action": "goto", "url": "/login"}', '{"id": "open-login", "action": "goto", "url": "https://evil.example/login"}')
        assert_true(off_origin != _SPEC_REPLY, "fixture assumption: the goto step is where the replace expects it")
        adapter = _adapter(spec=off_origin)
        draft = _draft(root, adapter)
        assert_true(_draft_info(draft).get("status") == "invalid" and draft["meta"]["e2e"].get("reason") == "spec_invalid", "off-origin navigation is an invalid draft")
        repair = draft["meta"]["e2e"].get("repair") or {}
        assert_true(
            repair.get("attempted") is True and repair.get("recovered") is False and any("evil.example" in e or "origin" in e for e in repair.get("errors") or []),
            f"the invalid draft got one repair, quoting the validator, and the unchanged reply stayed invalid: {repair}",
        )
        result = _run(root, adapter, _scenario(off_origin), env={"E2E_USER": "u"})
        assert_true(result["meta"]["e2e"].get("reason") == "spec_invalid" and result["meta"].get("verdict") == "incomplete", "and a run that ignores the draft is refused again")
        assert_true(_commands(adapter) == ["e2e_spec", "e2e_spec"], f"draft plus one repair, then no player run and no reviewer after a refused spec: {_commands(adapter)}")
        assert_true("artifacts" not in result["meta"]["e2e"], "nothing was archived for a run that never started")

        # --- grounding: a claim citing a file that does not exist ---------------------------------
        root = workspace("e2e-ungrounded-")
        ungrounded = _SPEC_REPLY.replace("source_refs: src/pages/Login.tsx:12", "source_refs: src/pages/Gone.tsx:12")
        assert_true(ungrounded != _SPEC_REPLY, "fixture assumption: the prose ref is where the replace expects it")
        adapter = _adapter(spec=ungrounded)
        draft = _draft(root, adapter)
        assert_true(_draft_info(draft).get("status") == "invalid" and "names no file" in draft["content"], f"an ungrounded claim is an invalid draft: {draft['content'][:300]}")
        result = _run(root, adapter, _scenario(ungrounded), env={"E2E_USER": "u"})
        refused = _e2e_rows(root)
        assert_true(
            len(refused) == 1 and refused[0]["verdict"] == "incomplete" and refused[0]["reason"] == "spec_invalid" and refused[0]["browser_runs"] == 0,
            f"a run refused before the browser still counts, with its reason: {refused}",
        )

        # --- existing tests: only through the user's command; a pass proves the claim it covers ---
        covered_spec = _SPEC_REPLY.replace(
            "existing_tests:\n- none", "existing_tests:\n- path: e2e/login.spec.ts | covers: login-valid-user | confidence: high"
        ).replace(
            '"source"}},\n   {"id": "assert-dashboard", "action": "expect_url", "contains": "/dashboard", "claim_id": "login-valid-user"}\n ]}',
            '"source"}}\n ]}',
        )
        assert_true(covered_spec.count("existing_tests:\n- path:") == 1 and '"expect_url"' not in covered_spec, "fixture assumption: existing test listed, assertion removed")
        typed = "existing.user@internal.example"
        runner_code = "import os, sys; print('ran', sys.argv[1:], os.environ.get('E2E_USER')); sys.exit(int(os.environ.get('E2E_EXISTING_EXIT', '0')))"
        existing_settings = {
            "existing_test_command": [sys.executable, "-c", runner_code, "{files}"],
            "existing_test_allowlist": ["e2e/*.spec.ts"],
            "existing_test_timeout_s": 60,
        }

        def with_existing_test(prefix: str) -> Path:
            root = workspace(prefix)
            (root / "e2e").mkdir()
            (root / "e2e" / "login.spec.ts").write_text("// the project's own test\n", encoding="utf-8")
            return root

        root = with_existing_test("e2e-existing-")
        _, result = _flow(root, _adapter(spec=covered_spec), "pass", {"E2E_USER": typed, "E2E_EXISTING_EXIT": "0"}, settings=existing_settings)
        e2e_meta = result["meta"]["e2e"]
        log = (Path(e2e_meta["artifacts"]) / "existing_tests.log").read_text(encoding="utf-8")
        assert_true(e2e_meta.get("existing_tests", {}).get("status") == "passed" and result["meta"].get("verdict") == "pass", f"a passing existing test proves its claim: {e2e_meta.get('existing_tests')} {result['meta'].get('verdict')}")
        assert_true("e2e:existing_test: e2e/login.spec.ts covers login-valid-user — pass" in result["content"], "the contract records the run and its result")
        assert_true("e2e/login.spec.ts" in log and typed not in log and "${E2E_USER}" in log, f"the log shows the command ran, scrubbed: {log}")

        root = with_existing_test("e2e-existing-fail-")
        adapter = _adapter(spec=covered_spec)
        _, result = _flow(root, adapter, "pass", {"E2E_USER": typed, "E2E_EXISTING_EXIT": "1"}, settings=existing_settings)
        assert_true(
            result["meta"].get("verdict") == "incomplete" and result["meta"]["e2e"].get("reason") == "unknown_origin",
            f"a failing existing test is unknown, not a pass and not an app failure: {result['meta']['e2e'].get('reason')}",
        )
        assert_true(_commands(adapter) == ["e2e_spec"], "an incomplete run skips the reviewer")

        root = with_existing_test("e2e-existing-off-")
        draft = _draft(root, _adapter(spec=covered_spec), env={"E2E_USER": typed})
        assert_true(
            draft["meta"]["e2e"].get("reason") == "spec_invalid" and "never asserted" in draft["content"],
            "with no command in the settings, a claim covered only by an existing test is refused",
        )

        # --- failure artifacts: player text scrubbed (raw + URL-encoded), size budget enforced ------
        root = workspace("e2e-artifacts-")
        typed = "artifact.user@internal.example"
        _, result = _flow(root, _adapter(), "artifacts", {"E2E_USER": typed}, settings={"artifact_max_mb": 1})
        e2e_meta = result["meta"]["e2e"]
        e2e_dir = Path(e2e_meta["artifacts"])
        html = (e2e_dir / "step02.html").read_text(encoding="utf-8")
        assert_true(
            typed not in html and quote(typed, safe="") not in html and html.count("${E2E_USER}") == 2,
            f"the echoed value is scrubbed in both forms: {html}",
        )
        assert_true(
            not (e2e_dir / "trace.zip").exists() and e2e_meta.get("artifacts_pruned") == ["trace.zip"],
            f"a trace over artifact_max_mb is pruned: {e2e_meta.get('artifacts_pruned')}",
        )
        evidence = (e2e_dir / "evidence.md").read_text(encoding="utf-8")
        assert_true(
            "- step02.html (html, step 2)" in evidence and "- trace.zip (trace) — pruned" in evidence,
            f"the evidence block lists what was kept and what was pruned:\n{evidence}",
        )
        assert_true(typed not in json.dumps(result) and result["meta"].get("verdict") == "fail", "nothing leaks into the result; the app failure still fails")

        # --- resolved ${ENV} values echoed by the page never leave the run ---------------------------
        root = workspace("e2e-secret-")
        secret = "operator.login@internal.example"
        echo_spec = _SPEC_REPLY.replace('"contains": "/dashboard"', '"contains": "/dashboard?as=${E2E_USER}"')
        adapter = _adapter(spec=echo_spec)
        _, result = _flow(root, adapter, "app_fail", {"E2E_USER": secret})
        assert_true(_commands(adapter) == ["e2e_spec", "verify"], "the echo case reaches the reviewer")
        assert_true(secret not in adapter.calls[1]["prompt"], "a resolved value echoed in `expected` must not reach the stage-3 prompt")
        assert_true("${E2E_USER}" in adapter.calls[1]["prompt"], "the placeholder stands in for it")
        assert_true(secret not in json.dumps(result), "nor the result content or meta")
        e2e_dir = Path(result["meta"]["e2e"]["artifacts"])
        leaked = [p.name for p in e2e_dir.iterdir() if secret in p.read_text(encoding="utf-8")]
        assert_true(not leaked, f"nor any archived artifact: {leaked}")

        # --- usage: every provider invocation recorded exactly once ---------------------------------
        root = workspace("e2e-usage-")
        adapter = _adapter()
        _flow(root, adapter, "pass", {"E2E_USER": "u"})
        rows = _usage_rows(root)
        assert_true(len(rows) == len(adapter.calls) == 2, f"draft + run: one row per invocation: rows={len(rows)} calls={len(adapter.calls)}")
        assert_true(sorted(r.get("command") for r in rows) == ["verify", "verify-browser"], f"the draft is billed as verify-browser, the run as verify: {[r.get('command') for r in rows]}")
        assert_true(
            all(r.get("graph_status") == "absent" and isinstance(r.get("graph_ms"), int) for r in rows),
            f"each browser command records whether a graph refresh ran beside it: {[(r.get('graph_status'), r.get('graph_ms')) for r in rows]}",
        )
        from exoma.core.audit.task_telemetry import load_events

        task_events = load_events(root)
        assert_true(
            sorted(e.get("skill") for e in task_events) == ["verify", "verify-browser"]
            and all(e.get("source") == "runtime" for e in task_events),
            f"one task event per delegated command (DEC-015): {task_events}",
        )
        stages = {r.get("command"): r.get("e2e_stage") for r in rows}
        assert_true(
            stages == {"verify-browser": "draft", "verify": "run"},
            f"each browser row names its stage (contract v4): {stages}",
        )
        run_row = next(r for r in rows if r.get("command") == "verify")
        assert_true(
            isinstance(run_row.get("browser_seconds"), (int, float)),
            f"a run records the browser's own time beside the provider's: {run_row.get('browser_seconds')}",
        )
        assert_true(
            all(r.get("reuse_outcome") == "not_offered" for r in rows),
            f"a browser command is never offered reuse, and says so: {[r.get('reuse_outcome') for r in rows]}",
        )

        # --- a run that ends before its review reached no provider: no usage row ---------------
        root = workspace("e2e-usage-noreview-")
        adapter = _adapter()
        _, result = _flow(root, adapter, "harness_fail", {"E2E_USER": "u"})
        rows = _usage_rows(root)
        assert_true(
            result["meta"].get("verdict") == "incomplete" and _commands(adapter) == ["e2e_spec"],
            f"the harness failure ends the run before its review: {_commands(adapter)}",
        )
        assert_true(
            [r.get("command") for r in rows] == ["verify-browser"],
            f"only the draft reached a provider, so only the draft is a usage row: {[r.get('command') for r in rows]}",
        )
        assert_true(
            sorted(e.get("skill") for e in load_events(root)) == ["verify", "verify-browser"],
            "the run is still a verify in the task's sequence",
        )

        root = workspace("e2e-usage-reviewfail-")
        adapter = _adapter(fail={"verify"})
        _, result = _flow(root, adapter, "pass", {"E2E_USER": "u"})
        rows = _usage_rows(root)
        assert_true(len(rows) == len(adapter.calls) == 2, f"a failed reviewer is not billed twice: rows={len(rows)} calls={len(adapter.calls)}")
        assert_true(result["meta"].get("verdict") == "incomplete" and "hybrid review: not obtained" in result["content"], "a failed reviewer is a declared gap")
        assert_true(
            rows[-1].get("command") == "verify" and rows[-1].get("verdict") == "incomplete"
            and rows[-1].get("incomplete_reasons") == ["runtime_gap"],
            f"a browser run's row says why it is incomplete: {rows[-1].get('verdict')} {rows[-1].get('incomplete_reasons')}",
        )

        root = workspace("e2e-usage-specfail-")
        adapter = _adapter(fail={"e2e_spec"})
        draft = _draft(root, adapter)
        rows = _usage_rows(root)
        assert_true(not draft.get("ok") and len(rows) == len(adapter.calls) == 1, f"a failed spec stage is returned and billed once: ok={draft.get('ok')} rows={len(rows)}")

        _check_browser_usage_is_one_row_per_invocation(workspace("e2e-usage-audit-"))

        # --- /.verify stays delegated | syntax: the browser is only ever /.verify-browser ----------
        root = workspace("e2e-syntax-", mode="syntax")
        adapter = _adapter()
        result = _execute(root, adapter, "verify")
        assert_true(result["meta"].get("verify_mode") == "syntax" and adapter.calls == [], "syntax mode still never calls a provider")
    finally:
        e2e_runner.display_available = real_display
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)
