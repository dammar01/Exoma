"""Verify honesty: unchecked files must not read as a pass, and the routing table
must decide what blocks — in both directions."""

import json
import os
import shutil
import tempfile
import threading
import time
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

def _check_scope_width() -> None:
    """The working tree's width is measured, scoped only when a plan declared a scope, and
    called wide past the ceiling rather than at it."""
    from exoma.core.evidence import quick_verify

    repo = Path(tempfile.mkdtemp(prefix="scope-width-"))
    git = ["git", "-c", "user.email=t@example.test", "-c", "user.name=t"]
    original_files = quick_verify.SCOPE_WIDE_FILES
    original_lines = quick_verify.SCOPE_WIDE_LINES
    try:
        assert_true(
            main.subprocess.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console()).returncode == 0,
            "scope width git init failed",
        )
        (repo / "src").mkdir()
        (repo / "src" / "a.py").write_text("one\ntwo\n", encoding="utf-8")
        main.subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, **no_console())
        committed = main.subprocess.run(
            [*git, "commit", "-q", "-m", "base"], cwd=repo, capture_output=True, text=True
        , **no_console())
        assert_true(committed.returncode == 0, f"scope width commit failed: {committed.stderr}")

        (repo / "src" / "a.py").write_text("one\nTWO\nthree\n", encoding="utf-8")  # +2 -1
        (repo / "notes.md").write_text("a\nb\nc\n", encoding="utf-8")  # untracked, +3

        unscoped = quick_verify.scope_width(repo, None)
        assert_true(
            unscoped["files"] == 2 and unscoped["lines"] == 6,
            f"tracked changes and untracked files are both measured: {unscoped}",
        )
        assert_true(
            unscoped["scope_declared"] is False and unscoped["outside_scope"] == [],
            f"with no plan scope, no file is accused of being unplanned: {unscoped}",
        )
        assert_true(unscoped["wide"] is False, f"two files is not wide: {unscoped}")

        scoped = quick_verify.scope_width(repo, ["src/", "  "])
        assert_true(
            scoped["scope_declared"] is True and scoped["outside_scope"] == ["notes.md"],
            f"only the file outside the declared scope is named: {scoped}",
        )
        backslash = quick_verify.scope_width(repo, ["SRC\\a.py", "notes.md"])
        assert_true(
            backslash["outside_scope"] == [],
            f"scope entries match case- and separator-insensitively: {backslash}",
        )

        quick_verify.SCOPE_WIDE_FILES = 2
        assert_true(
            quick_verify.scope_width(repo, None)["wide"] is False,
            "wide is past the file ceiling, not at it",
        )
        quick_verify.SCOPE_WIDE_FILES = 1
        assert_true(
            quick_verify.scope_width(repo, None)["wide"] is True,
            "more files than the ceiling reads as wide",
        )
        quick_verify.SCOPE_WIDE_FILES = original_files
        quick_verify.SCOPE_WIDE_LINES = 5
        assert_true(
            quick_verify.scope_width(repo, None)["wide"] is True,
            "more changed lines than the ceiling reads as wide on its own",
        )
        from unittest.mock import patch
        with patch.object(quick_verify, "_git_fields", return_value=([], "unavailable")):
            unknown = quick_verify.scope_width(repo, ["src/"])
        assert_true(unknown["measurement"] == "unknown" and unknown["files"] is None
                    and unknown["wide"] is None and unknown["outside_scope"] is None,
                    f"unavailable Git cannot certify a clean tree: {unknown}")
        with patch.object(quick_verify, "_git_fields", side_effect=[([], "unavailable"), (["notes.md"], None)]):
            partial = quick_verify.scope_width(repo, ["src/"])
        assert_true(partial["measurement"] == "partial" and partial["files"] is None
                    and partial["observed_files"] == 1,
                    f"partial observations remain visible without claiming complete totals: {partial}")
    finally:
        quick_verify.SCOPE_WIDE_FILES = original_files
        quick_verify.SCOPE_WIDE_LINES = original_lines
        shutil.rmtree(repo, ignore_errors=True)


