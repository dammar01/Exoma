"""Project-local, evidence-derived fact store (.workflow/facts.jsonl).

Memory-like knowledge distilled from delegated runs. Ingests ONLY durable facts
(config / pattern / invariant) or claims that recur across >= RECURRENCE_THRESHOLD
distinct sessions. Every fact is anchored to a file:line content hash so staleness
is detectable — at INGEST (skip facts whose anchor already vanished, i.e. no
stale-at-birth) and at READ (drop/flag facts whose anchored line changed).

Raw per-run logs keep everything; this store keeps only the durable/recurring subset.
"""
import hashlib
import json
import os
import re
import time
from pathlib import Path

from exoma.core.runtime.config_defaults import default_policies
from exoma.core.workspace.workspace_paths import (
    REPLACE_RETRY_DELAYS,
    _safe_component,
    atomic_write_text,
    now_iso,
    read_json_file,
    replace_with_retry,
    workflow_paths,
)
from exoma.utils.owned_lock import OwnedFileLock

FACTS_FILENAME = "facts.jsonl"
LOCK_FILENAME = "facts.jsonl.lock"
USAGE_FILENAME = "facts-usage.json"
# How long a writer waits for a live holder, and how old an ownerless lock file must be
# before it counts as a crashed writer's. ingest is sub-second, so 30s is generous.
LOCK_TTL_SECONDS = 30
# Distinct OTHER sessions a grounded claim must appear in to auto-promote. Read from the
# one default rather than restated: config.json holds overrides only, so this fallback IS
# the effective value for every project that never set the key, and a separate literal
# here (it was 3 while the documented default said 5) silently promoted claims early.
RECURRENCE_THRESHOLD = default_policies()["fact_recurrence_threshold"]
MAX_FACTS = default_policies()["fact_max_facts"]
STATUS_ACTIVE = "active"
STATUS_DEMOTION_CANDIDATE = "demotion_candidate"
STATUS_QUARANTINED = "quarantined"
DEMOTION_MIN_HARMFUL = default_policies()["fact_demotion_min_harmful"]
DEMOTION_SCORE_PENALTY = default_policies()["fact_demotion_score_penalty"]
DEMOTION_RECOVERY_HELPFUL = default_policies()["fact_demotion_recovery_helpful"]
UNCITED_DECAY_THRESHOLDS = tuple(default_policies()["fact_uncited_decay_thresholds"])
UNCITED_DECAY_FACTORS = tuple(default_policies()["fact_uncited_decay_factors"])
MAX_LIFECYCLE_HISTORY = 20

# Provenance of a stored fact. Only `discovered` (a run read code and grounded the claim)
# may raise cross-session recurrence; a fact that merely got injected and echoed back must
# never re-promote itself. user_provided is reserved for facts a human asserts directly.
ORIGIN_DISCOVERED = "discovered"
ORIGIN_MEMORY_INJECTED = "memory_injected"
ORIGIN_USER_PROVIDED = "user_provided"
RELEVANT_LIMIT = default_policies()["fact_relevant_limit"]
# Per-role defaults for `fact_relevant_limits`. Reasoning (plan/analyze) gets one more
# slot than exploration because it weighs several subsystems at once; neither number is
# measured yet — the fact lifecycle telemetry exists so they can be.
RELEVANT_LIMITS = default_policies()["fact_relevant_limits"]
# Weighted overlap a fact must reach to be served. 2.0 = one identifier, or two ordinary
# words, or four path-only tokens. The old floor was ONE shared token of any kind, so a
# fact matched every English task through `the` and every task through `core`.
MIN_RELEVANCE_SCORE = default_policies()["fact_min_relevance"]
IDENTIFIER_WEIGHT = 2.0
WORD_WEIGHT = 1.0
PATH_WEIGHT = 0.5
# A claim long enough to be a paragraph is a summary, not a fact, and it is injected
# into every matching prompt. Refused at ingest rather than truncated: a cut claim can
# state the opposite of the whole one.
MAX_CLAIM_CHARS = default_policies()["fact_max_claim_chars"]
# Two claims anchored to the SAME file are treated as one when their word sets
# overlap this much — proxies rephrase the same fact every run, and the plain
# normalized-string key never catches that.
DUPLICATE_SIMILARITY = 0.5
# Short claims overlap by accident ("validates token" vs "handles token" is 0.5),
# so similarity is only trusted once both claims carry enough words to be specific.
# Below that, only an exact normalized match counts as a duplicate.
MIN_WORDS_FOR_SIMILARITY = 6
# Line proximity is a WEAK identity signal, so it is allowed only for read-time dedup
# (which merely trims what gets injected). A collapse that deletes a stored record
# always demands an identical anchor_hash — losing a real fact is unrecoverable.
LINE_PROXIMITY = 3

# The optional single-letter prefix is a Windows drive. Without it the path group, which
# cannot contain `:`, stops at the drive colon: `E:\work\router.py:16` matched only
# `\work\router.py:16`, and that fragment resolves nowhere. An analysis whose evidence
# lives outside the repo — a transcript under ~/.claude, a sibling project — came back
# reporting zero anchors while every claim named its file. One letter is deliberate:
# `https:` and `note:` stay unmatched, so the shape this admits is still a path. The drive
# letter must also START a word: without that lookbehind a label before the path lent its
# last letter as a drive, so `proof:core/x.py:200` became `f:core/x.py:200` and
# `proxy:core/a.py:5` became `y:core/a.py:5` — real files reported as uncertified.
_PATH_SEG = r"(?:[A-Za-z0-9_.-]|\([A-Za-z0-9_.-]+\))+"
_FILELINE = re.compile(
    rf"((?:(?<![A-Za-z0-9_])[A-Za-z]:[/\\]?)?(?:(?=[A-Za-z0-9_./\\()-]*[A-Za-z_])(?:{_PATH_SEG}[/\\])+{_PATH_SEG}(?:\.[A-Za-z0-9_]+)?|{_PATH_SEG}\.[A-Za-z0-9_]+)):(\d+)"
)
_CATEGORY = re.compile(r"^\[(config|pattern|invariant)\]", re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9_]+")
# path:line or path:start-end; the path may carry a drive letter and either slash.
_CITATION = re.compile(r"((?:[A-Za-z]:)?[\w./\\-]+\.[\w]+):(\d+)(?:-(\d+))?")


def _norm_citation_path(path: str | None) -> str:
    return (path or "").replace("\\", "/").lstrip("./").lower()


def extract_citations(text: str) -> list[tuple[str, int, int]]:
    """Every file:line or file:start-end in `text`, as (normalized path, start, end)."""
    out: list[tuple[str, int, int]] = []
    for match in _CITATION.finditer(text or ""):
        start = int(match.group(2))
        end = int(match.group(3)) if match.group(3) else start
        out.append((_norm_citation_path(match.group(1)), start, max(start, end)))
    return out


def is_anchor_cited(
    file: str | None, line: int | None, cited: list[tuple[str, int, int]]
) -> bool:
    """True when `file:line` matches any extracted citation path/line or range."""
    norm_file = _norm_citation_path(file)
    if not norm_file or not isinstance(line, int):
        return False
    for path, start, end in cited:
        if (
            path == norm_file
            or path.endswith("/" + norm_file)
            or norm_file.endswith("/" + path)
        ) and start <= line <= end:
            return True
    return False
# "X is cached" and "X is not cached" share almost every word — high similarity, opposite
# meaning. A polarity mismatch vetoes a collapse outright.
_NEGATION = re.compile(
    r"\b(not|no|never|without|non|un|cannot|tidak|bukan|tanpa|belum|jangan)\b"
)


def _facts_path(project_root: Path) -> Path:
    return workflow_paths(project_root)["facts_store"]


class _FactLock(OwnedFileLock):
    """Cross-process advisory lock around the facts.jsonl read-modify-write.

    ingest/prune both load the whole store, mutate it, and rewrite it. Two sessions doing
    that at once (the norm for one project) would each save their own view, and the second
    write would silently drop the first's additions. An O_EXCL lock-file serialises them.

    Ownership lives in utils/owned_lock.py: a lock is taken over only when its recorded
    owner is no longer running, and release removes only a lock this holder still owns.
    A live holder past the wait raises TimeoutError; ingest reports that as
    `fact_ingest_error` rather than writing beside it.
    """

    def __init__(self, project_root: Path):
        super().__init__(_facts_path(project_root).with_name(LOCK_FILENAME), LOCK_TTL_SECONDS)


def _policies(project_root: Path) -> dict:
    """Project-local tuning knobs; falls back to module constants when absent."""
    try:
        config = read_json_file(workflow_paths(project_root)["config"])
    except (OSError, ValueError):
        return {}
    policies = config.get("policies")
    return policies if isinstance(policies, dict) else {}


def _policy_int(project_root: Path, key: str, fallback: int) -> int:
    value = _policies(project_root).get(key, fallback)
    try:
        value = int(value)
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


