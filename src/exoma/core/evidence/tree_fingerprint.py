"""The content of the project's working tree, as one Git tree id.

One part of the identity /.verify reuses a test run under (verify_tests.reuse_identity):
the files Git would see outside `.workflow/`, tracked or untracked-but-not-ignored, with
their content as Git stores it and their modes. That content is taken after the
repository's own conversions (`text`/`eol` attributes, `core.autocrlf`, clean filters), so
an edit those conversions undo, such as LF to CRLF in a file Git normalizes, leaves the id
unchanged: a documented limit. Unlike the e2e fingerprint (core/evidence/e2e/fingerprint.py) HEAD
is not part of it, so committing the tested change without touching a file keeps the
reuse, while any edit, new file or deletion of such a file ends it. Ignored files, the
environment and `.workflow/config.json` are not seen here; reuse_identity adds them.

Computed with a throwaway index: a copy of `.git/index` with its mtime (so Git's stat
cache spares re-hashing files that did not change, and its racy-entry check still
holds), `git add -A` of everything outside `.workflow/` into it, then `git write-tree`. The repository's own index, HEAD and objects the user sees
are untouched; `write-tree` may add loose tree/blob objects, which `git gc` prunes.

`None` when there is nothing to compare: not a Git work tree, Git missing, or Git failing.
A caller then treats the tree as unknown and reuses nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from exoma.utils.osutil import hidden_run_kwargs

GIT_TIMEOUT_S = 60
# Flagged paths per `update-index` call: short enough for any platform's command line.
FLAG_CHUNK = 100


def _git_bytes(root: Path, args: list[str], env: dict | None = None) -> bytes | None:
    """Git's stdout as raw bytes, for output that carries path names.

    Text mode decodes in the locale's code page (cp1252 on most Windows machines) while Git
    writes names as UTF-8, so `café.txt` came back as `cafÃ©.txt`; its universal newlines
    also turn a `\\r` in a name into `\\n`. Each name is decoded with `os.fsdecode` instead,
    the encoding the file system API takes back."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
            env=env,
            **hidden_run_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _git(root: Path, args: list[str], env: dict | None = None) -> str | None:
    """Read a single Git result, preserving pathname bytes up to the terminating LF."""
    out = _git_bytes(root, args, env)
    if out is None:
        return None
    try:
        return os.fsdecode(out.removesuffix(b"\n"))
    except UnicodeError:
        return None


def _flagged(root: Path, env: dict) -> list[str] | None:
    """Paths of the index entries marked assume-unchanged or skip-worktree, or None when
    the index cannot be listed. `ls-files -v` tags each entry: lowercase is
    assume-unchanged, `S` skip-worktree, `s` both."""
    out = _git_bytes(root, ["ls-files", "-v", "-z"], env)
    if out is None:
        return None
    return [
        os.fsdecode(entry[2:]) for entry in out.split(b"\0")
        if len(entry) > 2 and entry[1:2] == b" " and (entry[:1].islower() or entry[:1] == b"S")
    ]


