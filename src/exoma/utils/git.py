"""The git queries the promote flow needs, in one place.

Three call sites already shell out to git independently — core/graph/graph_meta.py
(`rev-parse HEAD`), core/evidence/quick_verify.py (`_git_fields`), and
core/audit/diagnostics.py (`git_run`). This module deliberately does NOT absorb them
yet: rewriting three verified paths to introduce a helper buys no user-visible
behaviour and hands back a real regression surface. It owns the queries promote
needs, and is where those three belong when one of them next needs editing anyway.

Every subprocess here carries `osutil.hidden_run_kwargs()`. On Windows a console
program inherits its parent's console, and allocates a NEW one when the parent has none.
The delegated worker now runs with a hidden console of its own
(`osutil.detached_popen_kwargs`), but the flags stay: a caller without one would otherwise
flash a console window on the user's screen once per call.

Every function answers with None on failure rather than raising. A promote precondition
that cannot resolve the repository must produce a readable block reason, not a traceback
from inside a subprocess call four frames down.
"""

import os
import subprocess
from pathlib import Path

from exoma.utils import osutil

GIT_TIMEOUT_SECONDS = 10


def _git_bytes(args: list[str], cwd: Path) -> bytes | None:
    """Raw stdout of `git <args>`. None when git fails, is missing, or hangs.

    Git writes path names and ref names as UTF-8 bytes. Text mode would decode them in
    the locale's code page (cp1252 on most Windows machines), so `café.py` came back as a
    different name, and a byte with no cp1252 mapping raised UnicodeDecodeError past the
    OSError guard. Its universal newlines also rewrote a `\\r` inside a NUL record.
    """
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            **osutil.hidden_run_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _git(args: list[str], cwd: Path, *, strip_output: bool = True) -> str | None:
    """stdout of `git <args>`, stripped. None when git fails, is missing, or hangs.

    Decoded with `os.fsdecode`, the encoding the file system API takes back, so a name
    read here opens the same file. Undecodable output is a failure (None), never a raise.
    """
    raw = _git_bytes(args, cwd)
    if raw is None:
        return None
    try:
        out = os.fsdecode(raw)
    except UnicodeError:
        return None
    return out.strip() if strip_output else out


def _nul_records(raw: bytes) -> list[str] | None:
    """NUL-separated records, each decoded on its own. None when one cannot be decoded."""
    try:
        return [os.fsdecode(record) for record in raw.split(b"\0") if record]
    except UnicodeError:
        return None


def toplevel(project_root: Path) -> Path | None:
    """The git repository root, which is NOT always the project root.

    A project inside a monorepo, a submodule, or a worktree has a project root below
    the repository root, and every path recorded in promoted knowledge is resolved
    against one of the two. Recording them against the wrong one produces anchors that
    point at nothing on another developer's checkout.
    """
    out = _git(["rev-parse", "--show-toplevel"], project_root)
    return Path(out) if out else None


def current_branch(project_root: Path) -> str | None:
    """The checked-out branch name. None when detached, mid-rebase, or on an empty repo.

    `rev-parse --abbrev-ref HEAD` answers the literal string "HEAD" on a detached head,
    which is not a branch and must never be compared against the configured production
    branch — a repo detached exactly at main would otherwise read as "not on main" or,
    worse, as some branch literally named HEAD. Collapsed to None so callers have one
    "no branch here" case instead of two.
    """
    out = _git(["rev-parse", "--abbrev-ref", "HEAD"], project_root)
    if not out or out == "HEAD":
        return None
    return out


def head_commit(project_root: Path) -> str | None:
    """Full SHA of HEAD. None on a repository with no commits yet."""
    return _git(["rev-parse", "HEAD"], project_root)