def _check_non_ascii_changed_files() -> None:
    """Changed-file discovery and its line stats name a non-ASCII file as the file system
    spells it. Without `-z` Git quoted it (`"caf\\303\\251.py"`), and text mode decoded the
    rest in the locale's code page: the file was named by a path that does not exist."""
    import unicodedata

    from exoma.core.evidence import quick_verify

    repo = Path(tempfile.mkdtemp(prefix="quick-verify-utf8-"))
    git = ["git", "-c", "user.email=t@example.test", "-c", "user.name=t"]
    try:
        main.subprocess.run(["git", "init", "-q", str(repo)], capture_output=True, **no_console())
        (repo / "dir ü").mkdir()
        (repo / "dir ü" / "tracked é.py").write_text("one\n", encoding="utf-8")
        (repo / "old.py").write_text("a\nb\nc\nd\n", encoding="utf-8")
        main.subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, **no_console())
        committed = main.subprocess.run(
            [*git, "commit", "-q", "-m", "base"], cwd=repo, capture_output=True, **no_console())
        assert_true(committed.returncode == 0, "non-ASCII quick verify commit failed")
        (repo / "dir ü" / "tracked é.py").write_text("one\ntwo\n", encoding="utf-8")  # +1
        (repo / "café.py").write_text("x = 1\n", encoding="utf-8")  # untracked, +1
        main.subprocess.run(["git", "mv", "old.py", "naïve.py"], cwd=repo, capture_output=True, **no_console())

        nfc = lambda name: unicodedata.normalize("NFC", name)  # noqa: E731
        files = sorted(nfc(rel) for rel in quick_verify.changed_files(repo))
        assert_true(files == ["café.py", "dir ü/tracked é.py", "naïve.py", "old.py"]
                    or files == ["café.py", "dir ü/tracked é.py", "naïve.py"],
                    f"non-ASCII names are discovered unquoted: {files}")
        for rel in files:
            if rel != "old.py":
                assert_true((repo / rel).is_file(), f"a discovered name is a real file: {rel!r}")
        stats = {nfc(rel): counts for rel, counts in quick_verify.changed_file_stats(repo).items()}
        assert_true(stats.get("dir ü/tracked é.py") == (1, 0) and stats.get("café.py") == (1, 0)
                    and "naïve.py" in stats and not any("=>" in rel for rel in stats),
                    f"numstat keys a non-ASCII or renamed file by its current name: {stats}")
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def _test_quick_verify_gaps() -> None:
    """Unavailable, deleted, and name-check failures cannot produce a pass verdict."""
    import shutil as _shutil

    from exoma.core.evidence import quick_verify

    _check_scope_width()
    _check_non_ascii_changed_files()

    root = Path(tempfile.mkdtemp(prefix="quick-verify-"))
    original_discover = quick_verify._discover_changed_files
    original_which = quick_verify.shutil.which
    original_run = quick_verify._run
    try:
        (root / "sample.php").write_text("<?php echo 1;\n", encoding="utf-8")
        quick_verify._discover_changed_files = lambda _root: (["sample.php"], [])
        quick_verify.shutil.which = lambda _tool: None
        result = quick_verify.run(root, "verify-gaps")
        assert_true(
            result.get("meta", {}).get("verdict") == "incomplete",
            f"missing toolchain must be incomplete: {result}",
        )

        quick_verify._discover_changed_files = lambda _root: (["deleted.py"], [])
        result = quick_verify.run(root, "verify-deleted")
        assert_true(
            result.get("meta", {}).get("verdict") == "incomplete",
            f"deleted changed files must be incomplete: {result}",
        )

        (root / "names.py").write_text("print(missing_name)\n", encoding="utf-8")
        quick_verify._discover_changed_files = lambda _root: (["names.py"], [])
        quick_verify.shutil.which = lambda _tool: None
        result = quick_verify.run(root, "verify-name-tool-missing")
        assert_true(
            result.get("meta", {}).get("verdict") == "incomplete",
            f"missing Python name checker must be incomplete: {result}",
        )

        quick_verify.shutil.which = lambda _tool: "pyflakes"
        quick_verify._run = lambda _argv, _root: (3, "")
        result = quick_verify.run(root, "verify-name-tool-silent")
        report = result["meta"]["quick_verify"]
        assert_true(result["meta"]["verdict"] == "incomplete" and main._verify_exit_code("verify", result) == 2
                    and not report["passed"] and report["not_checked"][0]["file"] == "names.py"
                    and "pyflakes exited 3 without diagnostics" in result["content"],
                    f"a silent name checker failure must leave a visible verification gap: {result}")
        quick_verify._run = lambda _argv, _root: (0, "")
        result = quick_verify.run(root, "verify-names-clean")
        assert_true(result["meta"]["verdict"] == "pass" and result["meta"]["quick_verify"]["passed"] == ["names.py"],
                    "a clean checker can still pass without diagnostics")
        quick_verify._run = lambda _argv, _root: (1, "undefined name 'missing_name'")
        result = quick_verify.run(root, "verify-names")
        assert_true(
            result.get("meta", {}).get("verdict") == "fail",
            f"name findings must fail verification: {result}",
        )

        quick_verify._discover_changed_files = lambda _root: (
            [],
            ["git diff --name-only --: not a git repository"],
        )
        result = quick_verify.run(root, "verify-discovery-error")
        assert_true(
            result.get("meta", {}).get("verdict") == "incomplete"
            and result.get("meta", {}).get("discovery_errors"),
            f"change-discovery failures must be incomplete: {result}",
        )

        quick_verify._discover_changed_files = original_discover
        quick_verify._run = original_run
        quick_verify.shutil.which = original_which
        unborn = Path(tempfile.mkdtemp(prefix="quick-unborn-"))
        try:
            initialized = main.subprocess.run(
                ["git", "init", "-q", str(unborn)], capture_output=True, text=True
            , **no_console())
            assert_true(initialized.returncode == 0, "quick verify git init failed")
            (unborn / "staged.json").write_text('{"ok": true}\n', encoding="utf-8")
            staged = main.subprocess.run(
                ["git", "add", "staged.json"], cwd=unborn, capture_output=True, text=True
            , **no_console())
            assert_true(staged.returncode == 0, f"quick verify git add failed: {staged.stderr}")
            result = quick_verify.run(unborn, "verify-unborn-staged")
            assert_true(
                result.get("meta", {}).get("verdict") == "pass"
                and "staged.json" in result.get("meta", {}).get("quick_verify", {}).get("passed", []),
                f"unborn staged files must be verified: {result}",
            )
        finally:
            _shutil.rmtree(unborn, ignore_errors=True)
    finally:
        quick_verify._discover_changed_files = original_discover
        quick_verify.shutil.which = original_which
        quick_verify._run = original_run
        _shutil.rmtree(root, ignore_errors=True)


