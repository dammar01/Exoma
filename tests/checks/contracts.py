"""The five workflow contracts, and the usage stream they feed.

Two things are worth proving here and they are not the same thing. The first is that the
dataclasses round-trip — cheap, and the reason `from_dict` can be trusted at a version
boundary. The second is that `usage_from_result` DERIVES the right things, which is where
a telemetry bug would actually live: a metric that is quietly wrong reads exactly like a
metric that is right, and nothing downstream can tell the difference.

So the derivation assertions are deliberately about the distinctions that would be
invisible if broken: `accepted=None` versus `accepted=False`, an absent duration versus a
zero one, and a reuse hit being recorded at all.
"""

from exoma.core.workspace.workspace_paths import data_dir
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from exoma.core.evidence.contracts import (
    CONTRACT_VERSION,
    EvidenceBundle,
    RouteDecision,
    TaskSpec,
    UsageRecord,
    VerificationReport,
    correlation_id_for,
    usage_from_result,
)
from exoma.core.provider.executor import Executor
from exoma.core.prompt.router import Router
from exoma.core.evidence.runtime_io import write_usage_record
from exoma.core.runtime.state import ensure_workflow_workspace
from tests.checks.support import assert_true, no_console


def _round_trips() -> None:
    spec = TaskSpec.build("EXPLORE", "  find the router  ", "sid-1", "/repo", model="m")
    assert_true(
        spec.command == "explore",
        "TaskSpec.build must normalise the command; routing and the usage stream key off it",
    )
    assert_true(
        TaskSpec.from_dict(spec.to_dict()) == spec,
        "TaskSpec must survive a dict round trip",
    )

    route = RouteDecision.from_dict(Router().route("explore"))
    assert_true(
        route.role == "exploration" and route.command == "explore",
        "RouteDecision must absorb a real Router.route() payload, not a hand-made one",
    )
    assert_true(
        RouteDecision.from_dict(route.to_dict()) == route,
        "RouteDecision must survive a dict round trip",
    )

    bundle = EvidenceBundle(artifact_path="a.md", anchors=3, reused=True)
    assert_true(
        EvidenceBundle.from_dict(bundle.to_dict()) == bundle,
        "EvidenceBundle must survive a dict round trip",
    )

    report = VerificationReport.from_dict(
        {"verdict": "pass", "declared_verdict": "DONE", "checks_run": 4}
    )
    assert_true(
        report.passed and report.checks_run == 4,
        "VerificationReport.passed must read the DERIVED verdict, not the declared one",
    )
    assert_true(
        not VerificationReport.from_dict({"verdict": "incomplete"}).passed,
        "an incomplete verification is not a pass — accepted-task accounting depends on it",
    )

    # Unknown keys are dropped, not raised on. An archived record written by a later
    # version must stay readable by the aggregator, or history breaks on every release.
    grown = UsageRecord().to_dict()
    grown["a_field_from_the_future"] = 1
    assert_true(
        UsageRecord.from_dict(grown).contract_version == CONTRACT_VERSION,
        "from_dict must ignore unknown keys instead of failing on a newer record",
    )


def _correlation_scoping() -> None:
    same = correlation_id_for("/repo", "sid-1", "Add the thing")
    assert_true(
        same == correlation_id_for("/repo", "sid-1", "  add   the thing  "),
        "correlation must survive whitespace and case, or rework counts as new work",
    )
    assert_true(
        same != correlation_id_for("/repo", "sid-2", "Add the thing"),
        "the same task in another session is a fresh attempt, not rework of the old one",
    )
    assert_true(
        same != correlation_id_for("/other", "sid-1", "Add the thing"),
        "correlation must not cross project roots",
    )


