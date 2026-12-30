"""Deterministic OMP 19.4.9 print-protocol and read-only delegation regressions."""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from exoma.adapters.contract.registry import resolve_adapter
from exoma.adapters.providers.codex_adapter import MAX_CAPTURE_CHARS
from exoma.adapters.shared.stream import StreamTracker
from exoma.config.providers import provider_boundary
from exoma.config.verification_policy import render_verification_routing
from exoma.core.provider import model_catalog, provider_select
from tests.checks.support import assert_true

_SESSION = "019febbb-012d-7710-83c8-5a59d3c6d7ed"


def _message(text="answer", **fields):
    return {"role": "assistant", "content": [{"type": "text", "text": text}],
            "stopReason": "stop", "usage": {"input": 10, "cacheRead": 20, "cacheWrite": 3,
                                             "output": 7, "reasoningTokens": 2}, **fields}


def _stream(message=None, terminal=True, session=True):
    message = message or _message()
    events = [{"type": "session", "id": _SESSION}] if session else []
    events.extend([{"type": "message_end", "message": message},
                   {"type": "turn_end", "message": message, "toolResults": []},
                   {"type": "agent_end", "isTerminal": terminal, "yielded": True, "messages": [message]}])
    return "\n".join(json.dumps(event) for event in events) + "\n"


def _outcome(stdout, **overrides):
    return {"stdout": stdout, "stderr": "", "returncode": 0, "duration_seconds": 0.01,
            "idle_seconds": 0, "timed_out": False, "kill": None, "output_complete": True, **overrides}