def _test_verification_routing() -> None:
    """A finding blocks because the table routes it there, not because of its heading.

    The table was applied one way. A note-class finding written into `blocking_findings`
    was flagged `finding_misrouted` and then counted as blocking anyway, so a run that had
    found nothing worth blocking still came back a failure — with the runtime naming a
    blocking finding it had just said belonged in notes.
    """
    from exoma.core.evidence.contract import validate_verification_contract

    def _report(section: str, finding: str) -> str:
        sections = {
            "blocking_findings": "- none",
            "escalations": "- none",
            "notes": "- none",
        }
        sections[section] = f"- {finding}"
        return (
            "[VERIFICATION]\n"
            "verdict: NEEDS FIX\n"
            f"blocking_findings:\n{sections['blocking_findings']}\n"
            f"escalations:\n{sections['escalations']}\n"
            f"notes:\n{sections['notes']}\n"
            "checks_run:\n- read the diff\n"
            "not_verified: none\n"
            "confidence: medium — read only\n"
        )

    # Golden outcomes for the pre-extraction policy, independent of the new ruleset.
    from exoma.core.evidence.contract import _expected_verification_section
    from exoma.core.evidence.e2e.normalize import _reviewer_sections

    blocking, escalation, note = "blocking_findings", "escalations", "notes"
    golden = (
        ("critical", "introduced", (blocking, blocking)),
        ("critical", "regression", (blocking, blocking)),
        ("critical", "pre_existing", (escalation, escalation)),
        ("critical", "unknown", (blocking, blocking)),
        ("high", "introduced", (blocking, blocking)),
        ("high", "regression", (blocking, blocking)),
        ("high", "pre_existing", (escalation, escalation)),
        ("high", "unknown", (blocking, blocking)),
        ("medium", "introduced", (note, escalation)),
        ("medium", "regression", (note, escalation)),
        ("medium", "pre_existing", (note, note)),
        ("medium", "unknown", (note, note)),
        ("low", "introduced", (note, escalation)),
        ("low", "regression", (note, escalation)),
        ("low", "pre_existing", (note, note)),
        ("low", "unknown", (note, note)),
    )
    for severity, origin, outcomes in golden:
        for scope, expected in zip(("in_scope", "out_of_scope"), outcomes):
            tags = {"severity": severity, "origin": origin, "scope_relation": scope}
            finding = (f"severity: {severity} | origin: {origin} | scope_relation: {scope}"
                       " — golden finding [app/main.py:1]")
            assert_true(_expected_verification_section(tags) == expected, f"routing changed for {tags}")
            report = _report(expected, finding)
            if expected != blocking:
                report = report.replace("verdict: NEEDS FIX", "verdict: DONE")
            assessed = validate_verification_contract(report)
            assert_true(assessed["verdict"] == ("fail" if expected == blocking else "pass")
                        and not assessed["warnings"], f"contract changed for {tags}: {assessed}")
            normalized = _reviewer_sections(_report("notes", finding))
            assert_true(len(normalized[expected]) == 1, f"E2E routing changed for {tags}: {normalized}")

    note_class = (
        "severity: low | origin: introduced | scope_relation: in_scope — naming drift "
        "[core/executor.py:808]"
    )
    demoted = validate_verification_contract(_report("blocking_findings", note_class))
    assert_true(
        demoted["blocking_findings"] == 0
        and any(w["kind"] == "finding_misrouted" for w in demoted["warnings"]),
        f"a note-class finding filed under blocking must not count as blocking: {demoted}",
    )

    # The other direction is what keeps this fail-closed and must not move.
    blocking_class = (
        "severity: critical | origin: introduced | scope_relation: in_scope — data loss "
        "[core/executor.py:808]"
    )
    promoted = validate_verification_contract(_report("notes", blocking_class))
    assert_true(
        promoted["blocking_findings"] == 1 and promoted["verdict"] == "fail",
        f"a blocking-class finding filed under notes must still block: {promoted}",
    )

    # Tags the table cannot read are no argument for ignoring the section they sit in.
    untagged = validate_verification_contract(
        _report("blocking_findings", "something is wrong [core/executor.py:808]")
    )
    assert_true(
        untagged["blocking_findings"] == 1
        and any(w["kind"] == "invalid_finding_tags" for w in untagged["warnings"]),
        f"an unroutable finding in blocking_findings must keep blocking: {untagged}",
    )


