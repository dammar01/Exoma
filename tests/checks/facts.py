"""Fact store concurrency and evidence artifact reuse."""

import json
import os
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from exoma import check
from exoma import cli as main
from exoma.adapters.providers.opencode_adapter import OpenCodeAdapter
from exoma.core.provider.executor import Executor
from exoma.core.jobs.job_manager import JobManager
from exoma.core.prompt.prompt_builder import build_prompt
from exoma.core.runtime.state import ensure_workflow_workspace

from tests.checks.support import (
    FakeJobProcess,
    FakeOpenCodeAdapter,
    RecordingOpenCodeAdapter,
    assert_true,
    clean_output,
    extract_session_id,
)
from tests.checks.support import no_console

def _test_facts_concurrency() -> None:
    """Concurrent ingest must not lose updates and must leave valid JSONL.

    N threads each ingest one distinct, file:line-anchored fact into the same store. The
    _FactLock read-modify-write serialises them, so all N must survive (an unlocked store
    would let the last writer clobber earlier additions), and every line must still parse.
    """
    import json as _json
    import shutil as _shutil

    from exoma.core.evidence import fact_store
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="facts-conc-"))
    try:
        wf = workflow_paths(root)["workflow_dir"]
        wf.mkdir(parents=True, exist_ok=True)
        src = root / "src.py"
        src.write_text(
            "\n".join(f"line_{i} = {i}" for i in range(20)) + "\n", encoding="utf-8"
        )

        n = 8
        errors: list[Exception] = []

        def worker(i: int) -> None:
            try:
                fact_store.ingest(
                    root,
                    f"durable_facts:\n- [config] fact number {i} distinct value [src.py:{i + 1}]\n",
                    f"sess-{i}",
                )
            except Exception as exc:  # noqa: BLE001 - surfaced via errors list
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert_true(not errors, f"concurrent ingest raised: {errors}")
        facts = fact_store._load_facts(root)
        assert_true(
            len(facts) == n,
            f"concurrent ingest lost updates: expected {n} facts, got {len(facts)}",
        )
        for line in fact_store._facts_path(root).read_text(encoding="utf-8").splitlines():
            if line.strip():
                _json.loads(line)  # raises if the atomic rewrite ever left a torn line
    finally:
        _shutil.rmtree(root, ignore_errors=True)


