"""Choosing which promoted knowledge a delegated call should see, and whether it applies.

Two questions the pack keeps apart, and so does this module:

    validity      is the claim still true in production?          -> verify.py
    applicability is it safe to describe the branch in hand?      -> here

They come apart on any feature branch. Knowledge verified on main stays true of main
while the branch under the developer's hands deliberately changes it, and a retrieval
layer that only asked the first question would hand the agent a confident, correct,
irrelevant answer.

Divergence is resolved per document, never globally. A branch that rewrites
authentication says nothing about payment, and blanking every document because one of
them is under construction throws away the knowledge the session most likely needs.
"""

import json
import re
from pathlib import Path

from exoma.core.evidence.fact_store import MIN_RELEVANCE_SCORE, relevance
from exoma.core.knowledge import schema, store, verify
from exoma.utils import git

APPLICABLE = "applicable"
EXCLUDED = "excluded"
NEEDS_BRANCH_VERIFICATION = "needs_branch_verification"

# Same shape as the fact shortlist: a handful of leads, not a library. The sidecar is a
# starting point for an agent that can still read the code, and a long list buys
# breadth at the cost of the agent treating it as the answer.
DEFAULT_LIMIT = 3


def _score(doc: dict, task: str) -> tuple[float, int]:
    """(weighted score, identifier hits) of one document for one task.

    The fact store's `relevance`, applied to the document's own vocabulary with its
    anchored paths as the path text — matched rather than improved past it: two
    selectors with different ideas of relevance would make the facts and the knowledge
    in one prompt disagree about what the task is.
    """
    text = " ".join(
        [
            str(doc.get("id", "")).replace("-", " "),
            str(doc.get("title", "")),
            str(doc.get("summary", "")),
            " ".join(
                str(c.get("statement", "")) for c in (doc.get("claims") or []) if isinstance(c, dict)
            ),
        ]
    )
    paths = " ".join(str(p) for p in (doc.get("anchors", {}) or {}).get("paths", []) or [])
    return relevance(task, text, paths)


