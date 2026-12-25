"""Evidence earlier commands of a session gathered, offered to the next one.

Exact-hit reuse (evidence_store.py) replaces a provider call and needs the same command,
task and context. The pool is the other half: an `analyze` followed by a `plan` shares no
task text, yet the second call can start from what the first one found. Rows whose recorded
code state equals the current one are written to the `prior_evidence.json` sidecar. The
provider call still runs and still does its own search; it only starts with more input.

The state is the branch (or the commit, on a detached HEAD) plus the Git tree id /.verify
uses. While both hold, every Git-visible file still has the content the answer was written
against, so a row needs no per-anchor recheck and the 40-anchor limit of exact reuse does
not apply. Without Git there is no state, and so no pool.
"""

from __future__ import annotations

import json
from pathlib import Path

from exoma.core.evidence import evidence_store, fact_store
from exoma.core.evidence.contract import (
    STRUCTURAL_KINDS,
    anchor_cap,
    cap_confidence,
    contract_warnings,
    extract_digest,
)
from exoma.core.evidence.tree_fingerprint import tree_fingerprint
from exoma.core.workspace.workspace_paths import JSON_INDENT
from exoma.utils import git
from exoma.utils.redact import redact

# The commands that feed the pool and read it. Verify and sweep judge a change and must not
# start from earlier conclusions about it.
POOL_COMMANDS = ("explore", "analyze", "plan")
SIDECAR_NAME = "prior_evidence.json"
SOURCE_ORIGIN = "prior_evidence"
# Not calibrated. In this repository the last three answers of a session held a median of
# 18 KB of grounded claims and digest.
MAX_ENTRIES = 3
MAX_BYTES = 24 * 1024


def capture_state(project_root: Path) -> dict | None:
    """What the code is right now: `{"branch", "tree"}`, or None when Git cannot say.

    A detached HEAD has no branch name; its commit stands in, so two detached checkouts are
    never taken for one another.
    """
    try:
        branch = git.current_branch(project_root)
        if branch is None:
            head = git.head_commit(project_root)
            if head is None:
                return None
            branch = f"detached:{head}"
        tree = tree_fingerprint(project_root, persist=False)
    except Exception:  # noqa: BLE001 — an unknown state offers nothing; it never fails a call
        return None
    return {"branch": branch, "tree": tree} if tree else None


def _payload_bytes(entries: list[dict]) -> int:
    """Size of the sidecar as `write_evidence_sidecars` serialises it."""
    return len(json.dumps(entries, indent=JSON_INDENT).encode("utf-8"))


def _certified_claims(
    project_root: Path, content: str, cache: dict, unvouched: list[str]
) -> list[str]:
    """Grounded claims whose every `file:line` resolves to a real line of a vouched file."""
    kept = []
    for claim in fact_store._parse_block(content, "grounded"):
        refs = fact_store._extract_filelines(claim)
        if refs and all(
            evidence_store._cached_anchor_hash(project_root, file, line, cache) is not None
            and (fact_store.resolve_project_file(project_root, file) or file) not in unvouched
            for file, line in refs
        ):
            kept.append(claim)
    return kept


def _entry(project_root: Path, row: dict, cache: dict) -> tuple[dict, list[str]] | None:
    """(entry without claims, its claims) for one row, or None when it is not usable."""
    content = evidence_store.read_artifact(project_root, row)
    if not content:
        return None
    # A cut or shapeless answer is no evidence. `low` confidence stays, and is stated: these
    # are leads, and the reader weighs them.
    if extract_digest(content) is None or any(
        issue["kind"] in STRUCTURAL_KINDS for issue in contract_warnings(row["command"], content)
    ):
        return None
    claims = _certified_claims(project_root, content, cache, row.get("unvouched") or [])
    if not claims:
        return None
    digest = dict(row["digest"]) if isinstance(row.get("digest"), dict) else {}
    # The row's digest is stored before the anchor cap; apply it here, so the pool never
    # states more confidence than the user was shown.
    scan = row.get("anchor_scan") or {}
    if scan.get("cited"):
        cap = anchor_cap(scan.get("certified") or 0, scan["cited"], bool(scan.get("scanned_all")))
        digest = cap_confidence(digest, [cap]) if cap else digest
    return {
        "evidence_id": evidence_store.evidence_id_for(row),
        "command": row["command"],
        "task": row.get("task_preview") or "",
        "captured_at": row.get("captured_at"),
        "confidence": digest.get("confidence"),
        "summary": digest.get("summary") or "",
        "omitted_claims": len(claims),
        "grounded": [],
    }, claims


def select(
    project_root: Path,
    session_id: str,
    state: dict | None,
    *,
    max_entries: int = MAX_ENTRIES,
    max_bytes: int = MAX_BYTES,
) -> list[dict]:
    """This session's evidence about exactly this code state, newest first and bounded.

    Claims are kept whole and in order; the ones that did not fit are counted in
    `omitted_claims`. Any error yields an empty pool: the call runs as it did without one.
    """
    if not state:
        return []
    try:
        session, _ = redact(session_id)
        rows = [
            row
            for row in evidence_store.load_rows(project_root)
            if row.get("session") == session
            and row.get("command") in POOL_COMMANDS
            and row.get("state") == state
        ]
        selected: list[dict] = []
        cache: dict = {}
        for row in reversed(rows):
            if len(selected) >= max_entries:
                break
            built = _entry(project_root, row, cache)
            if built is None:
                continue
            entry, claims = built
            for claim in claims:
                entry["grounded"].append(claim)
                entry["omitted_claims"] -= 1
                if _payload_bytes([*selected, entry]) > max_bytes:
                    entry["grounded"].pop()  # too big for the room left; a later one may fit
                    entry["omitted_claims"] += 1
            if entry["grounded"]:
                selected.append(entry)
        return selected
    except Exception:  # noqa: BLE001 — see the docstring
        return []


def claims_of(entries: list[dict]) -> list[str]:
    """Every claim the pool served, for keeping its echoes out of the fact store."""
    return [claim for entry in entries for claim in entry["grounded"]]


def attribution_items(entries: list[dict], state: dict | None) -> list[dict]:
    """One attribution row per served entry; `sources` decides `referenced` and `used`."""
    return [
        {
            "knowledge_id": f"prior:{entry['evidence_id']}",
            "evidence_id": entry["evidence_id"],
            "source_origin": SOURCE_ORIGIN,
            "decision": "injected",
            "retrieval_reason": "same_session_same_state",
            "freshness": "fresh",
            "source_version": (state or {}).get("tree"),
            "injected": True,
            "token_cost": _payload_bytes([entry]) // 4,
            "sources": sorted({
                f"{file}:{line}"
                for claim in entry["grounded"]
                for file, line in fact_store._extract_filelines(claim)
            }),
        }
        for entry in entries
    ]


def summary(entries: list[dict]) -> dict:
    """`meta.prior_evidence`: what this call was given."""
    return {
        "entries": len(entries),
        "evidence_ids": [entry["evidence_id"] for entry in entries],
        "claims": sum(len(entry["grounded"]) for entry in entries),
        "bytes": _payload_bytes(entries),
    }