def _test_anchor_relocation() -> None:
    """A fact whose anchor line MOVED survives; one whose content changed still does not.

    Inserting a block at the top of a file used to invalidate every fact anchored below it:
    lookup was by line NUMBER, so line 40 now held different text and hashed differently.
    Nothing about those claims had changed. Relocation closes that, and the assertions here
    pin the boundary — moved survives, edited drops, ambiguous drops.
    """
    import shutil as _shutil

    from exoma.core.evidence import fact_store
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="facts-reloc-"))
    try:
        workflow_paths(root)["workflow_dir"].mkdir(parents=True, exist_ok=True)
        src = root / "src.py"
        # Lines 2 and 3 are deliberately identical: their shared hash is what an ambiguous
        # anchor looks like, and no relocation may pick between them.
        src.write_text(
            "alpha_anchor = 1\ndup_line = 0\ndup_line = 0\nbeta_anchor = 2\n",
            encoding="utf-8",
        )
        fact_store.ingest(
            root,
            "durable_facts:\n"
            "- [config] alpha setting governs alpha behaviour [src.py:1]\n"
            "- [config] ambiguous setting sits on a repeated line [src.py:3]\n"
            "- [config] beta setting governs beta behaviour [src.py:4]\n",
            "sess-reloc",
        )
        assert_true(
            len(fact_store._load_facts(root)) == 3,
            f"fixture must start with 3 facts: {fact_store._load_facts(root)}",
        )

        # Shift everything down by four lines without touching any anchored text.
        src.write_text(
            "# header\n# header two\n# header three\n# header four\n"
            + src.read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        task = "alpha ambiguous beta setting"
        placed = {f["claim"]: f["line"] for f in fact_store.load_relevant(root, task, limit=10)}
        alpha = next((c for c in placed if "alpha" in c), None)
        beta = next((c for c in placed if "beta" in c), None)
        ambiguous = next((c for c in placed if "ambiguous" in c), None)
        assert_true(
            alpha is not None and placed[alpha] == 5,
            f"a fact whose anchor only moved must be served at its new line: {placed}",
        )
        assert_true(
            beta is not None and placed[beta] == 8,
            f"relocation must track each anchor independently: {placed}",
        )
        assert_true(
            ambiguous is None,
            "an anchor matching more than one line identifies nothing — it must stay "
            f"dropped rather than be relocated to a guess: {placed}",
        )

        # prune persists the move: the lock is held and the file is rewritten anyway.
        report = fact_store.prune(root)
        assert_true(
            report["relocated"] == 2 and report["removed"] == 1,
            f"prune must relocate the two movable facts and drop the ambiguous one: {report}",
        )
        stored = {f["claim"]: f["line"] for f in fact_store._load_facts(root)}
        assert_true(
            sorted(stored.values()) == [5, 8],
            f"relocated line numbers must be written back to facts.jsonl: {stored}",
        )

        # Content change is a different event and must still invalidate.
        src.write_text(
            src.read_text(encoding="utf-8").replace("alpha_anchor = 1", "alpha_anchor = 99"),
            encoding="utf-8",
        )
        after = [f["claim"] for f in fact_store.load_relevant(root, task, limit=10)]
        assert_true(
            not any("alpha" in c for c in after),
            f"an anchor whose CONTENT changed must still be dropped: {after}",
        )
    finally:
        _shutil.rmtree(root, ignore_errors=True)


@contextmanager
def _fact_workspace(prefix: str):
    """A temporary project with an empty .workflow/ directory, removed afterwards."""
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        paths = workflow_paths(root)
        paths["workflow_dir"].mkdir(parents=True, exist_ok=True)
        yield root, paths
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _test_fact_selection() -> None:
    """Every cited anchor must hold, relevance ignores grammar, and eviction keeps value.

    One helper per behavior, each in its own workspace, in the order a fact lives:
    ingest and retrieval, scoring, per-role limits, eviction, then lifecycle and ranking.
    """
    _fact_ingest_relevance_and_prune()
    _fact_rejected_recurring_claim()
    _watched_paths_keep_their_dot()
    _fact_relevance_prefers_identifiers()
    _fact_role_limits()
    _fact_eviction_archive_and_dedupe()
    _fact_scope_conflict_and_lifecycle()
    _fact_rank_decay_and_quarantine()


def _watched_paths_keep_their_dot() -> None:
    """Paths are compared as they are on disk, or a changed file is looked for elsewhere."""
    from exoma.core.evidence import evidence_store

    with _fact_workspace("watched-dot-") as (root, _paths):
        for raw, want in (
            (".github/ci.yml", ".github/ci.yml"), ("./src/a.py", "src/a.py"), ("././.env.py", ".env.py"),
            (str(root / "src" / "a.py"), "src/a.py"), ("src/../a.py", "a.py"), ("../a.py", None),
        ):
            got = evidence_store._norm_rel_path(root, raw)
            assert_true(got == want, f"{raw!r} is watched as {want!r}: {got!r}")


def _fact_rejected_recurring_claim() -> None:
    """A recurring claim that is refused is counted, and costs no other fact of the call."""
    from exoma.core.evidence import fact_store

    good = "`one` returns the constant 1 for every caller [app.py:2]"
    for name, claim, served in (
        ("rejected_anchor", "`gone` returns nothing for any caller [gone.py:2]", None),
        ("rejected_echo", good, [good]),
        (None, good, None),
    ):
        with _fact_workspace("facts-recurring-") as (root, paths):
            (root / "app.py").write_text(
                "def one():\n    return 1\n\n\ndef two():\n    return 2\n", encoding="utf-8"
            )
            for i in range(fact_store.RECURRENCE_THRESHOLD):
                run = paths["sessions_dir"] / f"other-{i}" / "logs" / "run"
                run.mkdir(parents=True)
                (run / "output.raw.md").write_text(f"grounded:\n- {claim}\n", encoding="utf-8")
            stats: dict = {}
            added = fact_store.ingest(
                root,
                f"grounded:\n- {claim}\n"
                "durable_facts:\n- [invariant] `two` always returns the constant 2 [app.py:6]\n",
                "sess-recurring",
                stats=stats,
                served_claims=served,
            )
            stored = [fact["line"] for fact in fact_store._load_facts(root)]
            if name is None:
                assert_true(added == 2 and sorted(stored) == [2, 6],
                            f"control: a valid recurring claim is promoted: {added} {stored}")
            else:
                assert_true(added == 1 and stored == [6] and stats[name] == 1,
                            f"{name}: the refusal is counted and the durable fact is kept: {added} {stored} {stats}")


def _fact_ingest_relevance_and_prune() -> None:
    """A claim is stored only when every citation holds, is found by the identifier it
    names, and is dropped once one of its anchors goes stale."""
    import json as _json

    from exoma.core.evidence import fact_store

    with _fact_workspace("facts-select-") as (root, paths):
        (root / "core").mkdir()
        (root / "core" / "store.py").write_text(
            "def fact_store_ingest():\n    pass\nLIMIT = 3\nTHRESHOLD = 5\n", encoding="utf-8"
        )

        stats: dict = {}
        added = fact_store.ingest(
            root,
            "durable_facts:\n"
            "- [invariant] `fact_store_ingest` validates anchors [core/store.py:1] [core/provider/registry.py:30]\n"
            "- [config] `LIMIT` and `THRESHOLD` bound retrieval [core/store.py:3] [core/store.py:4]\n"
            "- [config] " + "very long claim " * 40 + "[core/store.py:3]\n"
            "- [config] no anchor at all\n",
            "sess-select",
            stats=stats,
        )
        stored = fact_store._load_facts(root)
        assert_true(
            added == 1 and stats["rejected_anchor"] == 2 and stats["rejected_length"] == 1,
            f"one bad citation refuses the claim, as does a paragraph: {added} {stats}",
        )
        assert_true(
            stored[0]["line"] == 3
            and stored[0]["anchors"] == [
                {"file": "core/store.py", "line": 4,
                 "anchor_hash": fact_store._anchor_hash(root, "core/store.py", 4)}
            ],
            f"the primary anchor stays where old readers look, the rest ride beside it: {stored}",
        )

        read: dict = {}
        served = fact_store.load_relevant(root, "kenapa `LIMIT` dipakai", stats=read)
        assert_true(
            len(served) == 1 and read == {"candidates": 1, "rejected_stale": 0,
                                          "rejected_irrelevant": 0, "injected": 1},
            f"an Indonesian task finds the fact through the identifier it names: {served} {read}",
        )
        refs = fact_store.served_fact_refs(served)
        # The usage sidecar is written once the call answered (record_citations), keyed
        # by the same key the served ref carries.
        fact_store.record_citations(
            root,
            [{"knowledge_id": f"fact:{refs[0]['key']}", "source_origin": "fact", "injected": True, "referenced": True}],
        )
        usage = _json.loads(
            paths["facts_store"].with_name(fact_store.USAGE_FILENAME).read_text(encoding="utf-8")
        )
        assert_true(
            refs == [{"key": fact_store._fact_key(served[0]), "file": "core/store.py", "line": 3}]
            and refs[0]["key"] in usage,
            f"a served fact is named by its usage key and the anchor it was served at: {refs}",
        )
        for noise in ("the and for with that", "yang dan untuk dari", "core tests py"):
            assert_true(
                fact_store.load_relevant(root, noise) == [],
                f"grammar and generic path segments match nothing: {noise!r}",
            )

        (root / "core" / "store.py").write_text(
            "def fact_store_ingest():\n    pass\nLIMIT = 3\nTHRESHOLD = 50\n", encoding="utf-8"
        )
        stale: dict = {}
        assert_true(
            fact_store.load_relevant(root, "`LIMIT` `THRESHOLD`", stats=stale) == []
            and stale["rejected_stale"] == 1,
            f"a fact is only as fresh as its weakest citation: {stale}",
        )
        assert_true(
            fact_store.prune(root)["removed"] == 1,
            "and prune drops it for the same reason",
        )


def _fact_relevance_prefers_identifiers() -> None:
    """Relevance scoring: a shared identifier outweighs a shared plain word."""
    from exoma.core.evidence import fact_store

    score_id, ids = fact_store.relevance("why `fact_store_ingest` fails", "fact_store_ingest runs", "x.py")
    score_word, none = fact_store.relevance("why ingest fails", "ingest runs here", "x.py")
    assert_true(
        ids == 1 and score_id > score_word and none == 0,
        f"a shared identifier outweighs a shared word: {score_id} {score_word}",
    )


def _fact_role_limits() -> None:
    """Per-role fact limits: role default, the user's scalar, then a per-role override."""
    import json as _json

    from exoma.core.evidence import fact_store

    with _fact_workspace("facts-limits-") as (root, paths):
        # Per-role limits, and the scalar override still winning when set.
        assert_true(
            fact_store._policy_limit(root, "reasoning") == 4
            and fact_store._policy_limit(root, "exploration") == 3,
            "reasoning gets its own default",
        )
        paths["config"].write_text(
            _json.dumps({"policies": {"fact_relevant_limit": 2,
                                      "fact_relevant_limits": {"exploration": 6}}}),
            encoding="utf-8",
        )
        assert_true(
            fact_store._policy_limit(root, "exploration") == 6
            and fact_store._policy_limit(root, "reasoning") == 2,
            "a per-role value wins, else the user's scalar, else the default",
        )


def _fact_eviction_archive_and_dedupe() -> None:
    """Over the cap the least valuable fact leaves, archived first and never twice; a
    quarantined copy wins its duplicate group; load_relevant traces what it served."""
    import json as _json

    from exoma.core.evidence import fact_store

    with _fact_workspace("facts-evict-") as (root, paths):
        # The store is truncated below; its data/ directory is otherwise made by a first ingest.
        paths["facts_store"].parent.mkdir(parents=True, exist_ok=True)
        # Eviction by value: the used fact outlives two newer, never-served ones.
        (root / "a.py").write_text("one_value = 1\ntwo_value = 2\nthree_value = 3\n", encoding="utf-8")
        paths["config"].write_text(_json.dumps({"policies": {"fact_max_facts": 2}}), encoding="utf-8")
        paths["facts_store"].write_text("", encoding="utf-8")
        fact_store.ingest(root, "durable_facts:\n- [config] `one_value` is one [a.py:1]\n", "s1")
        one_key = fact_store.fact_key(fact_store._load_facts(root)[0])
        # Selection alone is not use: a load that no answered call followed adds no hit.
        fact_store.load_relevant(root, "`one_value`")
        assert_true(
            "hits" not in fact_store._load_usage(root).get(one_key, {}),
            f"load_relevant must not count a hit: {fact_store._load_usage(root)}",
        )
        fact_store.record_citations(
            root,
            [{"knowledge_id": f"fact:{one_key}", "source_origin": "fact", "injected": True, "referenced": True}],
        )
        fact_store.ingest(root, "durable_facts:\n- [config] `two_value` is two [a.py:2]\n", "s2")
        fact_store.ingest(root, "durable_facts:\n- [config] `three_value` is three [a.py:3]\n", "s3")
        kept = [f["claim"] for f in fact_store._load_facts(root)]
        history_file = paths["data_dir"] / "fact_history.jsonl"
        evicted = [
            row
            for row in (
                _json.loads(line)
                for line in history_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
            if row.get("archive_reason") == "evicted_over_cap"
        ] if history_file.exists() else []
        assert_true(
            any("one_value" in c for c in kept) and any("three_value" in c for c in kept)
            and len(kept) == 2,
            f"a fact an answered call used is not evicted for being old: {kept}",
        )
        assert_true(
            len(evicted) == 1 and "two_value" in evicted[0]["fact"]["claim"],
            f"an evicted fact is archived to fact_history.jsonl, not dropped: {evicted}",
        )
        # An eviction that cannot be archived does not happen: the store stays over the cap.
        from exoma.core.evidence import runtime_io as _runtime_io

        (root / "a.py").write_text(
            "one_value = 1\ntwo_value = 2\nthree_value = 3\nfour_value = 4\n", encoding="utf-8"
        )
        saved_history = _runtime_io.append_fact_history
        _runtime_io.append_fact_history = lambda *_args, **_kwargs: False
        try:
            fact_store.ingest(root, "durable_facts:\n- [config] `four_value` is four [a.py:4]\n", "s4")
        finally:
            _runtime_io.append_fact_history = saved_history
        assert_true(
            len(fact_store._load_facts(root)) == 3,
            f"a failed archive keeps the fact, over the cap: {[f['claim'] for f in fact_store._load_facts(root)]}",
        )
        # Per fact: of two evictions, the one recorded leaves and the one not recorded
        # stays; once archiving works again it leaves too, and no fact is recorded twice.
        paths["config"].write_text(_json.dumps({"policies": {"fact_max_facts": 1}}), encoding="utf-8")
        writes = 0

        def _second_fails(project_root, record):
            nonlocal writes
            writes += 1
            return saved_history(project_root, record) if writes == 1 else False

        _runtime_io.append_fact_history = _second_fails
        try:
            fact_store._save_facts(root, fact_store._load_facts(root))
        finally:
            _runtime_io.append_fact_history = saved_history
        partial = [f["claim"] for f in fact_store._load_facts(root)]
        fact_store._save_facts(root, fact_store._load_facts(root))
        final = [f["claim"] for f in fact_store._load_facts(root)]
        evicted_keys = [
            row["fact_key"]
            for row in (
                _json.loads(line)
                for line in history_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
            if row.get("archive_reason") == "evicted_over_cap"
        ]
        assert_true(
            writes == 2
            and len(partial) == 2
            and len(final) == 1
            and len(evicted_keys) == len(set(evicted_keys)) == 3,
            f"eviction archives per fact and never twice: partial={partial} final={final} keys={evicted_keys}",
        )
        paths["config"].write_text(_json.dumps({"policies": {"fact_max_facts": 2}}), encoding="utf-8")
        # Back to the two facts the trace check below expects.
        fact_store.ingest(root, "durable_facts:\n- [config] `three_value` is three [a.py:3]\n", "s3b")
        # A quarantined fact wins its duplicate group, wherever it sits in the store.
        base = dict(fact_store._load_facts(root)[0])
        withheld = {**base, "lifecycle": {"status": fact_store.STATUS_QUARANTINED}}
        assert_true(
            fact_store._dedupe([base, withheld]) == [withheld]
            and fact_store._dedupe([withheld, base]) == [withheld],
            "dedupe keeps the quarantined copy, so an active duplicate cannot be served in its place",
        )
        fact_trace: list[dict] = []
        traced = fact_store.load_relevant(root, "`one_value` `three_value`", limit=1, trace=fact_trace)
        decisions = {row["decision"] for row in fact_trace}
        assert_true(
            len(traced) == 1
            and "injected" in decisions
            and "rejected_over_limit" in decisions
            and all(row["knowledge_id"].startswith("fact:") for row in fact_trace)
            and all(isinstance(row.get("token_cost"), int) for row in fact_trace),
            f"load_relevant trace records injected and rejected_over_limit items with token_cost: {fact_trace}",
        )


def _fact_rank_decay_and_quarantine() -> None:
    """Demotion and uncited decay reorder past the floor; quarantine is an explicit, reversible withhold."""
    import json as _json
    import shutil as _shutil

    from exoma.core.evidence import fact_store
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="facts-rank-"))
    try:
        paths = workflow_paths(root)
        paths["workflow_dir"].mkdir(parents=True, exist_ok=True)
        (root / "rank.py").write_text("ALPHA_LIMIT = 1\nBETA_LIMIT = 2\n", encoding="utf-8")
        fact_store.ingest(root, "durable_facts:\n- [config] `ALPHA_LIMIT` is one [rank.py:1]\n", "s-a")
        fact_store.ingest(root, "durable_facts:\n- [config] `BETA_LIMIT` is two [rank.py:2]\n", "s-b")
        stored = fact_store._load_facts(root)
        key_alpha = fact_store.fact_key(next(f for f in stored if "ALPHA_LIMIT" in f["claim"]))
        key_beta = fact_store.fact_key(next(f for f in stored if "BETA_LIMIT" in f["claim"]))
        task = "`ALPHA_LIMIT` `BETA_LIMIT`"
        baseline = [f["claim"] for f in fact_store.load_relevant(root, task, limit=2)]
        first, second = baseline[0], baseline[1]
        key_first = key_alpha if "ALPHA_LIMIT" in first else key_beta
        key_second = key_beta if key_first == key_alpha else key_alpha

        # 1. A demoted fact loses rank to an equally relevant active one and is cut by the
        #    limit (traced rejected_over_limit), never by the floor.
        fact_store.apply_outcome_feedback(
            root, {key_first: {"helpful_candidate": 0, "harmful_candidate": 3, "last_outcome": "harmful_candidate"}}
        )
        demote_trace: list[dict] = []
        top = fact_store.load_relevant(root, task, limit=1, trace=demote_trace)
        cut = [t for t in demote_trace if t["knowledge_id"] == f"fact:{key_first}"]
        assert_true(
            [f["claim"] for f in top] == [second]
            and len(cut) == 1
            and cut[0]["decision"] == "rejected_over_limit"
            and cut[0]["lifecycle_status"] == fact_store.STATUS_DEMOTION_CANDIDATE,
            f"demotion reorders: the demoted fact falls below an active peer and the limit cuts it: {demote_trace}",
        )
        # 1b. A recount that no longer reaches the threshold (one outcome per verify, where
        #     the old count took one per linked call) re-evaluates the demotion away; a
        #     count that still reaches it leaves the fact demoted.
        held = fact_store.apply_outcome_feedback(
            root, {key_first: {"helpful_candidate": 0, "harmful_candidate": 3, "last_outcome": "harmful_candidate"}}
        )
        reeval = fact_store.apply_outcome_feedback(
            root, {key_first: {"helpful_candidate": 0, "harmful_candidate": 1, "last_outcome": "harmful_candidate"}}
        )
        lifecycle = next(
            f for f in fact_store._load_facts(root) if fact_store.fact_key(f) == key_first
        )["lifecycle"]
        assert_true(
            held.get("reevaluated") == 0
            and reeval.get("reevaluated") == 1
            and lifecycle["status"] == fact_store.STATUS_ACTIVE
            and lifecycle["history"][-1]["reason"] == "reevaluated:1"
            and lifecycle["baseline_harmful"] == 0,
            f"a demotion whose count no longer stands returns to active, baselines kept: {held} {reeval} {lifecycle}",
        )

        # 2. Uncited streaks: only injected facts of calls the caller passes count, a citation
        #    resets, and other origins or non-injected rows are ignored.
        def _item(key: str, referenced: bool, *, injected: bool = True, origin: str = "fact") -> dict:
            return {"knowledge_id": f"fact:{key}", "source_origin": origin, "injected": injected, "referenced": referenced}

        counted = fact_store.record_citations(
            root,
            [
                _item(key_first, False),
                _item(key_second, True),
                _item(key_second, False, injected=False),
                _item(key_first, False, origin="graph_lead"),
            ],
        )
        usage = fact_store._load_usage(root)
        assert_true(
            counted == {"cited": 1, "uncited": 1}
            and usage[key_first]["uncited"] == 1
            and usage[key_second]["uncited"] == 0
            and usage[key_first].get("hits", 0) >= 1,
            f"record_citations counts injected fact rows only and keeps hits: {counted} {usage}",
        )
        # Below the first default tier nothing changes; at the tier the rank factor applies.
        # The tier is read from the defaults, so a recalibration does not rewrite this check.
        first_tier = fact_store.UNCITED_DECAY_THRESHOLDS[0]
        assert_true(fact_store.UNCITED_DECAY_FACTORS[0] < 1, "the first default tier must decay")
        for _ in range(first_tier - 2):
            fact_store.record_citations(root, [_item(key_first, False)])
        assert_true(
            fact_store._load_usage(root)[key_first]["uncited"] == first_tier - 1
            and [f["claim"] for f in fact_store.load_relevant(root, task, limit=1)] == [first],
            "an uncited streak below the first tier leaves the order unchanged",
        )
        fact_store.record_citations(root, [_item(key_first, False)])
        decay_trace: list[dict] = []
        decayed = fact_store.load_relevant(root, task, limit=2, trace=decay_trace)
        first_row = next(t for t in decay_trace if t["knowledge_id"] == f"fact:{key_first}")
        assert_true(
            [f["claim"] for f in decayed] == [second, first]
            and first_row["decision"] == "injected"
            and f"uncited={first_tier}" in first_row["retrieval_reason"],
            f"an uncited streak at a tier reorders without dropping the fact: {decay_trace}",
        )
        assert_true(
            fact_store._load_usage(root)[key_first]["uncited"] == first_tier,
            "serving a fact (hits) keeps its uncited streak",
        )
        fact_store.record_citations(root, [_item(key_first, True)])
        assert_true(
            [f["claim"] for f in fact_store.load_relevant(root, task, limit=1)] == [first]
            and fact_store._load_usage(root)[key_first]["uncited"] == 0,
            "one citation resets the streak and restores the order",
        )
        # Decay off, or a malformed tier table (which reads as the defaults), never drops.
        # The streak reaches the first tier, so "off" is what keeps the order.
        for _ in range(first_tier):
            fact_store.record_citations(root, [_item(key_first, False)])
        paths["config"].write_text(
            _json.dumps({"policies": {"fact_uncited_decay_enabled": False}}), encoding="utf-8"
        )
        assert_true(
            [f["claim"] for f in fact_store.load_relevant(root, task, limit=1)] == [first],
            "fact_uncited_decay_enabled=false ignores the streak",
        )
        paths["config"].write_text(
            _json.dumps({"policies": {"fact_uncited_decay_thresholds": [3, 2], "fact_uncited_decay_factors": [0.9, 0]}}),
            encoding="utf-8",
        )
        assert_true(
            fact_store._uncited_decay_tiers(root)
            == list(zip(fact_store.UNCITED_DECAY_THRESHOLDS, fact_store.UNCITED_DECAY_FACTORS))
            and len(fact_store.load_relevant(root, task, limit=2)) == 2,
            "a malformed tier table reads as the defaults and still serves both facts",
        )
        # 0 is a value for the float policies (no floor, no penalty), not a missing key;
        # a negative, a bool or text still reads as the default.
        for value, expected in ((0, 0.0), (0.25, 0.25), (-1, None), (True, None), ("x", None)):
            paths["config"].write_text(
                _json.dumps({"policies": {"fact_demotion_score_penalty": value, "fact_min_relevance": value}}),
                encoding="utf-8",
            )
            got = (
                fact_store._policy_float(root, "fact_demotion_score_penalty", fact_store.DEMOTION_SCORE_PENALTY),
                fact_store._policy_float(root, "fact_min_relevance", fact_store.MIN_RELEVANCE_SCORE),
            )
            want = (
                (expected, expected)
                if expected is not None
                else (fact_store.DEMOTION_SCORE_PENALTY, fact_store.MIN_RELEVANCE_SCORE)
            )
            assert_true(got == want, f"_policy_float({value!r}) read {got}, expected {want}")
        paths["config"].write_text("{}", encoding="utf-8")

        # 3. Quarantine withholds, survives outcome sync, is idempotent, and recovers.
        quarantined = fact_store.quarantine_fact(root, key_second[:8], reason="wrong after refactor")
        quarantine_trace: list[dict] = []
        quarantine_stats: dict = {}
        served = fact_store.load_relevant(
            root, task, limit=2, trace=quarantine_trace, stats=quarantine_stats
        )
        assert_true(
            quarantined.get("ok") is True
            and quarantined.get("changed") is True
            and quarantined.get("previous_status") == fact_store.STATUS_ACTIVE
            and [f["claim"] for f in served] == [first]
            and any(t.get("decision") == "rejected_quarantined" for t in quarantine_trace),
            f"a quarantined fact is withheld from every prompt: {quarantined} {quarantine_trace}",
        )
        assert_true(
            quarantine_stats.get("rejected_quarantined") == 1
            and "rejected_scope" not in quarantine_stats,
            f"a quarantine is counted as itself, not as a scope rejection: {quarantine_stats}",
        )
        fact_store.apply_outcome_feedback(
            root, {key_second: {"helpful_candidate": 2, "harmful_candidate": 0, "last_outcome": "helpful_candidate"}}
        )
        statuses = {row["key"]: row for row in fact_store.list_fact_statuses(root)}
        again = fact_store.quarantine_fact(root, key_second, reason="other")
        assert_true(
            statuses[key_second]["status"] == fact_store.STATUS_QUARANTINED
            and statuses[key_second]["conflict_reason"] == "wrong after refactor"
            and statuses[key_second]["history_count"] == 1
            and again.get("changed") is False
            and again.get("conflict_reason") == "wrong after refactor",
            f"outcome sync never lifts a quarantine and a repeat leaves it as it is: {statuses[key_second]} {again}",
        )
        assert_true(
            fact_store.quarantine_fact(root, "zzzz").get("ok") is False
            and fact_store.quarantine_fact(root, "").get("ok") is False,
            "an unknown or empty key is refused",
        )
        recovered = fact_store.recover_fact(root, key_second)
        statuses = {row["key"]: row for row in fact_store.list_fact_statuses(root)}
        assert_true(
            recovered.get("previous_status") == fact_store.STATUS_QUARANTINED
            and statuses[key_second]["status"] == fact_store.STATUS_ACTIVE
            and statuses[key_second]["conflict_reason"] is None
            and len(fact_store.load_relevant(root, task, limit=2)) == 2,
            f"recover lifts the quarantine and clears its reason: {recovered} {statuses[key_second]}",
        )

        # 4. CLI: `exoma facts quarantine` and the status counter.
        from contextlib import redirect_stdout
        import io

        out = io.StringIO()
        with redirect_stdout(out):
            code = main._run_facts(["quarantine", key_first, "--reason", "cli check", "--work-dir", str(root)])
        payload = _json.loads(out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            status_code = main._run_facts(["status", "--work-dir", str(root)])
        status = _json.loads(out.getvalue())
        assert_true(
            code == 0
            and payload.get("status") == fact_store.STATUS_QUARANTINED
            and status_code == 0
            and status.get("quarantined") == 1
            and all("uncited" in row and "hits" in row for row in status["facts"]),
            f"exoma facts quarantine writes the status and facts status counts it: {payload} {status}",
        )
    finally:
        _shutil.rmtree(root, ignore_errors=True)


def _fact_scope_conflict_and_lifecycle() -> None:
    """Scope/conflict guards reject mismatched facts and outcome feedback conservatively soft-demotes."""
    import json as _json
    import shutil as _shutil

    from exoma.core.evidence import fact_store
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="facts-lifecycle-"))
    try:
        paths = workflow_paths(root)
        paths["workflow_dir"].mkdir(parents=True, exist_ok=True)
        (root / "auth.py").write_text(
            "CACHE_ENABLED = True\nTOKEN_TTL = 60\nLEGACY_MODE = False\n", encoding="utf-8"
        )
        # 1. Branch scope guard: feature-a fact is excluded on feature-b; main fact survives.
        fact_store.ingest(
            root,
            "durable_facts:\n- [config] `CACHE_ENABLED` is enabled in auth [auth.py:1]\n",
            "s-fa",
            branch="feature-a",
        )
        fact_store.ingest(
            root,
            "durable_facts:\n- [config] `TOKEN_TTL` defaults to sixty seconds [auth.py:2]\n",
            "s-main",
            branch="main",
        )
        scope_stats: dict = {}
        on_fb = fact_store.load_relevant(
            root, "`CACHE_ENABLED` `TOKEN_TTL`", branch="feature-b", stats=scope_stats
        )
        assert_true(
            len(on_fb) == 1
            and "TOKEN_TTL" in on_fb[0]["claim"]
            and scope_stats.get("rejected_scope") == 1,
            f"feature-b excludes feature-a fact while keeping main fact: {on_fb} {scope_stats}",
        )

        # 2. Conflict detection against promoted knowledge (opposite polarity on same file).
        promoted = [
            {
                "id": "auth",
                "claims": [
                    {
                        "id": "c1",
                        "statement": "CACHE_ENABLED is not enabled in auth",
                        "sources": ["auth.py:1"],
                    }
                ],
            }
        ]
        conflict_stats: dict = {}
        conflict_trace: list[dict] = []
        non_conflicting = fact_store.load_relevant(
            root,
            "`CACHE_ENABLED` `TOKEN_TTL`",
            branch="feature-a",
            promoted_knowledge=promoted,
            stats=conflict_stats,
            trace=conflict_trace,
        )
        assert_true(
            len(non_conflicting) == 1
            and conflict_stats.get("rejected_conflict") == 1
            and any(t.get("decision") == "rejected_conflict" for t in conflict_trace),
            f"fact contradicting promoted knowledge must be rejected: {conflict_stats} {conflict_trace}",
        )

        # 3. Conservative soft-demotion: 1 failure does not demote; 3 repeated failures do, without deleting.
        key_cache = fact_store.fact_key(
            next(f for f in fact_store._load_facts(root) if "CACHE_ENABLED" in f["claim"])
        )
        one_fail = fact_store.apply_outcome_feedback(
            root, {key_cache: {"helpful_candidate": 0, "harmful_candidate": 1, "last_outcome": "harmful_candidate"}}
        )
        assert_true(
            one_fail["demoted"] == 0,
            f"single harmful outcome must not demote a fact: {one_fail}",
        )
        three_fails = fact_store.apply_outcome_feedback(
            root, {key_cache: {"helpful_candidate": 0, "harmful_candidate": 3, "last_outcome": "harmful_candidate"}}
        )
        statuses = {row["key"]: row for row in fact_store.list_fact_statuses(root)}
        assert_true(
            three_fails["demoted"] == 1
            and statuses[key_cache]["status"] == fact_store.STATUS_DEMOTION_CANDIDATE
            and statuses[key_cache]["history_count"] == 1,
            f"repeated harmful outcomes transition fact to demotion_candidate with history: {three_fails} {statuses}",
        )
        # Weak query: raw score 2.0 meets the floor, so the demoted fact is still served. The
        # penalty halves only its rank score (2.0 -> 1.0); the floor never sees it, so a
        # demoted fact can be cited again and recover instead of dead-ending.
        demoted_trace: list[dict] = []
        served_weak = fact_store.load_relevant(root, "CACHE_ENABLED", trace=demoted_trace)
        weak_rows = [t for t in demoted_trace if t.get("decision") == "injected"]
        assert_true(
            len(served_weak) == 1
            and "CACHE_ENABLED" in served_weak[0]["claim"]
            and len(weak_rows) == 1
            and weak_rows[0]["lifecycle_status"] == fact_store.STATUS_DEMOTION_CANDIDATE
            and weak_rows[0]["score"] == 1.0
            and "raw=2.0" in weak_rows[0]["retrieval_reason"]
            and not any(t.get("decision") == "rejected_demoted" for t in demoted_trace),
            f"a demoted fact at the floor is served with a penalized rank score, not dropped: {demoted_trace}",
        )

        # 4. prune() archives before rewrite, retains unplaceable facts if archival fails, and keeps demoted placeable facts.
        fact_store.ingest(
            root,
            "durable_facts:\n- [config] `LEGACY_MODE` disabled [auth.py:3]\n",
            "s-leg",
            branch="main",
        )
        (root / "auth.py").write_text("CACHE_ENABLED = True\nTOKEN_TTL = 60\n", encoding="utf-8")
        from exoma.core.evidence import runtime_io

        saved_archive_fn = runtime_io.append_fact_history
        runtime_io.append_fact_history = lambda *_args, **_kwargs: False
        try:
            failed_prune = fact_store.prune(root)
        finally:
            runtime_io.append_fact_history = saved_archive_fn
        assert_true(
            failed_prune["kept"] == 3
            and failed_prune["removed"] == 0
            and failed_prune.get("archive_failed") == 1
            and any("LEGACY_MODE" in f["claim"] for f in fact_store._load_facts(root)),
            f"prune must preserve unplaceable fact when history archival fails: {failed_prune}",
        )

        pruned = fact_store.prune(root)
        history_path = paths["data_dir"] / "fact_history.jsonl"
        assert_true(
            pruned["kept"] == 2
            and pruned["removed"] == 1
            and pruned.get("archived") == 1
            and pruned.get("archive_failed") == 0
            and history_path.is_file()
            and "LEGACY_MODE" in history_path.read_text(encoding="utf-8"),
            f"prune keeps demoted placeable fact and archives unplaceable fact: {pruned}",
        )

        # 4b. Over-cap store + partial archive failure: failed-archive fact and active facts must not be evicted.
        (root / "cap.py").write_text(
            "CAP_ONE = 1\nCAP_TWO = 2\nCAP_GONE_A = 3\nCAP_GONE_B = 4\n", encoding="utf-8"
        )
        paths["config"].write_text(_json.dumps({"policies": {"fact_max_facts": 2}}), encoding="utf-8")
        cap_store = [
            {
                "claim": "`CAP_ONE` active",
                "category": "config",
                "file": "cap.py",
                "line": 1,
                "anchor_hash": fact_store._anchor_hash(root, "cap.py", 1),
                "origin": fact_store.ORIGIN_DISCOVERED,
                "captured_at": "2026-01-01T00:00:00+00:00",
                "session": "s-cap",
            },
            {
                "claim": "`CAP_TWO` active",
                "category": "config",
                "file": "cap.py",
                "line": 2,
                "anchor_hash": fact_store._anchor_hash(root, "cap.py", 2),
                "origin": fact_store.ORIGIN_DISCOVERED,
                "captured_at": "2026-01-01T00:00:01+00:00",
                "session": "s-cap",
            },
            {
                "claim": "`CAP_GONE_A` stale",
                "category": "config",
                "file": "cap.py",
                "line": 3,
                "anchor_hash": fact_store._anchor_hash(root, "cap.py", 3),
                "origin": fact_store.ORIGIN_DISCOVERED,
                "captured_at": "2026-01-01T00:00:02+00:00",
                "session": "s-cap",
            },
            {
                "claim": "`CAP_GONE_B` stale",
                "category": "config",
                "file": "cap.py",
                "line": 4,
                "anchor_hash": fact_store._anchor_hash(root, "cap.py", 4),
                "origin": fact_store.ORIGIN_DISCOVERED,
                "captured_at": "2026-01-01T00:00:03+00:00",
                "session": "s-cap",
            },
        ]
        paths["facts_store"].write_text(
            "\n".join(_json.dumps(row) for row in cap_store) + "\n", encoding="utf-8"
        )
        (root / "cap.py").write_text("CAP_ONE = 1\nCAP_TWO = 2\n", encoding="utf-8")
        archive_calls = 0

        def _partial_archive(project_root, record):
            nonlocal archive_calls
            archive_calls += 1
            if archive_calls == 1:
                return saved_archive_fn(project_root, record)
            return False

        runtime_io.append_fact_history = _partial_archive
        try:
            cap_fail = fact_store.prune(root)
        finally:
            runtime_io.append_fact_history = saved_archive_fn
        cap_claims = [f["claim"] for f in fact_store._load_facts(root)]
        assert_true(
            cap_fail["kept"] == 3
            and cap_fail["removed"] == 1
            and cap_fail.get("archive_failed") == 1
            and any("CAP_GONE_B" in c for c in cap_claims)
            and any("CAP_ONE" in c for c in cap_claims)
            and any("CAP_TWO" in c for c in cap_claims),
            f"failed-archive fact and active facts must survive over-cap rewrite: {cap_fail} {cap_claims}",
        )
        # Restore normal prune once archival succeeds; verify final store shrinks to active facts <= cap.
        cap_ok = fact_store.prune(root)
        assert_true(
            cap_ok["kept"] == 2 and cap_ok["removed"] == 1 and cap_ok.get("archive_failed") == 0,
            f"subsequent prune archives remaining stale fact cleanly: {cap_ok}",
        )
        paths["config"].write_text("{}", encoding="utf-8")
        # Restore original two facts for recovery check below.
        paths["facts_store"].write_text(
            "\n".join(
                _json.dumps(row)
                for row in fact_store._load_facts(root)
            )
            + "\n",
            encoding="utf-8",
        )
        fact_store.ingest(
            root,
            "durable_facts:\n- [config] `CACHE_ENABLED` is enabled in auth [auth.py:1]\n",
            "s-restore",
            branch="feature-a",
        )
        key_cache = fact_store.fact_key(
            next(f for f in fact_store._load_facts(root) if "CACHE_ENABLED" in f["claim"])
        )
        fact_store.apply_outcome_feedback(
            root, {key_cache: {"helpful_candidate": 0, "harmful_candidate": 3, "last_outcome": "harmful_candidate"}}
        )

        # 5. Recovery restores active status and resets baseline so old harmful count does not re-demote.
        rec = fact_store.recover_fact(root, key_cache[:8], reason="verified_useful")
        assert_true(
            rec.get("ok") is True and rec.get("status") == fact_store.STATUS_ACTIVE,
            f"recover_fact restores active status by prefix: {rec}",
        )
        re_sync = fact_store.apply_outcome_feedback(
            root, {key_cache: {"helpful_candidate": 0, "harmful_candidate": 3, "last_outcome": "harmful_candidate"}}
        )
        assert_true(
            re_sync["demoted"] == 0,
            f"recovered baseline prevents immediate re-demotion from prior failures: {re_sync}",
        )
        assert_true(
            len(fact_store.load_relevant(root, "CACHE_ENABLED")) == 1,
            "recovered fact is served normally again",
        )
    finally:
        _shutil.rmtree(root, ignore_errors=True)


