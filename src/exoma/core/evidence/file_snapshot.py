"""Did the files an answer cites hold still while it was written?

Anchors are hashed after the provider returns, so an edit made during the call would be
certified as if the answer described it. The Git tree id (evidence_pool.capture_state) sees
most edits, but nothing without Git, and neither ignored files nor uncommitted edits inside a
submodule. This looks at the files themselves: size and timestamps of every project file
before the call, compared afterwards for the files that matter. Which files those are is only
known once the answer exists, which is why the whole project is recorded and nothing is hashed.

Timestamps are only compared with each other, never with a clock. Not seen: a same-size write
in place that restores the modification time on Windows, where no change time is available.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path

from exoma.core.evidence.fact_store import resolve_project_file

# Dependencies, caches and Git's own store: large, and not what an answer is about.
_SKIP_DIRS = frozenset({".git", "node_modules", "venv", ".venv", "__pycache__"})
# Exoma's own records, which every call writes. The rest of `.workflow/` is recorded.
_SKIP_PATHS = frozenset({".workflow/data"})
# Past this the walk stops and the caller has to do without. About 30 us per file was
# measured on Windows with a warm cache, so the limit is worth one to two seconds.
MAX_FILES = 50000


def _key(rel: str) -> str:
    return os.path.normcase(rel.replace("\\", "/"))


def _signature(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _is_link(info: os.stat_result) -> bool:
    """A symlink, or a Windows junction: recorded itself, never walked through."""
    return stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)
    )


def capture(project_root: Path) -> dict[str, tuple[int, int, int]] | None:
    """Signature of every project file by relative path, or None when there are too many.

    `os.lstat`, not `DirEntry.stat`: on Windows the latter reads the directory's copy of the
    metadata, which may lag behind the file and would then differ from the later look.
    """
    found: dict[str, tuple[int, int, int]] = {}
    try:
        root = str(Path(project_root).resolve())
        pending = [""]
        while pending:
            rel_dir = pending.pop()
            try:
                names = os.listdir(os.path.join(root, rel_dir))
            except OSError:
                if not rel_dir:
                    return None
                continue  # its files stay unrecorded, so a citation of one counts as changed
            for name in names:
                rel = f"{rel_dir}/{name}" if rel_dir else name
                try:
                    info = os.lstat(os.path.join(root, rel))
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode) and not _is_link(info):
                    if name not in _SKIP_DIRS and rel not in _SKIP_PATHS:
                        pending.append(rel)
                    continue
                if len(found) >= MAX_FILES:
                    return None
                found[_key(rel)] = _signature(info)
    except (OSError, ValueError, RuntimeError):
        return None
    return found


def _relative(root: Path, path: str) -> str | None:
    """`path` under the resolved root as written, links not followed, or None outside it."""
    try:
        rel = os.path.relpath(os.path.join(root, path), root).replace("\\", "/")
    except ValueError:  # another drive
        return None
    return None if rel in (".", "..") or rel.startswith("../") else rel


def _other_case(before: dict, rel: str, signature: tuple[int, int, int]) -> bool:
    """Whether `rel` was recorded, exactly as it is now, under another letter case.

    macOS ignores case like Windows does, but `normcase` folds nothing there. Where case does
    matter the names are two files, and two files do not share size and both timestamps.
    """
    folded = _key(rel).casefold()
    return any(found == signature and key.casefold() == folded for key, found in before.items())


def _skipped(rel: str) -> bool:
    """Whether `capture` never looks at `rel`, so its absence there means nothing."""
    parents = rel.split("/")[:-1]
    return any(part in _SKIP_DIRS for part in parents) or any(
        rel.startswith(f"{path}/") for path in _SKIP_PATHS
    )


def _verdict(root: Path, before: dict, rel: str) -> str | None:
    """`changed`, `unvouched`, or None when `rel` is what was recorded.

    Judged at `rel` itself or at the first link on the way to it.
    """
    parts = rel.split("/")
    for end in range(1, len(parts) + 1):
        here = "/".join(parts[:end])
        recorded = before.get(_key(here))
        try:
            info = os.lstat(root / here)
        except (OSError, ValueError):
            return "changed" if recorded is not None or _key(rel) in before else None
        if end == len(parts) or _is_link(info):
            if stat.S_ISDIR(info.st_mode) and not _is_link(info):
                return "changed" if recorded is not None else None
            now = _signature(info)
            if recorded == now or (recorded is None and _other_case(before, here, now)):
                return None
            return "unvouched" if recorded is None and _skipped(here) else "changed"
    return None


def compare(
    project_root: Path, before: dict, cited: Iterable[str], seeds: Iterable[str] = ()
) -> tuple[bool, list[str]]:
    """(whether a file the answer rests on changed, cited files nobody can vouch for).

    A cited file that exists but was not recorded is new, which counts as changed, unless it
    lies in a directory the snapshot skips: then nothing is known about it, and only what
    cites it is in doubt. `seeds` are the files the call was pointed at; an unrecorded one is
    no citation and says nothing.
    """
    unvouched: list[str] = []
    try:
        root = Path(project_root).resolve()
        for paths, required in ((cited, True), (seeds, False)):
            for path in dict.fromkeys(paths):
                spellings = {_relative(root, path)}
                resolved = resolve_project_file(root, path)
                if resolved:
                    # The file as named, and the one behind any link in that name.
                    spellings |= {resolved, _relative(root, str((root / resolved).resolve()))}
                for rel in spellings - {None}:
                    if not required and _key(rel) not in before:
                        continue
                    verdict = _verdict(root, before, rel)
                    if verdict == "changed":
                        return True, []
                    name = resolved or rel
                    if verdict == "unvouched" and name not in unvouched:
                        unvouched.append(name)
    except (OSError, ValueError, RuntimeError):  # RuntimeError: a link loop, before Python 3.13
        return True, []
    return False, unvouched
