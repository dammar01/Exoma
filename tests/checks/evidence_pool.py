"""The session evidence pool: earlier answers feed the next command, and only honestly.

Driven through `Executor.execute` with a scripted provider, because the promises are about
the whole call: the provider still runs, the sidecar holds what the prompt names, and an
answer whose code changed under it is never served again.
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from exoma.core.evidence import evidence_pool, evidence_store, fact_store, file_snapshot
from exoma.core.provider.executor import Executor
from exoma.core.runtime.state import ensure_workflow_workspace
from exoma.core.workspace.workspace_paths import JSON_INDENT, workflow_paths

from tests.checks.support import assert_true, no_console

SESSION = "pool-session"


def _answer(claim: str, *, durable: str | None = None, confidence: str = "high") -> str:
    return (
        "[EVIDENCE]\n"
        f"confidence: {confidence}\n"
        "grounded:\n"
        f"- {claim}\n"
        + (f"durable_facts:\n- {durable}\n" if durable else "")
        + "assumptions: none\n"
        "dependencies: none\n"
        "dependents: none\n"
        "external: none\n"
        "scope_covered:\n"
        "- app.py\n"
        "scope_not_covered: none\n"
        "implications: none\n"
        "uncertainties: none\n"
        "[DIGEST]\n"
        "summary: read it.\n"
        "key_findings:\n"
        "- found it\n"
        "evidence_basis: grounded\n"
        "risk_level: low\n"
        "recommended_next_action: none\n"
        f"confidence: {confidence}\n"
    )


class _Provider:
    """Answers with one text; `during` runs while the call is in flight."""

    def __init__(self, content: str, during=None) -> None:
        self.content = content
        self.during = during
        self.prompts: list[str] = []

    def run(self, prompt, session, model=None, work_dir=None) -> dict:
        self.prompts.append(prompt)
        if self.during:
            self.during()
        return {"ok": True, "content": self.content, "meta": {"provider_session_id": "ses_pool"}}


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True, **no_console(),
    )


def _project(base: Path, name: str, *, git: bool = True) -> Path:
    root = base / name
    root.mkdir()
    (root / "app.py").write_text("def one():\n    return 1\n\n\ndef two():\n    return 2\n", encoding="utf-8")
    ensure_workflow_workspace(root, os.getenv("AGENT_PATH"))
    if git:
        (root / ".gitignore").write_text(".workflow/\n", encoding="utf-8")
        _git(root, "init", "-q", "-b", "main")
        _git(root, "add", "app.py", ".gitignore")
        _git(root, "commit", "-q", "-m", "init")
    return root


def _call(root: Path, command: str, task: str, provider: _Provider, *, session: str = SESSION, **kwargs) -> dict:
    result = Executor(adapter=provider).execute(
        command, task, {"session_id": session, "provider_session_id": "ses_pool"}, str(root), **kwargs
    )
    assert_true(result.get("ok"), f"{command} must succeed: {result}")
    return result


def _sidecar(root: Path, session: str = SESSION) -> list[dict]:
    path = workflow_paths(root, session)["runtime_dir"] / evidence_pool.SIDECAR_NAME
    return json.loads(path.read_text(encoding="utf-8"))


ONE = "`one` returns the constant 1 for every caller [app.py:2]"
TWO = "`two` returns the constant 2 for every caller [app.py:6]"


def _feeds_the_next_command(base: Path) -> None:
    root = _project(base, "feeds")
    first = _Provider(_answer(ONE))
    _call(root, "analyze", "what does one do", first)
    assert_true("prior_evidence" not in first.prompts[0] and _sidecar(root) == [],
                "the first command of a session has no pool, and says nothing about one")

    echo = "[invariant] " + ONE
    second = _Provider(_answer(TWO, durable=echo))
    result = _call(root, "plan", "plan a change to two", second)
    pool = _sidecar(root)
    assert_true(len(second.prompts) == 1, "a pool never replaces the provider call")
    assert_true("prior_evidence.json" in second.prompts[0] and "UNVERIFIED LEADS" in second.prompts[0],
                f"the prompt names the sidecar as leads: {second.prompts[0][:600]}")
    assert_true([(e["command"], e["grounded"], e["confidence"]) for e in pool] == [("analyze", [ONE], "high")],
                f"plan receives what analyze found: {pool}")
    assert_true(result["meta"]["prior_evidence"]["evidence_ids"] == [pool[0]["evidence_id"]],
                f"the result says what it was given: {result['meta'].get('prior_evidence')}")
    assert_true(result["evidence_ref"]["reused"] is False, "a pooled call is fresh evidence, not a reuse")
    assert_true(all("one" not in f["claim"] for f in fact_store._load_facts(root)),
                "a pool claim repeated as a durable fact is an echo, not a new fact")
    assert_true(result["meta"]["facts"]["ingest_rejected_echo"] == 1
                and result["meta"]["facts"]["ingest_duplicates"] == 0,
                f"the result counts the echo: {result['meta']['facts']}")

    rows = [json.loads(line) for line in
            (workflow_paths(root)["data_dir"] / "knowledge_attribution.jsonl").read_text(encoding="utf-8").splitlines()]
    items = [i for r in rows for i in r.get("items") or [] if i.get("source_origin") == evidence_pool.SOURCE_ORIGIN]
    assert_true(len(items) == 1 and items[0]["injected"] and items[0]["used"] is False,
                f"one attribution item, not used: the answer cites another line: {items}")

    third = _Provider(_answer(TWO))
    _call(root, "explore", "where is two", third)
    assert_true([e["command"] for e in _sidecar(root)] == ["plan", "analyze"], "multi-round: newest first")

    # The pool must not enter the exact-reuse key, or it would end every exact hit.
    repeat = _Provider(_answer(TWO))
    hit = _call(root, "explore", "where is two", repeat)
    assert_true(not repeat.prompts and hit["evidence_ref"]["reused"] is True,
                "an identical repeat is still served without a provider call")

    other = _Provider(_answer(TWO))
    _call(root, "plan", "another session plans", other, session="other-session")
    assert_true(_sidecar(root, "other-session") == [] and "prior_evidence" not in other.prompts[0],
                "the pool belongs to one session")
    fresh = _Provider(_answer(TWO))
    _call(root, "plan", "no reuse wanted", fresh, allow_reuse=False)
    assert_true(_sidecar(root) == [] and "prior_evidence" not in fresh.prompts[0],
                "disabling reuse disables the pool")


def _state_decides(base: Path) -> None:
    root = _project(base, "state")
    _call(root, "analyze", "what does one do", _Provider(_answer(ONE)))
    state = evidence_pool.capture_state(root)
    assert_true(len(evidence_pool.select(root, SESSION, state)) == 1, "an unchanged tree keeps the pool")

    (root / "unrelated.txt").write_text("new\n", encoding="utf-8")
    assert_true(evidence_pool.select(root, SESSION, evidence_pool.capture_state(root)) == [],
                "any Git-visible change empties the pool")
    (root / "unrelated.txt").unlink()
    assert_true(len(evidence_pool.select(root, SESSION, evidence_pool.capture_state(root))) == 1,
                "the same content again is the same state")

    _git(root, "checkout", "-q", "-b", "feature")
    assert_true(evidence_pool.select(root, SESSION, evidence_pool.capture_state(root)) == [],
                "another branch with identical files is another state")
    _git(root, "checkout", "-q", "--detach")
    detached = evidence_pool.capture_state(root)
    assert_true(detached and detached["branch"].startswith("detached:"), f"a detached HEAD is named by commit: {detached}")

    plain = _project(base, "plain", git=False)
    if evidence_pool.capture_state(plain) is None:  # a temp dir inside a checkout has a Git state
        _call(plain, "analyze", "what does one do", _Provider(_answer(ONE)))
        _call(plain, "plan", "plan it", _Provider(_answer(TWO)))
        assert_true(_sidecar(plain) == [], "no Git, no pool")
        repeat = _Provider(_answer(ONE))
        _call(plain, "analyze", "what does one do", repeat)
        assert_true(not repeat.prompts, "exact reuse without Git works as before")


def _edit_during_the_run_is_never_served(base: Path) -> None:
    root = _project(base, "racing")

    def edit() -> None:
        (root / "app.py").write_text("def one():\n    return 100\n\n\ndef two():\n    return 2\n", encoding="utf-8")

    answer = _answer(ONE, durable="[invariant] `one` always returns the constant 1 [app.py:2]")
    result = _call(root, "analyze", "what does one do", _Provider(answer, during=edit))
    assert_true(fact_store._load_facts(root) == [] and result["meta"].get("facts_ingested") == 0,
                f"a claim about the old code must not become a fact anchored to the new line: "
                f"{fact_store._load_facts(root)}")
    assert_true(result["meta"].get("state_changed_during_run") is True, f"the result says so: {result['meta']}")
    again = _Provider(_answer("`one` returns 100 [app.py:2]"))
    _call(root, "analyze", "what does one do", again)
    assert_true(len(again.prompts) == 1,
                "an answer about the old code must not be certified by hashes taken after the edit")
    assert_true(_sidecar(root) == [], "nor may it enter the pool")


def _reused(root: Path, claim: str, during=None) -> tuple[dict, bool]:
    """Ask twice, with `during` running inside the first call. (first result, second was reused)"""
    first = _call(root, "analyze", "what does it do", _Provider(_answer(claim), during=during))
    again = _Provider(_answer(claim))
    _call(root, "analyze", "what does it do", again)
    return first, not again.prompts


def _edits_git_cannot_see(base: Path) -> None:
    """The guard holds for a cited file whatever Git knows about it."""
    old, new = "def one():\n    return 1\n", "def one():\n    return 100\n"

    plain = _project(base, "plain-racing", git=False)
    ignored = _project(base, "ignored")
    (ignored / ".gitignore").write_text(".workflow/\nlocal/\n", encoding="utf-8")
    (ignored / "local").mkdir()
    (ignored / "local" / "gen.py").write_text(old, encoding="utf-8")
    nested = _project(base, "nested")
    (nested / "sub").mkdir()
    (nested / "sub" / "lib.py").write_text(old, encoding="utf-8")
    _git(nested / "sub", "init", "-q", "-b", "main")
    _git(nested / "sub", "add", "lib.py")
    _git(nested / "sub", "commit", "-q", "-m", "init")
    _git(nested, "add", "sub")
    _git(nested, "commit", "-q", "-m", "sub")

    for root, file in ((plain, "app.py"), (ignored, "local/gen.py"), (nested, "sub/lib.py")):
        claim = f"`one` returns the constant 1 for every caller [{file}:2]"
        first, reused = _reused(root, claim)
        assert_true(reused and "state_changed_during_run" not in first["meta"],
                    f"{file}: an untouched file is still reused: {first['meta']}")
        shutil.rmtree(root / ".workflow" / "data")

        def edit(path=root / file) -> None:
            stamp = path.stat()
            path.write_text(new, encoding="utf-8")
            # An editor or a copy may restore the time; the size still tells.
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        first, reused = _reused(root, claim, during=edit)
        assert_true(first["meta"].get("state_changed_during_run") is True and not reused,
                    f"{file}: an answer about the old code must not be served again: {first['meta']}")
        assert_true(first["meta"].get("facts_ingested") == 0, "and no fact is learned from it")

    # Too many files to snapshot: Git alone decides, and without Git nothing can vouch.
    for name, git in (("many-git", True), ("many-plain", False)):
        root = _project(base, name, git=git)
        with patch.object(file_snapshot, "MAX_FILES", 1):
            vouched = evidence_pool.capture_state(root) is not None
            _first, reused = _reused(root, ONE)
        assert_true(reused is vouched, f"{name}: reuse needs something that saw the code hold still")


def _snapshot_rules(base: Path) -> None:
    root = base / "snapshot"
    (root / "pkg").mkdir(parents=True)
    (root / ".workflow" / "data").mkdir(parents=True)
    (root / ".venv" / "lib").mkdir(parents=True)
    skipped = [".workflow/data/log.txt", ".venv/lib/dep.py"]
    for name in ("pkg/mod.py", ".workflow/config.json", *skipped):
        (root / name).write_text("one\n", encoding="utf-8")
    before = file_snapshot.capture(root)

    def changed(*cited: str, seeds=()) -> bool:
        return file_snapshot.compare(root, before, cited, seeds)[0]

    assert_true(not changed("pkg/mod.py", "mod.py", str(root / "pkg" / "mod.py"), ".workflow/config.json"),
                "an unchanged file is unchanged however it is cited")
    assert_true(not changed("nowhere.py", "../outside.py"), "a citation of nothing says nothing")
    assert_true(file_snapshot.compare(root, before, ["pkg/mod.py", *skipped]) == (False, skipped),
                "a file the snapshot skipped is not vouched for, which is not the same as changed")
    assert_true(not changed(seeds=[".workflow/data/log.txt"]), "a skipped lead is not a citation")
    (root / "fresh.py").write_text("new\n", encoding="utf-8")
    assert_true(changed("fresh.py"), "a file created during the call was not there to be read")
    assert_true(changed("fresh.py", *skipped) and changed(*skipped, "fresh.py"), "a proven change outweighs the unknown")
    (root / "pkg" / "mod.py").write_text("longer\n", encoding="utf-8")
    if (root / "PKG" / "Mod.py").exists():
        # macOS: the file system ignores case, but `normcase` does not fold it there.
        with patch.object(file_snapshot, "_key", lambda rel: rel):
            exact = file_snapshot.capture(root)
            assert_true(not file_snapshot.compare(root, exact, ["PKG/Mod.py"])[0],
                        "another spelling of an unchanged file is that file")
            (root / "pkg" / "mod.py").write_text("longer still\n", encoding="utf-8")
            assert_true(file_snapshot.compare(root, exact, ["PKG/Mod.py"])[0], "and its edit is seen")
    assert_true(changed("mod.py") and changed(seeds=["pkg/mod.py"]), "a short citation and a lead both see the edit")
    (root / "pkg" / "mod.py").unlink()
    assert_true(changed("pkg/mod.py"), "a deleted file changed")

    (root / "a.py").write_text("a\n", encoding="utf-8")
    (root / "b.py").write_text("b\n", encoding="utf-8")
    try:
        (root / "link.py").symlink_to("a.py")
        (root / "linked").symlink_to("pkg", target_is_directory=True)
    except OSError:
        return  # Windows without the symlink privilege
    (root / "pkg" / "mod.py").write_text("one\n", encoding="utf-8")
    before = file_snapshot.capture(root)
    assert_true(not changed("link.py", "linked/mod.py"), "links that hold still are unchanged")
    (root / "link.py").unlink()
    (root / "link.py").symlink_to("b.py")
    assert_true(changed("link.py"), "a link pointed at another old file changed")

    # Python before 3.13 raises RuntimeError, not OSError, when it resolves a loop.
    (root / "loop").symlink_to("loop")
    before = file_snapshot.capture(root)
    assert_true(not changed("loop/mod.py", seeds=["loop/mod.py"]), "a link loop names no file and stops nothing")


def _skipped_files_cost_only_their_claims(base: Path) -> None:
    """A citation nobody can vouch for is left out; the rest of the answer still counts."""
    root = _project(base, "skipped")
    (root / ".gitignore").write_text(".workflow/\n.venv/\n", encoding="utf-8")
    (root / ".venv" / "lib").mkdir(parents=True)
    (root / ".venv" / "lib" / "dep.py").write_text("LIMIT = 40\n", encoding="utf-8")
    dep = "`LIMIT` is forty in the installed package [.venv/lib/dep.py:1]"
    mixed = _answer(f"{ONE}\n- {dep}", durable=f"[invariant] {TWO}\n- [config] {dep}")

    first = _call(root, "analyze", "what does it do", _Provider(mixed))
    assert_true("state_changed_during_run" not in first["meta"]
                and first["meta"]["unvouched_files"] == [".venv/lib/dep.py"],
                f"nothing changed, and the result names what is not vouched for: {first['meta']}")
    assert_true([f["line"] for f in fact_store._load_facts(root)] == [6]
                and first["meta"]["facts"]["ingest_rejected_unvouched"] == 1,
                f"only the project fact is learned: {fact_store._load_facts(root)} {first['meta']['facts']}")
    _call(root, "plan", "plan it", _Provider(_answer(TWO)))
    assert_true([e["grounded"] for e in _sidecar(root)] == [[ONE]], f"only the project claim is served: {_sidecar(root)}")
    again = _Provider(mixed)
    _call(root, "analyze", "what does it do", again)
    assert_true(len(again.prompts) == 1, "the whole answer is not served again: part of it is unproven")

    def edit() -> None:
        (root / "app.py").write_text("def one():\n    return 100\n\n\ndef two():\n    return 2\n", encoding="utf-8")

    changed = _call(root, "analyze", "asked while editing", _Provider(mixed, during=edit))
    assert_true(changed["meta"].get("state_changed_during_run") is True and "unvouched_files" not in changed["meta"],
                f"a proven change still refuses the whole answer: {changed['meta']}")


def _same_code_same_answer(base: Path) -> None:
    """An identical question is served again while the code is the same, whatever was learned since."""
    def fill(root: Path) -> str:
        (root / "many.py").write_text("\n".join(f"value_{i} = {i}" for i in range(1, 60)) + "\n", encoding="utf-8")
        return "\n- ".join(f"value_{i} holds {i} [many.py:{i}]" for i in range(1, 51))

    def ask(root: Path, answer: str, **kwargs) -> tuple[dict, bool]:
        provider = _Provider(answer)
        result = _call(root, "analyze", "what does many hold", provider, **kwargs)
        return result, not provider.prompts

    def learn(root: Path, claim: str = "`value_9` in many holds nine [many.py:9]") -> None:
        fact_store.ingest(root, f"durable_facts:\n- [invariant] {claim}\n", "learner")

    root = _project(base, "same-code")
    many = _answer(fill(root))
    learn(root)
    assert_true(not ask(root, many)[1], "the first answer is asked for")
    learn(root, "`many` holds one value a line [many.py:1]")
    result, reused = ask(root, many)
    assert_true(reused and result["evidence_ref"]["reused"] is True and result["evidence_ref"]["anchors"] == 50
                and result["meta"]["reuse_match"] == "same_state",
                f"new facts and more than 40 anchors do not cost a second call: {result['meta']}")
    assert_true(not ask(root, many, allow_reuse=False)[1], "asking for a fresh answer still gets one")

    # A fact the answer was given, judged differently since.
    facts = fact_store._load_facts(root)
    for fact in facts:
        fact["lifecycle"]["status"] = fact_store.STATUS_QUARANTINED
    fact_store._save_facts(root, facts)
    assert_true(not ask(root, many)[1], "an answer built on a fact now quarantined is not served")

    _git(root, "checkout", "-q", "-b", "other")
    assert_true(not ask(root, many)[1], "another branch is another question")
    assert_true(ask(root, many)[1], "and has its own answer")
    (root / "app.py").write_text("changed = 1\n", encoding="utf-8")
    assert_true(not ask(root, many)[1], "any Git-visible edit ends it")

    # A cited file Git does not see is compared by content.
    hidden = _project(base, "same-hidden")
    (hidden / ".gitignore").write_text(".workflow/\nlocal/\n", encoding="utf-8")
    (hidden / "local").mkdir()
    (hidden / "local" / "gen.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    answer = _answer(fill(hidden) + "\n- `a` is one here [local/gen.py:1]")
    ask(hidden, answer)
    assert_true(ask(hidden, answer)[1], "control: an untouched ignored file")
    (hidden / "local" / "gen.py").write_text("a = 1\nb = 3\n", encoding="utf-8")
    assert_true(not ask(hidden, answer)[1], "an edit of a cited ignored file ends it, on any line")

    # So is a file the call was only pointed at, however many others are watched.
    led = _project(base, "same-led")
    (led / ".gitignore").write_text(".workflow/\nlocal/\n", encoding="utf-8")
    (led / "local").mkdir()
    (led / "local" / "zz.py").write_text("c = 1\nd = 2\n", encoding="utf-8")
    learn(led, "`one` follows the generated default [local/zz.py:1]")
    question = "what does `one` do"
    with patch.object(evidence_store, "_MAX_WATCHED_PATHS", 1):
        _call(led, "analyze", question, _Provider(_answer(ONE)))
    learn(led, "`one` is the first function [app.py:1]")  # the exact query no longer matches
    row = evidence_store.load_rows(led)[-1]
    find = lambda: evidence_store._same_state_entry(led, [row], row["same_state"]["key"], evidence_pool.capture_state(led))
    assert_true(find() is not None, "control: the fact's file is untouched")
    (led / "local" / "zz.py").write_text("c = 1\nd = 3\n", encoding="utf-8")
    assert_true(find() is None, "an edit of an ignored file behind a served fact ends it")

    # The newest answer is the one that counts, also when it cannot be served itself.
    replaced = _project(base, "same-replaced")
    many = _answer(fill(replaced))
    ask(replaced, many)
    ask(replaced, _answer(f"{ONE}\n- gone [nowhere.py:1]"), allow_reuse=False)
    assert_true(not ask(replaced, many)[1], "an answer that was replaced does not come back")

    plain = _project(base, "same-plain", git=False)
    if evidence_pool.capture_state(plain) is None:
        many = _answer(fill(plain))
        ask(plain, many)
        assert_true(not ask(plain, many)[1], "without Git nothing says the code is the same")

    # Rows written before this rule have no key for it.
    old = _project(base, "same-old")
    many = _answer(fill(old))
    ask(old, many)
    rows = evidence_store.load_rows(old)
    for row in rows:
        row.pop("same_state", None)
    evidence_store._save(old, rows)
    assert_true(not ask(old, many)[1], "an older row is only served by the exact rule")


def _bounds_and_quality(base: Path) -> None:
    root = _project(base, "bounds")
    lines = "\n".join(f"value_{i} = {i}" for i in range(1, 200)) + "\n"
    (root / "many.py").write_text(lines, encoding="utf-8")
    state = evidence_pool.capture_state(root)

    def store(name: str, content: str, command: str = "analyze") -> None:
        from exoma.core.evidence.runtime_io import write_response_snapshot

        write_response_snapshot(root, content, name, SESSION)
        evidence_store.record(
            root, command, name, SESSION, {"summary": name, "confidence": "low"},
            workflow_paths(root, SESSION)["logs_dir"] / name / "output.raw.md", content, state=state,
        )

    many = "\n- ".join(f"value_{i} holds {i} [many.py:{i}]" for i in range(1, 100))
    store("run-many", _answer(many))
    row = evidence_store.load_rows(root)[-1]
    assert_true(row["anchors_complete"] is False, "more than 40 anchors: exact reuse refuses the row")
    entry = evidence_pool.select(root, SESSION, state)[0]
    assert_true(len(entry["grounded"]) == 99 and entry["omitted_claims"] == 0 and entry["confidence"] == "low",
                f"the pool takes it whole and passes its confidence on: {len(entry['grounded'])}")

    small = evidence_pool.select(root, SESSION, state, max_bytes=2000)
    assert_true(0 < len(small[0]["grounded"]) < 99 and small[0]["omitted_claims"] == 99 - len(small[0]["grounded"])
                and len(json.dumps(small, indent=JSON_INDENT)) <= 2000,
                f"claims are cut whole, counted, and within the byte limit: {small}")

    huge = "value_1 " + "x" * 3000 + " [many.py:1]"
    store("run-huge", _answer(huge + "\n- value_2 holds 2 [many.py:2]"))
    fitted = evidence_pool.select(root, SESSION, state, max_bytes=2000)
    assert_true([e["task"] for e in fitted] == ["run-huge", "run-many"]
                and fitted[0]["grounded"] == ["value_2 holds 2 [many.py:2]"] and fitted[0]["omitted_claims"] == 1,
                f"one oversized claim is left out and counted; it does not empty the pool: {fitted}")
    rows = evidence_store.load_rows(root)
    evidence_store._save(root, rows[:-1])

    store("run-half", _answer("value_3 [many.py:3]\n- gone [nowhere.py:1]\n- gone too [nowhere.py:2]"))
    rows = evidence_store.load_rows(root)
    rows[-1]["digest"]["confidence"] = "high"
    evidence_store._save(root, rows)
    assert_true(evidence_pool.select(root, SESSION, state)[0]["confidence"] != "high",
                "confidence is capped by unresolvable anchors, as the user was shown it")
    evidence_store._save(root, rows[:-1])

    store("run-missing", _answer("invented [nowhere.py:9]"))
    store("run-cut", "[EVIDENCE]\ngrounded:\n- `one` [app.py:2]\n")
    store("run-verify", _answer(ONE), command="verify")
    assert_true([e["task"] for e in evidence_pool.select(root, SESSION, state)] == ["run-many"],
                "unresolvable claims, a cut answer and other commands stay out")
    for i in range(4):
        store(f"run-{i}", _answer(ONE))
    assert_true([e["task"] for e in evidence_pool.select(root, SESSION, state)] == ["run-3", "run-2", "run-1"],
                "at most three entries, newest first")
    artifact = workflow_paths(root, SESSION)["logs_dir"] / "run-3" / "output.raw.md"
    artifact.write_text("tampered", encoding="utf-8")
    assert_true([e["task"] for e in evidence_pool.select(root, SESSION, state)] == ["run-2", "run-1", "run-0"],
                "an artifact that no longer matches its hash is skipped")


def _index_rows(root: Path) -> list[dict]:
    path = workflow_paths(root)["data_dir"] / "evidence.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _a_moved_project_keeps_its_index(base: Path) -> None:
    """Rows of the old location are not served in the new one, and not erased by it either."""
    root = _project(base, "home")
    _call(root, "analyze", "what does one do", _Provider(_answer(ONE)))
    row = _index_rows(root)[0]

    away = base / "away"
    root.rename(away)
    asked = _Provider(_answer(ONE))
    _call(away, "analyze", "what does one do", asked)
    rows = _index_rows(away)
    assert_true(len(asked.prompts) == 1, "an artifact outside this data directory is never served")
    assert_true(len(rows) == 2 and rows[0] == row, f"the lookup kept the old row as it was: {rows}")

    away.rename(root)
    back = _Provider(_answer(ONE))
    _call(root, "analyze", "what does one do", back)
    assert_true(not back.prompts, "moved back, the first answer is served again")

    # Another OS's spelling of a path is not legacy; a mutable or incomplete row is.
    foreign = [{**row, "artifact_path": path} for path in (
        "Z:\\old\\.workflow\\data\\sessions\\s\\logs\\r\\output.raw.md",
        "/mnt/z/old/.workflow/data/sessions/s/logs/r/output.raw.md")]
    legacy = [{**row, "artifact_path": str(Path(row["artifact_path"]).with_name("response.last.md"))},
              {**row, "artifact_path": None}, {**row, "artifact_hash": None}]
    index = workflow_paths(root)["data_dir"] / "evidence.jsonl"
    index.write_text("".join(json.dumps(r) + "\n" for r in [*foreign, *legacy, row]), encoding="utf-8")
    hit = evidence_store.find_fresh(root, "analyze", "nothing asked this")
    assert_true(hit is None and _index_rows(root) == [*foreign, row],
                f"only rows nothing can ever serve are dropped: {_index_rows(root)}")

    # A deleted artifact keeps its row, and is asked again.
    Path(row["artifact_path"]).unlink()
    gone = _Provider(_answer(ONE))
    _call(root, "analyze", "what does one do", gone)
    assert_true(len(gone.prompts) == 1 and row in _index_rows(root), "a missing artifact is stale, not legacy")


def _snapshot_only_when_the_provider_runs(base: Path) -> None:
    root = _project(base, "snapshot-cost")
    taken: list[Path] = []
    capture = file_snapshot.capture

    def counted(project_root):
        taken.append(project_root)
        return capture(project_root)

    seen: list[int] = []
    with patch.object(file_snapshot, "capture", counted):
        _call(root, "analyze", "what does one do", _Provider(_answer(ONE), during=lambda: seen.append(len(taken))))
        assert_true(seen == [1] and len(taken) == 1, f"one snapshot, taken before the provider starts: {seen}")
        again = _Provider(_answer(ONE))
        _call(root, "analyze", "what does one do", again)
        assert_true(not again.prompts and len(taken) == 1, "a reused answer does not walk the project")
        _call(root, "analyze", "what does one do", _Provider(_answer(ONE), during=lambda: seen.append(len(taken))),
              allow_reuse=False)
        assert_true(seen == [1, 2] and len(taken) == 2, f"without reuse the snapshot is still taken first: {seen}")


def _test_evidence_pool() -> None:
    base = Path(tempfile.mkdtemp(prefix="evidence-pool-"))
    try:
        _feeds_the_next_command(base)
        _state_decides(base)
        _edit_during_the_run_is_never_served(base)
        _edits_git_cannot_see(base)
        _snapshot_rules(base)
        _skipped_files_cost_only_their_claims(base)
        _same_code_same_answer(base)
        _bounds_and_quality(base)
        _a_moved_project_keeps_its_index(base)
        _snapshot_only_when_the_provider_runs(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