def changed_paths(project_root: Path, ref: str = "HEAD") -> set[str] | None:
    """Project-relative paths changed against a ref, including staged/untracked files.

    Compare both the index and working tree: an unstaged revert must not hide a staged
    edit. NUL records preserve whitespace and newlines in filenames. None means that
    at least one comparison failed, never that the tree was clean.

    Index entries marked assume-unchanged or skip-worktree are included as well: Git
    never looks at a flagged entry's file, so both diffs call it unchanged however the
    file was edited. Counting it as changed only sends its claims to the anchor check;
    the real index is never modified.
    """
    commit = _git(["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], project_root)
    if not commit:
        return None
    paths: set[str] = set()
    for args in (
        ["diff", "--no-renames", "--relative", "--name-only", "-z", commit, "--", "."],
        ["diff", "--cached", "--no-renames", "--relative", "--name-only", "-z", commit, "--", "."],
        ["ls-files", "--others", "--exclude-standard", "-z", "--", "."],
    ):
        raw = _git_bytes(args, project_root)
        records = None if raw is None else _nul_records(raw)
        if records is None:
            return None
        paths.update(records)
    flagged = _flagged_paths(project_root)
    if flagged is None:
        return None
    paths.update(flagged)
    return paths


def _flagged_paths(project_root: Path) -> list[str] | None:
    """Project-relative paths of index entries marked assume-unchanged or skip-worktree.

    `ls-files -v` tags each entry: lowercase is assume-unchanged, `S` skip-worktree, `s`
    both. None when the index cannot be listed or a name cannot be decoded.
    """
    raw = _git_bytes(["ls-files", "-v", "-z", "--", "."], project_root)
    if raw is None:
        return None
    flagged: list[str] = []
    for entry in raw.split(b"\0"):
        if len(entry) > 2 and entry[1:2] == b" " and (entry[:1].islower() or entry[:1] == b"S"):
            try:
                flagged.append(os.fsdecode(entry[2:]))
            except UnicodeError:
                return None
    return flagged


def branches(project_root: Path) -> list[str] | None:
    """Every local branch name. None when the repository cannot be read.

    None is not an empty list here either: "this repo has no branches" and "I could not
    ask" lead to opposite decisions when deciding whether a branch exclusion still
    protects anything.
    """
    out = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads/"], project_root)
    if out is None:
        return None
    return [line for line in out.splitlines() if line]


def blob_oid(project_root: Path, path: str, ref: str = "HEAD") -> str | None:
    """Git's content id for one path at one ref. None when the path is not tracked there.

    Cheap file-level staleness: an unchanged blob means nothing in the file moved, so
    every claim anchored in it can be passed without reading the file. A CHANGED blob
    proves nothing on its own — a touched comment changes it — which is why this sits
    above the anchor check in the ladder rather than replacing it.
    """
    # Sources are project-relative. A bare ref:path is repository-relative, and may
    # silently resolve a different same-named file above a monorepo subproject.
    out = _git(["rev-parse", f"{ref}:./{path}"], project_root)
    return out or None


def diff_names(project_root: Path, ref_a: str, ref_b: str = "HEAD") -> list[str] | None:
    """Paths that differ between two refs. None when either ref cannot be resolved.

    None and [] mean different things and callers must keep them apart: [] is "compared,
    nothing differs", None is "could not compare". Treating the second as the first would
    quietly report every promoted claim as applicable on a branch nobody could diff.
    """
    out = _git(["diff", "--name-only", f"{ref_a}...{ref_b}"], project_root)
    if out is None:
        return None
    return [line for line in out.splitlines() if line]


def diff_paths_between(
    project_root: Path, since_commit: str, target_ref: str = "HEAD"
) -> set[str] | None:
    """Project-relative paths changed between `since_commit` and `target_ref` (`A..B`).

    Returns None when either endpoint cannot be resolved (e.g. after rebase/amend or outside
    a git repository) so callers can fail closed rather than assuming no changes occurred.
    """
    if not since_commit or not target_ref:
        return None
    base = _git(["rev-parse", "--verify", "--end-of-options", f"{since_commit}^{{commit}}"], project_root)
    head = _git(["rev-parse", "--verify", "--end-of-options", f"{target_ref}^{{commit}}"], project_root)
    if not base or not head:
        return None
    if base == head:
        return set()
    raw = _git_bytes(
        ["diff", "--no-renames", "--relative", "--name-only", "-z", f"{base}..{head}", "--", "."],
        project_root,
    )
    records = None if raw is None else _nul_records(raw)
    if records is None:
        return None
    return set(records)


def is_ignored(project_root: Path, path: str) -> bool:
    """Whether git ignores this path.

    The gate that keeps `.env` out of Git-tracked knowledge. Pattern-matching the
    content cannot do this job: `DB_PASSWORD=hunter2` matches none of the shapes in
    utils/redact.py and never will, because it has no shape — it is an ordinary word.
    What marks it as secret is not how it looks but where it lives, and that is exactly
    the question `check-ignore` answers.

    Unresolvable git (no repo, git missing) reads as "not ignored" so that a project
    outside version control still works; the branch precondition has already refused to
    promote in that case, so nothing reaches this on that path.
    """
    try:
        completed = subprocess.run(
            ["git", "check-ignore", "-q", "--", path],
            cwd=str(project_root),
            # Bytes: only the return code is read, and a locale decode of an error that
            # names a non-ASCII path would raise past the OSError guard.
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            **osutil.hidden_run_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    # 0 = ignored, 1 = not ignored, 128 = not a repo / bad usage.
    return completed.returncode == 0
