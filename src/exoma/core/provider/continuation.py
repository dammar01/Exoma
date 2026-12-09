"""Deciding whether a reply stopped short, and asking for the rest of it."""

import re

from exoma.core.evidence.contract import (
    _SECTION_HEAD,
    STRUCTURAL_KINDS,
    contract_warnings,
    digest_split,
    digest_trim_point,
    readable_claims,
    validate_verification_contract,
)
from exoma.core.provider.result_prep import unreachable_readable_paths


# Markers that say the reply is evidence rather than conversation. Kept as one list so the
# gap detector and the failure path below cannot drift apart.
_EVIDENCE_MARKERS = (
    "[evidence]",
    "[digest]",
    "[exploration result]",
    "entry_points",
    "grounded:",
    "assumptions:",
    "scope_covered",
)

# Verify warnings that describe the SHAPE of the reply, not its findings. A run that
# emitted a complete [VERIFICATION] block and honestly declared INCOMPLETE is finished
# work and must never be re-prompted; one missing the fields never got there.
_VERIFY_SHAPE_KINDS = {
    "missing_fields",
    "empty_section",
    "checks_missing",
    "invalid_confidence",
    "invalid_finding_tags",
    "verdict_mismatch",
}

# `finding_misrouted` is deliberately NOT here. The router already moves a blocking-class
# finding into the verdict on its own, so nothing is lost by leaving it where the agent
# put it — and a re-prompt would only offer it the chance to retract a true finding.
# Both name the sentinel. Without it, an entry that only said nothing was found came back
# as a finding the agent was told neither to remove nor to leave untagged — so it got tags,
# and the verdict was moved to match it: a clean verify turned into a fail (CASE-009).
_VERIFY_WANT_BY_KIND = {
    "invalid_finding_tags": (
        "the same findings again, each opening line carrying severity, origin and "
        "scope_relation — no new findings, no removals; an entry that only says nothing "
        "was found is not a finding: write it as exactly `- none`, without tags"
    ),
    "verdict_mismatch": (
        "the verdict line alone, made consistent with the blocking_findings you already "
        "reported — change the verdict, not the findings; but if an entry under "
        "blocking_findings only says nothing was found, write it as exactly `- none` and "
        "keep the verdict"
    ),
}


def _contract_gap(command: str, role: str, result, *, project_root=None) -> dict | None:
    """Did the reply stop before the contract, or is it simply not evidence?

    Distinct from a failed call, and distinct from a refusal. The observed case: the
    second agent reads every file, then hits its own context ceiling and hands back a
    work-state summary ending in "continue if you have next steps" — real work done,
    contract never emitted. Treating that as failure throws away a completed read and
    sends the user to /.local for evidence that already exists.

    Returns None when there is nothing to continue: a failed call, a shape that is
    already correct, or a verdict the agent reached deliberately.
    """
    if not isinstance(result, dict) or not result.get("ok"):
        return None
    content = result.get("content") or ""
    meta = result.get("meta") or {}

    if command == "verify":
        if meta.get("mode") == "quick" or "quick_verify" in meta:
            return None
        assessment = validate_verification_contract(content)
        shape = [
            warning
            for warning in assessment.get("warnings") or []
            if warning.get("kind") in _VERIFY_SHAPE_KINDS
        ]
        if not shape:
            return None
        kinds = {warning.get("kind") for warning in shape}
        # A block that arrived whole but tagged wrong needs a correction, not a rewrite:
        # asking for the whole thing again invites the agent to redo the reading too.
        narrow = [_VERIFY_WANT_BY_KIND[kind] for kind in sorted(kinds) if kind in _VERIFY_WANT_BY_KIND]
        if narrow and len(narrow) == len(kinds):
            wants = " and ".join(narrow)
            reason = "verification contract emitted but malformed"
        else:
            wants = (
                "the full [VERIFICATION] block — verdict, blocking_findings, "
                "escalations, notes, checks_run, not_verified, confidence — "
                "followed by [DIGEST]"
            )
            reason = "verification contract fields absent"
        return {
            "reason": reason,
            "missing": [warning.get("detail") for warning in shape],
            "wants": wants,
        }

    if role in ("exploration", "reasoning"):
        body = content.lower()
        if not any(marker in body for marker in _EVIDENCE_MARKERS):
            return {
                "reason": "no evidence contract in the reply",
                "missing": ["none of the evidence section markers are present"],
                "wants": "the normal [EVIDENCE] block followed by [DIGEST]",
            }
        damaged = [
            issue["kind"]
            for issue in contract_warnings(command, content)
            if issue["kind"] in STRUCTURAL_KINDS
        ]
        false_unreachable = (
            unreachable_readable_paths(project_root, content)
            if project_root is not None
            else []
        )
        claims = readable_claims(content)
        if false_unreachable:
            return {
                "reason": "readable project files marked in_scope_unreachable",
                "missing": [f"uninspected readable files: {', '.join(false_unreachable[:5])}"],
                "wants": "full inspection of those readable project files and complete [EVIDENCE] + [DIGEST] blocks",
                "complete_task": True,
            }
        if damaged:
            # Shallow early stop (< 2 grounded claims) needs task completion, not a digest patch.
            if len(claims) < 2:
                return {
                    "reason": "reply ended before its digest",
                    "missing": damaged,
                    "wants": "full completion of the task (inspecting remaining files in scope) with complete [EVIDENCE] + [DIGEST] blocks",
                    "complete_task": True,
                }
            return {
                "reason": "reply ended before its digest",
                "missing": damaged,
                "wants": "the missing [DIGEST] block",
            }
    return None