def _correlation_chain() -> None:
    """A plan and the verify that follows it must land in the usage stream as ONE task.

    This is the aggregation the P1 metrics group by: before the chain hop, plan and
    verify derived ids from their own task texts, so the same piece of work produced
    three subjects and "right on the first try" was true of none of them.
    """
    assert_true(
        TaskSpec.build("verify", "t", "sid", "/repo", correlation_id="chain-1").correlation_id
        == "chain-1",
        "an explicit correlation id must win over derivation — the chain depends on it",
    )
    assert_true(
        TaskSpec.build("verify", "t", "sid", "/repo", correlation_id=None).correlation_id
        == correlation_id_for("/repo", "sid", "t"),
        "no explicit id must fall back to deriving exactly as before",
    )

    root = Path(tempfile.mkdtemp(prefix="aw-chain-"))
    try:
        ensure_workflow_workspace(root, str(Path("main.py").resolve()))
        executor = Executor()
        executor._last_call_meta = None
        executor._finalize_runtime_result(
            {"ok": True, "content": "plan body", "meta": {}},
            root, "plan", "build feature X", "sid-1", {"session_reset": False}, False,
        )
        executor._finalize_runtime_result(
            {"ok": True, "content": _VERIFICATION, "meta": {}},
            root, "verify", "check the feature X work", "sid-1",
            {"session_reset": False}, False,
        )
        rows = [
            json.loads(line)
            for line in (data_dir(root) / "usage.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line
        ]
        plan_row = next(row for row in rows if row["command"] == "plan")
        verify_row = next(row for row in rows if row["command"] == "verify")
        assert_true(
            plan_row["correlation_id"] == verify_row["correlation_id"],
            "a verify following a plan must adopt the plan's correlation id — "
            "different task texts were exactly what broke the aggregation",
        )
        assert_true(
            plan_row["correlation_id"]
            == correlation_id_for(root, "sid-1", "build feature X"),
            "the chain's identity must be the PLAN's derived id, so history and "
            "derivation still agree on what the task is",
        )

        # Another session has no chain: verify there still derives its own id.
        executor._finalize_runtime_result(
            {"ok": True, "content": _VERIFICATION, "meta": {}},
            root, "verify", "unrelated check", "sid-2",
            {"session_reset": False}, False,
        )
        rows = [
            json.loads(line)
            for line in (data_dir(root) / "usage.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line
        ]
        lone = next(row for row in rows if row["session_id"] == "sid-2")
        assert_true(
            lone["correlation_id"] == correlation_id_for(root, "sid-2", "unrelated check"),
            "a chainless verify must fall back to derivation, never inherit another "
            "session's chain",
        )

        # Passing verify clears the active chain so later unrelated work in sid-1 derives its own id.
        from exoma.core.runtime.state import active_chain_correlation

        assert_true(
            active_chain_correlation(root, "sid-1") is None,
            "passing verify must clear active_chain_correlation to prevent cross-task leakage",
        )
        executor._finalize_runtime_result(
            {"ok": True, "content": _VERIFICATION, "meta": {}},
            root, "verify", "second unrelated check", "sid-1",
            {"session_reset": False}, False,
        )
        rows = [
            json.loads(line)
            for line in (data_dir(root) / "usage.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line
        ]
        second_sid1 = [row for row in rows if row["session_id"] == "sid-1"][-1]
        assert_true(
            second_sid1["correlation_id"]
            == correlation_id_for(root, "sid-1", "second unrelated check"),
            "after chain clear, a new verify derives its own correlation id",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _usage_derivation() -> None:
    verify_pass = usage_from_result(
        {"ok": True, "content": "x" * 400, "meta": {"verdict": "pass"}},
        spec=TaskSpec.build("verify", "t", "sid", "/repo"),
        call_meta={"role": "verification", "model": "m", "response_chars": 400,
                   "duration_seconds": 12.5, "token_source": "estimated"},
        recorded_at="2026-01-01T00:00:00+00:00",
    )
    assert_true(
        verify_pass.accepted is True,
        "a verify whose derived verdict is pass is the definition of an accepted task",
    )

    verify_fail = usage_from_result(
        {"ok": True, "content": "x", "meta": {"verdict": "fail"}},
        spec=TaskSpec.build("verify", "t", "sid", "/repo"),
        call_meta=None,
        recorded_at="2026-01-01T00:00:00+00:00",
    )
    assert_true(
        verify_fail.accepted is False,
        "a judged-and-rejected task must be False, never None",
    )

    explore = usage_from_result(
        {"ok": True, "content": "x" * 1000, "digest": {"summary": "s" * 100}},
        spec=TaskSpec.build("explore", "t", "sid", "/repo"),
        call_meta={"response_chars": 1000},
        recorded_at="2026-01-01T00:00:00+00:00",
    )
    assert_true(
        explore.accepted is None,
        "a command that never goes through verify is unjudged, not rejected — "
        "collapsing the two is what makes cost-per-accepted-task dishonest",
    )
    assert_true(
        explore.premium_context_avoided_tokens == (1000 - 100) // 4,
        "premium context avoided is the output the digest stood in for, in tokens",
    )
    assert_true(
        explore.duration_seconds is None,
        "an unrecorded duration must stay None; a zero would average into the report as fact",
    )

    reused = usage_from_result(
        {"ok": True, "content": "x" * 40, "meta": {"reused_evidence": True}},
        spec=TaskSpec.build("explore", "t", "sid", "/repo"),
        call_meta=None,
        recorded_at="2026-01-01T00:00:00+00:00",
    )
    assert_true(
        reused.provider_call_avoided and reused.reused_evidence,
        "a reuse hit is a delegated call that cost nothing — omitting it overstates cost per task",
    )

    # Provider-reported counts travel through untouched. The assertion is deliberately on
    # the values being IDENTICAL to what was measured: any arithmetic applied on the way
    # here would be this layer inventing a number it is not entitled to invent.
    measured = usage_from_result(
        {"ok": True, "content": "x" * 40},
        spec=TaskSpec.build("explore", "t", "sid", "/repo"),
        call_meta={
            "token_source": "provider",
            "estimated_input_tokens": 10,
            "estimated_output_tokens": 10,
            "actual_input_tokens": 1200,
            "actual_output_tokens": 900,
            "actual_reasoning_tokens": 700,
            "actual_cached_input_tokens": 1000,
            "provider_call_index": 1,
        },
        recorded_at="2026-01-01T00:00:00+00:00",
    )
    assert_true(
        measured.actual_input_tokens == 1200 and measured.actual_output_tokens == 900,
        "provider-reported token counts must reach the record unmodified",
    )
    assert_true(
        measured.actual_reasoning_tokens == 700
        and measured.actual_reasoning_tokens < measured.actual_output_tokens,
        "reasoning is a breakdown OF the output count, not a figure to add to it — a "
        "reasoning total exceeding the output it lives inside would mean the two were summed",
    )
    assert_true(
        measured.actual_cached_input_tokens == 1000
        and measured.actual_cached_input_tokens < measured.actual_input_tokens,
        "cached input is likewise a breakdown of the input count, never an addend",
    )
    assert_true(
        measured.estimated_output_tokens == 10,
        "the estimate stays on the row beside the measurement; dropping it would remove "
        "the only baseline that shows how far chars//4 was off",
    )
    assert_true(
        measured.provider_call_index == 1,
        "the invocation index distinguishes a continuation retry from the first attempt",
    )

    # The far more common row: a provider that reports nothing. Absent must stay absent
    # rather than becoming zero — an unmeasured count and a measured zero are different
    # facts, and only one of them belongs in an average.
    unmeasured = usage_from_result(
        {"ok": True, "content": "x" * 40},
        spec=TaskSpec.build("explore", "t", "sid", "/repo"),
        call_meta={"token_source": "estimated", "estimated_output_tokens": 10},
        recorded_at="2026-01-01T00:00:00+00:00",
    )
    assert_true(
        unmeasured.actual_output_tokens is None
        and unmeasured.actual_reasoning_tokens is None
        and unmeasured.provider_call_index is None,
        "a provider that reported no usage must leave the actual_* fields None, not zero",
    )


def _stream_append() -> None:
    root = Path(tempfile.mkdtemp(prefix="aw-contracts-"))
    try:
        write_usage_record(root, UsageRecord(command="explore").to_dict())
        write_usage_record(root, UsageRecord(command="verify").to_dict())
        path = data_dir(root) / "usage.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        assert_true(
            [row["command"] for row in rows] == ["explore", "verify"],
            "the usage stream is append-only; a rewritten history is not a measurement",
        )

        # Instrumentation must never fail the call it measures. A payload json cannot
        # serialise is the realistic version of that, so it is the one asserted.
        write_usage_record(root, {"command": "explore", "bad": object()})
        still = path.read_text(encoding="utf-8").splitlines()
        assert_true(
            len([line for line in still if line]) == 2,
            "an unserialisable record must be dropped silently, never partially written",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


_VERIFICATION = """[VERIFICATION]
verdict: DONE
blocking_findings: none
escalations: none
notes: none
checks_run:
- read core/router.py:48
not_verified: none
confidence: high
"""


def _verify_verdict_is_recorded() -> None:
    """The one ordering bug this wiring can have, asserted directly.

    `meta.verdict` is derived a layer above the executor, in job_lifecycle — so the usage
    record is assembled BEFORE it exists. Left unhandled, every verify lands with
    accepted=None and cost-per-accepted-task has no denominator at all: an empty metric
    that looks like a conservative one.

    Also asserts the result handed back is unchanged. `meta.verdict` belongs to
    job_lifecycle; measuring here must read the same validator without pre-empting the
    layer whose job it is to decide.
    """
    root = Path(tempfile.mkdtemp(prefix="aw-usage-"))
    try:
        ensure_workflow_workspace(root, str(Path("main.py").resolve()))
        executor = Executor()
        executor._last_call_meta = None
        result = {"ok": True, "content": _VERIFICATION, "meta": {}}
        returned = executor._finalize_runtime_result(
            result, root, "verify", "check it", "sid-1", {"session_reset": False}, False
        )
        row = json.loads(
            (data_dir(root) / "usage.jsonl").read_text(encoding="utf-8").splitlines()[0]
        )
        assert_true(
            row["verdict"] == "pass" and row["accepted"] is True,
            "a clean verification must record accepted=True; the verdict is derived later, "
            "so reading meta alone would leave every verify unjudged",
        )
        assert_true(
            "verdict" not in (returned.get("meta") or {}),
            "measuring must not mutate the result — job_lifecycle owns the verdict field",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


_GAPPY_VERIFICATION = """[VERIFICATION]
verdict: DONE
blocking_findings: none
escalations: none
notes: none
checks_run:
- read core/router.py:48
not_verified:
- the delegated path, no provider credentials here
confidence: high
"""


def _incomplete_names_its_reason() -> None:
    from exoma.core.audit import telemetry
    from exoma.core.evidence.contract import validate_verification_contract, verify_exit_status

    def reasons(content):
        assessment = validate_verification_contract(content)
        return assessment["verdict"], assessment["incomplete_reasons"], verify_exit_status(assessment["verdict"], assessment)

    gap = "- the delegated path, no provider credentials here"
    cases = (
        (_VERIFICATION, ("pass", [], 0)),
        (_GAPPY_VERIFICATION, ("incomplete", ["declared_gap"], 0)),
        (_GAPPY_VERIFICATION.replace(gap, "- tests: `x` was not run"), ("incomplete", ["runtime_gap"], 2)),
        (_GAPPY_VERIFICATION.replace(gap, "- e2e:login: never reached"), ("incomplete", ["runtime_gap"], 0)),
        (_GAPPY_VERIFICATION.replace(gap, "- e2e preflight: base_url — refused"), ("incomplete", ["runtime_gap"], 0)),
        (_GAPPY_VERIFICATION.replace(gap, f"{gap}\n- tests: `x` was not run"),
         ("incomplete", ["runtime_gap", "declared_gap"], 2)),
        (_VERIFICATION.replace("verdict: DONE", "verdict: INCOMPLETE"), ("incomplete", ["no_done_verdict"], 2)),
        (_VERIFICATION.replace("confidence: high", "confidence: sure"), ("incomplete", ["contract"], 2)),
    )
    for content, expected in cases:
        assert_true(reasons(content) == expected, f"expected {expected}, got {reasons(content)}")

    rows = [
        UsageRecord(command="verify", verdict="pass"),
        UsageRecord(command="verify", verdict="incomplete", incomplete_reasons=["runtime_gap", "declared_gap"]),
        UsageRecord(command="verify", verdict="incomplete"),
        UsageRecord(command="verify", verdict=None),
    ]
    assert_true(
        telemetry.verify_outcomes(rows) == {
            "pass": 1, "fail": 0, "incomplete": 2,
            "incomplete_by_reason": {"declared_gap": 1, "runtime_gap": 1, "unrecorded": 1},
        },
        f"the report counts verdicts and reasons: {telemetry.verify_outcomes(rows)}",
    )


def _finalize_is_idempotent() -> None:
    _incomplete_names_its_reason()
    """Finalising the same verify payload twice must not double its warnings.

    It happens twice by design: the worker finalises what it produced, and `await`
    finalises the stored output again on the way back — it cannot assume the record it
    read was ever finalised. The old `extend` turned one real gap into two rows, which
    reads as two problems and makes a clean-ish verify look worse than it is.

    Warnings from other producers must survive the merge. `contract_warnings` also
    carries executor entries (evidence contract misses, task truncation), so a replace
    would fix the duplication by dropping them.
    """
    from exoma.core.evidence.result_shaping import _finalize_verify_result

    foreign = {"kind": "task_truncated", "detail": "120 chars cut from the instruction"}
    result = {
        "ok": True,
        "content": _GAPPY_VERIFICATION,
        "meta": {"contract_warnings": [dict(foreign)]},
    }
    once = _finalize_verify_result("verify", result)
    first = list(once["meta"]["contract_warnings"])
    assert_true(
        any(item["kind"] == "verification_gap" for item in first),
        "the declared gap must be reported at least once",
    )

    twice = _finalize_verify_result("verify", once)
    assert_true(
        twice["meta"]["contract_warnings"] == first,
        "a second finalisation must add nothing; got "
        f"{len(twice['meta']['contract_warnings'])} vs {len(first)}",
    )
    # Three passes, not two. Two is the count the bug produced, so a fix asserted only at
    # two passes proves the count changed rather than that it stopped growing — and the
    # `await`-of-a-`result`-of-a-retry path can finalise more than twice.
    thrice = _finalize_verify_result("verify", twice)
    assert_true(
        thrice["meta"]["contract_warnings"] == first,
        "warnings must stop growing, not merely grow more slowly",
    )

    # No pre-existing key at all: the first producer to touch a fresh payload.
    fresh = _finalize_verify_result(
        "verify", {"ok": True, "content": _GAPPY_VERIFICATION, "meta": {}}
    )
    fresh_warnings = list(fresh["meta"]["contract_warnings"])
    assert_true(
        fresh_warnings
        and _finalize_verify_result("verify", fresh)["meta"]["contract_warnings"]
        == fresh_warnings,
        "a payload with no contract_warnings key must gain them once and only once",
    )
    assert_true(
        foreign in twice["meta"]["contract_warnings"],
        "merging must keep warnings this function did not produce — a wholesale replace "
        "would silently drop the executor's own entries",
    )

    kinds = [item["kind"] for item in twice["meta"]["contract_warnings"]]
    assert_true(
        len(kinds) == len(set(kinds)) or kinds.count("verification_gap") == 1,
        f"no warning may appear twice after two passes; got {kinds}",
    )


def _confidence_caps_keep_their_reasons() -> None:
    """A cap explains itself even when it has no number left to change.

    `confidence_capped_by` is what main_agent reads to know what was WRONG with a run, not
    only to explain why a number moved. A run that graded itself `low` and then hit a stale
    dependency graph used to record neither: the value needed no change, so the reason was
    dropped along with it, and the one signal saying why the run was weak never arrived.
    """
    from exoma.core.evidence.contract import cap_confidence

    already_low = cap_confidence({"confidence": "low"}, [("medium", "dependency graph is stale")])
    assert_true(
        already_low["confidence"] == "low"
        and already_low["confidence_capped_by"] == ["dependency graph is stale"]
        and already_low["confidence_reported"] == "low",
        f"a digest already under the ceiling still records why it was capped: {already_low}",
    )
    # Two callers, one reason. The membership test was taken against a list snapshotted
    # before either was appended, so both cleared it and the record said it twice.
    doubled = cap_confidence(
        {"confidence": "high"},
        [("medium", "scope is wide"), ("low", "scope is wide")],
    )
    assert_true(
        doubled["confidence"] == "low" and doubled["confidence_capped_by"] == ["scope is wide"],
        f"one reason is recorded once, however many caps carry it: {doubled}",
    )
    # Across calls: some signals are only known after archival, and arrive on a second
    # pass. The first pass's number is what the second agent said; the second pass must not
    # report the first cap as that.
    twice = cap_confidence({"confidence": "high"}, [("medium", "grounded claims carry no file:line")])
    twice = cap_confidence(twice, [("low", "no cited anchor could be verified in this project")])
    assert_true(
        twice["confidence"] == "low"
        and twice["confidence_reported"] == "high"
        and len(twice["confidence_capped_by"]) == 2,
        f"a later cap appends its reason and leaves the original number alone: {twice}",
    )
    assert_true(
        cap_confidence({"confidence": "high"}, []) == {"confidence": "high"}
        and cap_confidence(None, [("low", "x")]) is None,
        "nothing to cap with, or nothing to cap, changes nothing",
    )


def _whole_evidence(grounded: str, confidence: str = "high", scope: str = "- none") -> str:
    """An artifact that closes on a complete [DIGEST], the shape reuse may serve."""
    return (
        "[EVIDENCE]\n"
        f"grounded:\n- {grounded}\n\n"
        f"scope_not_covered:\n{scope}\n\n"
        "[DIGEST]\n"
        "summary: recalled\n"
        "key_findings:\n- one finding\n"
        "risk_level: low\n"
        "recommended_next_action: none\n"
        f"confidence: {confidence}\n"
    )


def _weak_evidence_is_not_reused() -> None:
    """Anchor freshness is not enough: an artifact that was never whole falls through.

    Each case records a row whose anchors are all intact, so only the quality gate can
    refuse it. The last case mirrors the Stage 2 `bad-cache-warmup` probe: the artifact
    is replaced by a stub after a sound digest was stored beside it.
    """
    from exoma.core.evidence import evidence_store
    from exoma.core.evidence.runtime_io import write_response_snapshot
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="reuse-quality-"))
    try:
        (root / "src.py").write_text("\n".join(f"line_{i} = {i}" for i in range(1, 30)) + "\n", encoding="utf-8")
        session_id = "quality-session"
        context = {"model": "provider/model-a", "agent": "analyze"}
        sound = {"summary": "recalled", "confidence": "high"}
        cases = [
            ("no digest", "claim [src.py:3]", sound, "low_quality"),
            ("truncated digest", "claim [src.py:3]\n\n[DIGEST]\nsummary: cut\nkey_findings:\n- x", sound, "low_quality"),
            ("unreachable scope", _whole_evidence("claim [src.py:3]", scope="- [in_scope_unreachable] src/other.py was not read"), sound, "low_quality"),
            ("low confidence", _whole_evidence("claim [src.py:3]", confidence="low"), {"summary": "recalled", "confidence": "low"}, "low_quality"),
            ("medium confidence", _whole_evidence("claim [src.py:3]", confidence="medium"), {"summary": "recalled", "confidence": "medium"}, "hit"),
            ("non-capping scope", _whole_evidence("claim [src.py:3]", scope="- [live_state] no runtime rows inspected"), sound, "hit"),
        ]
        for index, (label, content, digest, expected) in enumerate(cases):
            run_id = f"run-quality-{index}"
            task = f"quality query {index}"
            write_response_snapshot(root, content, run_id, session_id)
            evidence_store.record(
                root, "analyze", task, session_id, digest,
                workflow_paths(root, session_id)["logs_dir"] / run_id / "output.raw.md",
                content, context=context,
            )
            executor = Executor()
            result = executor._maybe_reuse(root, "analyze", task, session_id, context)
            assert_true(
                executor._reuse_outcome == expected and (result is None) == (expected != "hit"),
                f"{label}: expected `{expected}`, got `{executor._reuse_outcome}` (served={result is not None})",
            )

        # The probe: a sound row whose artifact is swapped for a stub, hash updated to match.
        content = _whole_evidence("claim [src.py:3]")
        write_response_snapshot(root, content, "run-swapped", session_id)
        evidence_store.record(
            root, "analyze", "swapped query", session_id, sound,
            workflow_paths(root, session_id)["logs_dir"] / "run-swapped" / "output.raw.md",
            content, context=context,
        )
        stub = "[EVIDENCE]\ngrounded:\n- Stub note only [src.py:3]\n"
        artifact = workflow_paths(root, session_id)["logs_dir"] / "run-swapped" / "output.raw.md"
        artifact.write_text(stub, encoding="utf-8")
        rows = evidence_store._load(root)
        rows[-1]["artifact_hash"] = evidence_store._content_hash(stub)
        evidence_store._save(root, rows)
        executor = Executor()
        assert_true(
            executor._maybe_reuse(root, "analyze", "swapped query", session_id, context) is None
            and executor._reuse_outcome == "low_quality",
            f"a stub behind a sound stored digest is judged by the stub: {executor._reuse_outcome}",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _grounded_ends_where_the_claims_end() -> None:
    """`grounded` holds the claims made there: not a later list, not half of a wrapped one."""
    from exoma.core.evidence.contract import contract_warnings, readable_claims

    def unbacked(grounded: str) -> list[str]:
        body = _whole_evidence("PLACEHOLDER").replace("- PLACEHOLDER", grounded)
        return [w["detail"] for w in contract_warnings("plan", body) if w["kind"] == "grounded_without_evidence"]

    steps = "- edit the parser\n- add a test"
    assert_true(unbacked(f"- claim [a.py:1]\n\nRencana (belum diimplementasikan):\n{steps}") == [],
                "steps under a prose heading are not grounded claims")
    assert_true(unbacked(f"- claim [a.py:1]\n\nproposed_steps:\n{steps}") == [], "nor under the official one")
    assert_true(unbacked("- a claim long enough to wrap\n  onto a second line [a.py:1]") == [],
                "an anchor on the wrapped line backs its claim")
    assert_true(len(unbacked("- claim [a.py:1]\n- a claim with no evidence\n\nRencana:\n- edit")) == 1,
                "a claim without evidence is still reported")
    assert_true(len(unbacked("- claim [a.py:1]\n\n**Callers:**\n- caller [b.py:2]\n- a caller with no evidence")) == 1,
                "also under a heading that sorts claims")
    for bullet in ("*", "•", "2."):
        assert_true(len(unbacked(f"- a claim with no evidence\n{bullet} other [a.py:1]")) == 1,
                    f"a `{bullet}` line lends no evidence to the claim above it")
    assert_true(unbacked("- claim [a.py:1]\n\nRencana:\n1. `a.py`:\n   - edit it\n2. `b.py`:\n   - edit that") == [],
                "numbered steps with details are not claims either")
    assert_true(unbacked("- claim [a.py:1]\n  * a detail of it") == [], "an indented detail belongs to its claim")
    whole = "```\n[EVIDENCE]\ngrounded:\n- a claim with no evidence\n- claim [a.py:1]\nassumptions: none\n```\n"
    assert_true(len(readable_claims(whole)) == 2, f"a reply wrapped in a fence keeps its claims: {readable_claims(whole)}")
    quoted = readable_claims("grounded:\n- claim [a.py:1]\n```\nx = {\nkey: value\n```\n- next [a.py:2]\n")
    assert_true([c["text"] for c in quoted] == ["claim", "next"], f"quoted code is neither claim nor heading: {quoted}")
    cited = readable_claims("grounded:\n- claim [a.py:1]\n\nThe caller [b.py:2] does two things:\n- one\n")
    assert_true("b.py:2" in str(cited), f"a line that cites is evidence, not a heading: {cited}")
    assert_true(len(unbacked("- X never happens\n\nCallers (a.py:5):\n- caller [b.py:1]")) == 1,
                "a cited heading lends no evidence to the claim above it")
    for rule in ("---", "* * *", "***"):
        assert_true(unbacked(f"- claim [a.py:1]\n{rule}\n- other [a.py:2]") == [], f"`{rule}` is a rule, not a claim")
    grouped = readable_claims("grounded:\n\n**Callers:**\n- caller [b.py:2]\n\nSteps:\n- edit\n")
    assert_true(grouped == [{"text": "caller", "refs": ["b.py:2"]}], f"a leading heading hides nothing: {grouped}")
    assert_true(readable_claims("grounded:\n- claim [a.py:1]\nexternal: none\n- stray\n")
                == [{"text": "claim", "refs": ["a.py:1"]}], "an inline `key: value` ends the section")


def _reused_evidence_reports_its_anchor_ratio() -> None:
    """A recalled digest says how much of it could be verified, in the block read first."""
    from exoma.core.evidence import evidence_store
    from exoma.core.evidence.runtime_io import write_response_snapshot
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="anchor-ratio-"))
    try:
        (root / "src.py").write_text("\n".join(f"line_{i} = {i}" for i in range(1, 30)) + "\n", encoding="utf-8")
        session_id = "ratio-session"
        content = _whole_evidence("claim [src.py:3] and claim [src.py:9]")
        context = {"model": "provider/model-a", "agent": "analyze"}
        write_response_snapshot(root, content, "run-ratio", session_id)
        stored = {"summary": "recalled", "confidence": "high"}
        evidence_store.record(
            root, "analyze", "ratio query", session_id, stored,
            workflow_paths(root, session_id)["logs_dir"] / "run-ratio" / "output.raw.md",
            content, context=context,
        )
        executor = Executor()
        result = executor._maybe_reuse(root, "analyze", "ratio query", session_id, context)
        assert_true(
            result is not None
            and result["digest"]["anchors"] == {"certified": 2, "total": 2, "scanned_all": True},
            f"a reused digest carries the ratio its evidence_ref reports: {result and result.get('digest')}",
        )
        assert_true(
            executor._reuse_outcome == "hit",
            f"a served artifact records the outcome `hit`: {executor._reuse_outcome}",
        )
        executor._maybe_reuse(root, "analyze", "other query", session_id, context)
        assert_true(
            executor._reuse_outcome == "no_prior",
            f"a query never asked before records `no_prior`: {executor._reuse_outcome}",
        )
        assert_true(
            "anchors" not in stored,
            f"and the stored digest is not annotated with this run's numbers: {stored}",
        )
        source = root / "src.py"
        source.write_text("# inserted\n" + source.read_text(encoding="utf-8"), encoding="utf-8")
        assert_true(executor._maybe_reuse(root, "analyze", "ratio query", session_id, context) is None
                    and executor._reuse_outcome == "stale",
                    "executor falls through to delegation rather than serving moved citations")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _partial_anchor_evidence_is_priced_in() -> None:
    """Half-unopenable evidence lowers the number, not only the footnote.

    The cap used to fire only when NOTHING could be certified. Between that and a clean
    run sat a digest reading `confidence: high` over two verifiable anchors out of forty,
    and the reader was told to read the digest FIRST and open the artifact only on a gap
    — so the one run whose gap most needed announcing was the one that announced nothing.
    """
    from exoma.core.evidence.contract import anchor_cap, cap_confidence

    assert_true(
        anchor_cap(4, 4) is None and anchor_cap(0, 0) is None,
        f"nothing to say about evidence that all checks out, or about none of it: "
        f"{anchor_cap(4, 4)} {anchor_cap(0, 0)}",
    )
    assert_true(
        anchor_cap(0, 40) == ("medium", "no cited anchor could be verified in this project"),
        f"nothing verified keeps the ceiling it always had: {anchor_cap(0, 40)}",
    )
    # The two rungs that did not exist. 1-of-40 and 39-of-40 used to be graded the same as
    # 40-of-40, which is the whole finding.
    mostly_unverified = anchor_cap(1, 40)
    mostly_verified = anchor_cap(39, 40)
    assert_true(
        mostly_unverified is not None and mostly_unverified[0] == "low" and "1 of 40" in mostly_unverified[1],
        f"mostly unverified is worth no more than low, and says the count: {mostly_unverified}",
    )
    assert_true(
        mostly_verified is not None and mostly_verified[0] == "medium" and "1 of 40" in mostly_verified[1],
        f"mostly verified is worth a medium, naming what was missed: {mostly_verified}",
    )
    # The boundary is a decision, so it is asserted rather than left to arithmetic.
    assert_true(
        anchor_cap(2, 4)[0] == "medium" and anchor_cap(1, 4)[0] == "low",
        f"half verified is the medium rung, below it is low: {anchor_cap(2, 4)} {anchor_cap(1, 4)}",
    )
    # And a cap never RAISES anything. A digest that graded itself low stays low, with the
    # ratio's reason appended to whatever was already recorded.
    lowered = cap_confidence({"confidence": "low"}, [anchor_cap(39, 40)])
    assert_true(
        lowered["confidence"] == "low" and lowered["confidence_capped_by"] == [mostly_verified[1]],
        f"a ceiling above the reported number moves nothing and still records why: {lowered}",
    )


def _anchor_scan_reads_past_the_stored_prefix() -> None:
    """A bad citation past the 40th must still count against the run.

    The scan used to stop at 40, so a session's explore citing three nonexistent files
    after forty good ones reported `40/40 certified` and kept an uncapped confidence.
    """
    from exoma.core.evidence import evidence_store
    from exoma.core.evidence.contract import anchor_cap
    from exoma.core.provider.executor import _anchor_counts

    root = Path(tempfile.mkdtemp(prefix="anchor-scan-"))
    try:
        (root / "src.py").write_text(
            "\n".join(f"line_{i} = {i}" for i in range(1, 260)) + "\n", encoding="utf-8"
        )
        forty_then_bad = "\n".join(f"claim [src.py:{n}]" for n in range(1, 41))
        forty_then_bad += "\nclaim [core/provider/registry.py:30]"
        scan = evidence_store.scan_anchors(root, forty_then_bad)
        assert_true(
            scan["cited"] == 41 and scan["certified"] == 40 and scan["scanned_all"]
            and len(scan["anchors"]) == 40 and scan["complete"] is False
            and scan["uncertified"] == ["core/provider/registry.py:30"],
            f"the 41st citation is certified, counted and named, not skipped: {scan}",
        )
        cap = anchor_cap(scan["certified"], scan["cited"], scan["scanned_all"])
        assert_true(
            cap is not None and cap[0] == "medium" and "1 of 41" in cap[1],
            f"and it lowers the number the reader sees first: {cap}",
        )

        past_limit = "\n".join(
            f"claim [src.py:{n}]" for n in range(1, evidence_store.MAX_ANCHORS_SCANNED + 2)
        )
        wide = evidence_store.scan_anchors(root, past_limit)
        assert_true(
            wide["scanned_all"] is False and wide["cited"] == evidence_store.MAX_ANCHORS_SCANNED,
            f"a scan that stops early says so: {wide['cited']} {wide['scanned_all']}",
        )
        clean_prefix = anchor_cap(wide["certified"], wide["cited"], wide["scanned_all"])
        assert_true(
            clean_prefix is not None and clean_prefix[0] == "medium"
            and "were not checked" in clean_prefix[1],
            f"a clean prefix is not a clean run: {clean_prefix}",
        )
        assert_true(
            anchor_cap(5, 5, True) is None and anchor_cap(5, 5) is None,
            "a fully scanned, fully certified run keeps its own number",
        )

        legacy_cut = {"anchors": [{"certified": True}] * 40, "anchors_complete": False}
        legacy_short = {"anchors": [{"certified": True}] * 3, "anchors_complete": True}
        assert_true(
            _anchor_counts(legacy_cut) == (40, 40, False)
            and _anchor_counts(legacy_short) == (3, 3, True),
            f"rows from before the scan record read as what they can prove: "
            f"{_anchor_counts(legacy_cut)} {_anchor_counts(legacy_short)}",
        )

        claims = evidence_store.certify_claim_refs(
            root,
            [
                {"text": "real", "refs": ["src.py:3"]},
                {"text": "moved", "refs": ["src.py:3", "core/provider/registry.py:30"]},
                {"text": "label", "refs": ["req:login"]},
            ],
        )
        assert_true(
            [c["ref_status"] for c in claims]
            == [["certified"], ["certified", "unverified"], ["not_a_file"]],
            f"each claim says which of its refs this project can open: {claims}",
        )

        from exoma.core.evidence.fact_store import _FILELINE

        drive = "E:" + "\\" + "w" + "\\" + "r.py:16"
        shapes = {
            "[proof:src.py:3]": "src.py:3",
            "[proxy:core/a.py:5]": "core/a.py:5",
            drive: drive,
            "(" + drive + ")": drive,
            "E:/w/r.py:9": "E:/w/r.py:9",
            "src/app/(dashboard)/dokumentasi/page.tsx:1": "src/app/(dashboard)/dokumentasi/page.tsx:1",
            ".git/HEAD:1": ".git/HEAD:1",
        }
        found = {s: (m.group(0) if (m := _FILELINE.search(s)) else None) for s in shapes}
        assert_true(
            found == shapes,
            f"a label before a path does not lend its last letter as a drive: {found}",
        )
        labelled = evidence_store.certify_claim_refs(
            root, [{"text": "tagged", "refs": ["proof:src.py:3", "proxy:src.py:4"]}]
        )
        assert_true(
            labelled[0]["ref_status"] == ["certified", "certified"],
            f"a labelled ref to a real line is certified: {labelled}",
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _short_citations_resolve_only_when_unique() -> None:
    """`cli.py:54` for `src/pkg/cli.py` is certified; a basename two files share is not.

    Every citation used to be read from the project root only, so a proxy that wrote paths
    relative to the package capped a run whose every claim was right.
    """
    from exoma.core.evidence import evidence_store, fact_store

    root = Path(tempfile.mkdtemp(prefix="anchor-suffix-"))
    try:
        (root / "src" / "pkg" / "installer").mkdir(parents=True)
        (root / "node_modules" / "dep").mkdir(parents=True)
        body = "\n".join(f"line_{i} = {i}" for i in range(1, 80)) + "\n"
        (root / "src" / "pkg" / "cli.py").write_text(body, encoding="utf-8")
        (root / "check.py").write_text(body, encoding="utf-8")
        (root / "src" / "pkg" / "check.py").write_text(body, encoding="utf-8")
        (root / "src" / "pkg" / "installer" / "base.py").write_text(body, encoding="utf-8")
        (root / "node_modules" / "dep" / "only_here.py").write_text(body, encoding="utf-8")
        (root / ".github").mkdir()
        (root / ".github" / "ci.yml").write_text(body, encoding="utf-8")
        fact_store._INDEX_CACHE.clear()

        resolve = fact_store.resolve_project_file
        cases = {
            "cli.py": "src/pkg/cli.py",
            "pkg/cli.py": "src/pkg/cli.py",
            "./src/pkg/cli.py": "src/pkg/cli.py",
            "installer/base.py": "src/pkg/installer/base.py",
            "check.py": "check.py",
            "pkg/check.py": "src/pkg/check.py",
            ".github/ci.yml": ".github/ci.yml",
            "ci.yml": ".github/ci.yml",
            "g/cli.py": None,
            "only_here.py": None,
            "../cli.py": None,
            "missing.py": None,
        }
        got = {c: resolve(root, c) for c in cases}
        assert_true(got == cases, f"a citation resolves to exactly the file it names: {got}")

        (root / "src" / "pkg" / "installer" / "check.py").write_text(body, encoding="utf-8")
        fact_store._INDEX_CACHE.clear()
        assert_true(
            resolve(root, "installer/check.py") == "src/pkg/installer/check.py"
            and resolve(root, "pkg/check.py") == "src/pkg/check.py",
            "a longer suffix still singles out one file",
        )
        (root / "check.py").unlink()
        fact_store._INDEX_CACHE.clear()
        assert_true(
            resolve(root, "check.py") is None,
            "two files ending in `check.py` leave a bare `check.py` unresolved",
        )

        scan = evidence_store.scan_anchors(
            root, "claim [cli.py:3]\nclaim [check.py:4]\nclaim [src/pkg/cli.py:5]"
        )
        assert_true(
            scan["cited"] == 3 and scan["certified"] == 2
            and scan["uncertified"] == ["check.py:4"]
            and [a["file"] for a in scan["anchors"]]
            == ["src/pkg/cli.py", "check.py", "src/pkg/cli.py"],
            f"a unique short citation certifies and is stored as its resolved path: {scan}",
        )
        claims = evidence_store.certify_claim_refs(
            root, [{"text": "short", "refs": ["cli.py:3", "proof:installer/base.py:2"]}]
        )
        assert_true(
            claims[0]["ref_status"] == ["certified", "certified"],
            f"claim refs use the same resolution: {claims}",
        )
    finally:
        fact_store._INDEX_CACHE.clear()
        shutil.rmtree(root, ignore_errors=True)
    _resolver_edges()


def _resolver_edges() -> None:
    """Case on Windows, the index's TTL and size cap, and a link that leaves the root."""
    from exoma.core.evidence import fact_store

    base = Path(tempfile.mkdtemp(prefix="anchor-edges-"))
    root, outside = base / "project", base / "outside"
    saved_clock, saved_cap = fact_store._clock, fact_store._INDEX_MAX_FILES
    try:
        (root / "src" / "pkg").mkdir(parents=True)
        outside.mkdir()
        (root / "src" / "pkg" / "cli.py").write_text("x = 1\n", encoding="utf-8")
        resolve = fact_store.resolve_project_file
        fact_store._INDEX_CACHE.clear()

        assert_true(
            resolve(root, "CLI.py", casefold=True) == "src/pkg/cli.py"
            and resolve(root, "Pkg/CLI.py", casefold=True) == "src/pkg/cli.py",
            "on Windows a short citation ignores case and returns the on-disk spelling",
        )
        assert_true(
            resolve(root, "CLI.py", casefold=False) is None,
            "elsewhere the suffix match keeps case",
        )

        now = [1000.0]
        fact_store._clock = lambda: now[0]
        fact_store._INDEX_CACHE.clear()
        assert_true(resolve(root, "late.py") is None, "a file that does not exist yet")
        (root / "src" / "pkg" / "late.py").write_text("y = 2\n", encoding="utf-8")
        now[0] += fact_store._INDEX_TTL_SECONDS / 2
        assert_true(resolve(root, "late.py") is None, "inside the TTL the built index answers")
        now[0] += fact_store._INDEX_TTL_SECONDS
        assert_true(resolve(root, "late.py") == "src/pkg/late.py", "past the TTL the index is rebuilt")

        fact_store._INDEX_MAX_FILES = 1
        fact_store._INDEX_CACHE.clear()
        assert_true(
            resolve(root, "cli.py") is None and resolve(root, "src/pkg/cli.py") == "src/pkg/cli.py",
            "past the file cap only a direct path resolves",
        )
        fact_store._INDEX_MAX_FILES = saved_cap

        (outside / "secret.py").write_text("k = 3\n", encoding="utf-8")
        link = root / "linked"
        made = False
        try:
            os.symlink(outside, link, target_is_directory=True)
            made = True
        except (OSError, NotImplementedError):
            if os.name == "nt":
                done = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                    capture_output=True, text=True, **no_console(),
                )
                made = done.returncode == 0
        if made:
            fact_store._INDEX_CACHE.clear()
            assert_true(
                resolve(root, "secret.py") is None and resolve(root, "linked/secret.py") is None,
                "a file reached through a link that leaves the root never resolves",
            )
        else:
            print("  note: no symlink or junction could be made; the link case is not checked")
    finally:
        fact_store._clock, fact_store._INDEX_MAX_FILES = saved_clock, saved_cap
        fact_store._INDEX_CACHE.clear()
        shutil.rmtree(base, ignore_errors=True)


def _scope_gaps_cap_only_what_the_answer_needed() -> None:
    """Live state and external systems are disclosed, not priced in."""
    from exoma.core.provider.result_prep import _scope_incomplete, scope_gaps, scope_warnings

    tagged = (
        "scope_not_covered:\n"
        "- [live_state] live provider sessions\n"
        "- [external] MCP database\n"
        "- [out_of_scope] unrelated tests\n"
    )
    assert_true(
        not _scope_incomplete(tagged) and len(scope_warnings(tagged)) == 3,
        f"non-capping gaps leave the number alone and stay visible: {scope_warnings(tagged)}",
    )
    reachable = tagged + "- [in_scope_unreachable] promote caller wiring\n"
    assert_true(_scope_incomplete(reachable), "a hole in the requested ground still caps")
    untagged = "scope_not_covered:\n- live browser behaviour\n"
    assert_true(
        _scope_incomplete(untagged) and scope_gaps(untagged) == [("unknown", "live browser behaviour")],
        "an untagged bullet keeps the cap it always had",
    )
    assert_true(
        not _scope_incomplete("scope_not_covered:\n- none\n"),
        "an empty section is still empty",
    )
    assert_true(
        scope_gaps("scope_not_covered:\n- [bogus] x\n") == [("unknown", "[bogus] x")],
        "an unrecognised tag is not trusted as a non-capping one",
    )


def _knowledge_attribution_contracts() -> None:
    """Attribution records tolerate unknown keys, redact secrets, and summarize into UsageRecord."""
    from exoma.core.audit import telemetry
    from exoma.core.evidence.contracts import (
        KnowledgeAttributionEvent,
        KnowledgeAttributionItem,
        TaskSpec,
        usage_from_result,
    )
    from exoma.core.evidence.runtime_io import write_knowledge_attribution
    from exoma.core.workspace.workspace_paths import data_dir

    item = KnowledgeAttributionItem.from_dict(
        {
            "knowledge_id": "fact:abc123",
            "evidence_ids": ["ev_1", "ev_2"],
            "source_origin": "fact",
            "decision": "injected",
            "reuse_classification": "exact_context_reuse",
            "injected": True,
            "referenced": True,
            "used": True,
            "token_cost": 12,
            "lifecycle_status": "demotion_candidate",
            "conflict_reason": "contradicts_promoted:auth#c1",
            "source_cited": False,
            "future_extra_field": "ignored",
        }
    )
    assert_true(
        item.knowledge_id == "fact:abc123"
        and item.used is True
        and item.token_cost == 12
        and item.evidence_ids == ["ev_1", "ev_2"]
        and item.reuse_classification == "exact_context_reuse"
        and item.lifecycle_status == "demotion_candidate"
        and item.conflict_reason == "contradicts_promoted:auth#c1"
        and item.source_cited is False
        and KnowledgeAttributionItem.from_dict({"knowledge_id": "fact:x"}).source_cited is None,
        f"KnowledgeAttributionItem coerces known fields cleanly: {item}",
    )
    spec = TaskSpec(command="analyze", task="t", session_id="s", correlation_id="c")
    usage = usage_from_result(
        {
            "ok": True,
            "meta": {
                "attribution": {
                    "considered": 5,
                    "injected": 2,
                    "rejected": 3,
                    "referenced": 1,
                    "used": 1,
                    "tokens": 24,
                }
            },
        },
        spec=spec,
        call_meta={"role": "reasoning", "prompt_id": "p1"},
        recorded_at="now",
    )
    assert_true(
        (
            usage.attribution_considered,
            usage.attribution_injected,
            usage.attribution_rejected,
            usage.attribution_referenced,
            usage.attribution_used,
            usage.attribution_tokens,
        )
        == (5, 2, 3, 1, 1, 24),
        f"UsageRecord captures attribution summary counts: {usage}",
    )

    with tempfile.TemporaryDirectory(prefix="attr-stream-") as tmp:
        root = Path(tmp)
        event = KnowledgeAttributionEvent(
            recorded_at="2026-12-06T00:00:00+00:00",
            correlation_id="c1",
            linked_correlation_ids=["exp-1"],
            session_id="s1",
            prompt_id="p1",
            command="analyze",
            role="reasoning",
            items=[
                {
                    **item.to_dict(),
                    "retrieval_reason": "token=sk-1234567890abcdefghijklmnop",
                }
            ],
            summary={"considered": 1, "injected": 1, "rejected": 0, "referenced": 1, "used": 1, "tokens": 12},
        )
        write_knowledge_attribution(root, event.to_dict())
        stream = data_dir(root) / "knowledge_attribution.jsonl"
        text = stream.read_text(encoding="utf-8")
        assert_true(
            "sk-1234567890" not in text and "[REDACTED" in text,
            f"write_knowledge_attribution must redact secret-shaped text: {text}",
        )
        with stream.open("a", encoding="utf-8") as handle:
            handle.write("{broken json\n")
        loaded = telemetry.load_knowledge_attribution(root)
        assert_true(len(loaded) == 1, f"torn attribution line is skipped, not fatal: {loaded}")


def _test_workflow_contracts() -> None:
    _anchor_scan_reads_past_the_stored_prefix()
    _short_citations_resolve_only_when_unique()
    _scope_gaps_cap_only_what_the_answer_needed()
    _confidence_caps_keep_their_reasons()
    _grounded_ends_where_the_claims_end()
    _reused_evidence_reports_its_anchor_ratio()
    _weak_evidence_is_not_reused()
    _partial_anchor_evidence_is_priced_in()
    _round_trips()
    _correlation_scoping()
    _correlation_chain()
    _usage_derivation()
    _stream_append()
    _verify_verdict_is_recorded()
    _finalize_is_idempotent()
    _knowledge_attribution_contracts()
