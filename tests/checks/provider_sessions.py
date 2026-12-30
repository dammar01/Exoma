"""A provider thread is resumed only by the provider that issued it.

One session record used to hold one thread id whoever issued it. After `/.provider`
switched codex to opencode mid-session, the next call handed opencode codex's id to
resume and failed in two seconds with "Session not found" — reproduced in a real
`usage.jsonl` before this check existed. The executor now binds the record to the
selected provider before every call, and keeps each provider's thread for when it is
selected again.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from functools import cache
from pathlib import Path
from unittest.mock import patch

from exoma.core.prompt.router import Router
from exoma.core.provider.executor import Executor
from exoma.core.runtime.state import ensure_workflow_workspace
from exoma.core.workspace.session_manager import SessionManager, bind_provider
from exoma.core.workspace.workspace_paths import data_dir
from exoma.utils import git
from tests.checks.continuation import _EVIDENCE
from tests.checks.support import assert_true


class _ThreadAdapter:
    """Resumes what it is handed; issues its own id when handed none."""

    def __init__(self, name: str, issued: str) -> None:
        self.adapter = name
        self.issued = issued
        self.resumed: list[str | None] = []
        self.on_session_created = None

    def run(self, prompt, session, model=None, work_dir=None) -> dict:
        resume = session.get("provider_session_id")
        self.resumed.append(resume)
        thread = resume or self.issued
        if not resume and self.on_session_created:
            self.on_session_created(thread)
        return {"ok": True, "content": _EVIDENCE, "meta": {"provider_session_id": thread}}


def _router(provider: str) -> Router:
    return Router({"provider": provider, "provider_command": provider, "default_model": None, "routes": {}})


def _test_provider_threads_are_kept_per_provider() -> None:
    # Legacy adoption: a bare id is kept only when its shape fits the selected provider.
    legacy_codex = {"session_id": "s", "provider_session_id": "01a0a4e5-f884-71e3-968e-d68ac3a944ea"}
    assert_true(bind_provider(legacy_codex, "opencode"), "binding a legacy record must report a change")
    assert_true(
        legacy_codex["provider_session_id"] is None and legacy_codex["provider_sessions"] == {},
        f"a codex-shaped legacy id must never be offered to opencode: {legacy_codex}",
    )
    legacy_opencode = {"session_id": "s", "provider_session_id": "ses_legacy"}
    bind_provider(legacy_opencode, "opencode")
    assert_true(
        legacy_opencode["provider_sessions"] == {"opencode": "ses_legacy"}
        and legacy_opencode["provider_session_id"] == "ses_legacy",
        f"an opencode-shaped legacy id is adopted by opencode: {legacy_opencode}",
    )
    legacy_for_codex = {"session_id": "s", "provider_session_id": "ses_legacy"}
    bind_provider(legacy_for_codex, "codex")
    assert_true(legacy_for_codex["provider_session_id"] is None, f"and never by codex: {legacy_for_codex}")
    unbound = {"session_id": "s", "provider_session_id": "x"}
    assert_true(not bind_provider(unbound, None) and unbound == {"session_id": "s", "provider_session_id": "x"}, "no provider, no rewrite")

    # An id written onto a NEW record before its first call (recovery does exactly this) is
    # adopted too: the empty map on a fresh record must not read as "already bound".
    early_root = Path(tempfile.mkdtemp(prefix="provider-threads-early-"))
    try:
        early_store = SessionManager(early_root)
        early = early_store.load_or_create("recover")
        early_store.update_provider_session_id(early, "ses_recover")
        early_store.bind_provider(early, "opencode")
        assert_true(early["provider_session_id"] == "ses_recover" and early["provider_sessions"] == {"opencode": "ses_recover"}, f"a pre-binding id survives the first bind: {early}")
        early_store.bind_provider(early, "codex")
        assert_true(early["provider_session_id"] is None, f"and a bound record never hands it to another provider: {early}")
        early_store.bind_provider(early, "opencode")
        assert_true(early["provider_session_id"] == "ses_recover", f"switching back finds it again: {early}")
    finally:
        shutil.rmtree(early_root, ignore_errors=True)

    root = Path(tempfile.mkdtemp(prefix="provider-threads-"))
    try:
        ensure_workflow_workspace(root, os.getenv("AGENT_PATH"))
        store = SessionManager(data_dir(root) / "provider-sessions")
        session = store.load_or_create("switch-session")

        def call(provider: str, adapter: _ThreadAdapter, task: str) -> dict:
            return Executor(router=_router(provider), adapter=adapter, session_manager=store).execute(
                "analyze", task, session, str(root), allow_reuse=False, session_manager=store
            )

        codex = _ThreadAdapter("codex", "codex-thread-1")
        first = call("codex", codex, "map the thing on codex")
        assert_true(first.get("ok") and codex.resumed == [None], f"a new session bootstraps on codex: {codex.resumed} {first.get('meta')}")

        opencode = _ThreadAdapter("opencode", "ses_opencode_1")
        second = call("opencode", opencode, "map the thing on opencode")
        assert_true(
            second.get("ok") and opencode.resumed == [None],
            f"after a switch opencode must not be handed codex's thread: {opencode.resumed} {second.get('meta')}",
        )

        back = _ThreadAdapter("codex", "codex-thread-2")
        third = call("codex", back, "map the thing on codex again")
        assert_true(
            third.get("ok") and back.resumed == ["codex-thread-1"],
            f"switching back resumes codex's own thread, not a new one: {back.resumed}",
        )
        again = _ThreadAdapter("codex", "codex-thread-3")
        call("codex", again, "and once more on codex")
        assert_true(again.resumed == ["codex-thread-1"], f"same provider keeps resuming: {again.resumed}")

        stored = json.loads((data_dir(root) / "provider-sessions" / "switch-session.json").read_text(encoding="utf-8"))
        assert_true(
            stored.get("provider_sessions") == {"codex": "codex-thread-1", "opencode": "ses_opencode_1"}
            and stored.get("provider") == "codex"
            and stored.get("provider_session_id") == "codex-thread-1",
            f"both threads are persisted, the flat key follows the active provider: {stored}",
        )

        # An answer that calls a readable file unreachable opens a fresh thread next call.
        # Ground the run really could not reach, and a large token count, do not.
        degraded_session = store.load_or_create("degraded-reset")

        class _DegradedAdapter(_ThreadAdapter):
            def __init__(self, thread_id: str, reply: str, input_tokens: int = 100) -> None:
                super().__init__("codex", thread_id)
                self._reply = reply
                self._input_tokens = input_tokens

            def run(self, prompt: str, session: dict, model: str | None = None, work_dir: str | None = None) -> dict:
                res = super().run(prompt, session, model, work_dir)
                res["content"] = self._reply
                self.last_call_meta = {"provider_usage": {"input_tokens": self._input_tokens, "output_tokens": 50}}
                return res

        unreachable_reply = (
            "[EVIDENCE]\nconfidence: low\ngrounded:\n- a [a.py:1]\n"
            "scope_not_covered:\n- [in_scope_unreachable] uninspected\nuncertainties:\n- incomplete\n"
            "[DIGEST]\nsummary: low.\nkey_findings:\n- x\nevidence_basis: mixed\nrisk_level: high\n"
            "recommended_next_action: retry\nconfidence: low\n"
        )
        ok_reply = (
            "[EVIDENCE]\nconfidence: high\ngrounded:\n- a [a.py:1]\n"
            "scope_not_covered: none\nuncertainties: none\n"
            "[DIGEST]\nsummary: ok.\nkey_findings:\n- x\nevidence_basis: grounded\nrisk_level: low\n"
            "recommended_next_action: none\nconfidence: high\n"
        )
        (root / "readable.py").write_text("x = 1\n", encoding="utf-8")
        low_reply = unreachable_reply.replace("uninspected", "`readable.py` could not be opened")
        d0 = _DegradedAdapter("codex-bad-1", unreachable_reply, input_tokens=5_000_000)
        Executor(router=_router("codex"), adapter=d0, session_manager=store).execute(
            "analyze", "q0", degraded_session, str(root), allow_reuse=False, session_manager=store
        )
        d1 = _DegradedAdapter("codex-bad-1", low_reply, input_tokens=500)
        Executor(router=_router("codex"), adapter=d1, session_manager=store).execute(
            "analyze", "q1", degraded_session, str(root), allow_reuse=False, session_manager=store
        )
        assert_true(
            d1.resumed[0] == "codex-bad-1",
            f"unreachable ground and a large token count must both keep the thread: {d1.resumed}",
        )
        d2 = _DegradedAdapter("codex-fresh-2", ok_reply, input_tokens=250_000)
        res2 = Executor(router=_router("codex"), adapter=d2, session_manager=store).execute(
            "analyze", "q2", degraded_session, str(root), allow_reuse=False, session_manager=store
        )
        assert_true(
            d2.resumed == [None] and (res2.get("meta") or {}).get("thread_reset_reason", "").startswith("prior_degraded:"),
            f"degraded prior result must reset codex thread: resumed={d2.resumed} meta={res2.get('meta')}",
        )
        d3 = _DegradedAdapter("codex-fresh-3", ok_reply, input_tokens=100)
        res3 = Executor(router=_router("codex"), adapter=d3, session_manager=store).execute(
            "analyze", "q3", degraded_session, str(root), allow_reuse=False, session_manager=store
        )
        assert_true(
            d3.resumed == ["codex-fresh-2"] and "thread_reset_reason" not in (res3.get("meta") or {}),
            f"a large token count never resets a thread: resumed={d3.resumed} meta={res3.get('meta')}",
        )
        # A reply cut off before its digest has no confidence at all, and is the worst case.
        d4 = _DegradedAdapter("codex-fresh-2", ok_reply.split("[DIGEST]")[0])
        res4 = Executor(router=_router("codex"), adapter=d4, session_manager=store).execute(
            "analyze", "q4", degraded_session, str(root), allow_reuse=False, session_manager=store
        )
        assert_true(
            res4.get("ok") and "digest" not in res4
            and (res4.get("meta") or {}).get("content_incomplete") == ["digest_missing"],
            f"the fixture must reach grading without a digest: {res4}",
        )
        d5 = _DegradedAdapter("codex-fresh-5", ok_reply)
        res5 = Executor(router=_router("codex"), adapter=d5, session_manager=store).execute(
            "analyze", "q5", degraded_session, str(root), allow_reuse=False, session_manager=store
        )
        assert_true(
            d5.resumed == [None]
            and (res5.get("meta") or {}).get("thread_reset_reason") == "prior_degraded:content_incomplete",
            f"an answer without a digest must not be resumed: resumed={d5.resumed} meta={res5.get('meta')}",
        )

        # The same partial reply, left partial by the call that would have completed it.
        class _CutShort(_DegradedAdapter):
            def __init__(self, thread_id: str, reply: str, error_type: str) -> None:
                super().__init__(thread_id, reply)
                self.error_type = error_type

            def run(self, *args, **kwargs) -> dict:
                res = super().run(*args, **kwargs)
                if len(self.resumed) == 1:
                    return res
                return {"ok": False, "content": "failed", "meta": {"error_type": self.error_type, "next_action": "x"}}

        for error_type, kept in (("rate_limited", True), ("timeout", True), ("empty_output", False)):
            cut_session = store.load_or_create(f"cut-{error_type}")
            cut = _CutShort("codex-cut", ok_reply.split("[DIGEST]")[0], error_type)
            res = Executor(router=_router("codex"), adapter=cut, session_manager=store).execute(
                "analyze", "cut", cut_session, str(root), allow_reuse=False, session_manager=store
            )
            meta = res.get("meta") or {}
            assert_true(
                res.get("ok") and meta.get("content_incomplete") and meta.get("continuation_error_type") == error_type,
                f"the fixture must keep a partial reply: {res}",
            )
            after = _DegradedAdapter("codex-cut", ok_reply)
            Executor(router=_router("codex"), adapter=after, session_manager=store).execute(
                "analyze", "after", cut_session, str(root), allow_reuse=False, session_manager=store
            )
            assert_true(
                (after.resumed[0] == "codex-cut") is kept,
                f"a continuation that ended in {error_type}: kept={kept}, resumed={after.resumed}",
            )
        # The recovery matrix never changes Git refs. Reuse the real probes, not session state.
        with (
            patch.object(git, "current_branch", cache(git.current_branch)),
            patch.object(git, "head_commit", cache(git.head_commit)),
        ):
            _check_a_thread_that_keeps_failing_is_replaced(root, store)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _check_a_thread_that_keeps_failing_is_replaced(root: Path, store: SessionManager) -> None:
    """Two failures in a row that the thread may have caused end it; anything else keeps it."""

    class _Failing(_ThreadAdapter):
        def __init__(self, error_type: str | None, reason: str | None = None, reached: bool = True,
                     provider_error: str | None = None) -> None:
            super().__init__("codex", "thread-new")
            self.provider_error = provider_error
            self.outcome, self.reason, self.reached = error_type, reason, reached

        def run(self, prompt, session, model=None, work_dir=None) -> dict:
            result = super().run(prompt, session, model, work_dir)
            self.last_call_meta = {"returncode": 1 if self.outcome else 0} if self.reached else None
            if self.outcome:
                meta = {"error_type": self.outcome, "next_action": "x"}
                if self.reason:
                    meta["reason"] = self.reason
                if self.provider_error:
                    meta["provider_error"] = self.provider_error
                return {"ok": False, "content": "failed", "meta": meta}
            return result

    def resumed_after(name: str, *outcomes) -> tuple[str | None, dict]:
        """What the call after `outcomes` resumes, starting from an open thread."""
        session = store.load_or_create(name)
        store.bind_provider(session, "codex")
        store.update_provider_session_id(session, "thread-old")
        for index, outcome in enumerate([*outcomes, None]):
            adapter = _Failing(*outcome) if isinstance(outcome, tuple) else _Failing(outcome)
            session = store.load_or_create(name)  # each call is its own process
            result = Executor(router=_router("codex"), adapter=adapter, session_manager=store).execute(
                "analyze", f"question {index}", session, str(root), allow_reuse=False, session_manager=store)
        return adapter.resumed[0], result.get("meta") or {}

    thread, meta = resumed_after("fail-twice", "unknown", "empty_output")
    assert_true(thread is None and meta.get("thread_reset_reason") == "prior_degraded:repeated_failure:empty_output",
                f"the second failure in a row retires the thread: {thread} {meta}")
    thread, _ = resumed_after("fail-sandbox", *[("sandbox_unavailable", "resume_sandbox_failed")] * 2)
    assert_true(thread is None, "a sandbox that cannot reopen the thread counts")
    for message in ("Your input exceeds the context window of this model.", "Something went wrong."):
        thread, _ = resumed_after(f"fail-{message[:5]}", *[("unknown", None, True, message)] * 2)
        assert_true(thread is None, f"a failure the thread may have caused counts: {message}")
    refused_model = "The 'gpt-x' model is not supported when using Codex with a ChatGPT account."
    kept = {
        "model": [("unknown", None, True, refused_model)] * 3,
        "one": ["unknown"],
        "broken-row": ["unknown", None, "unknown"],
        "quota": ["rate_limited"] * 3,
        "timeout": ["timeout"] * 3,
        "sandbox": ["sandbox_unavailable"] * 3,
        "refused-before-start": [("unknown", None, False)] * 3,
    }
    for name, outcomes in kept.items():
        thread, _ = resumed_after(f"keep-{name}", *outcomes)
        assert_true(thread == "thread-old", f"{name} keeps the thread: {thread}")