# How much of the first reply the digest trim may discard before the cut is read as a
# mis-hit rather than a trim. A digest that belongs to this reply sits at its END, so
# trimming it costs a tail; a cut that takes half the body found something else.
_MIN_BODY_RETENTION = 0.5

# Sections that state what is still OPEN rather than what was found. A follow-up that
# writes one re-states it for the run as a whole, so its version replaces the first
# reply's: carrying the first's forward would keep a file the follow-up went on to read
# listed as unreachable, and the merge would be judged incomplete for it. A follow-up
# that leaves one out has not re-stated it, so the first reply's version stays: dropping
# it made the merged answer read more certain than either reply was.
_SUPERSEDED_SECTIONS = frozenset({"scope_not_covered", "uncertainties", "assumptions"})

# An `[EVIDENCE]` block opens on a line of its own; the marker inside a sentence is a mention.
# The line may carry a Markdown heading prefix (`## [EVIDENCE]`) and a parenthetical or a
# colon after the marker (`[EVIDENCE] (continued)`); anything else on the line is prose.
_EVIDENCE_HEADER = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?\[EVIDENCE\](?:[ \t]*\([^()\r\n]*\))?[ \t]*:?[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)

# The sentinel a section carries when it holds nothing.
_NONE_BULLETS = frozenset({"- none", "- (none)"})


def _section_blocks(text: str) -> tuple[list[str], list[tuple[str, str, list[str]]]]:
    """Lines before the first `name:` heading, then (name, heading line, lines) per heading."""
    lead: list[str] = []
    blocks: list[tuple[str, str, list[str]]] = []
    for line in text.splitlines():
        head = _SECTION_HEAD.match(line)
        if head:
            blocks.append((head.group(1).lower(), line, []))
        elif blocks:
            blocks[-1][2].append(line)
        else:
            lead.append(line)
    return lead, blocks


def _union_sections(first: str, retry: str) -> str:
    """The follow-up's text, with the first reply's findings carried into its sections.

    The follow-up is the base: its lead (`confidence:`, `summary:`) and every line it wrote
    stay as written. Each finding section gains the first reply's bullet lines it does not
    already hold, and a finding section only the first reply had is kept whole. Only
    bullets are carried because only bullets are read as claims (`contract._section`);
    the first reply's field lines (`evidence_basis:`, `risk_level:`) would contradict the
    follow-up's own.
    """
    _, first_blocks = _section_blocks(first)
    retry_lead, retry_blocks = _section_blocks(retry)
    first_bullets: dict[str, list[str]] = {}
    for name, _, lines in first_blocks:
        # The first reply's "- none" said nothing was found in what it had read; carried
        # beside what the follow-up went on to find, it would contradict the section.
        first_bullets.setdefault(name, []).extend(
            line
            for line in lines
            if line.strip().startswith("-") and line.strip().lower() not in _NONE_BULLETS
        )
    out = list(retry_lead)
    retry_names = {name for name, _, _ in retry_blocks}
    for name, heading, lines in retry_blocks:
        carried: list[str] = []
        if name not in _SUPERSEDED_SECTIONS:
            present = {line.strip() for line in lines if line.strip()}
            carried = [line for line in first_bullets.get(name, []) if line.strip() not in present]
            if carried:
                # "- none" from the follow-up is not true of a section that now has findings.
                lines = [line for line in lines if line.strip().lower() not in _NONE_BULLETS]
        out.append(heading)
        out.extend(carried)
        out.extend(lines)
    for name, heading, lines in first_blocks:
        # A section the follow-up left out is carried whole, the open-state ones included:
        # only a follow-up that wrote the section has superseded it.
        if name in retry_names:
            continue
        retry_names.add(name)
        out.append(heading)
        out.extend(first_bullets.get(name, []))
    return "\n".join(out).strip()


