"""Persistent, staleness-checked index over immutable evidence artifacts."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

from exoma.core.evidence.fact_store import (
    _FILELINE,
    _line_hash,
    _read_lines,
    current_anchor_line,
    fact_statuses,
    read_store_text,
    resolve_project_file,
)
from exoma.core.workspace.workspace_paths import (
    _safe_component,
    atomic_write_text,
    now_iso,
    workflow_paths,
)
from exoma.utils import git, osutil
from exoma.utils.redact import redact, redact_value

REUSE_CLASSIFICATION = {
    "hit": "exact_context_reuse",
    "stale": "stale_context",
    "context_changed": "context_changed",
    "no_prior": "no_prior_evidence",
    "unreadable": "cache_miss",
    "low_quality": "cache_miss",
    "error": "cache_miss",
}


def classify_reuse_outcome(reason: str | None) -> str | None:
    """Map runtime reuse reason codes to canonical Area 2 classifications."""
    if not isinstance(reason, str):
        return None
    return REUSE_CLASSIFICATION.get(reason.strip().lower())

EVIDENCE_FILENAME = "evidence.jsonl"
LOCK_FILENAME = "evidence.jsonl.lock"
LOCK_TIMEOUT_SECONDS = 30
MAX_EVIDENCE = 200
MAX_ANCHORS_PER_ARTIFACT = 40
# How many distinct citations are CERTIFIED, as opposed to stored. The two used to be one
# number: the scan stopped at the 40th anchor, so a run citing a nonexistent path at
# position 41 reported `40/40 certified` — the ratio described the prefix it had read, and
# the reader is told to trust that ratio before opening anything. Storing stays bounded
# (every stored anchor is re-hashed on each reuse check); certifying is one hash per line
# against a per-call file cache, so the scan can afford to read much further.
MAX_ANCHORS_SCANNED = 200
# Uncertified citations named back to the reader, so a cap reason can say WHICH refs failed.
MAX_UNCERTIFIED_LISTED = 10

_EVIDENCE_THREAD_LOCK = threading.Lock()


def _path(project_root: Path) -> Path:
    return workflow_paths(Path(project_root))["evidence_store"]


class _EvidenceLock:
    """Serialize evidence mutations with a persistent native file lock."""

    def __init__(self, project_root: Path):
        self.path = _path(project_root).with_name(LOCK_FILENAME)
        self.handle = None
        self.thread_locked = False
        self.file_locked = False

    def __enter__(self) -> "_EvidenceLock":
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        remaining = max(0.0, deadline - time.monotonic())
        if not _EVIDENCE_THREAD_LOCK.acquire(timeout=remaining):
            raise TimeoutError("timed out waiting for evidence index lock")
        self.thread_locked = True

        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.handle = osutil.open_lock_file(self.path)

            while not self.file_locked:
                try:
                    osutil.lock_file(self.handle)
                    self.file_locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out waiting for evidence index lock")
                    time.sleep(0.01)
            return self
        except Exception:
            self._release()
            raise

    def __exit__(self, *exc) -> None:
        self._release()

    def _release(self) -> None:
        try:
            if self.file_locked and self.handle is not None:
                osutil.unlock_file(self.handle)
        finally:
            self.file_locked = False
            if self.handle is not None:
                self.handle.close()
                self.handle = None
            if self.thread_locked:
                self.thread_locked = False
                _EVIDENCE_THREAD_LOCK.release()


def _context_json(context: dict | None) -> str:
    return json.dumps(
        context or {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _context_hash(context: dict | None) -> str:
    return hashlib.sha256(_context_json(context).encode("utf-8")).hexdigest()[:24]


def _query_hash(command: str, task: str | None, context: dict | None = None) -> str:
    """Hash the literal task plus the effective delegated execution context."""
    payload = {
        "command": str(command or "").strip().lower(),
        "task": task or "",
        "context": context or {},
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def _task_hash(command: str, task: str | None) -> str:
    """Hash the command and literal task alone, without the execution context.

    `query_hash` folds the context in and cannot be split again, so a repeat of the same
    task under different facts, knowledge or leads reads as `no_prior`. This key is what
    lets the lookup name that miss `context_changed` instead.
    """
    payload = {"command": str(command or "").strip().lower(), "task": task or ""}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


# What an unchanged tree makes irrelevant: facts are learned from the code, leads are
# computed from it. Route, config version, fan-out, branch and promoted knowledge stay.
_DERIVED_CONTEXT = ("known_facts", "fact_statuses", "graph_leads")


def _same_state_hash(command: str, task: str | None, context: dict | None) -> str:
    """Hash of the question without the parts of the context derived from the code."""
    kept = {key: value for key, value in (context or {}).items() if key not in _DERIVED_CONTEXT}
    return _query_hash(command, task, kept)


def _is_legacy_row(entry: dict) -> bool:
    """A row from before immutable artifacts, which nothing can ever serve again.

    Judged by the file name alone: a row whose artifact lies outside this data directory
    was written where the project used to be, or by another OS's spelling of the same path,
    and is valid again once the project is back there. Both separators count because
    `Path` on POSIX reads a Windows path as one name.
    """
    value = entry.get("artifact_path")
    if not isinstance(value, str) or not value or not entry.get("artifact_hash"):
        return True
    return value.replace("\\", "/").rsplit("/", 1)[-1] != "output.raw.md"


def _content_hash(content: str) -> str:
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


def _immutable_artifact_path(project_root: Path, entry: dict) -> Path | None:
    value = entry.get("artifact_path")
    if not value or not entry.get("artifact_hash"):
        return None
    try:
        artifact = Path(value).resolve()
        # Relative to the data directory, where sessions/ lives in either layout.
        data = workflow_paths(Path(project_root))["data_dir"].resolve()
        relative = artifact.relative_to(data)
    except (OSError, ValueError):
        return None
    parts = relative.parts
    expected_session = _safe_component(str(entry.get("session") or ""))
    if (
        len(parts) != 5
        or parts[0] != "sessions"
        or parts[1] != expected_session
        or parts[2] != "logs"
        or not parts[3]
        or parts[4] != "output.raw.md"
    ):
        return None
    return artifact


def read_artifact_with_redactions(
    project_root: Path, entry: dict
) -> tuple[str | None, list[dict]]:
    """Read a hash-checked artifact and report any defensive redactions."""
    artifact = _immutable_artifact_path(project_root, entry)
    if artifact is None or not artifact.is_file():
        return None, []
    try:
        content = artifact.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, []
    if _content_hash(content) != entry.get("artifact_hash"):
        return None, []
    return redact(content)


def read_artifact(project_root: Path, entry: dict) -> str | None:
    """Read an indexed artifact only when its location and digest are unchanged."""
    return read_artifact_with_redactions(project_root, entry)[0]


def _extract_anchors(project_root: Path, content: str) -> tuple[list[dict], bool]:
    """Return unique anchors and whether every citation was certifiable.

    An uncertifiable citation no longer ends the scan. It used to: the first anchor that
    could not be hashed — one outside the project root, or a file that has since moved —
    returned whatever had been collected so far, and when that anchor came first the
    answer was an empty list. A cross-project analysis whose every claim named a file
    reported `anchors: 0`, which reads as "no evidence" rather than "evidence this process
    cannot open".

    So each anchor is kept and marked. `certified` says whether its line was hashed;
    `hash` is None when it was not. The completeness flag still goes False, so nothing
    downstream treats a partly-uncertified artifact as reusable — `_is_fresh` demands
    every anchor hold, and it cannot check one it never hashed.

    Kept as the stored-prefix view of `scan_anchors`, which also counts what lies past it.
    """
    scan = scan_anchors(project_root, content)
    return scan["anchors"], scan["complete"]


def scan_anchors(project_root: Path, content: str) -> dict:
    """Certify every cited anchor up to the scan limit; keep the first few for reuse.

    Returns:
      anchors        the stored prefix (at most MAX_ANCHORS_PER_ARTIFACT), as before
      complete       reuse eligibility: every citation was stored AND certified
      cited          distinct citations certified-or-not (bounded by MAX_ANCHORS_SCANNED)
      certified      how many of `cited` hash to a line in this project
      scanned_all    False when the scan limit cut the content short — the ratio then
                     describes a prefix, and a reader must not take it for the whole
      uncertified    up to MAX_UNCERTIFIED_LISTED `file:line` strings that did not certify

    `complete` and `scanned_all` answer different questions and are kept apart: evidence
    with 60 good anchors is fully certified (scanned_all, certified == cited) yet not
    reusable, because only 40 of them are stored to be re-checked later.
    """
    seen: set[tuple[str, int]] = set()
    anchors: list[dict] = []
    uncertified: list[str] = []
    cited = 0
    certified = 0
    complete = True
    scanned_all = True
    line_cache: dict = {}
    for m in _FILELINE.finditer(content or ""):
        file, line = m.group(1), int(m.group(2))
        key = (file, line)
        if key in seen:
            continue
        seen.add(key)
        if cited >= MAX_ANCHORS_SCANNED:
            scanned_all = False
            break
        cited += 1
        h = _cached_anchor_hash(project_root, file, line, line_cache)
        if h is None:
            complete = False
            if len(uncertified) < MAX_UNCERTIFIED_LISTED:
                uncertified.append(f"{file}:{line}")
        else:
            certified += 1
        if len(anchors) < MAX_ANCHORS_PER_ARTIFACT:
            # Stored as the path it resolved to: a reuse check must re-read the same file
            # the certification read, not re-run the short-citation fallback later.
            stored = (resolve_project_file(project_root, file) or file) if h else file
            anchors.append(
                {"file": stored, "line": line, "hash": h, "certified": h is not None}
            )
        else:
            complete = False  # cited but not stored: a later reuse could not re-check it
    return {
        "anchors": anchors,
        "complete": complete and scanned_all,
        "cited": cited,
        "certified": certified,
        "scanned_all": scanned_all,
        "uncertified": uncertified,
    }


def certify_claim_refs(project_root: Path, claims: list[dict]) -> list[dict]:
    """Give every claim's refs a status: `certified`, `unverified`, or `not_a_file`.

    `meta.claims[].refs` was presentation only — lifted out of the prose and never opened —
    so a grounded claim citing a path that does not exist looked exactly like one citing a
    real line. The anchor ratio catches that in aggregate; this says WHICH claim.

    `not_a_file` covers refs that are not `file:line` at all (`req:<id>`, labels with no
    path in them); they are bookkeeping, not evidence, and are neither counted for nor
    against the claim. A label that wraps a path (`proof:core/x.py:200`) is judged by that
    path. Returns new dicts; the input is unchanged.
    """
    cache: dict = {}
    out: list[dict] = []
    for claim in claims or []:
        statuses: list[str] = []
        for ref in claim.get("refs") or []:
            m = _FILELINE.search(str(ref))
            if not m:
                statuses.append("not_a_file")
                continue
            h = _cached_anchor_hash(project_root, m.group(1), int(m.group(2)), cache)
            statuses.append("certified" if h is not None else "unverified")
        out.append({**claim, "ref_status": statuses})
    return out


def _cached_anchor_hash(
    project_root: Path, file: str, line: int, cache: dict
) -> str | None:
    """`_anchor_hash` with the file read once per scan, not once per cited line."""
    if file not in cache:
        cache[file] = _read_lines(project_root, file)
    lines = cache[file]
    if not line or lines is None or line < 1 or line > len(lines):
        return None
    return _line_hash(lines[line - 1])


def _load(project_root: Path) -> list[dict]:
    """Every indexed row; [] only when there is no index.

    Raises OSError when the index exists and cannot be read. `record` saves what this
    returns plus one row, so reporting a failed read as empty would erase the index.
    """
    text = read_store_text(_path(project_root))
    if text is None:
        return []
    out: list[dict] = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            row = json.loads(ln)
        except ValueError:
            continue  # skip a corrupt line rather than lose the whole index
        if isinstance(row, dict):
            out.append(row)
    return out


def _save(project_root: Path, rows: list[dict]) -> None:
    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    atomic_write_text(_path(project_root), payload + ("\n" if payload else ""))


def load_rows(project_root: Path) -> list[dict]:
    """Every indexed row, oldest first, read under the index lock."""
    with _EvidenceLock(project_root):
        return _load(project_root)


def _is_fresh(project_root: Path, entry: dict) -> bool:
    """An artifact is fresh only if EVERY cited anchor still hashes to the recorded value.

    No anchors -> cannot certify -> not fresh (never serve unverifiable cached evidence).
    """
    if entry.get("state_changed_during_run"):
        # Anchors are hashed after the provider returns, so an edit made while it ran is
        # what they certify, not what the answer describes.
        return False
    if read_artifact(project_root, entry) is None:
        return False
    anchors = entry.get("anchors") or []
    if not anchors or entry.get("anchors_complete") is not True:
        return False
    # Unlike individual facts, an immutable artifact cannot rewrite a relocated citation.
    # Reusing it would return obsolete line numbers in content/digest. Keep fact relocation,
    # but require this artifact's recorded positions and fall through to fresh delegation.
    index_cache: dict = {}
    for a in anchors:
        resolved = current_anchor_line(
            project_root, a.get("file"), a.get("line"), a.get("hash"), index_cache
        )
        if resolved is None or resolved != a.get("line"):
            return False
    return True


def _content_signatures(project_root: Path, content: str, context: dict | None) -> dict[str, str]:
    """Content signature of every file the answer cites or was pointed at.

    Unlike `watched_signatures` this is never cut short: the rule it serves has no other look
    at a file Git does not see.
    """
    files = {resolve_project_file(project_root, m.group(1)) for m in _FILELINE.finditer(content)}
    files.update(_extract_context_watched(project_root, context))
    return {file: _file_sig(project_root, file) for file in sorted(files - {None})}


def _same_state_entry(
    project_root: Path, rows: list[dict], key: str, state: dict
) -> dict | None:
    """The newest answer to this question, if the code, unchanged, still supports it.

    Only the newest: one that cannot be served still replaced those before it.

    The exact rule re-checks a bounded number of anchors under an identical context. Here the
    whole tree is known to be the same, so neither the number of anchors nor what was learned
    since matters. Git does not see everything: each cited file and each file the call was
    pointed at must also hold the same content. And a fact the answer was given must still
    stand as it did, or the answer may rest on something since found wrong.
    """
    for entry in reversed(rows):
        same = entry.get("same_state")
        if not isinstance(same, dict) or same.get("key") != key:
            continue
        if not same.get("files") or entry.get("state") != state or read_artifact(project_root, entry) is None:
            return None
        provenance = entry.get("repo_provenance") or {}
        recorded = {**(provenance.get("watched_signatures") or {}), **same["files"]}
        if any(_file_sig(project_root, path) != sig for path, sig in recorded.items()):
            return None
        served = same.get("facts") or []
        if served:
            now = fact_statuses(project_root)
            if any(now.get(fact) != status for fact, _, status in (s.rpartition(":") for s in served)):
                return None
        return entry
    return None


def evidence_id_for(entry: dict | None) -> str | None:
    """Stable identifier for an evidence artifact row, derived from artifact_hash."""
    if not isinstance(entry, dict):
        return None
    explicit = entry.get("evidence_id")
    if isinstance(explicit, str) and explicit:
        return explicit
    artifact_hash = entry.get("artifact_hash")
    if isinstance(artifact_hash, str) and artifact_hash:
        return f"ev_{artifact_hash[:16]}"
    return None


_WATCH_SKIP_DIRS = {"__pycache__", ".git", ".workflow", "graphify-out", "node_modules", ".venv", "venv"}
_MAX_WATCHED_PATHS = 100


def _norm_rel_path(project_root: Path, raw_path: str | None) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    # Only whole `./` segments: `.venv/x.py` and `.github/x.yml` keep their dot.
    rel = raw_path.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:].lstrip("/")
    p = Path(rel)
    if p.is_absolute() or p.root or ".." in p.parts:
        try:
            root = Path(project_root).resolve()
            resolved = (root / rel).resolve()
            if not resolved.is_relative_to(root):
                return None
            return resolved.relative_to(root).as_posix()
        except (OSError, ValueError, RuntimeError):
            return None
    return Path(rel).as_posix()


def _parent_dir(rel_path: str) -> str:
    parent = Path(rel_path).parent.as_posix()
    return "." if parent in ("", ".") else parent


def _file_sig(project_root: Path, rel_path: str) -> str:
    target = Path(project_root) / rel_path
    try:
        data = target.read_bytes()
    except OSError:
        return "MISSING"
    return hashlib.sha256(data).hexdigest()[:16]


def _dir_listing_sig(project_root: Path, rel_dir: str) -> str:
    target = Path(project_root) if rel_dir == "." else Path(project_root) / rel_dir
    try:
        entries = sorted(
            entry.name
            for entry in target.iterdir()
            if entry.name not in _WATCH_SKIP_DIRS and not entry.name.startswith(".")
        )
    except OSError:
        return "MISSING"
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()[:16]


def _extract_context_watched(project_root: Path, context: dict | None) -> list[str]:
    if not isinstance(context, dict):
        return []
    paths: list[str] = []
    leads = context.get("graph_leads")
    if isinstance(leads, dict):
        for entry in leads.get("files") or []:
            raw = entry.get("file") or entry.get("path") if isinstance(entry, dict) else entry
            norm = _norm_rel_path(project_root, raw if isinstance(raw, str) else None)
            if norm:
                paths.append(norm)
    for fact_line in context.get("known_facts") or []:
        if isinstance(fact_line, str):
            for m in _FILELINE.finditer(fact_line):
                norm = _norm_rel_path(project_root, m.group(1))
                if norm:
                    paths.append(norm)
    return paths


def _collect_repo_provenance(
    project_root: Path,
    anchors: list[dict],
    context: dict | None,
    extra_watched: list[str] | None = None,
) -> dict:
    raw_candidates: list[str] = []
    for a in anchors:
        if isinstance(a, dict):
            norm = _norm_rel_path(project_root, a.get("file"))
            if norm:
                raw_candidates.append(norm)
    raw_candidates.extend(_extract_context_watched(project_root, context))
    for item in extra_watched or []:
        norm = _norm_rel_path(project_root, item)
        if norm:
            raw_candidates.append(norm)

    watched_paths = sorted(set(raw_candidates))[:_MAX_WATCHED_PATHS]
    watched_dirs = sorted({_parent_dir(p) for p in watched_paths})
    watched_signatures = {p: _file_sig(project_root, p) for p in watched_paths}
    watched_dir_listings = {d: _dir_listing_sig(project_root, d) for d in watched_dirs}

    branch = git.current_branch(project_root)
    head = git.head_commit(project_root)
    dirty_all = git.changed_paths(project_root)
    watched_dir_set = set(watched_dirs)
    watched_path_set = set(watched_paths)
    watched_dirty_sigs: dict[str, str] = {}
    if dirty_all:
        for p in sorted(dirty_all):
            norm = _norm_rel_path(project_root, p)
            if norm and (norm in watched_path_set or _parent_dir(norm) in watched_dir_set):
                watched_dirty_sigs[norm] = _file_sig(project_root, norm)

    return {
        "branch": branch,
        "head_commit": head,
        "watched_paths": watched_paths,
        "watched_dirs": watched_dirs,
        "watched_signatures": watched_signatures,
        "watched_dir_listings": watched_dir_listings,
        "watched_dirty_sigs": watched_dirty_sigs,
    }


def _watched_context_changed(project_root: Path, entry: dict) -> bool:
    prov = entry.get("repo_provenance")
    if not isinstance(prov, dict):
        return False

    recorded_branch = prov.get("branch")
    current_branch = git.current_branch(project_root)
    if recorded_branch != current_branch:
        return True

    watched_paths = prov.get("watched_paths") or []
    watched_dirs = prov.get("watched_dirs") or []
    recorded_sigs = prov.get("watched_signatures") or {}
    for p in watched_paths:
        if _file_sig(project_root, p) != recorded_sigs.get(p):
            return True

    recorded_listings = prov.get("watched_dir_listings") or {}
    for d in watched_dirs:
        if _dir_listing_sig(project_root, d) != recorded_listings.get(d):
            return True

    recorded_head = prov.get("head_commit")
    current_head = git.head_commit(project_root)
    dirty_all = git.changed_paths(project_root)

    if not watched_paths:
        # Broad/unanchored query: fail closed on any repo commit or worktree change.
        if recorded_head and current_head != recorded_head:
            return True
        if dirty_all:
            return True
        return False

    watched_dir_set = set(watched_dirs)
    watched_path_set = set(watched_paths)
    current_dirty_sigs: dict[str, str] = {}
    if dirty_all:
        for p in sorted(dirty_all):
            norm = _norm_rel_path(project_root, p)
            if norm and (norm in watched_path_set or _parent_dir(norm) in watched_dir_set):
                current_dirty_sigs[norm] = _file_sig(project_root, norm)
    if current_dirty_sigs != (prov.get("watched_dirty_sigs") or {}):
        return True

    if recorded_head and current_head != recorded_head:
        delta = git.diff_paths_between(project_root, recorded_head, "HEAD")
        if delta is None:
            return True
        for p in delta:
            norm = _norm_rel_path(project_root, p)
            if norm and (norm in watched_path_set or _parent_dir(norm) in watched_dir_set):
                return True

    return False


def record(
    project_root: Path,
    command: str,
    task: str | None,
    session_id: str,
    digest,
    artifact_path,
    content: str,
    context: dict | None = None,
    *,
    extra_watched: list[str] | None = None,
    state: dict | None = None,
    state_changed_during_run: bool = False,
    unvouched: list[str] | None = None,
) -> dict:
    """Index one delegated evidence artifact. Returns the stored entry.

    `state` is the code state the whole run saw (evidence_pool.capture_state), the key the
    session pool selects on. `state_changed_during_run` marks an answer whose code changed
    under it: kept in the index, never served. `unvouched` are cited files nobody can say
    held still (file_snapshot.compare): the pool leaves out what cites them, and the answer
    as a whole is not served again.
    """
    _, content_redactions = redact(content)
    if content_redactions:
        raise ValueError("evidence content must be redacted before indexing")
    safe_session, _ = redact(session_id)
    resolved_artifact = None
    if artifact_path:
        raw_artifact = Path(artifact_path)
        resolved_artifact = (
            raw_artifact.resolve()
            if raw_artifact.is_absolute()
            else (Path(project_root) / raw_artifact).resolve()
        )
    provisional = {
        "artifact_path": str(resolved_artifact) if resolved_artifact else None,
        "artifact_hash": _content_hash(content),
        "session": safe_session,
    }
    if _immutable_artifact_path(project_root, provisional) is None:
        raise ValueError("evidence artifact must be an immutable logs/<run>/output.raw.md")
    try:
        stored_content = resolved_artifact.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ValueError("evidence artifact is not readable") from exc
    if _content_hash(stored_content) != provisional["artifact_hash"]:
        raise ValueError("evidence artifact content does not match delegated output")
    task_preview, _ = redact((task or "")[:200])
    safe_digest, _ = redact_value(digest)
    safe_command, _ = redact(command)
    scan = scan_anchors(project_root, content)
    anchors, anchors_complete = scan["anchors"], scan["complete"]
    repo_provenance = _collect_repo_provenance(
        project_root, anchors, context, extra_watched=extra_watched
    )
    entry = {
        "evidence_id": f"ev_{provisional['artifact_hash'][:16]}",
        "query_hash": _query_hash(command, task, context),
        # Rows written before this field carry none of it; a lookup cannot match them on
        # the task alone and reports their misses as `no_prior`, as it always did.
        "task_hash": _task_hash(command, task),
        "context_hash": _context_hash(context),
        "command": safe_command,
        "task_preview": task_preview,
        "digest": safe_digest,
        **provisional,
        "anchors": anchors,
        "anchors_complete": anchors_complete,
        "repo_provenance": repo_provenance,
        # Rows written before this field carry none of it; readers fall back to the
        # stored-prefix count, which is what those rows always reported.
        "anchor_scan": {
            "cited": scan["cited"],
            "certified": scan["certified"],
            "scanned_all": scan["scanned_all"],
            "uncertified": scan["uncertified"],
        },
        "captured_at": now_iso(),
        "session": safe_session,
    }
    if state_changed_during_run:
        entry["state_changed_during_run"] = True
    elif state:
        entry["state"] = dict(state)
    if unvouched and not state_changed_during_run:
        entry["unvouched"] = list(unvouched)
        entry["anchors_complete"] = False  # what every reader of the row refuses reuse on
    # The key goes on every row, so an answer that cannot be served still hides older ones.
    entry["same_state"] = {"key": _same_state_hash(command, task, context)}
    if (
        "state" in entry
        and "unvouched" not in entry
        and scan["scanned_all"]
        and scan["certified"] == scan["cited"] > 0
    ):
        entry["same_state"].update(
            files=_content_signatures(project_root, content, context),
            facts=list((context or {}).get("fact_statuses") or []),
        )
    with _EvidenceLock(project_root):
        rows = _load(project_root)
        rows.append(entry)
        if len(rows) > MAX_EVIDENCE:
            rows = rows[-MAX_EVIDENCE:]
        _save(project_root, rows)
    return entry


def find_fresh(
    project_root: Path,
    command: str,
    task: str | None,
    context: dict | None = None,
) -> dict | None:
    """Most-recent artifact for this EXACT query whose anchors are all still fresh.

    If the most-recent match is stale, return None (re-delegate) rather than reaching for
    an older, necessarily-staler entry.
    """
    return find_fresh_with_reason(project_root, command, task, context)[0]


def lookup_with_details(
    project_root: Path,
    command: str,
    task: str | None,
    context: dict | None = None,
    state: dict | None = None,
) -> dict:
    """Look up fresh evidence and return structured attribution details alongside hit/reason.

    The exact rule comes first. When it misses and `state` (evidence_pool.capture_state) is
    known, an answer given about exactly this code may still serve: `match: same_state`.
    """
    details = _lookup_exact(project_root, command, task, context)
    if details["entry"] is not None or not state:
        return details
    entry = _same_state_entry(
        project_root, load_rows(project_root), _same_state_hash(command, task, context), state
    )
    if entry is None:
        return details
    provenance = entry.get("repo_provenance") or {}
    return {
        **details,
        "entry": entry,
        "reason": "hit",
        "match": "same_state",
        "reuse_classification": classify_reuse_outcome("hit"),
        "evidence_id": evidence_id_for(entry),
        "branch": provenance.get("branch"),
        "commit": provenance.get("head_commit"),
        "captured_at": entry.get("captured_at"),
        "session": entry.get("session"),
    }


def _lookup_exact(
    project_root: Path,
    command: str,
    task: str | None,
    context: dict | None = None,
) -> dict:
    qh = _query_hash(command, task, context)
    th = _task_hash(command, task)
    ch = _context_hash(context)
    with _EvidenceLock(project_root):
        rows = _load(project_root)
        kept = [entry for entry in rows if not _is_legacy_row(entry)]
        if len(kept) != len(rows):
            _save(project_root, kept)
    usable = [
        entry
        for entry in kept
        if _immutable_artifact_path(project_root, entry) is not None
    ]
    for entry in reversed(usable):
        if entry.get("query_hash") == qh:
            eid = evidence_id_for(entry)
            prov = entry.get("repo_provenance") if isinstance(entry.get("repo_provenance"), dict) else {}
            if not _is_fresh(project_root, entry):
                return {
                    "entry": None,
                    "reason": "stale",
                    "reuse_classification": classify_reuse_outcome("stale"),
                    "evidence_id": eid,
                    "query_hash": qh,
                    "task_hash": th,
                    "context_hash": ch,
                    "branch": prov.get("branch"),
                    "commit": prov.get("head_commit"),
                    "captured_at": entry.get("captured_at"),
                    "session": entry.get("session"),
                }
            if _watched_context_changed(project_root, entry):
                return {
                    "entry": None,
                    "reason": "context_changed",
                    "reuse_classification": classify_reuse_outcome("context_changed"),
                    "evidence_id": eid,
                    "query_hash": qh,
                    "task_hash": th,
                    "context_hash": ch,
                    "prior_context_hash": entry.get("context_hash"),
                    "branch": prov.get("branch"),
                    "commit": prov.get("head_commit"),
                    "captured_at": entry.get("captured_at"),
                    "session": entry.get("session"),
                }
            return {
                "entry": entry,
                "reason": "hit",
                "reuse_classification": classify_reuse_outcome("hit"),
                "evidence_id": eid,
                "query_hash": qh,
                "task_hash": th,
                "context_hash": ch,
                "branch": prov.get("branch"),
                "commit": prov.get("head_commit"),
                "captured_at": entry.get("captured_at"),
                "session": entry.get("session"),
            }
    for entry in reversed(usable):
        if entry.get("task_hash") == th:
            prov = entry.get("repo_provenance") if isinstance(entry.get("repo_provenance"), dict) else {}
            return {
                "entry": None,
                "reason": "context_changed",
                "reuse_classification": classify_reuse_outcome("context_changed"),
                "evidence_id": evidence_id_for(entry),
                "query_hash": qh,
                "task_hash": th,
                "context_hash": ch,
                "prior_context_hash": entry.get("context_hash"),
                "branch": prov.get("branch"),
                "commit": prov.get("head_commit"),
                "captured_at": entry.get("captured_at"),
                "session": entry.get("session"),
            }
    return {
        "entry": None,
        "reason": "no_prior",
        "reuse_classification": classify_reuse_outcome("no_prior"),
        "evidence_id": None,
        "query_hash": qh,
        "task_hash": th,
        "context_hash": ch,
        "captured_at": None,
        "session": None,
    }


def find_fresh_with_reason(
    project_root: Path,
    command: str,
    task: str | None,
    context: dict | None = None,
) -> tuple[dict | None, str]:
    """`find_fresh`, plus why it missed: `hit`, `stale`, `context_changed`, or `no_prior`.

    The reason is what CASE-009 could not measure. A zero reuse rate made of queries that
    never repeat and one made of repeats whose anchors moved call for different fixes.
    `context_changed` separates a third case: the same task asked before, under a
    different execution context (facts, knowledge, leads, route). It is a miss, never a
    hit: the stored answer was produced from inputs this call no longer has.
    """
    details = lookup_with_details(project_root, command, task, context)
    return details["entry"], details["reason"]