def _test_empty_section_is_not_a_finding() -> None:
    """An empty section holds nothing — not the heading that follows it.

    `_section_items` matched the heading with `\\s*` after the colon, and `\\s` includes the
    newline. Under re.MULTILINE that walked off the end of the heading line: a section with
    nothing under it swallowed the blank line and captured the NEXT heading, so
    `blocking_findings:` came back holding one item, the literal string "escalations:".

    That is exactly the shape a CLEAN verify has, so the phantom item collided with
    `verdict: DONE` and every honest pass was returned as `fail` — naming a blocking
    finding that was a section header. Two real delegated verifies failed that way before
    the cause was found, which is why this pins the parse and the verdict, not just one.

    The only spelling the parser accepted was a literal `- none` line, so that path is
    asserted here too: it is what most reports use, and loosening the heading match must
    not quietly change it.
    """
    from exoma.core.evidence.contract import _section_items, validate_verification_contract

    note = (
        "severity: low | origin: introduced | scope_relation: in_scope — checked "
        "[core/executor.py:808]"
    )

    def _report(blocking: str, escalations: str, not_verified: str = "none") -> str:
        return (
            "[VERIFICATION]\n"
            "verdict: DONE\n"
            f"blocking_findings:{blocking}\n"
            f"escalations:{escalations}\n"
            f"notes:\n- {note}\n"
            "checks_run:\n- read the diff\n"
            f"not_verified: {not_verified}\n"
            "confidence: high — read the diff\n"
        )

    empty = _report("\n", "\n")
    assert_true(
        _section_items(empty, "blocking_findings") == [],
        "an empty section must not absorb the heading that follows it: "
        f"{_section_items(empty, 'blocking_findings')}",
    )
    assert_true(
        _section_items(empty, "escalations") == [],
        "the same holds one heading further down, where the bug repeated",
    )
    assert_true(
        len(_section_items(empty, "notes")) == 1,
        "a section that does have an item still yields exactly that item",
    )

    assessed = validate_verification_contract(empty)
    assert_true(
        assessed["blocking_findings"] == 0
        and not any(w["kind"] == "verdict_mismatch" for w in assessed["warnings"]),
        f"an empty section is not a blocking finding and cannot conflict: {assessed}",
    )
    # Still not a pass: an empty section is ambiguous between "found nothing" and "did not
    # fill this in", and the contract answers that with `- none`. Only the phantom finding
    # was the bug — the demand for an explicit answer is the rule.
    assert_true(
        assessed["verdict"] == "incomplete"
        and any(w["kind"] == "empty_section" for w in assessed["warnings"]),
        f"an unanswered section stays incomplete rather than passing: {assessed}",
    )

    spelled_out = validate_verification_contract(_report("\n- none", "\n- none"))
    assert_true(
        spelled_out["verdict"] == "pass"
        and spelled_out["blocking_findings"] == 0
        and not spelled_out["warnings"],
        f"an explicit none is still the clean pass it was: {spelled_out}",
    )

    # The inline form shares the heading regex; it is the reason the match cannot simply
    # stop at the end of the heading word.
    inline = validate_verification_contract(
        _report("\n- none", "\n- none", not_verified="none")
    )
    assert_true(
        inline["verdict"] == "pass",
        f"`not_verified: none` on the heading line still parses: {inline}",
    )
    padded = _report("   \n", "\n").replace("notes:", "  notes:  ")
    assert_true(
        len(_section_items(padded, "notes")) == 1,
        "indentation and trailing spaces around a heading stay tolerated",
    )

    # The other spellings agents write for "nothing found". Each used to read as an
    # untagged blocking finding, so a clean DONE came back `fail` (CASE-009).
    for clean in (
        "none.",
        "None; all clean",
        "none (checked core/evidence/contract.py:590 and its callers, clean)",
        "none - semua bersih",
        "none - clean",
        "none: nothing blocking",
        "(none)",
        "none (tidak ada blocking findings)",
        "tidak ada",
        "Tidak ada temuan",
        "no blocking findings",
        "nothing to report",
        "none (checked hooks and telemetry)",
        "none (clean)",
        "none (checked src/pkg.py:1, clean)",
    ):
        verdict = validate_verification_contract(_report(f"\n- {clean}", f"\n- {clean}"))
        assert_true(
            verdict["verdict"] == "pass" and verdict["blocking_findings"] == 0,
            f"`- {clean}` says nothing was found and must stay a clean pass: {verdict}",
        )
    # And what must still be a finding: a sentinel word running into a claim, a note that
    # carries tags, or a phrase that only starts like one.
    for finding in (
        "none of the callers handle a missing token",
        "none; severity: high | origin: introduced | scope_relation: in_scope",
        "tidak ada validasi untuk input kosong",
        "no check on the empty path",
        "nothing stops a second writer",
        # A note after a separator must end clean and name no problem.
        "none - caller X fails",
        "none; caller X fails, rest clean",
        "none - see below",
        # A blocklist of problem words lost to each of these in review; only a closed list
        # of neutral phrases may follow a separator; parentheses are bounded too.
        "none - issue in caller X, clean",
        "none - defect found, clean",
        "none - concern remains, clean",
        "none; all inspected paths are clean",
        "none (caller X fails)",
        "none (checked hooks and telemetry; caller X fails)",
        "none (checked hooks and telemetry, clean; caller X fails)",
        "none (clean)\n  caller X fails [fixture.py:1]",
        "none (checked the retry path)\n  and the timeout path fails",
        "none (checked the retry path)\n  and the timeout path\n  caller X fails",
    ):
        verdict = validate_verification_contract(_report(f"\n- {finding}", "\n- none"))
        assert_true(
            verdict["verdict"] == "fail" and verdict["blocking_findings"] == 1,
            f"`- {finding}` is a claim, not an empty section, and keeps blocking: {verdict}",
        )

    # Inline items obey the same continuation and section boundaries as bullet items.
    bounded = _report(" none\n  caller X fails [fixture.py:1]", " none")
    assert_true(
        _section_items(bounded, "blocking_findings") == ["none\n  caller X fails [fixture.py:1]"]
        and _section_items(bounded, "escalations") == ["none"],
        "keep inline continuation text without absorbing the next section",
    )
    assert_true(validate_verification_contract(bounded)["verdict"] == "fail",
                "an inline none cannot discard a continuation finding")

    # The browser reviewer's normalizer reads the same sentinel; it must not keep as a
    # finding what the validator above now drops.
    from exoma.core.evidence.contract import _NONE_ITEM

    assert_true(
        not _NONE_ITEM.fullmatch("none - clean\ncaller X fails"),
        "a separator sentinel cannot hide a finding on the next line",
    )

    from exoma.core.evidence.e2e.normalize import _reviewer_sections

    reviewed = _reviewer_sections(_report("\n- none; all clean", "\n- tidak ada"))
    assert_true(
        not reviewed.get("blocking_findings") and not reviewed.get("escalations"),
        f"the E2E normalizer drops the same sentinels as the validator: {reviewed}",
    )
    # Both parsers classify the complete item, not just its first line.
    hidden = _reviewer_sections(_report("\n- none - clean\n  caller X fails on retry", "\n- none"))
    assert_true(
        len(hidden.get("blocking_findings") or []) == 1,
        f"`none - clean` followed by a continuation line is kept as an item: {hidden}",
    )
    plain = _reviewer_sections(_report("\n- none (checked the retry path)\n  and the timeout path", "\n- none"))
    assert_true(
        not plain.get("blocking_findings"),
        f"the whole bounded checked-target continuation stays empty: {plain}",
    )
    assert_true(
        validate_verification_contract(_report("\n- none (checked the retry path)\n  and the timeout path", "\n- none"))["verdict"] == "pass",
        "validator and normalizer agree on the supported neutral continuation",
    )
    for finding in (
        "none (caller X fails)",
        "none (checked hooks and telemetry; caller X fails)",
        "none\n  caller X fails [fixture.py:1]",
        "none (checked the retry path)\n  and the timeout path fails",
    ):
        normalized = _reviewer_sections(_report(f"\n- {finding}", "\n- none"))
        assert_true(normalized["blocking_findings"] == [finding],
                    f"normalizer preserves the entire finding: {normalized}")
    tagged = "none\n  [severity:high] [origin:introduced] [scope_relation:in_scope]"
    late_tags = _report("\n- none", f"\n- {tagged}")
    normalized = _reviewer_sections(late_tags)
    assert_true(
        validate_verification_contract(late_tags)["verdict"] == "fail"
        and normalized["blocking_findings"] == [tagged] and not normalized["escalations"],
        "tags on a continuation survive section parsing and route consistently",
    )
    # Sentinel-looking first lines never discard a continuation finding.
    for first in ("none.", "(none).", "none!", "no findings", "nothing found", "tidak ada", "none (severity: high)"):
        kept = _reviewer_sections(_report(f"\n- {first}\n  caller X fails on retry", "\n- none"))
        assert_true(
            len(kept.get("blocking_findings") or []) == 1,
            f"`{first}` followed by a continuation line is kept as an item: {kept}",
        )