def _merge_task_completion(first: str, retry: str) -> str:
    """Join a task-completing follow-up with the reply it completes, section by section.

    The follow-up to a reply that skipped readable files (or stopped after one claim) is
    asked to finish the task, and it answers with a whole [EVIDENCE] + [DIGEST] that holds
    only what it went on to read: "everything in my previous reply still stands". Taking
    it alone, as a full re-send, discarded every finding of the first reply while the run
    still reported the two as merged. Concatenating instead leaves two of every heading,
    and the contract reads only the first of each. So the two are unioned per section,
    the evidence body and the digest each on their own.
    """
    # The first reply is cut where its own digest begins, and only where that tail is a
    # digest: a `[DIGEST]` it merely quoted on a line of its own is followed by evidence
    # sections, and cutting there would carry them as digest fields instead of findings.
    cut = digest_trim_point(first)
    first_body, first_digest = (first, "") if cut is None else (first[:cut], first[cut:])
    retry_parts = digest_split(retry)
    retry_body, retry_digest = retry_parts if retry_parts is not None else (retry, "")
    body = _union_sections(first_body, retry_body)
    if retry_parts is None:
        return body
    digest = _union_sections(first_digest, retry_digest)
    return f"{body}\n\n[DIGEST]\n{digest}"


def _merge_continuation(
    first: str | None, retry: str | None, *, complete_task: bool = False
) -> str:
    """Keep the work from the first reply and the contract block from the second.

    The continuation prompt asks for the missing block ONLY, so the follow-up comes back
    carrying a digest and little else. Swapping it in wholesale threw away the evidence the
    run had already paid for: artifacts landed holding a digest and zero anchors while the
    body that earned them was discarded, and the reader was left summarising a summary.

    A follow-up that answers with an `[EVIDENCE]` block of its own is a contract of its
    own, whether it was asked to finish the task (`complete_task`) or only for a missing
    block, and is joined section by section. `complete_task` is kept for callers; the
    header decides.
    """
    first = (first or "").strip()
    retry = (retry or "").strip()
    if not first:
        return retry
    if not retry:
        return first
    if _EVIDENCE_HEADER.search(retry):
        # Sections dedupe identical lines, so a follow-up that re-sent the whole answer
        # merges to itself. The head test below cannot be trusted for such a follow-up:
        # nearly every reply opens with the same `[EVIDENCE]` and confidence lines, and
        # taking that for a re-send replaced a first reply's findings with a delta. Only
        # a standalone header counts: a verify reply that names the marker in a sentence
        # is not an evidence block.
        return _merge_task_completion(first, retry)
    # An agent that ignored "do NOT redo it" and re-sent the whole answer supersedes the
    # first reply outright; concatenating there would duplicate every section.
    head = "\n".join(first.splitlines()[:3]).strip()
    if head and head in retry:
        return retry
    lower_retry = retry.lower()
    if "[evidence]" in lower_retry and "[digest]" in lower_retry:
        return retry
    # Everything past the digest header is digest anyway, so the body is what precedes it
    # and the truncated header the first reply stopped inside has to go: left in place it
    # sits in front of the complete block behind it, and the contract reads the shadow.
    #
    # Two things narrow that cut. `digest_split` anchors to a standalone HEADER and takes
    # the LAST one, so a marker named mid-sentence no longer counts as the start of a
    # section. The retention floor catches what that still cannot: a quotation that happens
    # to sit alone on its line. A task ABOUT this contract names "[DIGEST]" in its findings
    # as a matter of course, and cutting there discarded every section that followed the
    # mention — an artifact then indexed, and its anchors counted, from what survived.
    if digest_split(retry) is not None:
        cut = digest_trim_point(first)
        if cut is not None:
            trimmed = first[:cut].rstrip()
            if len(trimmed) >= len(first) * _MIN_BODY_RETENTION:
                first = trimmed
    if not first:
        return retry
    return f"{first}\n\n{retry}"

# Enough to name every missing field several times over; far short of the argv budget
# the recovery call has to fit.
_MISSING_CHARS = 800


def _continuation_prompt(command: str, gap: dict) -> str:
    """Ask for the missing part only — the work itself already happened."""
    missing = "; ".join(str(item) for item in gap.get("missing") or []) or "unknown"
    # Bounded because this text is quoted FROM the reply that failed, so its size is set by
    # the provider rather than by us — a malformed tag can carry a paragraph. This prompt is
    # argv on opencode like any other, and an oversized one costs the recovery itself: the
    # adapter refuses the call that existed to rescue the run.
    if len(missing) > _MISSING_CHARS:
        missing = missing[:_MISSING_CHARS] + f" …(+{len(missing) - _MISSING_CHARS} chars)"
    if gap.get("complete_task"):
        return (
            f"Your previous reply for this {command} call stopped short or skipped readable "
            f"files: {gap['reason']} ({missing}).\n"
            "Verified findings already in this session still count. Do NOT redo what you "
            "already verified — finish reading the remaining uninspected files/items (without "
            "truncating reads) and reply with "
            f"{gap['wants']}."
        )
    return (
        f"Your previous reply for this {command} call stopped before the required "
        f"output: {gap['reason']} ({missing}).\n"
        "The work you already did in this session still counts. Do NOT redo it and do "
        "NOT start over.\n"
        f"Reply with {gap['wants']}, built from what you already found. If some part is "
        "genuinely unverified, say so in the field it belongs to rather than omitting "
        "the field."
    )