def _test_evidence_anchor_relocation() -> None:
    """Immutable evidence must not return citations with obsolete line numbers."""
    import shutil as _shutil

    from exoma.core.evidence import evidence_store
    from exoma.core.evidence.runtime_io import write_response_snapshot
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="evidence-reloc-"))
    try:
        src = root / "src.py"
        src.write_text(
            "\n".join(f"anchor_{i} = {i}" for i in range(1, 21)) + "\n", encoding="utf-8"
        )
        session_id = "evidence-reloc-session"
        content = "FINDING [src.py:3]"
        context = {"model": "provider/model-a", "agent": "plan"}
        write_response_snapshot(root, content, "run-a", session_id)
        entry = evidence_store.record(
            root,
            "analyze",
            "shifted query",
            session_id,
            {"summary": "first"},
            workflow_paths(root, session_id)["logs_dir"] / "run-a" / "output.raw.md",
            content,
            context=context,
        )
        assert_true(
            evidence_store.find_fresh(root, "analyze", "shifted query", context=context)
            is not None,
            "fixture must be reusable before the file is touched",
        )
        assert_true(not evidence_store._is_fresh(root, {**entry, "anchors": [{}]}),
                    "missing anchor position and hash cannot certify cached evidence")

        src.write_text("# added\n# added two\n" + src.read_text(encoding="utf-8"), encoding="utf-8")
        assert_true(
            evidence_store.find_fresh(root, "analyze", "shifted query", context=context)
            is None,
            "a shifted citation needs fresh evidence rather than returning the old line number",
        )
        artifact = workflow_paths(root, session_id)["logs_dir"] / "run-a" / "output.raw.md"
        assert_true(artifact.read_text(encoding="utf-8") == content,
                    "rejecting relocated reuse never rewrites the original artifact")

        src.write_text(
            src.read_text(encoding="utf-8").replace("anchor_3 = 3", "anchor_3 = 300"),
            encoding="utf-8",
        )
        assert_true(
            evidence_store.find_fresh(root, "analyze", "shifted query", context=context)
            is None,
            "an artifact citing a line whose CONTENT changed must not be reused",
        )
        assert_true(
            evidence_store.find_fresh_with_reason(
                root, "analyze", "shifted query", context=context
            )[1] == "stale"
            and evidence_store.find_fresh_with_reason(
                root, "analyze", "never asked", context=context
            ) == (None, "no_prior"),
            "a miss names its cause: a moved anchor is `stale`, an unseen query `no_prior`",
        )
        other_context = {**context, "facts": "different-fingerprint"}
        assert_true(
            evidence_store.find_fresh_with_reason(
                root, "analyze", "shifted query", context=other_context
            ) == (None, "context_changed"),
            "the same task under a different context is `context_changed`, never a hit",
        )
        details = evidence_store.lookup_with_details(
            root, "analyze", "shifted query", context=other_context
        )
        assert_true(
            details["reason"] == "context_changed"
            and details.get("reuse_classification") == "context_changed"
            and isinstance(details.get("evidence_id"), str)
            and details["evidence_id"].startswith("ev_"),
            f"lookup_with_details exposes evidence_id, reason, and reuse_classification: {details}",
        )
        assert_true(
            evidence_store.find_fresh_with_reason(
                root, "plan", "shifted query", context=other_context
            ) == (None, "no_prior"),
            "the task identity includes the command: another command is `no_prior`",
        )
        legacy = evidence_store._load(root)
        for row in legacy:
            row.pop("task_hash", None)
        evidence_store._save(root, legacy)
        assert_true(
            evidence_store.find_fresh_with_reason(
                root, "analyze", "shifted query", context=other_context
            ) == (None, "no_prior"),
            "a row written before `task_hash` cannot be matched on the task and stays `no_prior`",
        )
    finally:
        _shutil.rmtree(root, ignore_errors=True)


