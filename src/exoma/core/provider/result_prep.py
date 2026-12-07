"""Shaping and sanitising a delegated call result before it is returned."""

import hashlib
import json
import os
import re
from pathlib import Path

from exoma.core.workspace.workspace_paths import CONFIG_VERSION
from exoma.utils.redact import redact_value

# What a `scope_not_covered` bullet can be about. Only the first two lower confidence:
# a requested surface the run could not reach is a hole in THIS answer, and an untagged
# bullet is treated the same because nothing says otherwise. Live state (a running
# provider, a browser, a database) and external systems are outside what any read of the
# repository can cover — capping on them capped every honest run, since nearly every run
# lists one, and a ceiling that always fires tells the reader nothing.
SCOPE_CAPPING = ("in_scope_unreachable", "unknown")
SCOPE_CATEGORIES = ("in_scope_unreachable", "live_state", "external", "out_of_scope")
_SCOPE_TAG = re.compile(r"^\[([a-z_]+)\]\s*", re.IGNORECASE)


def scope_gaps(content: str) -> list[tuple[str, str]]:
    """Every `scope_not_covered` bullet as (category, text).

    The category comes from a leading `[tag]`; a missing or unrecognised tag is `unknown`,
    so output from a provider that predates the tags keeps the cap it always had.
    """
    gaps: list[tuple[str, str]] = []
    collecting = False
    for line in (content or "").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("scope_not_covered"):
            collecting = True
            continue
        if collecting:
            if not stripped:
                continue
            if not stripped.startswith("-"):
                break
            body = stripped.lstrip("-").strip()
            if not body or body.lower() in {"none", "(none)", "n/a"}:
                continue
            category = "unknown"
            tag = _SCOPE_TAG.match(body)
            if tag and tag.group(1).lower() in SCOPE_CATEGORIES:
                category = tag.group(1).lower()
                body = body[tag.end():].strip()
            gaps.append((category, body))
    return gaps


def _scope_incomplete(content: str) -> bool:
    """True when the run reported ground it did not cover THAT THIS ANSWER NEEDED.

    Read off the agent's own `scope_not_covered` section: it is the one admission of
    incompleteness that arrives without lowering the confidence line beside it. Only the
    capping categories count; the rest are reported through `scope_warnings`.
    """
    return any(category in SCOPE_CAPPING for category, _ in scope_gaps(content))


def scope_warnings(content: str) -> list[dict]:
    """The non-capping gaps, kept visible instead of silently dropped with the cap."""
    return [
        {"category": category, "detail": text}
        for category, text in scope_gaps(content)
        if category not in SCOPE_CAPPING
    ]


# Absolute paths come in both flavours: a Windows drive (`C:\...`, `C:/...`) and a POSIX
# root (`/tmp/...`). Without the POSIX branch, `/tmp/x/spec.pdf` was captured as the
# relative `tmp/x/spec.pdf`, which names nothing under the project root, so an existing
# outside-root file passed preflight on Linux and macOS. The lookbehind keeps a slash
# inside a word, a URL (`https://`), a fraction or `and/or` from starting a POSIX path.
# An unquoted UNC path (`\\server\share\...`) has its own branch, so its leading
# backslashes survive; it never starts after a backslash or a word character, so a
# backslash run inside prose or an escaped string is not read as a share.
_PATH_TOKEN_RE = re.compile(
    r"""(?:`([^`\r\n]+)`|"([^"\r\n]+)"|'([^'\r\n]+)'|((?:[A-Za-z]:[\\/]|~[\\/]|(?:\.\.?[\\/])+)[^\s,;:)\]]+|(?<![\\\w])\\\\[^\s\\/,;:)\]]+\\[^\s,;:)\]]+|(?<![A-Za-z0-9_.:/\\~-])/[^\s,;:)\]/][^\s,;:)\]]*|(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,10}|[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,10}))"""
)
_BINARY_ATTACHMENT_EXTS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".zip", ".7z", ".tar", ".gz", ".rar", ".exe", ".dll", ".bin",
})