def _clear_index_flags(root: Path, scratch: Path, env: dict) -> bool:
    """Clear assume-unchanged and skip-worktree on every entry of the copied index.

    Git never looks at a flagged entry's file, so `add -A` keeps its old blob however the
    file was edited, and the tree id says nothing changed. Cleared, the entry's cached stat
    no longer matches and the file is hashed like any other. The rewrite stamps the copy
    "now", so its original mtime is put back: the racy-git rule (see the copy2 below) needs
    it. False when the flags cannot be listed or cleared: the copy is not trustworthy."""
    flagged = _flagged(root, env)
    if flagged is None:
        return False
    if not flagged:
        return True
    try:
        stamp = scratch.stat()
    except OSError:
        return False
    # One flag per call: given together, --no-skip-worktree did not take (git 2.52, exit 0,
    # `S` still listed). The re-list below is what proves the clear, never the exit code.
    for option in ("--no-assume-unchanged", "--no-skip-worktree"):
        for at in range(0, len(flagged), FLAG_CHUNK):
            if _git(root, ["update-index", option, "--", *flagged[at:at + FLAG_CHUNK]], env) is None:
                return False
    if _flagged(root, env) != []:
        return False  # unlistable, or a flag survived: no tree id over a stale blob
    try:
        os.utime(scratch, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    except OSError:
        return False
    return True


def tree_fingerprint(project_root, *, persist=True) -> str | None:
    """Return the tree id. Only persistent snapshots must remain available for diff-tree."""
    root = Path(project_root)
    if _git(root, ["rev-parse", "--is-inside-work-tree"]) != "true":
        return None
    index = _git(root, ["rev-parse", "--git-path", "index"])
    if not index:
        return None
    index_path = Path(index) if Path(index).is_absolute() else root / index
    with tempfile.TemporaryDirectory(prefix="exoma-tree-") as tmp:
        scratch = Path(tmp) / "index"
        try:
            if index_path.is_file():
                # copy2, not copyfile: the copy must keep the index's mtime. Git trusts a
                # cached stat only for entries older than the index file ("racy git"); a
                # copy stamped "now" made a same-size edit written just after the index
                # look clean, and verify reused a pass for code that had changed.
                shutil.copy2(index_path, scratch)
        except OSError:
            pass  # an empty index still gives the right answer, only slower
        env = dict(os.environ, GIT_INDEX_FILE=str(scratch))
        if not persist:
            objects = _git(root, ["rev-parse", "--path-format=absolute", "--git-path", "objects"])
            if not objects:
                return None
            store = Path(tmp) / "objects"
            store.mkdir()
            # Git accepts C-quoted alternate entries, including paths containing the
            # platform list separator. Keep alternates inherited from the caller too.
            original = json.dumps(objects, ensure_ascii=False)
            alternates = env.get("GIT_ALTERNATE_OBJECT_DIRECTORIES")
            env.update(GIT_OBJECT_DIRECTORY=str(store),
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=original + (os.pathsep + alternates if alternates else ""))
        if scratch.is_file() and not _clear_index_flags(root, scratch, env):
            return None
        # Exclude runtime state BEFORE add reads contents. Removing it only afterwards
        # still asks Git to open a held Windows guard in projects without a .gitignore.
        # A NUL pathspec file also avoids argv limits and treats unusual names literally.
        listed = _git_bytes(root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "."], env)
        if listed is None:
            return None
        paths = sorted({p for p in listed.split(b"\0") if p and p != b".workflow" and not p.startswith(b".workflow/")})
        if paths:
            pathspec = Path(tmp) / "paths"
            pathspec.write_bytes(b"\0".join(paths) + b"\0")
            literal_env = dict(env, GIT_LITERAL_PATHSPECS="1")
            if _git(root, ["add", "-A", f"--pathspec-from-file={pathspec}", "--pathspec-file-nul"], literal_env) is None:
                return None
        # `.workflow/` is the runtime's own state, never part of what was tested.
        # Checked: a failed removal would leave the runtime's own state inside the tree id.
        if _git(root, ["rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", ".workflow"], env) is None:
            return None
        return _git(root, ["write-tree"], env) or None