# Function words of the two languages tasks arrive in. Matching on them is matching on
# grammar: an English task shared `the` with nearly every stored claim, and an Indonesian
# task shared `yang` with none of them, so the same intent was over-served in one
# language and starved in the other. Only words of three or more letters are listed —
# the tokenizer never produces shorter ones.
STOPWORDS = frozenset(
    """
    the and for are was were with that this these those from into onto over under than
    then them they their there here what when where which while who whom whose why how
    has have had not but its can could should would will shall may might must does did
    done any all each every some such only also very just more most less least other
    about after before again against between both during through until upon via per
    yang dan atau untuk dari dengan pada dalam ini itu tidak bukan ada akan sudah belum
    juga saja oleh karena agar supaya jika kalau maka bahwa apa apakah bagaimana gimana
    mana siapa kenapa mengapa lalu kemudian serta sebagai seperti para nya kan dong
    lakukan buat bikin coba tolong mohon harus bisa dapat lagi masih sangat lebih
    """.split()
)
# Path segments so common that sharing one says nothing about relevance.
GENERIC_PATH_TOKENS = frozenset(
    """
    core src lib app tests test checks dist config docs utils tools main index init
    module modules common shared base py md json yaml yml txt js ts
    """.split()
)
_TOKEN = re.compile(r"[a-z0-9_]{3,}")
# An identifier is anything the author would not have written as plain prose: a
# snake_case or dotted name, a camelCase word, or something in backticks.
_IDENTIFIER = re.compile(r"`([^`]+)`|\b([A-Za-z]+[A-Z_][A-Za-z0-9_]*|[a-z0-9]+(?:_[a-z0-9]+)+)\b")


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN.findall((text or "").lower()) if t not in STOPWORDS}


def _identifier_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for m in _IDENTIFIER.finditer(text or ""):
        span = m.group(1) or m.group(2) or ""
        out |= {t for t in _TOKEN.findall(span.lower()) if t not in STOPWORDS}
        if m.group(2) and "_" in m.group(2):
            out.add(m.group(2).lower())
    return out


def relevance(task: str, claim: str, path: str | None = None) -> tuple[float, int]:
    """(weighted score, identifier hits) of one claim for one task.

    Weights: an identifier both sides name is worth 2, an ordinary word 1, a token found
    only in the fact's path 0.5 — the path says where a fact lives, not what it is about.
    Generic path segments (`core`, `tests`, `py`) and function words score nothing.
    Shared with core/knowledge/retrieve.py so facts and knowledge in one prompt agree on
    what the task is.
    """
    task_tokens = _tokens(task) - GENERIC_PATH_TOKENS
    if not task_tokens:
        return 0.0, 0
    task_ids = _identifier_tokens(task)
    claim_tokens = _tokens(claim) - GENERIC_PATH_TOKENS
    claim_ids = _identifier_tokens(claim)
    path_tokens = _tokens((path or "").replace("/", " ").replace("\\", " ").replace(".", " "))
    path_tokens -= GENERIC_PATH_TOKENS
    path_tokens -= claim_tokens

    shared = task_tokens & claim_tokens
    id_hits = len(shared & (task_ids | claim_ids))
    words = len(shared) - id_hits
    path_hits = len(task_tokens & path_tokens)
    score = id_hits * IDENTIFIER_WEIGHT + words * WORD_WEIGHT + path_hits * PATH_WEIGHT
    return score, id_hits


def _policy_limit(project_root: Path, role: str | None) -> int:
    """The fact limit for one role: `fact_relevant_limits[role]`, else the scalar key."""
    scalar = _policy_int(project_root, "fact_relevant_limit", RELEVANT_LIMIT)
    per_role = _policies(project_root).get("fact_relevant_limits")
    if role and isinstance(per_role, dict) and role in per_role:
        try:
            value = int(per_role[role])
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    # An explicit scalar override is the user's number and wins over the role default.
    if "fact_relevant_limit" in _policies(project_root):
        return scalar
    return RELEVANT_LIMITS.get(role or "", scalar)


def _policy_float(project_root: Path, key: str, fallback: float) -> float:
    """A non-negative float policy. 0 is a value (no floor, no penalty), not a missing key;
    negative, non-finite and non-numeric values read as `fallback`."""
    value = _policies(project_root).get(key, fallback)
    if isinstance(value, bool):
        return fallback
    try:
        value = float(value)
    except (TypeError, ValueError):
        return fallback
    return value if 0 <= value < float("inf") else fallback


def _policy_bool(project_root: Path, key: str, fallback: bool) -> bool:
    value = _policies(project_root).get(key, fallback)
    return value if isinstance(value, bool) else fallback


def _uncited_decay_tiers(project_root: Path) -> list[tuple[int, float]]:
    """`fact_uncited_decay_thresholds` paired with `fact_uncited_decay_factors`.

    Thresholds must be positive integers in strictly ascending order and factors numbers
    in (0, 1], one per threshold. Anything else reads as the defaults: a malformed tier
    table must not quietly turn decay into an eviction.
    """
    policies = _policies(project_root)
    thresholds = policies.get("fact_uncited_decay_thresholds", list(UNCITED_DECAY_THRESHOLDS))
    factors = policies.get("fact_uncited_decay_factors", list(UNCITED_DECAY_FACTORS))
    default = list(zip(UNCITED_DECAY_THRESHOLDS, UNCITED_DECAY_FACTORS))
    if not (isinstance(thresholds, list) and isinstance(factors, list)):
        return default
    if not thresholds or len(thresholds) != len(factors):
        return default
    tiers: list[tuple[int, float]] = []
    for threshold, factor in zip(thresholds, factors):
        if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
            return default
        if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not 0 < factor <= 1:
            return default
        if tiers and threshold <= tiers[-1][0]:
            return default
        tiers.append((threshold, float(factor)))
    return tiers


def uncited_decay_factor(streak: int, tiers: list[tuple[int, float]]) -> float:
    """The rank-score factor for `streak` consecutive uncited serves: the highest tier reached."""
    factor = 1.0
    for threshold, tier_factor in tiers:
        if streak >= threshold:
            factor = tier_factor
    return factor


def _normalize(claim: str) -> str:
    text = _FILELINE.sub("", claim)          # drop file:line
    text = re.sub(r"\[[^\]]*\]", "", text)   # drop [tags]
    text = text.replace("*", "").replace("`", "")  # drop markdown emphasis/code ticks
    return re.sub(r"\s+", " ", text).strip().lower()


def _words(normalized: str) -> set[str]:
    return set(_WORD.findall(normalized))


