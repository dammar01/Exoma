"""OMP print/JSON as an evidence-only secondary provider.

Contract evidence: local `omp --help` 19.4.9 and the matching upstream tag:
https://github.com/can1357/oh-my-pi/blob/v19.4.9/docs/cli-reference.md
https://github.com/can1357/oh-my-pi/blob/v19.4.9/packages/coding-agent/src/modes/print-mode.ts
https://github.com/can1357/oh-my-pi/blob/v19.4.9/packages/catalog/src/types.ts

Stdin is prompt text (no '-' argument). The session header is {type:session,id};
message_end contains the authoritative assistant message. turn_end/agent_end repeat
messages and must NOT be counted again for usage. A terminal agent_end ends the run;
nonterminal agent_end is only a pause. Failed assistant stop reasons are not evidence.

--no-tools restricts tools to built-ins named by --tools and excludes MCP, extensions,
custom tools and memory. The allowlist excludes shell, edits, eval and task/subagents.
This is a tool boundary, NOT an OS sandbox: read supports arbitrary accessible paths,
URLs, archives and databases; OMP can write its own sessions/caches. Secrets and network
reads are not denied. The overlay disables advisor and model fallback, not credentials.
"""

import json
import os
import uuid
from importlib import resources
from pathlib import Path

from exoma.adapters.providers.codex_adapter import (
    CodexAdapter, MAX_CAPTURE_CHARS, _argv_meta, _matches, _RATE_LIMIT_SIGNS, _STREAM_FAIL_SIGNS,
)
from exoma.adapters.shared.redaction import make_error, make_ok
from exoma.config.providers import OMP_OVERLAY, OMP_THINKING_LEVELS, effort_args
from exoma.config.settings import DEFAULT_TIMEOUT_SECONDS
from exoma.config.verification_policy import render_verification_guidance
from exoma.core.provider.versions import read_version
from exoma.core.workspace.workspace_paths import data_dir, detect_project_root
from exoma.utils import osutil
from exoma.utils.parser import ensure_text

READ_ONLY_TOOLS = "read,grep,glob"


def _events(text):
    for line in ensure_text(text).splitlines():
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            yield value


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class _OmpUsageCapture:
    """Count message_end once, retaining at most one bounded JSONL event.

    The transport feeds readline fragments, not necessarily whole events. If an event
    cannot be read in full, no sum from the remaining stream is a complete measurement.
    """

    def __init__(self):
        self.parts = []
        self.size = 0
        self.complete = True
        self.total = None
        self.messages = 0

    def feed(self, fragment):
        if not self.complete:
            return
        self.size += len(fragment)
        if self.size > MAX_CAPTURE_CHARS:
            self.complete = False
            self.parts.clear()
            return
        self.parts.append(fragment)
        if fragment.endswith("\n"):
            self._event("".join(self.parts))
            self.parts.clear()
            self.size = 0

    def _event(self, text):
        if not text.strip():
            return
        try:
            event = json.loads(text)
        except (ValueError, RecursionError):
            self.complete = False
            return
        if not isinstance(event, dict):
            self.complete = False
            return
        message = event.get("message")
        if (event.get("type") != "message_end" or not isinstance(message, dict)
                or message.get("role") != "assistant"):
            return
        raw = message.get("usage")
        raw = raw if isinstance(raw, dict) else {}
        # OMP input excludes both cache buckets; Exoma input includes them.
        buckets = [_count(raw.get(key)) for key in ("input", "cacheRead", "cacheWrite")]
        usage = {"input_tokens": sum(buckets) if all(v is not None for v in buckets) else None,
                 "output_tokens": _count(raw.get("output")),
                 "cached_input_tokens": _count(raw.get("cacheRead")),
                 "reasoning_tokens": _count(raw.get("reasoningTokens"))}
        if not self.messages:
            self.total = usage
        else:
            # A missing count for any request makes that entire field unknown, not
            # the sum of just the requests that happened to report it.
            self.total = {key: self.total[key] + value
                          if self.total[key] is not None and value is not None else None
                          for key, value in usage.items()}
        self.messages += 1

    def finish(self, drained=True):
        # An unfinished stdout reader may still be feeding: do not touch its buffers.
        if not drained:
            return {"provider_usage": None, "provider_usage_complete": False}
        if self.complete and self.parts:
            self._event("".join(self.parts))
            self.parts.clear()
        usage = self.total if self.complete else None
        if usage is not None and not any(value is not None for value in usage.values()):
            usage = None
        return {"provider_usage": usage, "provider_usage_complete": self.complete}


