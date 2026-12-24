"""Which job records admission may skip without opening them.

Every admission scan runs under the one per-user capacity guard, and almost every record it
used to open was history: thousands of finished jobs around one or two live ones. Opening
them all is cheap on a warm file cache and takes most of a minute on a cold one, longer than
other sessions wait for the guard.

The index remembers records that can no longer affect admission, keyed by name, size and
mtime. Records are only ever published by atomic replace (`JobManager._save`), so a rewritten
record gets a new key and is opened again. It is a cache, never proof: a missing, damaged or
outdated index means more files are opened, not that a record is overlooked.
"""

import json
import os
import time
from pathlib import Path

from exoma.core.workspace.workspace_paths import atomic_write_text
from exoma.utils import osutil

# Not `*.json` and not `job_*`: every record scan in the store matches one of those.
INDEX_NAME = ".terminal-index"
# Bump when `settled` changes, so entries classified under the old rule are dropped.
INDEX_VERSION = 1
# File timestamps advance in ticks, so two same-size writes in quick succession can share a
# key. A record is indexed only once it is older than any filesystem's tick: a later write
# is then certain to carry a different mtime.
_MIN_AGE_NS = 5 * 10**9

STARTUP_RETIRED_ERROR = "startup_reservation_retired_for_update"


def settled(job) -> bool:
    """Whether a record is finished history that no admission check can act on.

    A terminal status alone is not enough: unconfirmed cleanup blocks a mutation whatever
    the status, malformed cleanup metadata must keep failing closed, and a retired startup
    reservation is still judged against its session lock.
    """
    if not isinstance(job, dict):
        return False
    status = job.get("status")
    if not isinstance(status, str) or status not in {"completed", "failed"}:
        return False
    if "verify_checkpoint" in job or job.get("error") == STARTUP_RETIRED_ERROR:
        return False
    for field in ("cancellation", "ownership"):
        claim = job.get(field)
        if claim is None:
            continue
        if not isinstance(claim, dict) or (claim and not claim.get("cleanup_confirmed")):
            return False
    return True


def _scan(job_dir: Path) -> dict[str, list[int] | None]:
    """Current key of every job record, from the directory listing alone."""
    found: dict[str, list[int] | None] = {}
    try:
        with os.scandir(job_dir) as entries:
            for entry in entries:
                if not (entry.name.startswith("job_") and entry.name.endswith(".json")):
                    continue
                try:
                    info = entry.stat()
                    found[entry.name] = [info.st_size, info.st_mtime_ns]
                except OSError:
                    found[entry.name] = None  # The reader decides what this record means.
    except FileNotFoundError:
        pass
    return found


def _load(job_dir: Path) -> dict:
    try:
        with osutil.open_snapshot(job_dir / INDEX_NAME) as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
        return {}
    records = data.get("records")
    return records if isinstance(records, dict) else {}


def unsettled_paths(job_dir: Path) -> list[Path]:
    """Job records an admission scan has to open, in name order."""
    found = _scan(job_dir)
    known = _load(job_dir) if found else {}
    return [job_dir / name for name, key in sorted(found.items())
            if key is None or known.get(name) != key]


def refresh(job_dir: Path) -> None:
    """Classify new and changed records. Call BEFORE taking the capacity guard.

    The slow part, opening records nobody classified yet, happens here where no other
    session waits for it. Never raises: without an index the scan opens every record.
    """
    try:
        found = _scan(job_dir)
        known = _load(job_dir)
        newest = time.time_ns() - _MIN_AGE_NS
        records = {}
        for name, key in found.items():
            if key is None:
                continue
            if known.get(name) == key:
                records[name] = key
                continue
            if key[1] > newest:
                continue
            try:
                # The key was taken before this read. A replace in between leaves an entry
                # that no longer matches, so the new content is opened next time.
                with osutil.open_snapshot(job_dir / name) as stream:
                    job = json.load(stream)
            except (OSError, ValueError):
                continue
            if settled(job):
                records[name] = key
        if records != known:
            atomic_write_text(job_dir / INDEX_NAME, json.dumps(
                {"version": INDEX_VERSION, "records": records}, separators=(",", ":")))
    except Exception:
        return