def _extract_path_candidates(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _PATH_TOKEN_RE.finditer(text or ""):
        raw = next((g for g in match.groups() if g), "").strip()
        if not raw or "://" in raw or raw in seen:
            continue
        seen.add(raw)
        found.append(raw)
    return found


_SENTENCE_END = ".?!"


def _path_spellings(token: str) -> list[str]:
    """`token` as written, then without the sentence punctuation that may follow it.

    An unquoted path at the end of a sentence carries its `.`, `?` or `!`. A filename can
    legitimately end in one of them, so the exact spelling is always tried first and the
    trimmed one only when the exact one names nothing.
    """
    trimmed = token.rstrip(_SENTENCE_END)
    return [token, trimmed] if trimmed and trimmed != token else [token]


def unreachable_readable_paths(project_root: Path, content: str) -> list[str]:
    """Project-root text files claimed `in_scope_unreachable` that are actually readable."""
    from exoma.core.evidence.fact_store import resolve_project_file

    root = Path(project_root).resolve()
    readable: list[str] = []
    seen: set[str] = set()
    for category, detail in scope_gaps(content):
        if category not in SCOPE_CAPPING:
            continue
        for token in _extract_path_candidates(detail):
            rel = next(
                (found for found in (resolve_project_file(root, s) for s in _path_spellings(token)) if found),
                None,
            )
            if not rel or rel in seen:
                continue
            target = (root / rel).resolve()
            if target.suffix.lower() in _BINARY_ATTACHMENT_EXTS:
                continue
            try:
                with target.open("rb") as fh:
                    sample = fh.read(4096)
                if b"\x00" in sample:
                    continue
                sample.decode("utf-8", errors="strict")
            except (OSError, UnicodeDecodeError):
                continue
            seen.add(rel)
            readable.append(rel)
    return readable


_GLOB_CHARS = frozenset("*?[]")


def _existing_attachment(root: Path, token: str) -> tuple[Path, str] | None:
    """(resolved file, lower-case suffix) when `token` names an existing file, else None.

    A glob, and a bare name that is neither a binary type nor a path, name nothing."""
    if _GLOB_CHARS.intersection(token):
        return None
    expanded = token
    if token == "~" or token.startswith(("~/", "~\\")):
        expanded = str(Path.home() / token[2:])
    p = Path(expanded)
    has_explicit_prefix = p.is_absolute() or token.startswith(("~/", "~\\", "../", "..\\", "./", ".\\"))
    has_dir_sep = "/" in token or "\\" in token
    # The type comes from the name without sentence punctuation: Win32 drops a trailing dot,
    # so `report.pdf.` resolves to the existing `report.pdf` while its own suffix is empty.
    ext = Path(expanded.rstrip(_SENTENCE_END) or expanded).suffix.lower()
    if not has_explicit_prefix and not has_dir_sep and ext not in _BINARY_ATTACHMENT_EXTS:
        return None
    try:
        candidate = p.resolve() if p.is_absolute() else (root / p).resolve()
        if not candidate.is_file():
            return None
    except (OSError, ValueError):
        return None
    return candidate, ext


def find_unreadable_attachments(project_root: Path, task: str) -> list[dict]:
    """Existing files named in `task` that the second agent must not be handed.

    `binary_attachment`: a binary/PDF file, anywhere; the read-only text agent cannot read
    it. `outside_project_root`: a file outside the project; the second agent must not see
    it, so the main agent reads it itself (executor: `main_agent_read_required`). A path
    that does not exist, or a glob, names nothing to hand over and is ignored. A path
    followed by sentence punctuation is matched without it when the exact spelling names
    nothing (`_path_spellings`).
    """
    root = Path(project_root).resolve()
    issues: list[dict] = []
    seen: set[str] = set()
    for raw in _extract_path_candidates(task):
        for token in _path_spellings(raw):
            found = _existing_attachment(root, token)
            if found:
                break
        else:
            continue
        candidate, ext = found
        inside = candidate == root or root in candidate.parents
        key = str(candidate)
        if key in seen:
            continue
        if ext in _BINARY_ATTACHMENT_EXTS:
            seen.add(key)
            issues.append({
                "path": token,
                "reason": "binary_attachment",
                "inside_root": inside,
                "exists": True,
            })
        elif not inside:
            seen.add(key)
            issues.append({
                "path": token,
                "reason": "outside_project_root",
                "inside_root": False,
                "exists": True,
            })
    return issues

def _attach_redactions(meta: dict, hits: list[dict]) -> None:
    if not hits:
        return
    counts: dict[str, int] = {}
    for hit in [*(meta.get("redactions") or []), *hits]:
        if not isinstance(hit, dict) or not hit.get("kind"):
            continue
        kind = str(hit["kind"])
        counts[kind] = counts.get(kind, 0) + int(hit.get("count") or 0)
    meta["redactions"] = [
        {"kind": kind, "count": count} for kind, count in counts.items()
    ]
    meta["redaction_count"] = sum(counts.values())

def _without_raw_args(value):
    """Remove argv payloads from injected/legacy adapter data."""
    if isinstance(value, dict):
        raw_args = value.get("args")
        clean = {
            key: _without_raw_args(child)
            for key, child in value.items()
            if key != "args"
        }
        if isinstance(raw_args, (list, tuple)):
            clean.setdefault("argv_count", len(raw_args))
            clean.setdefault("argv_chars", sum(len(str(arg)) for arg in raw_args))
        return clean
    if isinstance(value, list):
        return [_without_raw_args(child) for child in value]
    if isinstance(value, tuple):
        return tuple(_without_raw_args(child) for child in value)
    return value

def _sanitize_result(result):
    clean, hits = redact_value(_without_raw_args(result))
    if isinstance(clean, dict):
        meta = clean.setdefault("meta", {})
        if isinstance(meta, dict):
            _attach_redactions(meta, hits)
    return clean, hits

def knowledge_fingerprint(known_knowledge: list[dict] | None) -> str | None:
    """A stable identity for the promoted knowledge a call was shown, or None for none.

    The digest of the injected entries themselves — ids, applicability, claims — rather
    than of the files: what can change the answer is what the second agent READ, and a
    document excluded for this branch was never read. A hash, not the text, so the
    evidence context stays small and an index row never carries the knowledge twice.
    """
    if not known_knowledge:
        return None
    encoded = json.dumps(
        known_knowledge, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def _evidence_context(
    route: dict,
    fanout: bool,
    graph_leads: dict | None,
    known_facts: list[str] | None,
    known_knowledge: list[dict] | None = None,
    branch: str | None = None,
    fact_statuses: list[str] | None = None,
) -> dict:
    """Inputs that can materially change an otherwise identical delegated answer.

    Schema 3 added promoted knowledge. Schema 4 adds the current branch so switching
    branches never silently reuses evidence collected under another branch. Schema 5
    adds served fact lifecycle statuses so soft-demotion/recovery invalidates reuse.
    """
    return {
        "schema": 5,
        "runtime_config_version": CONFIG_VERSION,
        "route": dict(route),
        "fanout": bool(fanout),
        "branch": branch,
        "graph_leads": graph_leads,
        "known_facts": known_facts or [],
        "known_knowledge": knowledge_fingerprint(known_knowledge),
        "fact_statuses": fact_statuses or [],
    }