def _bundle_file(name):
    return resources.files("exoma").joinpath("_bundle", "config", "providers", "omp", name)


class OmpAdapter(CodexAdapter):
    """Reuse the bounded stdin transport, heartbeat, redaction and process-tree cleanup."""

    adapter = stream_provider = "omp"

    def __init__(self, command=None, timeout_seconds=DEFAULT_TIMEOUT_SECONDS, on_progress=None):
        super().__init__(command=command or os.getenv("OMP_COMMAND", "omp"),
                         timeout_seconds=timeout_seconds, on_progress=on_progress)
        self.sandbox = "tools:" + READ_ONLY_TOOLS

    @staticmethod
    def extract_session_id(text):
        for event in _events(text):
            if event.get("type") != "session":
                continue
            value = event.get("id")
            if not isinstance(value, str):
                continue
            try:
                if str(uuid.UUID(value)) == value:
                    return value
            except ValueError:
                pass
        return None

    @staticmethod
    def _response(text):
        last = {}
        terminal = False
        for event in _events(text):
            if event.get("type") == "agent_end":
                terminal = event.get("isTerminal") is True
            elif event.get("type") in ("agent_start", "message_start", "message_end"):
                terminal = False
                message = event.get("message")
                if isinstance(message, dict) and message.get("role") == "assistant":
                    last = message
        # A trailing tool-call or failure must not resurrect an earlier answer.
        content = ""
        if last.get("stopReason") in ("stop", "length"):
            content = "".join(part["text"] for part in last.get("content") or ()
                              if isinstance(part, dict) and part.get("type") == "text"
                              and isinstance(part.get("text"), str)).strip()
        return last, terminal, content

    @staticmethod
    def clean_output(text):
        return OmpAdapter._response(text)[2]

    @staticmethod
    def extract_usage(text):
        capture = _OmpUsageCapture()
        for fragment in ensure_text(text).splitlines(keepends=True):
            capture.feed(fragment)
        return capture.finish()["provider_usage"]

    def _new_usage_capture(self):
        return _OmpUsageCapture()

    def _command_guard(self, work_dir):
        name = Path(str(self.command)).name.lower()
        if name not in ("omp", "omp.exe", "omp.cmd", "omp.bat"):
            return make_error("command_not_found", f"provider omp cannot run provider_command {self.command!r}",
                              next_action="Set provider=omp and provider_command to omp or its absolute executable path.")
        return None

    def _build_args(self, *, resume_id, model, cwd, last_message=None):
        args = [osutil.resolve_exe(self.command), "-p", "--mode", "json", "--no-tools", "--tools", READ_ONLY_TOOLS,
                "--no-extensions", "--no-skills", "--no-rules", "--no-context-files", "--no-lsp", "--no-pty",
                "--no-title", "--no-prewalk", "--offline", "--allow-home",
                "--config", str(_bundle_file(OMP_OVERLAY)),
                "--append-system-prompt", render_verification_guidance(
                    _bundle_file("second-agent.md").read_text(encoding="utf-8"))]
        # A fresh explicit UUID prevents ambient autoResume from selecting a host session.
        args.extend(["--session-dir", str(data_dir(detect_project_root(cwd)) / "omp-sessions")])
        args.extend(["--resume", resume_id] if resume_id else ["--session-id", str(uuid.uuid4())])
        if cwd:
            args.extend(["--cwd", cwd])
        if model:
            args.extend(["--model", model])
        args.extend(effort_args("omp", self.effort))
        return args

    def run(self, prompt, session, model=None, work_dir=None):
        guard = self._command_guard(work_dir)
        if guard is not None:
            return guard
        if not model or not model.strip():
            return make_error("model_unset", "omp requires an explicitly selected model",
                              next_action="Select an omp model with the provider command before delegating.")
        if self.effort and self.effort not in OMP_THINKING_LEVELS:
            return make_error("invalid_provider_selection", f"omp does not accept thinking level {self.effort!r}",
                              next_action="Use --thinking levels: " + ", ".join(OMP_THINKING_LEVELS))
        session = session if isinstance(session, dict) else {}
        resume_id = session.get("provider_session_id")
        cwd = self._resolve_work_dir(work_dir)
        args = self._build_args(resume_id=resume_id, model=model, cwd=cwd)
        # cmd.exe parses shim arguments as shell syntax, including the system contract.
        # Native omp.exe is supported; do not weaken the tool boundary to launch a shim.
        if os.name == "nt" and Path(args[0]).suffix.lower() in (".cmd", ".bat"):
            return make_error("unsafe_command_line", "omp requires a native executable on Windows",
                              next_action="Set provider_command to the absolute path of native omp.exe, not a cmd/bat shim.")
        captured = {"id": None}

        def on_session(value):
            captured["id"] = value
            session["provider_session_id"] = value
            if self.on_session_created and value != resume_id:
                try:
                    self.on_session_created(value)
                except Exception:
                    pass  # Executor owns persistence diagnostics and retry.

        try:
            outcome = self._popen_capture(args, prompt, cwd, self._effective_timeout(), "agent", on_session)
        except OSError as exc:
            kind = "command_not_found" if isinstance(exc, FileNotFoundError) else "unknown"
            return make_error(kind, str(exc), next_action="Install omp or correct provider_command; inspect the provider logs.")
        if not captured["id"]:
            recovered = self.extract_session_id(outcome["stdout"])
            if recovered:
                on_session(recovered)
        meta = {**self.last_call_meta, **_argv_meta(args), "provider": "omp", "cwd": cwd,
                "returncode": outcome["returncode"], "duration_seconds": outcome["duration_seconds"],
                "idle_seconds": outcome["idle_seconds"], "provider_session_id": captured["id"] or resume_id,
                "resumed": bool(resume_id), "thread_changed": bool(resume_id and captured["id"] and resume_id != captured["id"]),
                "sandbox": self.sandbox, "provider_version": read_version(self.command),
                "stderr": outcome["stderr"]}
        self.last_call_meta.update({key: meta[key] for key in ("provider_version", "resumed", "thread_changed")})
        last, terminal, content = self._response(outcome["stdout"])
        failed = last.get("stopReason") in ("error", "aborted")
        error_text = str(last.get("errorMessage") or "")
        tail = outcome["stderr"] + "\n" + error_text
        kind = None
        if outcome["timed_out"]:
            kind = "rate_limited" if _matches(tail, _RATE_LIMIT_SIGNS) else "timeout"
        elif outcome["returncode"] != 0 or failed:
            if last.get("errorStatus") == 429 or _matches(tail, _RATE_LIMIT_SIGNS):
                kind = "rate_limited"
            elif last.get("errorStatus") in (401, 403):
                kind = "permission_denied"
            elif _matches(tail, _STREAM_FAIL_SIGNS):
                kind = "streaming_failed"
            else:
                kind = "unknown"
        elif meta.get("stdin_write_failed") or not outcome.get("output_complete", True) or not terminal:
            kind = "streaming_failed"
        elif last.get("stopReason") == "length":
            kind = "task_truncated"
        elif not content:
            kind = "empty_output"
        elif not captured["id"]:
            kind = "session_capture_failed"
        if kind:
            action = ("Wait for quota to reset; do not immediately resubmit or silently switch providers."
                      if kind == "rate_limited" else "Inspect the omp JSON/stderr logs and correct the failure before retrying.")
            return make_error(kind, error_text or f"omp call failed: {kind}", next_action=action, meta=meta)
        return make_ok(content, meta=meta)

    def probe(self, session_id=None, model=None, work_dir=None, timeout_seconds=45):
        probe = OmpAdapter(self.command, max(1, int(timeout_seconds or 45)))
        probe.poll_interval = self.poll_interval
        probe.effort = self.effort
        result = probe.run("PING. Reply PONG.", {}, model=model, work_dir=work_dir)
        meta = result.get("meta") or {}
        kind = meta.get("error_type")
        reason = "probe_ok" if result["ok"] else "probe_" + str(kind)
        if kind == "streaming_failed":
            reason = "probe_stream_failed"
        return {"alive": result["ok"], "reason": reason, "stream_failed": kind == "streaming_failed",
                "rate_limited": kind == "rate_limited", "timed_out": kind == "timeout",
                "returncode": meta.get("returncode"), "duration_seconds": meta.get("duration_seconds")}


def load_config(path):
    from exoma.core.workspace.workspace_paths import read_json_file
    return read_json_file(path)


def merge_policy(current, incoming, warn):
    merged = dict(current or {})
    added = 0
    for key, value in (incoming or {}).items():
        if key not in merged:
            merged[key] = value
            added += 1
    return merged, added, 0


def install_project_config(project_root):
    return {"path": None, "status": "not_enforceable", "keys_added": 0,
            "permissions_enforced": 0, "permissions_declared": 0,
            "warnings": ["omp uses only read,grep,glob on every call; secret-file and URL reads are unbounded. "
                         "This is not an OS sandbox. Use opencode when secret-file reads must be denied."]}