def _test_omp_provider():
    with tempfile.TemporaryDirectory(prefix="omp-provider-") as tmp, \
            patch("exoma.adapters.providers.omp_adapter.read_version", return_value="omp v19.4.9"), \
            patch("exoma.adapters.providers.omp_adapter.osutil.resolve_exe", side_effect=lambda value: value):
        adapter = resolve_adapter("omp")
        adapter.command = "omp.exe" if os.name == "nt" else "omp"
        adapter.effort = "high"
        adapter.poll_interval = 0.01
        model = "example/test-model"
        session = {}
        observed = []
        adapter.on_session_created = observed.append
        captured = []

        def capture(args, prompt, cwd, timeout, phase, on_session):
            captured.append((args, prompt, cwd))
            on_session(_SESSION)
            return _outcome(_stream(_message("[EVIDENCE]\ngrounded: src/demo.py:1\n[DIGEST]\nsummary: found")))

        with patch.object(adapter, "_popen_capture", side_effect=capture):
            result = adapter.run("question\nwith quoted \"data\" & | % !", session, model=model, work_dir=tmp)
            resumed = adapter.run("follow-up", session, model=model, work_dir=tmp)
        assert_true(result["ok"] and resumed["ok"] and "[DIGEST]" in result["content"], "OMP completed evidence reaches caller")
        assert_true(session["provider_session_id"] == _SESSION and observed == [_SESSION], "OMP session persists once and resumes")
        assert_true(resumed["meta"]["resumed"] and not resumed["meta"]["thread_changed"], "resume metadata retains provider identity")
        for index, (args, prompt, cwd) in enumerate(captured):
            for flag in ("--no-tools", "--no-extensions", "--no-skills", "--no-rules", "--no-context-files", "--no-lsp", "--no-pty", "--no-title", "--no-prewalk", "--offline"):
                assert_true(flag in args, f"{flag} must protect fresh AND resumed OMP calls")
            assert_true(args[args.index("--tools") + 1] == "read,grep,glob", "No shell/edit/eval/task delegation tool")
            assert_true(args[args.index("--thinking") + 1] == "high" and args[args.index("--model") + 1] == model, "OMP model and effort flags")
            assert_true(prompt not in args and "-" not in args and cwd == str(Path(tmp).resolve()), "OMP prompt is stdin, not argv or '-' placeholder")
            assert_true(("--session-id" in args) if index == 0 else args[args.index("--resume") + 1] == _SESSION, "fresh explicit identity and exact resume")
            contract = args[args.index("--append-system-prompt") + 1]
            assert_true(render_verification_routing() in contract and all("{{" not in arg for arg in args),
                        "fresh and resumed OMP calls receive rendered verification policy, not a template")
            overlay = json.loads(Path(args[args.index("--config") + 1]).read_text(encoding="utf-8"))
            assert_true(overlay["retry"]["modelFallback"] is False and overlay["retry"]["enabled"] is False
                        and overlay["advisor"]["enabled"] is False, "ambient advisor/retry/provider fallback disabled")
        assert_true(provider_boundary("omp") == {"reads": "unbounded", "writes": "denied"}, "Tool restriction must not claim secret-read sandbox")

        usage = adapter.extract_usage(_stream())
        assert_true(usage == {"input_tokens": 33, "output_tokens": 7, "cached_input_tokens": 20, "reasoning_tokens": 2}, "cache buckets included once; repeated turn/agent payloads not billed again")
        two = _stream() + json.dumps({"type": "message_end", "message": _message("second")}) + "\n"
        assert_true(adapter.extract_usage(two)["input_tokens"] == 66, "all assistant requests counted across tool turns")
        assert_true(adapter.extract_usage(_stream(_message(usage={}))) is None, "unreported usage is unknown, not zero")
        partial = adapter.extract_usage(_stream() + _stream(_message(usage={"output": 5})))
        assert_true(partial == {"input_tokens": None, "output_tokens": 12,
                                "cached_input_tokens": None, "reasoning_tokens": None},
                    "a missing request count cannot become a falsely complete total")
        assert_true(adapter.extract_usage(_stream() + _stream(_message(usage={}))) is None,
                    "an entirely unreported request cannot be omitted from billed totals")
        assert_true(adapter.extract_usage(_stream() + '{"type":"message_end"') is None,
                    "a broken trailing event cannot leave a supposedly complete usage total")
        unfinished = adapter._new_usage_capture()
        for fragment in _stream().splitlines(keepends=True):
            unfinished.feed(fragment)
        assert_true(unfinished.finish(drained=False) == {"provider_usage": None, "provider_usage_complete": False},
                    "an undrained transport never publishes its partial usage")
        assert_true(adapter.clean_output(_stream(_message(content=[{"type": "thinking", "thinking": "private"}, {"type": "text", "text": "answer"}]))) == "answer", "thinking and tools cannot leak into evidence")
        assert_true(adapter.extract_session_id('{"type":"tool_execution_end","id":"'+_SESSION+'"}') is None, "unrelated event ID cannot become resumable OMP identity")
        assert_true(adapter.clean_output("plain text fallback") == "", "non-protocol text is not accepted as completed evidence")

        cases = [
            (_outcome(_stream(_message(stopReason="error", errorStatus=429, errorMessage="quota reached"))), "rate_limited"),
            (_outcome(_stream(_message(stopReason="error", errorStatus=403, errorMessage="unauthorized"))), "permission_denied"),
            (_outcome(_stream(_message(stopReason="aborted", errorMessage="cancelled"))), "unknown"),
            (_outcome(_stream(), returncode=1, stderr="connection reset"), "streaming_failed"),
            (_outcome(_stream(), returncode=1, stderr="rate limit reached"), "rate_limited"),
            (_outcome(_stream(), returncode=2, stderr="bad CLI arguments"), "unknown"),
            (_outcome(_stream(), timed_out=True), "timeout"),
            (_outcome(_stream(), output_complete=False), "streaming_failed"),
            (_outcome(_stream(terminal=False)), "streaming_failed"),
            (_outcome(_stream() + '{"type":"agent_start"}\n'), "streaming_failed"),
            (_outcome(_stream(session=False)), "session_capture_failed"),
            (_outcome(_stream(_message(""))), "empty_output"),
            (_outcome(_stream(_message(stopReason="length"))), "task_truncated"),
        ]
        for outcome, expected in cases:
            with patch.object(adapter, "_popen_capture", return_value=outcome):
                failure = adapter.run("question", {}, model=model, work_dir=tmp)
            assert_true(not failure["ok"] and failure["meta"]["error_type"] == expected, f"OMP failure {expected}: {failure}")
        with patch.object(adapter, "_popen_capture", side_effect=FileNotFoundError("missing")):
            assert_true(adapter.run("question", {}, model=model, work_dir=tmp)["meta"]["error_type"] == "command_not_found", "missing omp cannot fall back to another provider")
        with patch.object(adapter, "_popen_capture") as process:
            assert_true(adapter.run("question", {}, work_dir=tmp)["meta"]["error_type"] == "model_unset", "unset model must not select ambient defaults")
            adapter.effort = "ultra"
            assert_true(adapter.run("question", {}, model=model, work_dir=tmp)["meta"]["error_type"] == "invalid_provider_selection", "invalid OMP thinking level refused before spawn")
            assert_true(not process.called, "invalid configuration cannot invoke provider")
        adapter.effort = None

        # Real bounded transport, synthetic child: prove live session callback, stdin,
        # usage and heartbeat parsing without network, credentials or a real OMP run.
        script = "import sys; p=sys.stdin.read(); print(" + repr(_stream()) + ", end='')"
        live = []
        outcome = adapter._popen_capture([sys.executable, "-c", script], "small prompt", tmp, 3, "agent", live.append)
        assert_true(outcome["returncode"] == 0 and live == [_SESSION], "live OMP header captured by inherited transport")
        assert_true(adapter.last_call_meta["provider_usage"] == usage and adapter.last_call_meta["semantic_progress_supported"], "OMP usage and semantic telemetry survive transport")

        # Cross the real tail cap, with individual JSON records also spanning transport
        # reads. Only message_end counts; the final turn/agent events repeat its usage.
        final = _message("final evidence", usage={"input": 2, "cacheRead": 3, "cacheWrite": 5,
                                                  "output": 11, "reasoningTokens": 1})
        script = ("import json,sys; sys.stdin.read(); "
                  "sys.stdout.write(" + repr(_stream()) + ".replace('\"answer\"',json.dumps('x'*100000))); "
                  "padding=json.dumps({'type':'tool_execution_end','result':'x'*100000})+'\\n'; "
                  "sys.stdout.write(padding*42); "
                  "sys.stdout.write(" + repr(_stream(final, session=False)) + ")")
        outcome = adapter._popen_capture([sys.executable, "-c", script], "question", tmp, 5, "agent", live.append)
        expected = {"input_tokens": 43, "output_tokens": 18,
                    "cached_input_tokens": 23, "reasoning_tokens": 3}
        assert_true(outcome["returncode"] == 0 and outcome["output_complete"]
                    and adapter.last_call_meta["capture_truncated"], "synthetic OMP output crosses the actual transport cap")
        assert_true(len(outcome["stdout"]) <= MAX_CAPTURE_CHARS + 100
                    and "earlier stdout dropped" in outcome["stdout"]
                    and adapter.clean_output(outcome["stdout"]) == "final evidence", "bounded stdout keeps the final evidence")
        assert_true(adapter.last_call_meta["provider_usage"] == expected
                    and adapter.last_call_meta["provider_usage_complete"],
                    "usage includes evicted requests exactly once, independently of tail retention")
        assert_true(adapter.extract_usage(outcome["stdout"]) is None,
                    "a truncated tail alone cannot claim complete invocation usage")

        # One oversized event cannot be buffered without bound or silently skipped.
        # The final evidence remains usable, but no partial provider total is published.
        script = ("import json,sys; sys.stdin.read(); "
                  "sys.stdout.write(" + repr(_stream()) + "); "
                  "huge=" + repr(_message()) + "; huge['content'][0]['text']='x'*" + str(MAX_CAPTURE_CHARS) + "; "
                  "print(json.dumps({'type':'message_end','message':huge})); "
                  "sys.stdout.write(" + repr(_stream(final, session=False)) + ")")
        with patch.object(adapter, "_build_args", return_value=[sys.executable, "-c", script]):
            oversized = adapter.run("question", {}, model=model, work_dir=tmp)
        assert_true(oversized["ok"] and oversized["content"] == "final evidence",
                    "oversized earlier events do not discard completed final evidence")
        assert_true(oversized["meta"]["provider_usage"] is None
                    and not oversized["meta"]["provider_usage_complete"],
                    "an oversized event marks usage incomplete rather than publishing a partial total")

        now = [0]
        tracker = StreamTracker("omp", tmp, clock=lambda: now[0])
        tracker.feed("stdout", json.dumps({"type": "session", "id": _SESSION}) + "\n")
        now[0] = 5
        tracker.feed("stdout", json.dumps({"type": "auto_retry_start", "errorMessage": "rate limit"}) + "\n")
        assert_true(tracker.snapshot()["work_events"] == 0 and tracker.snapshot()["work_idle_seconds"] == 5, "retry is not semantic work")
        tracker.feed("stdout", json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "answer"}}) + "\n")
        assert_true(tracker.snapshot()["work_events"] == 1, "text delta advances OMP work")
        tracker.close()

        rows = {"models": [{"selector": model, "thinking": ["low", "high"]}, {"selector": "example/plain", "thinking": None}]}
        with patch.object(model_catalog, "_run_list", return_value=json.dumps(rows)) as listing:
            entries = model_catalog._read_omp()
        assert_true(entries == [{"id": model, "efforts": ("off", "low", "high", "auto")}, {"id": "example/plain", "efforts": ()}], "OMP live catalog uses actual selectors and thinking ladder")
        assert_true(listing.call_args.args == ("omp", ["models", "--json", "--no-extensions"]), "catalog cannot load providers unavailable to delegated session")
        with patch.object(model_catalog, "_run_list", return_value='{"models":null}'):
            assert_true(model_catalog._read_omp() == [], "a malformed catalog still allows manual model selection")
        path = Path(tmp) / ".workflow" / "second_agent.json"
        rows["models"].append({"selector": "example/light", "thinking": ["low"]})
        with patch.dict(os.environ, OMP_PROFILE="first", PI_CONFIG_DIR=tmp, PI_CODING_AGENT_DIR=tmp,
                        EXOMA_MODEL_CATALOG="live"), \
                patch.object(model_catalog, "LIVE_ENABLED", True), \
                patch.object(model_catalog, "CACHE_PATH", Path(tmp) / "catalog.json"), \
                patch.object(model_catalog, "_run_list", return_value=json.dumps(rows)) as listing:
            applied = provider_select.run(Path(tmp), "omp|" + model + "|high")
            config = json.loads(path.read_text(encoding="utf-8"))
            assert_true(applied["ok"] and config["provider"] == "omp" and config["effort"] == "high"
                        and config["provider_agent"] is None, "OMP provider picker writes coherent selection")
            before = path.read_bytes()
            for route in ("example/plain", "example/light"):
                refused = provider_select.run(Path(tmp), f"omp|{model}|high|explore={route}")
                assert_true(not refused["ok"] and "routes.explore" in refused["content"] and route in refused["content"]
                            and path.read_bytes() == before, "an incompatible OMP route cannot overwrite the selection")

            listing.return_value = json.dumps({"models": [{"selector": model, "thinking": ["low"]}]})
            with patch.dict(os.environ, OMP_PROFILE="second"):
                refused = provider_select.run(Path(tmp), f"omp|{model}|high")
                assert_true(not refused["ok"] and path.read_bytes() == before,
                            "switching OMP profiles rechecks the same selector's thinking levels")
            with patch.dict(os.environ, PI_CONFIG_DIR=str(Path(tmp) / "other")):
                assert_true(model_catalog.catalog("omp")["source"] == "live", "a new OMP config has its own catalog")
            os.environ["PI_CODING_AGENT_DIR"] = str(Path(tmp) / "alternate")
            assert_true(model_catalog.catalog("omp")["source"] == "cache",
                        "a named profile ignores agent overrides and reuses its own catalog")
            mixed = provider_select.run(Path(tmp), f"omp|{model}|low|explore=example/light,plan=example/manual,verify=")
            routes = json.loads(path.read_text(encoding="utf-8"))["routes"]
            assert_true(mixed["ok"] and routes["explore"]["model"] == "example/light"
                        and routes["plan"]["model"] == "example/manual" and routes["verify"]["model"] is None,
                        "compatible, unlisted and cleared OMP route models remain selectable")
            os.environ["OMP_PROFILE"] = "default"
            model_catalog.catalog("omp")
            os.environ["PI_CODING_AGENT_DIR"] = tmp
            assert_true(model_catalog.catalog("omp")["source"] == "live", "default-profile agent overrides isolate catalogs")
        before = path.read_bytes()
        with patch.object(model_catalog, "LIVE_ENABLED", False):
            for payload in ("omp", "omp|   |high", "omp||low|explore=example/model"):
                refused = provider_select.run(Path(tmp), payload)
                assert_true(not refused["ok"] and refused["meta"]["error_type"] == "invalid_provider_selection"
                            and path.read_bytes() == before, "a missing OMP model cannot overwrite an existing selection")
            manual = provider_select.run(Path(tmp), "omp example/manual")
            assert_true(manual["ok"] and json.loads(path.read_text(encoding="utf-8"))["default_model"] == "example/manual",
                        "a typed model is saved even when OMP discovery is empty")