def _with_link_targets(project_root: Path, paths: list) -> set[str]:
    """Anchored paths plus the in-project target of each one reached through a symlink.

    An edit lands on the target, never on the link: Git reports the target as changed
    and the alias as clean, so comparing aliases alone called a document applicable while
    its cited file had moved under it. Paths are only resolved here, never read; a path
    that leaves the project or cannot be resolved contributes itself alone.
    """
    anchored = {p for p in paths if isinstance(p, str) and p}
    try:
        root = Path(project_root).resolve()
    except (OSError, RuntimeError, ValueError):
        return anchored
    targets: set[str] = set()
    for path in anchored:
        relative = Path(path.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            continue
        try:
            resolved = (root / relative).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved.is_relative_to(root):
            target = resolved.relative_to(root).as_posix()
            if target != relative.as_posix():
                targets.add(target)
    return anchored | targets


def applicability(
    project_root: Path,
    doc: dict,
    *,
    branch: str | None,
    production_ref: str,
    comparison: dict | None = None,
) -> dict:
    """Whether this document may describe the current branch, and which claims survive.

    Order follows the pack's pseudo-policy: an explicit exclusion wins over a diff. A
    developer who wrote down "this branch reworks auth" knows something the diff cannot
    show — that the change is intended and incomplete — and that statement should not be
    overridden by a file that happens not to be touched yet.
    """
    exclusions = (doc.get("applicability") or {}).get("excluded_branches") or []
    excluded_claims: list[str] = []
    for exclusion in exclusions:
        if not isinstance(exclusion, dict):
            continue
        pattern = exclusion.get("pattern")
        if branch is None or not isinstance(pattern, str) or not store.matches_branch(pattern, branch):
            continue
        affected = exclusion.get("affected_claims")
        if not affected:
            return {
                "status": EXCLUDED,
                "reason": f"branch excluded: {exclusion.get('reason')}",
                "excluded_claims": [],
            }
        excluded_claims.extend(str(c) for c in affected)

    changed = comparison.get("paths") if comparison is not None else git.changed_paths(project_root, production_ref)
    if changed is None:
        # Could not compare. Reporting "applicable" here would assert something the
        # repository never confirmed, on the branch where being wrong matters most.
        return {
            "status": NEEDS_BRANCH_VERIFICATION,
            "reason": f"cannot compare {production_ref} with the index and working tree",
            "excluded_claims": sorted(set(excluded_claims)),
        }

    anchored = _with_link_targets(project_root, (doc.get("anchors") or {}).get("paths") or [])
    overlap = sorted(anchored & changed)
    if not overlap:
        return {
            "status": APPLICABLE,
            "reason": "commit, index and working tree leave this document's anchored paths unchanged",
            "excluded_claims": sorted(set(excluded_claims)),
        }
    return {
        "status": NEEDS_BRANCH_VERIFICATION,
        "reason": f"commit, index or working tree changes anchored path(s): {', '.join(overlap)}",
        "excluded_claims": sorted(set(excluded_claims)),
    }


def load_relevant(
    project_root: Path,
    task: str,
    *,
    production_ref: str,
    limit: int = DEFAULT_LIMIT,
    trace: list[dict] | None = None,
    max_chars: int = 0,
) -> list[dict]:
    """The knowledge entries worth putting in front of a delegated call.

    Documents that are excluded outright are dropped rather than shipped with a warning:
    a sidecar entry the agent is told to ignore still spends context and still invites
    being used. `trace`, when given, captures considered/rejected/injected items with
    branch, head, freshness, applicability, and estimated token cost without altering the
    returned entry structure or `knowledge_fingerprint`.

    `max_chars` > 0 budgets the serialized entries in rank order. Claims are kept in
    order until the next one would not fit; the rest of that document and every later
    one are dropped whole and traced `rejected_over_limit`. Trimming happens here, before
    the caller fingerprints the entries, so the reuse hash matches what the agent read.
    """
    doc_ids = store.list_docs(project_root)
    if not doc_ids:
        return []

    branch = git.current_branch(project_root)
    head = git.head_commit(project_root)
    worktree = {"paths": git.changed_paths(project_root)}
    comparison = {"paths": git.changed_paths(project_root, production_ref)}
    cache: dict = {}
    scored: list[tuple[tuple, dict, dict]] = []
    for doc_id in doc_ids:
        loaded = store.load(project_root, doc_id)
        doc = loaded.get("doc")
        if not loaded.get("ok") or not isinstance(doc, dict):
            if trace is not None:
                trace.append({
                    "knowledge_id": f"knowledge:{doc_id}",
                    "source_origin": "promoted_knowledge",
                    "decision": "invalid_schema",
                    "retrieval_reason": "load_failed",
                    "branch": branch,
                    "commit": head,
                    "injected": False,
                })
            continue
        if schema.validate(doc):
            if trace is not None:
                trace.append({
                    "knowledge_id": f"knowledge:{doc.get('id') or doc_id}",
                    "source_origin": "promoted_knowledge",
                    "decision": "invalid_schema",
                    "retrieval_reason": "schema_validation_failed",
                    "branch": branch,
                    "commit": head,
                    "injected": False,
                })
            continue
        verdict = applicability(
            project_root, doc, branch=branch, production_ref=production_ref, comparison=comparison
        )
        verified_commit = (doc.get("production") or {}).get("verified_commit")
        if verdict["status"] == EXCLUDED:
            if trace is not None:
                trace.append({
                    "knowledge_id": f"knowledge:{doc.get('id')}",
                    "source_origin": "promoted_knowledge",
                    "decision": "excluded_branch",
                    "retrieval_reason": verdict["reason"],
                    "applicability": EXCLUDED,
                    "source_version": production_ref,
                    "branch": branch,
                    "commit": verified_commit or head,
                    "injected": False,
                    "token_cost": len(json.dumps(doc.get("claims") or [], ensure_ascii=False)) // 4,
                })
            continue
        excluded = set(verdict["excluded_claims"])
        claims = []
        retained = []
        for claim in doc.get("claims") or []:
            if not isinstance(claim, dict):
                continue
            cid = claim.get("id")
            if cid in excluded:
                if trace is not None:
                    trace.append({
                        "knowledge_id": f"knowledge:{doc.get('id')}#{cid}",
                        "source_origin": "promoted_knowledge",
                        "decision": "excluded_branch",
                        "retrieval_reason": verdict["reason"],
                        "applicability": EXCLUDED,
                        "source_version": production_ref,
                        "branch": branch,
                        "commit": verified_commit or head,
                        "injected": False,
                        "token_cost": len(json.dumps(claim, ensure_ascii=False)) // 4,
                    })
                continue
            freshness = verify.verify_claim(
                project_root, claim, head=head, verified_commit=verified_commit,
                cache=cache, worktree=worktree,
            )
            if freshness["status"] in (verify.SOURCE_MISSING, verify.NEEDS_VERIFICATION):
                if trace is not None:
                    trace.append({
                        "knowledge_id": f"knowledge:{doc.get('id')}#{cid}",
                        "source_origin": "promoted_knowledge",
                        "decision": "rejected_stale",
                        "retrieval_reason": f"claim_freshness:{freshness['status']}",
                        "applicability": verdict["status"],
                        "freshness": freshness["status"],
                        "source_version": production_ref,
                        "branch": branch,
                        "commit": verified_commit or head,
                        "injected": False,
                        "token_cost": len(json.dumps(claim, ensure_ascii=False)) // 4,
                    })
                continue
            retained.append(claim)
            sources = [s for s in claim.get("sources") or [] if isinstance(s, dict)]
            claims.append({
                "id": cid,
                "type": claim.get("type"),
                "statement": claim.get("statement"),
                "freshness": freshness["status"],
                "sources": [
                    f"{s.get('path')}:{checked.get('line', (s.get('lines') or {}).get('start'))}"
                    for s, checked in zip(sources, freshness["sources"])
                    if s.get("type") == "code"
                ],
            })
        if not claims:
            if trace is not None:
                trace.append({
                    "knowledge_id": f"knowledge:{doc.get('id')}",
                    "source_origin": "promoted_knowledge",
                    "decision": "rejected_stale",
                    "retrieval_reason": "no_fresh_claims",
                    "applicability": verdict["status"],
                    "freshness": verify.NEEDS_VERIFICATION,
                    "source_version": production_ref,
                    "branch": branch,
                    "commit": verified_commit or head,
                    "injected": False,
                    "token_cost": 0,
                })
            continue
        # The original summary may describe excluded/stale claims. Only surviving
        # statements may influence ranking or ride the knowledge sidecar.
        summary = " ".join(str(c.get("statement", "")) for c in retained)
        score, id_hits = _score({**doc, "summary": summary, "claims": retained}, task)
        if score < MIN_RELEVANCE_SCORE:
            if trace is not None:
                for raw_claim, formatted_claim in zip(retained, claims):
                    claim_eids = [
                        eid
                        for src in (raw_claim.get("sources") or [])
                        if isinstance(src, dict)
                        for eid in (src.get("evidence_ids") or [])
                        if isinstance(eid, str) and eid
                    ]
                    cid = formatted_claim.get("id")
                    kid = f"knowledge:{doc.get('id')}#{cid}" if cid else f"knowledge:{doc.get('id')}"
                    trace.append({
                        "knowledge_id": kid,
                        "source_origin": "promoted_knowledge",
                        "decision": "rejected_irrelevant",
                        "retrieval_reason": f"score<{MIN_RELEVANCE_SCORE}",
                        "applicability": verdict["status"],
                        "freshness": formatted_claim.get("freshness"),
                        "source_version": production_ref,
                        "branch": branch,
                        "commit": verified_commit or head,
                        "injected": False,
                        "token_cost": len(json.dumps(formatted_claim, ensure_ascii=False)) // 4,
                        "score": round(score, 3),
                        "evidence_id": claim_eids[0] if claim_eids else None,
                        "evidence_ids": list(dict.fromkeys(claim_eids)),
                    })
            continue
        entry = {
            "id": doc.get("id"),
            "title": doc.get("title"),
            "summary": summary,
            "applicability": verdict["status"],
            "applicability_reason": verdict["reason"],
            "verified_commit": verified_commit,
            "claims": claims,
        }
        scored.append(
            (
                (-score, -id_hits, str(doc.get("id"))),
                entry,
                {"score": round(score, 3), "id_hits": id_hits, "retained": retained},
            )
        )

    scored.sort(key=lambda pair: pair[0])
    selected = scored[:limit]
    over_budget: list[tuple[tuple, dict, dict]] = []
    if max_chars > 0:
        selected, over_budget = _apply_char_budget(selected, max_chars)
    if trace is not None:
        def _emit_claim_traces(entry: dict, meta: dict, *, decision: str, injected: bool) -> None:
            retained_claims = meta.get("retained") or []
            entry_claims = entry.get("claims") or []
            reason = (
                f"score={meta['score']},id_hits={meta['id_hits']};{entry['applicability_reason']}"
                if injected
                else f"rank>{limit},score={meta['score']}"
            )
            for idx, c in enumerate(entry_claims):
                raw_c = retained_claims[idx] if idx < len(retained_claims) else {}
                claim_eids = list(
                    dict.fromkeys(
                        eid
                        for src in (raw_c.get("sources") or [])
                        if isinstance(src, dict)
                        for eid in (src.get("evidence_ids") or [])
                        if isinstance(eid, str) and eid
                    )
                )
                cid = c.get("id")
                kid = f"knowledge:{entry['id']}#{cid}" if cid else f"knowledge:{entry['id']}"
                trace.append({
                    "knowledge_id": kid,
                    "source_origin": "promoted_knowledge",
                    "decision": decision,
                    "retrieval_reason": reason,
                    "applicability": entry["applicability"],
                    "freshness": c.get("freshness"),
                    "source_version": production_ref,
                    "branch": branch,
                    "commit": entry.get("verified_commit") or head,
                    "injected": injected,
                    "token_cost": len(json.dumps(c, ensure_ascii=False)) // 4,
                    "score": meta["score"],
                    "sources": list(c.get("sources") or []),
                    "statement": str(c.get("statement") or ""),
                    "evidence_id": claim_eids[0] if claim_eids else None,
                    "evidence_ids": claim_eids,
                })

        for _, entry, meta in selected:
            _emit_claim_traces(entry, meta, decision="injected", injected=True)
        for _, entry, meta in over_budget + scored[limit:]:
            _emit_claim_traces(entry, meta, decision="rejected_over_limit", injected=False)
    return [entry for _score_value, entry, _meta in selected]


def _apply_char_budget(
    selected: list[tuple[tuple, dict, dict]], max_chars: int
) -> tuple[list[tuple[tuple, dict, dict]], list[tuple[tuple, dict, dict]]]:
    """Split ranked entries into what fits `max_chars` (serialized) and what does not.

    A document's frame (everything but its claims) must fit before any of its claims do;
    claims then go in order while they fit. The first claim that does not fit closes the
    budget: it, the rest of its document, and every later document are returned as
    dropped, with `retained` kept parallel to `claims` for the trace.
    """
    kept: list[tuple[tuple, dict, dict]] = []
    dropped: list[tuple[tuple, dict, dict]] = []
    remaining = max_chars
    closed = False
    for rank, entry, meta in selected:
        claims = list(entry.get("claims") or [])
        retained = list(meta.get("retained") or [])
        if closed:
            dropped.append((rank, entry, meta))
            continue
        frame = len(json.dumps({**entry, "claims": []}, ensure_ascii=False))
        if frame > remaining:
            closed = True
            dropped.append((rank, entry, meta))
            continue
        used = frame
        fit = 0
        for claim in claims:
            size = len(json.dumps(claim, ensure_ascii=False)) + 2  # separator
            if used + size > remaining:
                closed = True
                break
            used += size
            fit += 1
        if fit == 0 and claims:
            dropped.append((rank, entry, meta))
            continue
        remaining -= used
        kept.append((rank, {**entry, "claims": claims[:fit]}, {**meta, "retained": retained[:fit]}))
        if fit < len(claims):
            dropped.append((rank, {**entry, "claims": claims[fit:]}, {**meta, "retained": retained[fit:]}))
    return kept, dropped


def prune_dead_exclusions(project_root: Path, doc: dict) -> dict:
    """Drop branch exclusions whose branch no longer exists.

    The cost of keeping exclusions inside the Git-tracked document: branch names are
    short-lived and the file is not, so without this the list grows one dead entry per
    merged feature branch until nobody trusts any of it. Bounded here rather than argued
    about later.
    """
    applicability_block = doc.get("applicability")
    if not isinstance(applicability_block, dict):
        return {"doc": doc, "dropped": []}
    exclusions = applicability_block.get("excluded_branches")
    if not isinstance(exclusions, list) or not exclusions:
        return {"doc": doc, "dropped": []}

    living = git.branches(project_root)
    if living is None:
        # Cannot enumerate branches; keeping every exclusion is the conservative side.
        return {"doc": doc, "dropped": []}

    kept, dropped = [], []
    for exclusion in exclusions:
        pattern = exclusion.get("pattern") if isinstance(exclusion, dict) else None
        if isinstance(pattern, str) and not any(
            store.matches_branch(pattern, branch) for branch in living
        ):
            dropped.append(pattern)
            continue
        kept.append(exclusion)

    if not dropped:
        return {"doc": doc, "dropped": []}
    updated = dict(doc)
    updated["applicability"] = {**applicability_block, "excluded_branches": kept}
    return {"doc": updated, "dropped": dropped}