def _similar(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _signature(
    claim: str, category: str | None, anchor_hash: str | None, line: int | None
) -> dict:
    normalized = _normalize(claim)
    return {
        "words": _words(normalized),
        "negated": bool(_NEGATION.search(normalized)),
        "category": category,
        "anchor_hash": anchor_hash,
        "line": line,
    }


def _fact_signature(fact: dict) -> dict:
    return _signature(
        fact.get("claim", ""),
        fact.get("category"),
        fact.get("anchor_hash"),
        fact.get("line"),
    )


def _is_duplicate(
    sig: dict, others: list[dict], *, allow_line_proximity: bool = False
) -> bool:
    """Two same-file claims are the same fact only when EVERY guard agrees.

    Word similarity alone is not identity: it happily merges a claim with its own
    negation, or two unrelated facts that happen to share vocabulary. Each guard below
    exists to veto one of those false merges, and a veto always means "keep both".
    """
    for other in others:
        if sig["category"] != other["category"]:
            continue  # a [config] value and an [invariant] are not interchangeable
        if sig["negated"] != other["negated"]:
            continue  # opposite polarity — never the same fact
        same_anchor = (
            sig["anchor_hash"] is not None
            and sig["anchor_hash"] == other["anchor_hash"]
        )
        near_line = (
            allow_line_proximity
            and sig["line"] is not None
            and other["line"] is not None
            and abs(sig["line"] - other["line"]) <= LINE_PROXIMITY
        )
        if not (same_anchor or near_line):
            continue  # different anchor → treat as different facts
        if sig["words"] == other["words"]:
            return True
        if min(len(sig["words"]), len(other["words"])) < MIN_WORDS_FOR_SIMILARITY:
            continue
        if _similar(sig["words"], other["words"]) >= DUPLICATE_SIMILARITY:
            return True
    return False


# A sibling section starts at column 0 with a snake_case key and a colon — the shape
# every block in the agent's output format uses (`grounded:`, `external:`, `confidence:`).
# Trailing text after the colon still counts: `external: none (...)` ends the previous
# block, it is NOT a continuation of the last bullet.
_SECTION_HEADER = re.compile(r"^[a-z][a-z0-9_]{0,30}:(\s|$)")
_BULLET = re.compile(r"^[-*•]\s*")


def is_prose_heading(line: str, after_blank: bool) -> bool:
    """Whether `line` opens a group of its own, such as `Next steps (not done yet):`.

    Providers write headings the contract does not name. The blank line before it is what
    tells a heading from a wrapped line that happens to end in a colon.
    """
    if not after_blank or not line or line[0].isspace():
        return False
    text = line.strip().strip("*_# ")
    return text.endswith(":") and not (_BULLET.match(line) and not line.startswith("**"))


def drop_uncited_group(out: list[str], start: int) -> None:
    """Remove the bullets from `start` on when a prose heading opened them and none cites a line.

    Most such headings sort claims by topic, and those stay. A list without a single
    `file:line` is something else, usually the steps of a plan. `start` 0 is the part right
    under the section's own header, which always stays: there a missing citation is a defect
    to report.
    """
    if start and not any(_FILELINE.search(item) for item in out[start:]):
        del out[start:]


def _parse_block(content: str, header: str) -> list[str]:
    """Bullet lines under `header:`, up to the next section header.

    Blank lines, sub-bullets, fenced blocks, and alternate bullet markers do not end
    the section; only a genuine new section does. A prose heading groups the bullets below
    it (`drop_uncited_group`).
    """
    out: list[str] = []
    collecting = False
    in_fence = False
    after_blank = False
    group = 0  # where the bullets of the current prose heading start
    header_prefix = header.lower() + ":"

    for line in content.splitlines():
        stripped = line.strip()

        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        if not collecting:
            if stripped.lower().startswith(header_prefix):
                collecting = True
                inline = stripped[len(header_prefix):].strip()
                if inline and inline.lower() != "none":
                    out.append(_BULLET.sub("", inline).strip())
            continue

        if not re.search(r"\w", stripped):  # empty, or a rule such as `---`
            after_blank = True
            continue  # blank lines separate bullets, they do not end the section
        # Unindented on purpose: an indented `key:` is sub-structure of the current
        # bullet, only a column-0 key opens the next section.
        if _SECTION_HEADER.match(line) and not _BULLET.match(stripped):
            break
        if stripped.startswith("[") and stripped.endswith("]"):
            break  # a bracketed block marker, e.g. [DIGEST]
        if is_prose_heading(line, after_blank):
            drop_uncited_group(out, group)
            group = len(out)
            after_blank = False
            continue
        after_blank = False
        if _BULLET.match(stripped):
            out.append(_BULLET.sub("", stripped).strip())
            continue
        if len(out) > group:
            # Continuation of the previous bullet (wrapped line).
            out[-1] = f"{out[-1]} {stripped}".strip()

    drop_uncited_group(out, group)
    return [o for o in out if o and o.lower() != "none"]


def _extract_fileline(text: str) -> tuple[str | None, int | None]:
    m = _FILELINE.search(text)
    return (m.group(1), int(m.group(2))) if m else (None, None)


def _extract_filelines(text: str) -> list[tuple[str, int]]:
    """Every distinct `file:line` in a claim, in order. The first is the primary anchor."""
    out: list[tuple[str, int]] = []
    for m in _FILELINE.finditer(text or ""):
        key = (m.group(1), int(m.group(2)))
        if key not in out:
            out.append(key)
    return out


def _extract_category(text: str) -> str | None:
    m = _CATEGORY.match(text.strip())
    return m.group(1).lower() if m else None


def _line_hash(text: str) -> str:
    """The anchor value for one line of source. Whitespace is stripped first, so
    re-indenting a block does not invalidate every fact anchored inside it."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


# Directories a short citation is never resolved into: dependencies, build output, caches
# and Exoma's own workspace. A citation that only exists in there is not project evidence.
_INDEX_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".workflow", "node_modules", "vendor", "__pycache__",
    ".venv", "venv", "env", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "dist", "build", "target", ".next", "coverage", "graphify-out",
})
# Past this many files the index is not built and short citations stay unverified: walking
# a monorepo once per scan would cost more than the certification is worth. Not measured;
# this repository has a few hundred files.
_INDEX_MAX_FILES = 20000
# How long one built index answers for a root. A scan or an ingest finishes well inside
# this; the bound is what keeps a long-lived process from resolving against a stale tree.
_INDEX_TTL_SECONDS = 5.0
_INDEX_CACHE: dict[str, tuple[float, dict[str, list[str]] | None]] = {}
# The index's clock, a module attribute so a test can move it past the TTL.
_clock = time.monotonic


def _project_file_index(root: Path) -> dict[str, list[str]] | None:
    """Lowercased basename -> every root-relative posix path carrying it (on-disk case),
    or None when too large. Keyed lowercase so one index serves both the exact and the
    Windows case-folded lookup."""
    key = os.path.normcase(str(root))
    cached = _INDEX_CACHE.get(key)
    now = _clock()
    if cached is not None and now - cached[0] <= _INDEX_TTL_SECONDS:
        return cached[1]
    index: dict[str, list[str]] | None = {}
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _INDEX_SKIP_DIRS]
        rel_dir = os.path.relpath(dirpath, root).replace("\\", "/")
        for name in filenames:
            count += 1
            if count > _INDEX_MAX_FILES:
                index = None
                break
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            index.setdefault(name.lower(), []).append(rel)
        if index is None:
            break
    _INDEX_CACHE[key] = (now, index)
    return index


def resolve_project_file(
    project_root: Path, file: str | None, casefold: bool | None = None
) -> str | None:
    """The root-relative posix path a citation names, or None when it names none.

    A citation is first read as written, relative to the project root. A proxy often cites
    a path relative to some other base (`cli.py:54` for `src/exoma/cli.py`), and that used
    to count as an uncertified anchor, which capped the confidence of a run whose every
    claim was right. So a relative citation that does not resolve directly falls back to a
    path-suffix match over the project's files, accepted only when EXACTLY ONE file ends
    with it on a component boundary. Two candidates (`check.py` at the root and under
    `src/exoma/`) leave it unresolved: picking one would certify a line nobody checked.
    Absolute paths and `..` segments get no fallback.

    On Windows (`casefold` defaults to it) the suffix match ignores case, as the execution
    scope does (`core.runtime.execution.in_scope`): `CLI.py` names `src/exoma/cli.py`, and
    two files differing only in case are two candidates, so neither is picked. The path
    returned is always the on-disk spelling.
    """
    if not file:
        return None
    if casefold is None:
        casefold = os.name == "nt"
    try:
        root = Path(project_root).resolve()
        path = (root / file).resolve()
    except (OSError, ValueError, RuntimeError):  # RuntimeError: a link loop, before Python 3.13
        return None
    if (path == root or root in path.parents) and path.is_file():
        return path.relative_to(root).as_posix()
    cited = str(file).replace("\\", "/")
    while cited.startswith("./"):
        cited = cited[2:]
    if not cited or os.path.isabs(cited) or ":" in cited or ".." in cited.split("/"):
        return None
    index = _project_file_index(root)
    if not index:
        return None
    want = cited.lower() if casefold else cited
    candidates = [
        rel for rel in index.get(cited.rsplit("/", 1)[-1].lower(), [])
        if (have := rel.lower() if casefold else rel) == want or have.endswith("/" + want)
    ]
    if len(candidates) != 1:
        return None
    try:
        found = (root / candidates[0]).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if root not in found.parents or not found.is_file():
        return None
    return candidates[0]


def _read_lines(project_root: Path, file: str | None) -> list[str] | None:
    """Lines of a project file, or None if it cannot be read as one.

    The containment check is the reason this is not just `read_text`: `file` arrives from a
    stored fact, and a fact claiming `../../etc/passwd` must not turn into a read outside
    the project root. `resolve_project_file` decides which file a citation names.
    """
    rel = resolve_project_file(project_root, file)
    if rel is None:
        return None
    try:
        path = (Path(project_root).resolve() / rel).resolve()
    except (OSError, ValueError):
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _anchor_hash(project_root: Path, file: str | None, line: int | None) -> str | None:
    """Hash the referenced line's content. None if file/line is missing or out of range
    (used as the light ingest-time verify AND the read-time staleness check)."""
    if not line:
        return None
    lines = _read_lines(project_root, file)
    if lines is None or line < 1 or line > len(lines):
        return None
    return _line_hash(lines[line - 1])


def _hash_index(
    project_root: Path, file: str | None, cache: dict | None = None
) -> dict[str, list[int]]:
    """Every line hash in a file mapped to the line numbers carrying it.

    Built once per file per call via `cache`: without it, a store where many facts point at
    the same edited file re-reads and re-hashes that file once per fact.
    """
    if cache is not None and file in cache:
        return cache[file]
    lines = _read_lines(project_root, file)
    index: dict[str, list[int]] = {}
    for number, text in enumerate(lines or [], 1):
        index.setdefault(_line_hash(text), []).append(number)
    if cache is not None:
        cache[file] = index
    return index


def current_anchor_line(
    project_root: Path,
    file: str | None,
    line: int | None,
    anchor_hash: str | None,
    cache: dict | None = None,
) -> int | None:
    """Where this fact's anchor text lives NOW, or None if the fact can no longer be placed.

    Staleness used to be decided by one question — does line N still hash to the recorded
    value? — which conflates two very different events. A line whose CONTENT changed is a
    fact that may well have stopped being true. A line that merely MOVED, because something
    was inserted above it, is the same source text at a new index: the fact is intact and
    only the lookup is wrong. The first question was answering both, so inserting a block at
    the top of a file silently invalidated every fact anchored below it.

    So: try the recorded line first, and if that fails, look for the recorded hash elsewhere
    in the file. A UNIQUE match is a relocation — same text, new position, nothing about the
    claim weakened. Anything else is still a drop.

    The uniqueness rule is what keeps this honest. Anchor text like a lone `)`, or a bare
    docstring delimiter, hashes identically on dozens of lines, and picking the first would
    hand back a fact pointing at unrelated code with full confidence. An anchor that cannot
    single out a line never identified anything in the first place; it is dropped exactly as
    before.
    """
    if not anchor_hash:
        return None
    if line and _anchor_hash(project_root, file, line) == anchor_hash:
        return line
    matches = _hash_index(project_root, file, cache).get(anchor_hash) or []
    return matches[0] if len(matches) == 1 else None


def _load_facts(project_root: Path) -> list[dict]:
    path = _facts_path(project_root)
    if not path.exists():
        return []
    facts: list[dict] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            facts.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return facts


def _dedupe(facts: list[dict], *, allow_line_proximity: bool = False) -> list[dict]:
    """Collapse duplicate claims anchored to the same file, keeping the first.

    The store is append-only, so a rephrased-but-identical fact would otherwise be
    stored (and later injected) once per phrasing.

    `allow_line_proximity` is for READ-time trimming only, where dropping a near-duplicate
    costs nothing. Persistent collapse (save/ingest/prune) leaves it off, so a stored
    record is deleted only when another record carries the very same anchor.

    A quarantined fact wins its duplicate group wherever it sits in the store. Quarantine
    is a person's explicit withhold; keeping the first of the group let an active copy of
    the same claim outlive it, and that copy would be served in its place.
    """
    kept_at: list[int] = []
    per_file: dict[str | None, list[dict]] = {}
    # Quarantined facts are matched first, so a duplicate of one is the copy that drops.
    order = sorted(
        range(len(facts)), key=lambda index: _fact_status(facts[index]) != STATUS_QUARANTINED
    )
    for index in order:
        fact = facts[index]
        sig = _fact_signature(fact)
        if not sig["words"]:
            continue
        file = fact.get("file")
        if _is_duplicate(
            sig, per_file.get(file, []), allow_line_proximity=allow_line_proximity
        ):
            continue
        per_file.setdefault(file, []).append(sig)
        kept_at.append(index)
    return [facts[index] for index in sorted(kept_at)]


def _evict(project_root: Path, facts: list[dict], cap: int) -> list[dict]:
    """Keep `cap` facts, chosen by value; the store's order is preserved among them.

    The store used to keep its newest tail, which evicted a fact served in every session
    for a month the moment enough new ones arrived. Value here is use first (`hits`), then
    how recently it was used or, never used, captured, then position. A store whose facts
    were never served ranks by capture time and position — the old newest-tail rule.

    Every evicted fact is archived to `fact_history.jsonl` first (`evicted_over_cap`). A
    fact whose archive write fails is not evicted this time: it stays, over the cap, until
    a later save can record it, as `prune` does for unplaceable facts.
    """
    if len(facts) <= cap:
        return facts
    usage = _load_usage(project_root)

    def value(item: tuple[int, dict]) -> tuple:
        index, fact = item
        entry = usage.get(_fact_key(fact))
        entry = entry if isinstance(entry, dict) else {}
        last = entry.get("last_used") or fact.get("captured_at") or ""
        status = _fact_status(fact)
        tier = 2 if status == STATUS_ACTIVE else (1 if status == STATUS_DEMOTION_CANDIDATE else 0)
        return (tier, _usage_int(entry, "hits"), str(last), index)

    keep = sorted(enumerate(facts), key=value, reverse=True)[:cap]
    kept_at = {index for index, _ in keep}
    unarchived = _archive_evicted(
        project_root, [(index, fact) for index, fact in enumerate(facts) if index not in kept_at]
    )
    return [fact for index, fact in enumerate(facts) if index in kept_at or index in unarchived]


def _archive_evicted(project_root: Path, evicted: list[tuple[int, dict]]) -> set[int]:
    """Append each evicted fact to `fact_history.jsonl`; the indexes whose write failed.

    A fact whose row landed leaves the store; one whose row did not stays, over the cap,
    until a later save records it. Deciding per fact, rather than keeping every fact when
    any write failed, is what stops the facts that were recorded from being recorded again
    on every save while the stream keeps failing.
    """
    from exoma.core.evidence.runtime_io import append_fact_history

    stamp = now_iso()
    failed: set[int] = set()
    for index, fact in evicted:
        ok = append_fact_history(
            project_root,
            {
                "fact_key": _fact_key(fact),
                "archived_at": stamp,
                "archive_reason": "evicted_over_cap",
                "fact": fact,
            },
        )
        if not ok:
            failed.add(index)
    return failed


def _save_facts(project_root: Path, facts: list[dict], *, evict: bool = True) -> int:
    path = _facts_path(project_root)
    facts = _dedupe(facts)
    if evict:
        facts = _evict(
            project_root, facts, _policy_int(project_root, "fact_max_facts", MAX_FACTS)
        )
    atomic_write_text(
        path,
        "\n".join(json.dumps(f, ensure_ascii=False) for f in facts) + ("\n" if facts else ""),
    )
    return len(facts)


def _recurrence_counts(
    project_root: Path,
    exclude_session_id: str | None = None,
    injected: set[str] | None = None,
) -> dict[str, int]:
    """normalized grounded claim -> number of DISTINCT sessions whose logs contain it.

    The CURRENT session is excluded: its output.raw.md is written before ingest runs,
    so counting it lets a fact that was injected as a KNOWN_FACT (and merely echoed
    back by second_agent) raise its own recurrence — evidence laundering, not support.

    `injected` extends that guard ACROSS sessions: any claim already in the store gets
    injected as a KNOWN_FACT into every later run, so its reappearance in those runs'
    `grounded` blocks is an echo, not independent support. Such claims are skipped in all
    sessions, not just the current one.
    """
    paths = workflow_paths(project_root)
    sessions = paths["sessions_dir"]
    cache_path = paths["recurrence_cache"]
    if not sessions.exists():
        return {}
    excluded = _safe_component(exclude_session_id) if exclude_session_id else None
    injected_norms = injected or set()
    cache = _load_claim_cache(cache_path)
    dirty = False
    per_claim: dict[str, set[str]] = {}
    for sdir in sessions.iterdir():
        logs = sdir / "logs"
        if not (sdir.is_dir() and logs.exists()):
            continue
        if excluded and sdir.name == excluded:
            continue
        runs = sorted((p for p in logs.iterdir() if p.is_dir()), key=lambda p: p.name)
        fingerprint_parts: list[str] = []
        for run in runs:
            out = run / "output.raw.md"
            try:
                stat = out.stat()
                fingerprint_parts.append(
                    f"{run.name}:{stat.st_mtime_ns}:{stat.st_size}"
                )
            except OSError:
                fingerprint_parts.append(f"{run.name}:missing")
        fingerprint = hashlib.sha256(
            "\n".join(fingerprint_parts).encode("utf-8")
        ).hexdigest()[:24]
        entry = cache.get(sdir.name)
        if entry and entry.get("fingerprint") == fingerprint:
            seen = set(entry.get("claims") or [])
        else:
            seen = set()
            for run in runs:
                out = run / "output.raw.md"
                if not out.exists():
                    continue
                try:
                    content = out.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for claim in _parse_block(content, "grounded"):
                    norm = _normalize(claim)
                    if norm:
                        seen.add(norm)
            cache[sdir.name] = {"fingerprint": fingerprint, "claims": sorted(seen)}
            dirty = True
        # The injected filter is applied AFTER the cache, never baked into it: it varies
        # per call, and a cache that folded it in would answer the wrong question later.
        for norm in seen - injected_norms:
            per_claim.setdefault(norm, set()).add(sdir.name)

    if dirty:
        _save_claim_cache(cache_path, cache, {p.name for p in sessions.iterdir()})
    return {claim: len(dirs) for claim, dirs in per_claim.items()}


_CLAIM_CACHE_FILE = "recurrence-cache.json"


def _load_claim_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_claim_cache(path: Path, cache: dict, live: set[str]) -> None:
    """Best-effort write, dropping sessions that no longer exist.

    Pruning here rather than never: `prune_jobs` deletes old session dirs, and a cache
    that only grew would outlive the data it describes.
    """
    try:
        pruned = {k: v for k, v in cache.items() if k in live}
        atomic_write_text(path, json.dumps(pruned))
    except OSError:
        pass


def ingest(
    project_root: Path,
    content: str,
    session_id: str,
    stats: dict | None = None,
    *,
    branch: str | None = None,
    commit: str | None = None,
    served_claims: list[str] | None = None,
    unvouched: list[str] | None = None,
) -> int:
    """Promote qualifying claims from one run's output into the fact store. Returns count added.

    The whole read-modify-write runs under _FactLock so a concurrent ingest in another
    session cannot overwrite this one's additions.

    Every `file:line` a claim cites must resolve, not only the first. The store used to
    hash the first anchor and ignore the rest, so a claim citing one real line and one
    file that does not exist was stored whole — and served later with the false half
    attached. `stats`, when given, receives the counts the telemetry reports:
    `rejected_anchor`, `rejected_length`, `duplicates`, `rejected_echo`,
    `rejected_unvouched`.

    `served_claims` are claims this call was handed as leads (evidence_pool). One that
    comes back at the same anchor is an echo of the earlier answer, not a finding of this
    run, and is not promoted.

    `unvouched` are cited files nobody can say held still during the run
    (file_snapshot.compare). A claim citing one would be anchored to a line it may not
    describe, so it is refused; the other claims are judged as usual.
    """
    counts = stats if stats is not None else {}
    for key in ("rejected_anchor", "rejected_length", "duplicates", "rejected_echo", "rejected_unvouched"):
        counts.setdefault(key, 0)
    max_chars = _policy_int(project_root, "fact_max_claim_chars", MAX_CLAIM_CHARS)
    with _FactLock(project_root):
        loaded = _load_facts(project_root)
        existing = _dedupe(loaded)
        collapsed = len(loaded) - len(existing)
        seen: dict[str | None, list[dict]] = {}
        for fact in existing:
            sig = _fact_signature(fact)
            if sig["words"]:
                seen.setdefault(fact.get("file"), []).append(sig)
        added = 0
        served: dict[str | None, list[dict]] = {}
        for served_claim in served_claims or []:
            for f, n in _extract_filelines(served_claim):
                resolved = resolve_project_file(project_root, f) or f
                served.setdefault(resolved, []).append(
                    _signature(served_claim, None, _anchor_hash(project_root, resolved, n), n)
                )

        def _try_add(
            raw_claim: str, category: str, origin: str = ORIGIN_DISCOVERED
        ) -> None:
            nonlocal added
            refs = _extract_filelines(raw_claim)
            if not refs:
                counts["rejected_anchor"] += 1
                return
            # Stored under the path the citation resolved to, so `cli.py:54` and
            # `src/exoma/cli.py:54` are one file for dedupe and staleness, not two.
            refs = [(resolve_project_file(project_root, f) or f, n) for f, n in refs]
            if any(f in (unvouched or ()) for f, _ in refs):
                counts["rejected_unvouched"] += 1
                return
            hashes = [_anchor_hash(project_root, f, n) for f, n in refs]
            if any(h is None for h in hashes):
                # ingest-time verify: any anchor gone/invalid → skip stale-at-birth
                counts["rejected_anchor"] += 1
                return
            claim = _CATEGORY.sub("", raw_claim).strip()
            if len(claim) > max_chars:
                counts["rejected_length"] += 1
                return
            (file, line), anchor = refs[0], hashes[0]
            sig = _signature(claim, category, anchor, line)
            if not sig["words"]:
                return
            if _is_duplicate(sig, seen.get(file, [])):
                counts["duplicates"] += 1
                return
            # Compared without the category: the pool serves `grounded` claims, which have none.
            if _is_duplicate({**sig, "category": None}, served.get(file, [])):
                counts["rejected_echo"] += 1
                return
            seen.setdefault(file, []).append(sig)
            fact = {
                "claim": claim,
                "category": category,
                "file": file,
                "line": line,
                "anchor_hash": anchor,
                "origin": origin,
                "captured_at": now_iso(),
                "session": session_id,
                "provenance": {
                    "branch": branch,
                    "commit": commit,
                    "module_scope": _module_scope(file),
                },
                "lifecycle": _default_lifecycle(),
            }
            if len(refs) > 1:
                # The primary anchor stays in file/line/anchor_hash, where every reader
                # written before this field already looks; the rest ride beside it.
                fact["anchors"] = [
                    {"file": f, "line": n, "anchor_hash": h}
                    for (f, n), h in zip(refs[1:], hashes[1:])
                ]
            existing.append(fact)
            added += 1

        # Everything already stored is exactly what load_relevant injects as a KNOWN_FACT
        # into later runs, so its reappearance in their `grounded` is an echo, not support.
        # Feed that set to recurrence so an injected fact can never re-promote itself.
        injected = {_normalize(f.get("claim", "")) for f in existing}

        # 1) explicit durable facts (config/pattern/invariant) — read from THIS run's output
        for item in _parse_block(content, "durable_facts"):
            _try_add(item, _extract_category(item) or "invariant")

        # 2) grounded claims recurring across >= threshold distinct OTHER sessions
        threshold = _policy_int(
            project_root, "fact_recurrence_threshold", RECURRENCE_THRESHOLD
        )
        recurrence = _recurrence_counts(
            project_root, exclude_session_id=session_id, injected=injected
        )
        for claim in _parse_block(content, "grounded"):
            if recurrence.get(_normalize(claim), 0) >= threshold:
                _try_add(claim, "recurring")

        if added or collapsed:
            _save_facts(project_root, existing)
        return added


def _fact_key(fact: dict) -> str:
    """Stable identity of one stored fact for the usage sidecar."""
    raw = f"{fact.get('file')}|{fact.get('anchor_hash')}|{_normalize(fact.get('claim', ''))}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def fact_key(fact: dict) -> str:
    """Public alias for `_fact_key`, used by attribution telemetry."""
    return _fact_key(fact)


def fact_statuses(project_root: Path) -> dict[str, str]:
    """Lifecycle status of every stored fact, by the key `fact_key` gives it."""
    return {_fact_key(fact): _fact_status(fact) for fact in _load_facts(project_root)}


def served_fact_refs(facts: list[dict]) -> list[dict]:
    """Identity of each served fact, for the call's archived meta (EXP-013).

    `key` is the usage-sidecar key, so a replay can join a call to the store; file and line
    are the anchor as served, which is what an answer would cite.
    """
    return [
        {"key": _fact_key(f), "file": f.get("file"), "line": f.get("line")}
        for f in facts
    ]


def _usage_path(project_root: Path) -> Path:
    return _facts_path(project_root).with_name(USAGE_FILENAME)


def read_store_text(path: Path) -> str | None:
    """A store's text, or None only when the file does not exist.

    For a caller that writes back what it read: treating an unreadable file as an empty one
    would replace the whole store with that caller's single row. Windows refuses a read for
    a moment while another process holds or replaces the file, so that is retried first.
    Raises OSError when the file is there and stays unreadable.
    """
    for delay in (*REPLACE_RETRY_DELAYS, None):
        try:
            return path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return None
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)
    return None


def _parse_usage(text: str | None) -> dict:
    try:
        data = json.loads(text or "")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _load_usage(project_root: Path) -> dict:
    """The usage sidecar for ranking and eviction, where an unreadable one ranks nothing."""
    try:
        return _parse_usage(_usage_path(project_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _read_usage(path: Path) -> dict | None:
    """The sidecar's counts, `{}` when there are none yet, None when the file is corrupt."""
    try:
        text = read_store_text(path)
        data = json.loads(text) if text and text.strip() else {}
    except ValueError:  # not JSON, or not UTF-8
        return None
    return data if isinstance(data, dict) else None


def _read_usage_for_update(project_root: Path) -> dict:
    """The sidecar for a caller about to write it back; a corrupt one is kept beside it.

    Raising would stop the counting for good, and starting empty in place would destroy the
    only copy, so the file moves to `<name>.corrupt` (the newest one is kept) first. That
    rare move takes the store lock and reads again: another call may have moved the file and
    written a good one meanwhile, and that one must not end up as the corrupt copy.
    """
    path = _usage_path(project_root)
    usage = _read_usage(path)
    if usage is not None:
        return usage
    with _FactLock(project_root):
        usage = _read_usage(path)
        if usage is not None:
            return usage
        replace_with_retry(path, path.with_name(f"{path.name}.corrupt"))
    return {}


def _usage_int(entry: object, field: str) -> int:
    """A non-negative integer field of one usage entry; anything malformed reads as 0."""
    if not isinstance(entry, dict):
        return 0
    value = entry.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def record_citations(project_root: Path, items: list[dict]) -> dict:
    """Record one finished call's use of its served facts: `hits`, `last_used`, `uncited`.

    Every fact injected into the call counts one hit. One cited anywhere in its answer
    resets its `uncited` streak to 0; one not cited counts one more. Only items of
    `source_origin` fact that were injected count. The caller passes only calls that
    reached an answer of their own: a failed call or a reuse hit used no fact, and says
    nothing about whether one was worth citing.

    All three live in the usage sidecar (`facts-usage.json`), not in facts.jsonl: rewriting
    the store per call would put every delegated call behind `_FactLock`, which ingest and
    prune hold for a whole read-modify-write (only moving a corrupt sidecar aside takes it).
    The sidecar is written without the lock, by this function alone: two calls racing lose
    one update of a ranking-only signal, which eviction and decay can afford and a fact
    cannot. Raises OSError when the sidecar cannot be read or written, so the caller can
    record it and the counts already there are not overwritten. A corrupt sidecar is moved
    aside, then counting starts over.
    """
    cited_by_key: dict[str, bool] = {}
    for item in items or []:
        if not isinstance(item, dict) or item.get("source_origin") != "fact" or not item.get("injected"):
            continue
        knowledge_id = str(item.get("knowledge_id") or "")
        if not knowledge_id.startswith("fact:") or len(knowledge_id) <= len("fact:"):
            continue
        key = knowledge_id[len("fact:"):]
        cited_by_key[key] = cited_by_key.get(key, False) or bool(item.get("referenced"))
    if not cited_by_key:
        return {"cited": 0, "uncited": 0}
    usage = _read_usage_for_update(project_root)
    stamp = now_iso()
    for key, cited in cited_by_key.items():
        entry = usage.get(key)
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry["hits"] = _usage_int(entry, "hits") + 1
        entry["last_used"] = stamp
        entry["uncited"] = 0 if cited else _usage_int(entry, "uncited") + 1
        usage[key] = entry
    atomic_write_text(_usage_path(project_root), json.dumps(usage, sort_keys=True))
    cited_count = sum(1 for cited in cited_by_key.values() if cited)
    return {"cited": cited_count, "uncited": len(cited_by_key) - cited_count}


def _anchors_placeable(project_root: Path, fact: dict, cache: dict) -> dict | None:
    """The fact with every anchor placed where its text sits today, or None if any is gone.

    The primary anchor is file/line/anchor_hash; any extra ones ride in `anchors`. A fact
    is only as fresh as its weakest citation, so one unplaceable extra drops the fact.
    Returns the SAME dict when nothing moved, a copy when something did.
    """
    placed = current_anchor_line(
        project_root, fact.get("file"), fact.get("line"), fact.get("anchor_hash"), cache
    )
    if placed is None:
        return None
    out = fact if placed == fact.get("line") else {**fact, "line": placed}
    extras = fact.get("anchors")
    if isinstance(extras, list) and extras:
        moved = []
        for extra in extras:
            if not isinstance(extra, dict):
                return None
            where = current_anchor_line(
                project_root, extra.get("file"), extra.get("line"), extra.get("anchor_hash"), cache
            )
            if where is None:
                return None
            moved.append(extra if where == extra.get("line") else {**extra, "line": where})
        if moved != extras:
            out = {**out, "anchors": moved}
    return out


def _newest_first(stamp) -> str:
    """Sort key that puts the NEWER ISO timestamp first in an ascending sort."""
    text = str(stamp or "")
    return "".join(chr(0x10FFFF - ord(ch)) for ch in text) if text else chr(0x10FFFF)


def _module_scope(file: str | None) -> str:
    """Normalized parent module directory stored as provenance-only metadata (retrieval permits cross-module facts)."""
    norm = _norm_citation_path(file)
    if not norm or "/" not in norm:
        return "."
    return norm.rsplit("/", 1)[0]


def _default_lifecycle() -> dict:
    return {
        "status": STATUS_ACTIVE,
        "outcome_stats": {
            "helpful": 0,
            "harmful": 0,
            "neutral": 0,
            "unattributable": 0,
        },
        "baseline_helpful": 0,
        "baseline_harmful": 0,
        "conflict_reason": None,
        "history": [],
    }


def _ensure_lifecycle(fact: dict) -> dict:
    raw = fact.get("lifecycle")
    if not isinstance(raw, dict):
        return _default_lifecycle()
    base = _default_lifecycle()
    status = raw.get("status")
    if status in (STATUS_ACTIVE, STATUS_DEMOTION_CANDIDATE, STATUS_QUARANTINED):
        base["status"] = status
    raw_stats = raw.get("outcome_stats")
    if isinstance(raw_stats, dict):
        for k in ("helpful", "harmful", "neutral", "unattributable"):
            val = raw_stats.get(k, 0)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                base["outcome_stats"][k] = val
    for k in ("baseline_helpful", "baseline_harmful"):
        val = raw.get(k, 0)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            base[k] = val
    if isinstance(raw.get("conflict_reason"), str) and raw.get("conflict_reason"):
        base["conflict_reason"] = raw["conflict_reason"]
    if isinstance(raw.get("history"), list):
        base["history"] = [dict(h) for h in raw["history"][-MAX_LIFECYCLE_HISTORY:] if isinstance(h, dict)]
    return base


def _fact_status(fact: dict) -> str:
    return _ensure_lifecycle(fact)["status"]


def _fact_branch(fact: dict) -> str | None:
    prov = fact.get("provenance")
    if isinstance(prov, dict) and isinstance(prov.get("branch"), str) and prov["branch"].strip():
        return prov["branch"].strip()
    if isinstance(fact.get("branch"), str) and fact["branch"].strip():
        return fact["branch"].strip()
    return None


def _branch_applicable(fact: dict, branch: str | None) -> tuple[bool, str | None]:
    if not branch:
        return True, None
    scope = fact.get("scope")
    if isinstance(scope, dict):
        excluded = scope.get("excluded_branches")
        if isinstance(excluded, list) and branch in excluded:
            return False, f"excluded_branch:{branch}"
    recorded = _fact_branch(fact)
    if (
        recorded
        and recorded != branch
        and recorded not in ("main", "master")
        and fact.get("origin") != ORIGIN_USER_PROVIDED
    ):
        return False, f"branch_mismatch:{recorded}!={branch}"
    return True, None


def _detect_fact_conflict(fact: dict, promoted_knowledge: list[dict] | None) -> str | None:
    existing_reason = _ensure_lifecycle(fact).get("conflict_reason")
    if existing_reason:
        return existing_reason
    if not promoted_knowledge:
        return None
    fact_file = _norm_citation_path(fact.get("file"))
    if not fact_file:
        return None
    fact_norm = _normalize(fact.get("claim", ""))
    fact_words = _words(fact_norm)
    if not fact_words:
        return None
    fact_neg = bool(_NEGATION.search(fact_norm))
    fact_ids = _identifier_tokens(fact.get("claim", ""))

    for doc in promoted_knowledge:
        if not isinstance(doc, dict):
            continue
        doc_id = doc.get("id") or "unknown"
        for claim in doc.get("claims") or []:
            if not isinstance(claim, dict):
                continue
            sources = claim.get("sources") or []
            same_file = False
            for src in sources:
                if isinstance(src, str) and ":" in src:
                    spath = _norm_citation_path(src.rpartition(":")[0])
                    if spath == fact_file or spath.endswith("/" + fact_file) or fact_file.endswith("/" + spath):
                        same_file = True
                        break
            if not same_file:
                continue
            stmt = str(claim.get("statement") or "")
            stmt_norm = _normalize(stmt)
            stmt_words = _words(stmt_norm)
            if not stmt_words:
                continue
            stmt_neg = bool(_NEGATION.search(stmt_norm))
            if fact_neg == stmt_neg:
                continue
            overlap = _similar(fact_words, stmt_words)
            shared_ids = fact_ids & _identifier_tokens(stmt)
            if (len(fact_words) >= 4 and len(stmt_words) >= 4 and overlap >= 0.45) or (
                shared_ids and overlap >= 0.3
            ):
                cid = claim.get("id") or "claim"
                return f"contradicts_promoted:{doc_id}#{cid}"
    return None


def load_relevant(
    project_root: Path,
    task: str,
    limit: int | None = None,
    *,
    role: str | None = None,
    stats: dict | None = None,
    trace: list[dict] | None = None,
    branch: str | None = None,
    promoted_knowledge: list[dict] | None = None,
) -> list[dict]:
    """FRESH facts relevant to `task` (stale ones dropped — never served as fresh).

    Scored by `relevance` and kept only when the raw score is at or above
    `fact_min_relevance` (default 2.0). Scope, quarantine and conflict reject before
    scoring. Soft-demotion and uncited decay only scale the rank score: they reorder the
    facts that pass the floor and never drop one on their own, so a demoted fact can still
    be served, cited, and recover. Ties break on identifier hits, then recency, then the
    claim text, so the same store, usage, and task always serve the same facts. `stats`,
    when given, receives `candidates`, `rejected_stale`, `rejected_irrelevant`, and
    `injected`, plus `rejected_scope`, `rejected_quarantined`, `rejected_conflict`, and
    `demoted_served` once one occurs.
    """
    counts = stats if stats is not None else {}
    for key in ("candidates", "rejected_stale", "rejected_irrelevant", "injected"):
        counts.setdefault(key, 0)
    if limit is None:
        limit = _policy_limit(project_root, role)
    floor = _policy_float(project_root, "fact_min_relevance", MIN_RELEVANCE_SCORE)
    scope_strict = _policy_bool(project_root, "fact_scope_strict", True)
    demotion_enabled = _policy_bool(project_root, "fact_demotion_enabled", True)
    demotion_penalty = min(
        0.95, max(0.0, _policy_float(project_root, "fact_demotion_score_penalty", DEMOTION_SCORE_PENALTY))
    )
    decay_enabled = _policy_bool(project_root, "fact_uncited_decay_enabled", True)
    decay_tiers = _uncited_decay_tiers(project_root) if decay_enabled else []
    usage = _load_usage(project_root) if decay_enabled else {}
    # read-time trimming: nothing is deleted here, so the weaker proximity signal is safe
    facts = _dedupe(_load_facts(project_root), allow_line_proximity=True)
    counts["candidates"] += len(facts)
    if not facts:
        return []
    scored: list[tuple[tuple, dict, dict]] = []
    index_cache: dict = {}
    for f in facts:
        status = _fact_status(f)
        # A moved line comes back as a copy: the dicts come from _load_facts and writing
        # through them here would edit the store from a read path. Persisting the move is
        # `prune`'s job, which holds the lock.
        placed = _anchors_placeable(project_root, f, index_cache)
        if placed is None:
            counts["rejected_stale"] += 1
            if trace is not None:
                rendered = f"{f.get('claim', '')} [{f.get('file')}:{f.get('line')}]"
                trace.append({
                    "knowledge_id": f"fact:{_fact_key(f)}",
                    "source_origin": "fact",
                    "decision": "rejected_stale",
                    "retrieval_reason": "anchor_unplaceable",
                    "applicability": f.get("origin"),
                    "freshness": "stale",
                    "source_version": f.get("anchor_hash"),
                    "branch": _fact_branch(f),
                    "injected": False,
                    "token_cost": len(rendered) // 4,
                    "file": f.get("file"),
                    "line": f.get("line"),
                    "lifecycle_status": status,
                })
            continue  # stale/invalid/unplaceable → drop, do not inject
        if status == STATUS_QUARANTINED:
            counts["rejected_quarantined"] = counts.get("rejected_quarantined", 0) + 1
            if trace is not None:
                rendered = f"{placed.get('claim', '')} [{placed.get('file')}:{placed.get('line')}]"
                trace.append({
                    "knowledge_id": f"fact:{_fact_key(placed)}",
                    "source_origin": "fact",
                    "decision": "rejected_quarantined",
                    "retrieval_reason": "lifecycle_quarantined",
                    "applicability": placed.get("origin"),
                    "freshness": "relocated" if placed is not f else "fresh",
                    "source_version": placed.get("anchor_hash"),
                    "branch": _fact_branch(placed),
                    "injected": False,
                    "token_cost": len(rendered) // 4,
                    "file": placed.get("file"),
                    "line": placed.get("line"),
                    "lifecycle_status": status,
                })
            continue
        if scope_strict:
            applicable, scope_reason = _branch_applicable(placed, branch)
            if not applicable:
                counts["rejected_scope"] = counts.get("rejected_scope", 0) + 1
                if trace is not None:
                    rendered = f"{placed.get('claim', '')} [{placed.get('file')}:{placed.get('line')}]"
                    trace.append({
                        "knowledge_id": f"fact:{_fact_key(placed)}",
                        "source_origin": "fact",
                        "decision": "rejected_scope",
                        "retrieval_reason": scope_reason or "scope_mismatch",
                        "applicability": "excluded",
                        "freshness": "relocated" if placed is not f else "fresh",
                        "source_version": placed.get("anchor_hash"),
                        "branch": _fact_branch(placed),
                        "injected": False,
                        "token_cost": len(rendered) // 4,
                        "file": placed.get("file"),
                        "line": placed.get("line"),
                        "lifecycle_status": status,
                    })
                continue
        conflict_reason = _detect_fact_conflict(placed, promoted_knowledge)
        if conflict_reason:
            counts["rejected_conflict"] = counts.get("rejected_conflict", 0) + 1
            if trace is not None:
                rendered = f"{placed.get('claim', '')} [{placed.get('file')}:{placed.get('line')}]"
                trace.append({
                    "knowledge_id": f"fact:{_fact_key(placed)}",
                    "source_origin": "fact",
                    "decision": "rejected_conflict",
                    "retrieval_reason": conflict_reason,
                    "applicability": placed.get("origin"),
                    "freshness": "relocated" if placed is not f else "fresh",
                    "source_version": placed.get("anchor_hash"),
                    "branch": _fact_branch(placed),
                    "injected": False,
                    "token_cost": len(rendered) // 4,
                    "file": placed.get("file"),
                    "line": placed.get("line"),
                    "lifecycle_status": status,
                    "conflict_reason": conflict_reason,
                })
            continue
        raw_score, id_hits = relevance(task, placed.get("claim", ""), placed.get("file"))
        freshness = "relocated" if placed is not f else "fresh"
        if raw_score < floor:
            counts["rejected_irrelevant"] += 1
            if trace is not None:
                rendered = f"{placed.get('claim', '')} [{placed.get('file')}:{placed.get('line')}]"
                trace.append({
                    "knowledge_id": f"fact:{_fact_key(placed)}",
                    "source_origin": "fact",
                    "decision": "rejected_irrelevant",
                    "retrieval_reason": f"score<{floor}",
                    "applicability": placed.get("origin"),
                    "freshness": freshness,
                    "source_version": placed.get("anchor_hash"),
                    "branch": _fact_branch(placed),
                    "injected": False,
                    "token_cost": len(rendered) // 4,
                    "file": placed.get("file"),
                    "line": placed.get("line"),
                    "score": round(raw_score, 3),
                    "lifecycle_status": status,
                })
            continue  # below the floor == irrelevant; do not pad the top-N with noise
        # Past the floor, lifecycle only reorders: the rank score scales the raw score by
        # the demotion penalty and the uncited-decay tier, and the limit does the rest.
        score = raw_score
        if demotion_enabled and status == STATUS_DEMOTION_CANDIDATE:
            score *= 1.0 - demotion_penalty
        uncited = _usage_int(usage.get(_fact_key(placed)), "uncited") if decay_enabled else 0
        if uncited:
            score *= uncited_decay_factor(uncited, decay_tiers)
        rank = (-score, -id_hits, _newest_first(placed.get("captured_at")), placed.get("claim", ""))
        meta = {
            "score": round(score, 3),
            "raw_score": round(raw_score, 3),
            "uncited": uncited,
            "id_hits": id_hits,
            "freshness": freshness,
            "lifecycle_status": status,
        }
        scored.append((rank, placed, meta))
    scored.sort(key=lambda pair: pair[0])
    served_items = scored[:limit]
    served = [f for _, f, _ in served_items]
    counts["injected"] += len(served)
    demoted_count = sum(
        1 for _, _, meta in served_items if meta["lifecycle_status"] == STATUS_DEMOTION_CANDIDATE
    )
    if demoted_count:
        counts["demoted_served"] = counts.get("demoted_served", 0) + demoted_count
    # No usage is written here: selection is not use. A reuse hit returns before any
    # provider call, and a call can still fail; `record_citations` counts a fact's `hits`
    # once its call has produced an answer of its own.
    if trace is not None:
        for _, placed, meta in served_items:
            rendered = f"{placed.get('claim', '')} [{placed.get('file')}:{placed.get('line')}]"
            trace.append({
                "knowledge_id": f"fact:{_fact_key(placed)}",
                "source_origin": "fact",
                "decision": "injected",
                "retrieval_reason": f"score={meta['score']},id_hits={meta['id_hits']}{_rank_detail(meta)}",
                "applicability": placed.get("origin"),
                "freshness": meta["freshness"],
                "source_version": placed.get("anchor_hash"),
                "branch": _fact_branch(placed),
                "injected": True,
                "token_cost": len(rendered) // 4,
                "file": placed.get("file"),
                "line": placed.get("line"),
                "score": meta["score"],
                "lifecycle_status": meta["lifecycle_status"],
            })
        for _, placed, meta in scored[limit:]:
            rendered = f"{placed.get('claim', '')} [{placed.get('file')}:{placed.get('line')}]"
            trace.append({
                "knowledge_id": f"fact:{_fact_key(placed)}",
                "source_origin": "fact",
                "decision": "rejected_over_limit",
                "retrieval_reason": f"rank>{limit},score={meta['score']}{_rank_detail(meta)}",
                "applicability": placed.get("origin"),
                "freshness": meta["freshness"],
                "source_version": placed.get("anchor_hash"),
                "branch": _fact_branch(placed),
                "injected": False,
                "token_cost": len(rendered) // 4,
                "file": placed.get("file"),
                "line": placed.get("line"),
                "score": meta["score"],
                "lifecycle_status": meta["lifecycle_status"],
            })
    return served


def _rank_detail(meta: dict) -> str:
    """Why a served or over-limit fact's rank score differs from its raw relevance, if it does."""
    detail = ""
    if meta.get("score") != meta.get("raw_score"):
        detail += f",raw={meta.get('raw_score')}"
    if meta.get("uncited"):
        detail += f",uncited={meta['uncited']}"
    return detail


def prune(project_root: Path) -> dict:
    """Drop unplaceable facts (archiving snapshots), RELOCATE moved ones, and keep demoted placeable facts.

    This is the only path that deletes, so it is also the only sensible place to write a
    relocation back. `load_relevant` recomputes the move on every read and throws it away —
    correct for a read path, but it means a shifted fact pays the file scan forever. Here the
    lock is already held and the file is already being rewritten, so the new line number
    persists and later reads hit the fast path again. Every anchor a fact carries is placed,
    not only the first. Archived unplaceable snapshots preserve provenance and lifecycle
    history in `fact_history.jsonl`.
    """
    from exoma.core.evidence.runtime_io import append_fact_history

    with _FactLock(project_root):
        facts = _load_facts(project_root)
        index_cache: dict = {}
        fresh: list[dict] = []
        archived: list[dict] = []
        relocated = 0
        for f in facts:
            placed = _anchors_placeable(project_root, f, index_cache)
            if placed is None:
                archived.append(f)
                continue
            if placed is not f:
                relocated += 1
            fresh.append(placed)
        deduped = _dedupe(fresh)
        archived_ok = 0
        archive_failed = 0
        retained_unarchived: list[dict] = []
        stamp = now_iso()
        for stale_fact in archived:
            ok = append_fact_history(
                project_root,
                {
                    "fact_key": _fact_key(stale_fact),
                    "archived_at": stamp,
                    "archive_reason": "anchor_unplaceable",
                    "fact": stale_fact,
                },
            )
            if ok:
                archived_ok += 1
            else:
                archive_failed += 1
                retained_unarchived.append(stale_fact)
        final_facts = deduped + retained_unarchived
        duplicates_collapsed = len(fresh) - len(deduped)
        kept = len(final_facts)
        if archived_ok or duplicates_collapsed or relocated:
            kept = _save_facts(project_root, final_facts, evict=not retained_unarchived)
        return {
            "kept": kept,
            "removed": archived_ok,
            "relocated": relocated,
            "duplicates_collapsed": duplicates_collapsed,
            "archived": archived_ok,
            "archive_failed": archive_failed,
        }


def apply_outcome_feedback(project_root: Path, outcomes_by_key: dict[str, dict]) -> dict:
    """Conservatively update fact outcome counters and soft-demotion candidates without deleting facts."""
    if not outcomes_by_key:
        return {"updated": 0, "demoted": 0, "recovered": 0, "reevaluated": 0}
    min_harmful = _policy_int(project_root, "fact_demotion_min_harmful", DEMOTION_MIN_HARMFUL)
    recovery_helpful = _policy_int(
        project_root, "fact_demotion_recovery_helpful", DEMOTION_RECOVERY_HELPFUL
    )
    demotion_enabled = _policy_bool(project_root, "fact_demotion_enabled", True)
    stamp = now_iso()

    with _FactLock(project_root):
        facts = _load_facts(project_root)
        changed = False
        updated = demoted = recovered = reevaluated = 0
        new_facts: list[dict] = []
        for f in facts:
            key = _fact_key(f)
            summary = outcomes_by_key.get(key)
            if not isinstance(summary, dict):
                new_facts.append(f)
                continue
            lc = _ensure_lifecycle(f)
            prev_stats = dict(lc["outcome_stats"])
            next_stats = {
                "helpful": int(summary.get("helpful_candidate") or 0),
                "harmful": int(summary.get("harmful_candidate") or 0),
                "neutral": int(summary.get("neutral") or 0),
                "unattributable": int(summary.get("unattributable") or 0),
            }
            lc["outcome_stats"] = next_stats
            last_outcome = summary.get("last_outcome")
            eff_harmful = max(0, next_stats["harmful"] - lc["baseline_harmful"])
            eff_helpful = max(0, next_stats["helpful"] - lc["baseline_helpful"])
            prev_status = lc["status"]
            next_status = prev_status

            if demotion_enabled:
                if (
                    prev_status == STATUS_ACTIVE
                    and eff_harmful >= min_harmful
                    and (eff_helpful == 0 or (last_outcome == "harmful_candidate" and eff_harmful >= min_harmful + eff_helpful))
                ):
                    next_status = STATUS_DEMOTION_CANDIDATE
                    lc["status"] = next_status
                    lc["history"].append(
                        {
                            "at": stamp,
                            "from": prev_status,
                            "to": next_status,
                            "reason": f"repeated_harmful_candidate:{eff_harmful}",
                            "actor": "outcome_feedback",
                        }
                    )
                    demoted += 1
                elif (
                    prev_status == STATUS_DEMOTION_CANDIDATE
                    and eff_helpful >= recovery_helpful
                    and last_outcome == "helpful_candidate"
                ):
                    next_status = STATUS_ACTIVE
                    lc["status"] = next_status
                    lc["baseline_harmful"] = next_stats["harmful"]
                    lc["baseline_helpful"] = next_stats["helpful"]
                    lc["history"].append(
                        {
                            "at": stamp,
                            "from": prev_status,
                            "to": next_status,
                            "reason": f"helpful_recovery:{eff_helpful}",
                            "actor": "outcome_feedback",
                        }
                    )
                    recovered += 1
                elif prev_status == STATUS_DEMOTION_CANDIDATE and eff_harmful < min_harmful:
                    # The count that demoted it no longer stands. Harmful totals only grow
                    # under a fixed counting rule, so this fires when the rule itself was
                    # corrected (one outcome per fact per verify, not per linked call) and
                    # the recomputed total falls short of the threshold that demoted it.
                    # Baselines are kept: nothing was proven helpful.
                    next_status = STATUS_ACTIVE
                    lc["status"] = next_status
                    lc["history"].append(
                        {
                            "at": stamp,
                            "from": prev_status,
                            "to": next_status,
                            "reason": f"reevaluated:{eff_harmful}",
                            "actor": "outcome_feedback",
                        }
                    )
                    reevaluated += 1

            lc["history"] = lc["history"][-MAX_LIFECYCLE_HISTORY:]
            if next_stats != prev_stats or next_status != prev_status or "lifecycle" not in f:
                updated += 1
                changed = True
                new_facts.append({**f, "lifecycle": lc})
            else:
                new_facts.append(f)

        if changed:
            _save_facts(project_root, new_facts)
        return {
            "updated": updated,
            "demoted": demoted,
            "recovered": recovered,
            "reevaluated": reevaluated,
        }


def recover_fact(
    project_root: Path,
    fact_key_or_prefix: str,
    *,
    reason: str = "manual_recovery",
    actor: str = "user",
) -> dict:
    """Restore a demoted/quarantined fact back to `active` and reset effective outcome baselines."""
    target = (fact_key_or_prefix or "").strip().lower()
    if not target:
        return {"ok": False, "error": "fact key or prefix required"}
    stamp = now_iso()
    with _FactLock(project_root):
        facts = _load_facts(project_root)
        idx, error = _match_fact(facts, target, fact_key_or_prefix)
        if error:
            return {"ok": False, "error": error}
        f = facts[idx]
        lc = _ensure_lifecycle(f)
        prev_status = lc["status"]
        lc["status"] = STATUS_ACTIVE
        lc["conflict_reason"] = None
        lc["baseline_harmful"] = lc["outcome_stats"]["harmful"]
        lc["baseline_helpful"] = lc["outcome_stats"]["helpful"]
        lc["history"].append(
            {
                "at": stamp,
                "from": prev_status,
                "to": STATUS_ACTIVE,
                "reason": reason,
                "actor": actor,
            }
        )
        lc["history"] = lc["history"][-MAX_LIFECYCLE_HISTORY:]
        facts[idx] = {**f, "lifecycle": lc}
        _save_facts(project_root, facts)
        return {
            "ok": True,
            "key": _fact_key(facts[idx]),
            "previous_status": prev_status,
            "status": STATUS_ACTIVE,
            "claim": facts[idx].get("claim"),
        }


def _match_fact(facts: list[dict], target: str, shown: str) -> tuple[int, str | None]:
    """Index of the one fact whose key is `target` or starts with it, else an error message."""
    matches = [
        idx for idx, f in enumerate(facts)
        if _fact_key(f) == target or _fact_key(f).startswith(target)
    ]
    if not matches:
        return -1, f"no fact matching {shown!r}"
    exact = [idx for idx in matches if _fact_key(facts[idx]) == target]
    if exact:
        return exact[0], None
    if len(matches) > 1:
        return -1, f"ambiguous prefix {shown!r} matched {len(matches)} facts"
    return matches[0], None


def quarantine_fact(
    project_root: Path,
    fact_key_or_prefix: str,
    *,
    reason: str = "manual_quarantine",
    actor: str = "user",
) -> dict:
    """Withhold one fact from every prompt until `recover_fact` restores it. Nothing is deleted.

    The only writer of `quarantined`: no heuristic sets it, because a wrong quarantine is
    silent (the fact simply stops being served). `reason` is kept as `conflict_reason` and
    in the history, and outcome sync never lifts it; only recovery does. A fact already
    quarantined is left as it is.
    """
    target = (fact_key_or_prefix or "").strip().lower()
    if not target:
        return {"ok": False, "error": "fact key or prefix required"}
    reason = (reason or "").strip() or "manual_quarantine"
    with _FactLock(project_root):
        facts = _load_facts(project_root)
        idx, error = _match_fact(facts, target, fact_key_or_prefix)
        if error:
            return {"ok": False, "error": error}
        f = facts[idx]
        lc = _ensure_lifecycle(f)
        prev_status = lc["status"]
        result = {
            "ok": True,
            "key": _fact_key(f),
            "previous_status": prev_status,
            "status": STATUS_QUARANTINED,
            "claim": f.get("claim"),
        }
        if prev_status == STATUS_QUARANTINED:
            return {**result, "changed": False, "conflict_reason": lc["conflict_reason"]}
        lc["status"] = STATUS_QUARANTINED
        lc["conflict_reason"] = reason
        lc["history"].append(
            {"at": now_iso(), "from": prev_status, "to": STATUS_QUARANTINED, "reason": reason, "actor": actor}
        )
        lc["history"] = lc["history"][-MAX_LIFECYCLE_HISTORY:]
        facts[idx] = {**f, "lifecycle": lc}
        _save_facts(project_root, facts)
        return {**result, "changed": True, "conflict_reason": reason}


def list_fact_statuses(project_root: Path) -> list[dict]:
    """Return non-mutating lifecycle & provenance summary for all stored facts."""
    out: list[dict] = []
    usage = _load_usage(project_root)
    for f in _load_facts(project_root):
        lc = _ensure_lifecycle(f)
        entry = usage.get(_fact_key(f))
        out.append(
            {
                "key": _fact_key(f),
                "hits": _usage_int(entry, "hits"),
                "uncited": _usage_int(entry, "uncited"),
                "claim": f.get("claim"),
                "file": f.get("file"),
                "line": f.get("line"),
                "origin": f.get("origin"),
                "branch": _fact_branch(f),
                "status": lc["status"],
                "conflict_reason": lc["conflict_reason"],
                "outcome_stats": lc["outcome_stats"],
                "history_count": len(lc["history"]),
            }
        )
    return out