_HOLD_EVIDENCE_LOCK = """
import sys, time
from pathlib import Path
from exoma.core.evidence.evidence_store import _EvidenceLock
with _EvidenceLock(Path(sys.argv[1])):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


def _unreadable_stores_are_not_overwritten() -> None:
    """A read that fails must not turn into a write of an almost empty store."""
    from unittest import mock

    from exoma.core.evidence import evidence_store, fact_store
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="aw-unreadable-"))
    try:
        ensure_workflow_workspace(root, None)
        index = evidence_store._path(root)
        usage = fact_store._usage_path(root)
        artifact = workflow_paths(root, "s")["logs_dir"] / "run" / "output.raw.md"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("answer", encoding="utf-8")
        index.write_text('{"id": 1}\n{"id": 2}\n', encoding="utf-8")
        usage.write_text('{"k": {"hits": 9, "uncited": 0}}', encoding="utf-8")
        before = index.read_bytes(), usage.read_bytes()
        real, failures = Path.read_text, {"left": 0}

        def read_text(self, *args, **kwargs):
            if self in (index, usage) and failures["left"]:
                failures["left"] -= 1
                raise PermissionError(13, "sharing violation", str(self))
            return real(self, *args, **kwargs)

        def record():
            evidence_store.record(root, "analyze", "t", "s", None, artifact, "answer", {})

        def cite():
            fact_store.record_citations(
                root, [{"source_origin": "fact", "injected": True, "knowledge_id": "fact:k", "referenced": True}]
            )

        with mock.patch.object(Path, "read_text", read_text), mock.patch.object(fact_store.time, "sleep"):
            for write in (record, cite):
                failures["left"] = 99
                try:
                    write()
                    raised = False
                except OSError:
                    raised = True
                assert_true(raised, f"{write.__name__}: an unreadable store is an error, not an empty one")
            assert_true((index.read_bytes(), usage.read_bytes()) == before, "and both files are left as they were")
            failures["left"] = 2
            assert_true(len(evidence_store.load_rows(root)) == 2, "a read refused for a moment is retried")
        cite()
        assert_true(json.loads(usage.read_text(encoding="utf-8"))["k"]["hits"] == 10, "counts go on from what was there")
        aside = usage.with_name("facts-usage.json.corrupt")
        assert_true(not aside.exists(), "a readable sidecar is never moved aside")
        for broken in (b'{"k": {"hits": 10', b"[1, 2]", b'{"k": "\xff"}'):
            usage.write_bytes(broken)
            cite()
            assert_true(aside.read_bytes() == broken, f"a corrupt sidecar is kept as it was: {broken!r}")
            assert_true(json.loads(usage.read_text(encoding="utf-8"))["k"]["hits"] == 1, "and counting starts over")
        # Another call repaired the file between this one's read and its move.
        kept, reads = aside.read_bytes(), [None, {"k": {"hits": 5}}]
        with mock.patch.object(fact_store, "_read_usage", side_effect=lambda path: reads.pop(0)):
            cite()
        assert_true(not reads and aside.read_bytes() == kept, "a repaired sidecar never replaces the corrupt copy")
        assert_true(json.loads(usage.read_text(encoding="utf-8"))["k"]["hits"] == 6, "and its counts go on")
        index.unlink()
        assert_true(evidence_store.load_rows(root) == [], "a missing index is an empty one")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _test_evidence_lock_file() -> None:
    _unreadable_stores_are_not_overwritten()
    """`evidence.jsonl.lock` is a persistent one-byte OS lock, not an owner record.

    It holds a single NUL byte (so it reads as empty), survives release, and excludes a
    second process while held. Deleting it under a holder is what the design rules out:
    Windows refuses the delete, and on POSIX a new file would be a second, unlocked lock.
    """
    import subprocess
    import sys

    from exoma.core.evidence.evidence_store import _EvidenceLock
    from exoma.core.workspace.workspace_paths import workflow_paths

    repo = Path(__file__).resolve().parents[2]
    root = Path(tempfile.mkdtemp(prefix="evidence-lock-"))
    try:
        with _EvidenceLock(root):
            pass
        lock = workflow_paths(root)["evidence_store"].with_name("evidence.jsonl.lock")
        assert_true(
            lock.read_bytes() == b"\0",
            f"the lock file is one NUL byte and stays after release: {lock.read_bytes()!r}",
        )

        hold_s = 1.5

        def _acquire_while_held(before_acquire) -> float:
            holder = subprocess.Popen(
                [sys.executable, "-c", _HOLD_EVIDENCE_LOCK, str(root), str(hold_s)],
                cwd=repo,
                env={**os.environ, "PYTHONPATH": str(repo / "src")},
                stdout=subprocess.PIPE,
                text=True,
                **no_console(),
            )
            try:
                assert_true(holder.stdout.readline().strip() == "held", "the holder process took the lock")
                before_acquire()
                started = time.monotonic()
                with _EvidenceLock(root):
                    return time.monotonic() - started
            finally:
                holder.wait(timeout=30)

        waited = _acquire_while_held(lambda: None)
        assert_true(
            waited >= hold_s * 0.5,
            f"a second process waits for the holder, it does not share the lock; waited {waited:.2f}s",
        )

        refused: list[bool] = []

        def _delete_lock() -> None:
            try:
                lock.unlink()
                refused.append(False)
            except OSError:
                refused.append(True)

        waited = _acquire_while_held(_delete_lock)
        if os.name == "nt":
            assert_true(
                refused == [True] and waited >= hold_s * 0.5,
                f"Windows refuses to delete a held lock file, so exclusion holds; refused={refused}",
            )
        else:
            assert_true(
                refused == [False] and waited < hold_s * 0.5,
                "on POSIX a deleted lock file is replaced by a new, unlocked one: exclusion is "
                f"lost, which is why the file is never cleaned up; waited {waited:.2f}s",
            )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _test_evidence_reuse() -> None:
    """Reuse must read immutable, hash-checked artifacts and preserve concurrent rows."""
    import shutil as _shutil

    from exoma.core.evidence import evidence_store
    from exoma.core.evidence.runtime_io import write_response_snapshot
    from exoma.core.workspace.workspace_paths import workflow_paths

    root = Path(tempfile.mkdtemp(prefix="evidence-reuse-"))
    try:
        (root / "src.py").write_text(
            "\n".join(f"anchor_{i} = {i}" for i in range(1, 51)) + "\n",
            encoding="utf-8",
        )
        session_id = "evidence-session"
        first = "FIRST [src.py:1]"
        evidence_context = {"model": "provider/model-a", "agent": "plan"}
        write_response_snapshot(root, first, "run-a", session_id)
        paths = workflow_paths(root, session_id)
        first_artifact = paths["logs_dir"] / "run-a" / "output.raw.md"
        evidence_store.record(
            root,
            "analyze",
            "same query",
            session_id,
            {"summary": "first"},
            first_artifact,
            first,
            context=evidence_context,
        )

        write_response_snapshot(root, "UNRELATED SECOND", "run-b", session_id)
        hit = evidence_store.find_fresh(
            root, "analyze", "same query", context=evidence_context
        )
        assert_true(hit is not None, "fresh immutable evidence must be reusable")
        assert_true(
            evidence_store.read_artifact(root, hit) == first,
            "reuse must return the indexed run, never mutable response.last.md",
        )
        assert_true(
            evidence_store.find_fresh(
                root,
                "analyze",
                "same query",
                context={"model": "provider/model-b", "agent": "plan"},
            )
            is None
            and evidence_store.find_fresh(
                root, "analyze", "Same query", context=evidence_context
            )
            is None,
            "evidence reuse must distinguish effective model context and task casing",
        )

        errors: list[Exception] = []

        def record_one(index: int) -> None:
            try:
                content = f"claim {index} [src.py:1]"
                prompt_id = f"run-{index + 10}"
                write_response_snapshot(root, content, prompt_id, f"session-{index}")
                artifact = (
                    workflow_paths(root, f"session-{index}")["logs_dir"]
                    / prompt_id
                    / "output.raw.md"
                )
                evidence_store.record(
                    root,
                    "explore",
                    f"query {index}",
                    f"session-{index}",
                    {"summary": str(index)},
                    artifact,
                    content,
                )
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=record_one, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert_true(not errors, f"concurrent evidence record failed: {errors}")
        index_path = workflow_paths(root)["data_dir"] / "evidence.jsonl"
        rows = [json.loads(line) for line in index_path.read_text(encoding="utf-8").splitlines()]
        assert_true(len(rows) == 7, f"concurrent evidence writes lost rows: {len(rows)}")

        outside = root.parent / f"{root.name}-outside.py"
        outside.write_text("outside_secret = 1\n", encoding="utf-8")
        try:
            traversal_content = f"claim [../{outside.name}:1]"
            write_response_snapshot(
                root, traversal_content, "run-traversal", session_id
            )
            traversal_entry = evidence_store.record(
                root,
                "analyze",
                "outside anchor",
                session_id,
                {"summary": "outside"},
                paths["logs_dir"] / "run-traversal" / "output.raw.md",
                traversal_content,
            )
            assert_true(
                traversal_entry.get("anchors_complete") is False
                and evidence_store.find_fresh(root, "analyze", "outside anchor") is None,
                "an anchor outside the project must never be certifiable or reusable",
            )
            traversal_anchors = traversal_entry.get("anchors") or []
            assert_true(
                len(traversal_anchors) == 1
                and traversal_anchors[0].get("certified") is False
                and traversal_anchors[0].get("hash") is None,
                "an uncertifiable anchor is recorded and marked, not dropped: "
                f"{traversal_anchors}",
            )

            drive_content = "claim [E:\\elsewhere\\router.py:16]"
            write_response_snapshot(root, drive_content, "run-drive", session_id)
            drive_entry = evidence_store.record(
                root,
                "analyze",
                "drive anchor",
                session_id,
                {"summary": "drive"},
                paths["logs_dir"] / "run-drive" / "output.raw.md",
                drive_content,
            )
            drive_anchors = drive_entry.get("anchors") or []
            assert_true(
                len(drive_anchors) == 1
                and drive_anchors[0].get("file") == "E:\\elsewhere\\router.py",
                "a Windows drive-qualified anchor keeps its drive letter: "
                f"{drive_anchors}",
            )
            # The widening admits a drive letter and nothing else. A prose colon reads like
            # `name:line` to a pattern that stops requiring an extension, and one anchor
            # invented out of a ratio is a claim the reader is told was verified.
            from exoma.core.evidence import contract as evidence_contract
            from exoma.core.evidence.fact_store import _FILELINE

            for prose in ("a ratio 3:14 of runs", "at 09:30 today", "chapter 2:4"):
                assert_true(
                    not _FILELINE.search(prose),
                    f"prose carrying a colon is not an anchor: {prose!r}",
                )
            # One pattern, two readers. They lived in separate files and drifted apart once
            # already, silently — the same text has to yield the same anchors in both.
            bare = "dispatch happens in E:\\elsewhere\\router.py:16 and core/runtime/state.py:301"
            assert_true(
                evidence_contract.split_claim(bare)["refs"]
                == [m.group(0) for m in _FILELINE.finditer(bare)]
                == ["E:\\elsewhere\\router.py:16", "core/runtime/state.py:301"],
                f"the contract parser and the fact store read one pattern the same way: "
                f"{evidence_contract.split_claim(bare)['refs']}",
            )
            route_and_dot = "see [src/app/(dashboard)/dokumentasi/page.tsx:1] and [.git/HEAD:1]"
            assert_true(
                evidence_contract.split_claim(route_and_dot)["refs"]
                == ["src/app/(dashboard)/dokumentasi/page.tsx:1", ".git/HEAD:1"]
                and [m.group(0) for m in _FILELINE.finditer(route_and_dot)]
                == ["src/app/(dashboard)/dokumentasi/page.tsx:1", ".git/HEAD:1"],
                f"route-group parens and extensionless dotfiles are extracted as anchors: "
                f"{evidence_contract.split_claim(route_and_dot)['refs']}",
            )
            assert_true(
                evidence_contract.split_claim("a ratio 3:14 of runs")["refs"] == [],
                "and neither of them turns prose into an anchor",
            )
            import time as _time
            long_seg = "../" + "-".join(["evidence"] * 40) + "/missing_extension_and_line"
            long_slashes = "/".join(["seg"] * 80)
            t_start = _time.monotonic()
            assert_true(
                list(_FILELINE.finditer(long_seg)) == []
                and evidence_contract._REF_ATOM.match(long_slashes) is None
                and _time.monotonic() - t_start < 0.25,
                "anchor regexes must reject long non-matching inputs in linear time",
            )
        finally:
            outside.unlink(missing_ok=True)

        many = "\n".join(f"claim [src.py:{line}]" for line in range(1, 42))
        write_response_snapshot(root, many, "run-many", session_id)
        many_artifact = paths["logs_dir"] / "run-many" / "output.raw.md"
        many_entry = evidence_store.record(
            root,
            "analyze",
            "many anchors",
            session_id,
            {"summary": "many"},
            many_artifact,
            many,
        )
        assert_true(
            many_entry.get("anchors_complete") is False
            and evidence_store.find_fresh(root, "analyze", "many anchors") is None,
            "evidence with more anchors than the validation cap must never be reused",
        )

        first_artifact.write_text("tampered", encoding="utf-8")
        assert_true(
            evidence_store.find_fresh(
                root, "analyze", "same query", context=evidence_context
            )
            is None,
            "artifact hash mismatch must invalidate reuse",
        )
    finally:
        _shutil.rmtree(root, ignore_errors=True)

    # Watched-scope diff-intersection: parallel edits in unrelated dirs preserve reuse,
    # while non-cited edits/new files in watched dirs or branch switches invalidate reuse.
    import subprocess as _sub
    from exoma.utils import osutil as _osutil

    git_root = Path(tempfile.mkdtemp(prefix="evidence-watched-"))
    try:
        def _g(*args: str) -> None:
            res = _sub.run(
                ["git", *args], cwd=git_root, capture_output=True, text=True, **_osutil.hidden_run_kwargs()
            )
            assert_true(res.returncode == 0, f"git {args}: {res.stderr}")

        _g("init", "-b", "main")
        _g("config", "user.email", "test@example.invalid")
        _g("config", "user.name", "Exoma Test")
        _g("config", "core.autocrlf", "false")
        (git_root / "auth").mkdir()
        (git_root / "billing").mkdir()
        (git_root / "auth" / "login.py").write_text(
            "def login():\n    return True\n\ndef extra():\n    return 1\n", encoding="utf-8"
        )
        (git_root / "billing" / "pay.py").write_text("def pay():\n    return 2\n", encoding="utf-8")
        _g("add", ".")
        _g("commit", "-m", "init")

        sid = "watched-sid"
        auth_content = "AUTH [auth/login.py:1]"
        write_response_snapshot(git_root, auth_content, "run-auth", sid)
        auth_art = workflow_paths(git_root, sid)["logs_dir"] / "run-auth" / "output.raw.md"
        ctx = {"schema": 4, "branch": "main"}
        evidence_store.record(
            git_root, "analyze", "check login", sid, {"summary": "login"}, auth_art, auth_content, ctx
        )

        # Parallel edit + commit in billing/ does not invalidate auth/ evidence.
        (git_root / "billing" / "pay.py").write_text("def pay():\n    return 99\n", encoding="utf-8")
        _g("add", "billing/pay.py")
        _g("commit", "-m", "parallel billing commit")
        (git_root / "billing" / "dirty_wip.py").write_text("x = 1\n", encoding="utf-8")
        hit_details = evidence_store.lookup_with_details(git_root, "analyze", "check login", ctx)
        assert_true(
            hit_details["reason"] == "hit"
            and hit_details["reuse_classification"] == "exact_context_reuse",
            f"parallel feature edit/commit in unrelated dir keeps exact_context_reuse: {hit_details}",
        )

        # Non-cited line edit in watched file triggers context_changed even though anchor line 1 holds.
        (git_root / "auth" / "login.py").write_text(
            "def login():\n    return True\n\ndef extra():\n    return 999\n", encoding="utf-8"
        )
        changed_line = evidence_store.lookup_with_details(git_root, "analyze", "check login", ctx)
        assert_true(
            changed_line["reason"] == "context_changed"
            and changed_line["reuse_classification"] == "context_changed",
            f"non-cited edit inside watched file invalidates reuse: {changed_line}",
        )

        # Restore login.py, then add a new file inside watched dir auth/ -> context_changed.
        _g("checkout", "--", "auth/login.py")
        (git_root / "auth" / "new_guard.py").write_text("GUARD = True\n", encoding="utf-8")
        added_file = evidence_store.lookup_with_details(git_root, "analyze", "check login", ctx)
        assert_true(
            added_file["reason"] == "context_changed",
            f"new file in watched dir invalidates reuse: {added_file}",
        )
        (git_root / "auth" / "new_guard.py").unlink()

        # Branch switch triggers context_changed.
        _g("checkout", "-b", "feature/other")
        switched = evidence_store.lookup_with_details(git_root, "analyze", "check login", ctx)
        assert_true(
            switched["reason"] == "context_changed",
            f"branch switch invalidates reuse: {switched}",
        )
    finally:
        _shutil.rmtree(git_root, ignore_errors=True)