def scope_fingerprint(project_root, scope) -> str | None:
    """A digest over the content of the files an execution's scope names, or None.

    `scope` holds project-relative entries as a plan's `files` names them: a file, a
    directory, or a glob. Each selects the Git-visible files (tracked, or untracked and not
    ignored) the execution gate's own rule matches (`execution.in_scope`: the file, a
    directory above it, or a glob, case-folded on Windows); an entry that matches nothing is
    recorded as missing, so creating a file it names changes the digest. Only these files
    count: an edit elsewhere in the shared tree — another session's, typically — leaves the
    digest as it was. None without Git."""
    import hashlib

    from exoma.core.runtime.execution import in_scope

    root = Path(project_root)
    entries = sorted({str(e).strip().replace("\\", "/").strip("/") for e in scope or [] if str(e).strip()})
    if not entries or _git(root, ["rev-parse", "--is-inside-work-tree"]) != "true":
        return None
    # Every Git-visible file, then the gate's matcher: a literal pathspec would miss a glob
    # entry (`tests/*.py`), leaving its files out of the identity.
    listed = _git_bytes(root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    if listed is None:
        return None
    visible = {p.decode("utf-8", "surrogateescape") for p in listed.split(b"\0") if p}
    visible = {p for p in visible if p != ".workflow" and not p.startswith(".workflow/")}
    matched = {entry: {p for p in visible if in_scope(p, [entry])} for entry in entries}
    files = sorted(set().union(*matched.values()))
    staged = _staged_modes(root)
    if staged is None:
        return None
    # Git records a file's mode next to its bytes, and core.filemode says whether the
    # working tree's executable bit counts (off on Windows checkouts, where Git keeps the
    # index mode). The whole-tree identity carries both; so must this one.
    filemode = _git(root, ["config", "--bool", "core.filemode"]) != "false" and os.name != "nt"
    digest = hashlib.sha256()
    for entry in entries:
        if not matched[entry]:
            digest.update(b"\0missing\0" + entry.encode("utf-8", "surrogateescape"))
    for name in files:
        entry = _scoped_entry(root, name, staged.get(name), filemode)
        if entry is None:
            return None
        digest.update(b"\0file\0" + name.encode("utf-8", "surrogateescape") + entry)
    return digest.hexdigest()


def covers(project_root, names, scope) -> bool:
    """Whether an edit to any of `names` would change the identity a test run is reused under.

    `names` are project-relative paths. Each must be a file Git lists outside `.workflow/`,
    which both identities start from: a file inside a submodule or behind a linked directory
    is not listed. With a `scope` it must also match an entry, by the rule
    `scope_fingerprint` selects files with. False when Git cannot list the tree."""
    from exoma.core.runtime.execution import in_scope

    listed = _git_bytes(Path(project_root), ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    if listed is None:
        return False
    fold = str.lower if os.name == "nt" else str
    visible = {fold(p.decode("utf-8", "surrogateescape")) for p in listed.split(b"\0") if p}
    entries = [e for e in (str(e).strip().replace("\\", "/").strip("/") for e in scope or []) if e]
    return bool(names) and all(
        fold(name) in visible and not fold(name).startswith(".workflow/")
        and (not entries or in_scope(name, entries))
        for name in names
    )


def _staged_modes(root: Path) -> dict[str, tuple[str, str]] | None:
    """Path -> (mode, object id) as the index holds it, or None when Git cannot list it."""
    listed = _git_bytes(root, ["ls-files", "-z", "--stage"])
    if listed is None:
        return None
    staged = {}
    for record in listed.split(b"\0"):
        head, tab, path = record.partition(b"\t")
        fields = head.split()
        if tab and len(fields) >= 2:
            staged[path.decode("utf-8", "surrogateescape")] = (fields[0].decode(), fields[1].decode())
    return staged


def _scoped_entry(root: Path, name: str, staged, filemode: bool) -> bytes | None:
    """Mode and content of one scoped path, or None when its state is unknown."""
    import hashlib

    path = root / name
    mode = staged[0] if staged else "100644"
    if mode == "160000":
        # A submodule is a gitlink: its checked-out commit, never the directory's bytes. Only a
        # directory holding its own .git (a file for an absorbed submodule, or a directory) is
        # that checkout; in an uninitialized one Git climbs to the enclosing repository and
        # answers with its HEAD, so the staged gitlink id stands instead.
        head = _git(path, ["rev-parse", "HEAD"]) if (path / ".git").exists() else staged[1]
        return b"160000\0" + head.encode() if head else None
    try:
        bits = path.lstat().st_mode
        if stat.S_ISLNK(bits):
            return b"120000\0" + hashlib.sha256(os.fsencode(os.readlink(path))).digest()
        if stat.S_ISDIR(bits):
            return b"directory"  # Git still lists the replaced file; children are hashed separately.
        data = path.read_bytes()
        if filemode:
            mode = "100755" if bits & 0o111 else "100644"
    except (FileNotFoundError, NotADirectoryError):
        return b"absent"  # deleted, or an ancestor directory was replaced by a file
    except OSError:
        return None
    return mode.encode() + b"\0" + hashlib.sha256(data).digest()


def changed_paths(project_root, old: str | None, new: str | None) -> list[dict] | None:
    """What changed between two ids `tree_fingerprint` returned: one `{"status", "path"}`
    per file (status A, M, D or T, the path relative to the project root, forward slashes).

    Comparing two snapshots, not the working tree with HEAD, isolates the edits made
    between them from changes the tree already carried. None when either id is missing or
    Git cannot compare them (no Git, or `git gc` pruned an unreferenced tree): unknown,
    never "nothing changed"."""
    if not old or not new:
        return None
    if old == new:
        return []
    # -z: names unquoted, NUL-separated (`<status>\0<path>\0` per file), read as bytes so a
    # non-ASCII name survives (_git_bytes). A name that does not decode raises ValueError:
    # the caller (execution._changed) reports that as unknown, never as a wrong path.
    out = _git_bytes(Path(project_root), ["diff-tree", "-r", "-z", "--no-renames", "--relative",
                                          "--name-status", old, new])
    if out is None:
        return None
    fields = out.split(b"\0")
    changed = []
    for status, path in zip(fields[0::2], fields[1::2]):
        status = status.strip()
        if status and path:
            changed.append({"status": status[:1].decode("ascii"), "path": os.fsdecode(path)})
    return changed
