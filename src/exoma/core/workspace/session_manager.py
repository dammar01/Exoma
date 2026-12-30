import json
import re
from datetime import datetime, timezone
from pathlib import Path

from exoma.config.settings import SESSION_DIR
from exoma.core.workspace.workspace_paths import atomic_write_json

# A provider thread id belongs to the provider that issued it. opencode ids carry a `ses_`
# prefix; codex and agy issue opaque ids that never do. That is the only provenance a
# record written before `provider_sessions` existed can offer, so it is used exactly once,
# to adopt a legacy id, and never to route a live call.
_OPENCODE_ID_PREFIX = "ses_"


def _legacy_id_fits(provider: str, provider_session_id: str) -> bool:
    if provider == "omp":
        # OMP postdates provider_sessions. Legacy UUIDs can belong to Codex or Claude.
        return False
    if provider == "opencode":
        return provider_session_id.startswith(_OPENCODE_ID_PREFIX)
    return not provider_session_id.startswith(_OPENCODE_ID_PREFIX)


def bind_provider(session: dict, provider: str | None) -> bool:
    """Point `provider_session_id` at the thread THIS provider issued. True if changed.

    One record used to hold one thread id whoever had issued it, so switching the second
    agent mid-session handed the new provider the old one's id to resume, and it refused
    (opencode: "Session not found") before doing any work. Threads are now kept per
    provider in `provider_sessions`; `provider_session_id` stays as the active provider's
    entry because every reader of the record (adapters, recovery, the e2e continuation)
    already reads that key.

    A bare id on a record that was never bound to a provider — a pre-3.6.0 record, or one
    written before its first call (recovery stores the captured id that way) — is adopted
    only when its shape fits the provider now selected, otherwise dropped: a fresh thread
    costs one bootstrap, a foreign resume costs the call. Once bound, a record never
    adopts again, so a switch cannot inherit the previous provider's id. codex and agy ids
    are indistinguishable by shape, so an unbound id from one can still be offered to the
    other once.
    """
    if not provider:
        return False
    before = (
        dict(session.get("provider_sessions") or {}),
        session.get("provider_session_id"),
        session.get("provider"),
    )
    threads = session.get("provider_sessions")
    if not isinstance(threads, dict):
        threads = session["provider_sessions"] = {}
    if session.get("provider") is None and provider not in threads:
        unbound = session.get("provider_session_id")
        if isinstance(unbound, str) and unbound and _legacy_id_fits(provider, unbound):
            threads[provider] = unbound
    session["provider"] = provider
    session["provider_session_id"] = threads.get(provider)
    return before != (threads, session["provider_session_id"], provider)


def record_provider_session(session: dict, provider_session_id: str) -> None:
    """Store a captured thread id under the provider the record is bound to."""
    session["provider_session_id"] = provider_session_id
    provider = session.get("provider")
    if provider:
        threads = session.get("provider_sessions")
        if not isinstance(threads, dict):
            threads = session["provider_sessions"] = {}
        threads[provider] = provider_session_id


def provider_thread_meta(session: dict, provider: str | None) -> dict:
    """Return freshness metadata dict for `provider` on `session`."""
    if not provider:
        return {}
    all_meta = session.get("provider_thread_meta")
    if not isinstance(all_meta, dict):
        all_meta = session["provider_thread_meta"] = {}
    entry = all_meta.get(provider)
    if not isinstance(entry, dict):
        entry = all_meta[provider] = {}
    return entry


def record_provider_thread_state(
    session: dict,
    provider: str | None,
    *,
    degraded: bool | None = None,
    degraded_reason: str | None = None,
) -> None:
    """Record whether `provider`'s thread gave a damaged answer and should not be resumed.

    Size is not a reason to drop a thread: every provider CLI compacts its own context.
    """
    if not provider:
        return
    entry = provider_thread_meta(session, provider)
    entry.pop("last_input_tokens", None)  # written up to 1.4.4, read by nothing now
    if degraded is not None:
        entry["degraded"] = bool(degraded)
        entry["degraded_reason"] = degraded_reason if degraded else None


# Failures in a row on one resumed thread before it is given up.
MAX_THREAD_FAILURES = 2


def record_thread_failure(
    session: dict, provider: str | None, thread_id: str | None, error_type: str | None
) -> bool:
    """Count one failed resume of `thread_id`, or forget the count when `error_type` is None.

    At `MAX_THREAD_FAILURES` in a row the thread is marked degraded, so the next call opens a
    fresh one. Returns whether the record changed.
    """
    if not provider:
        return False
    entry = provider_thread_meta(session, provider)
    if error_type is None:
        return entry.pop("failures", None) is not None
    held = entry.get("failures")
    same = isinstance(held, dict) and held.get("thread_id") == thread_id
    count = (int(held.get("count") or 0) if same else 0) + 1
    entry["failures"] = {"thread_id": thread_id, "count": count}
    if count >= MAX_THREAD_FAILURES:
        entry["degraded"] = True
        entry["degraded_reason"] = f"repeated_failure:{error_type}"
    return True


_USAGE_FIELDS = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens")


def hold_usage_total(session: dict, provider: str | None) -> dict | None:
    """Take the thread's recorded total off the session for the length of one run.

    A run that is killed or raises never gets to replace the total. Left on record, it would
    charge that run to the next one; gone, the next one reads as not measured.
    """
    if not provider:
        return None
    return provider_thread_meta(session, provider).pop("usage_total", None)


def restore_usage_total(session: dict, provider: str | None, held: dict | None) -> None:
    """Put a held total back: for the charge, or because no provider ran."""
    if provider and held is not None:
        provider_thread_meta(session, provider)["usage_total"] = held


def take_run_usage(
    session: dict,
    provider: str | None,
    *,
    thread_id: str | None,
    fresh: bool,
    usage: dict | None,
) -> dict | None:
    """What ONE run spent, from a provider that reports its thread's running total.

    Codex's `turn.completed` counts everything the thread has used since it was opened, so
    a resumed call's figure contains every call before it. The total is kept per thread and
    the next run is charged the difference.

    None, "not measured", when the difference cannot be known: no total recorded for this
    thread, or one that went down. A run that reported no usage drops the recorded total,
    because the next difference would otherwise charge both runs to the second one.
    """
    if not provider:
        return usage
    entry = provider_thread_meta(session, provider)
    previous = entry.pop("usage_total", None)
    if not isinstance(usage, dict):
        return None
    if thread_id:
        entry["usage_total"] = {
            "thread_id": thread_id,
            **{field: usage.get(field) for field in _USAGE_FIELDS},
        }
    if fresh:
        return usage
    if not thread_id or not isinstance(previous, dict) or previous.get("thread_id") != thread_id:
        return None
    spent: dict = {}
    for field in _USAGE_FIELDS:
        now, before = usage.get(field), previous.get(field)
        if now is None or before is None:
            spent[field] = None
        elif now < before:
            return None
        else:
            spent[field] = now - before
    return spent


def reset_provider_session(session: dict, provider: str | None, reason: str) -> bool:
    """Drop the stored thread id for `provider` so the next call opens a fresh thread."""
    if not provider:
        return False
    threads = session.get("provider_sessions")
    had_thread = bool(session.get("provider_session_id")) or (
        isinstance(threads, dict) and bool(threads.get(provider))
    )
    if isinstance(threads, dict):
        threads.pop(provider, None)
    if session.get("provider") == provider:
        session["provider_session_id"] = None
    entry = provider_thread_meta(session, provider)
    entry.pop("last_input_tokens", None)
    entry.pop("usage_total", None)
    entry.pop("failures", None)
    entry["degraded"] = False
    entry["degraded_reason"] = None
    entry["reset_count"] = int(entry.get("reset_count") or 0) + 1
    entry["last_reset_reason"] = reason
    return had_thread


class SessionManager:
    def __init__(self, session_dir: Path = SESSION_DIR, *, initialize: bool = True) -> None:
        self.session_dir = Path(session_dir)
        if initialize:
            self.session_dir.mkdir(parents=True, exist_ok=True)

    def load_or_create(self, session_id: str) -> dict:
        if not session_id or not session_id.strip():
            raise ValueError("session_id is required")

        path = self._path_for(session_id)
        if path.exists():
            with path.open("r", encoding="utf-8") as file:
                session = json.load(file)
            if self._migrate_legacy_key(session):
                self._save(session)
            return session

        now = self._now()
        session = {
            "session_id": session_id,
            "provider_session_id": None,
            "provider_sessions": {},
            "history": {
                "created_at": now,
                "updated_at": now,
                "runs": [],
            },
        }
        self._save(session)
        return session

    @staticmethod
    def _migrate_legacy_key(session: dict) -> bool:
        """Move a v3.4.2 `opencode_session_id` onto the current key. True if changed.

        Runs on every load rather than only on upgrade. The bulk migration in
        core/provider_migration.py fires from `upgrade_workflow_workspace`, but nothing
        forces a user to upgrade before their next delegated call — and a session record
        the reader cannot understand does not fail loudly. It reads as "no session yet",
        so the adapter bootstraps a fresh one: a full model round trip, on every call,
        to rebuild an id that was sitting on disk the whole time.
        """
        if "opencode_session_id" not in session:
            return False
        legacy = session.pop("opencode_session_id")
        if session.get("provider_session_id") is None and legacy:
            session["provider_session_id"] = legacy
        return True

    def update_provider_session_id(self, session: dict, provider_session_id: str) -> None:
        record_provider_session(session, provider_session_id)
        self._save(session)

    def bind_provider(self, session: dict, provider: str | None) -> None:
        if bind_provider(session, provider):
            self._save(session)

    def reset_provider_session(self, session: dict, provider: str | None, reason: str) -> bool:
        changed = reset_provider_session(session, provider, reason)
        if changed:
            self._save(session)
        return changed

    def record_provider_thread_state(
        self,
        session: dict,
        provider: str | None,
        *,
        degraded: bool | None = None,
        degraded_reason: str | None = None,
    ) -> None:
        record_provider_thread_state(
            session,
            provider,
            degraded=degraded,
            degraded_reason=degraded_reason,
        )
        self._save(session)

    def record_thread_failure(
        self, session: dict, provider: str | None, thread_id: str | None, error_type: str | None
    ) -> bool:
        changed = record_thread_failure(session, provider, thread_id, error_type)
        if changed:
            self._save(session)
        return changed

    def hold_usage_total(self, session: dict, provider: str | None) -> dict | None:
        held = hold_usage_total(session, provider)
        if held is not None:
            try:
                self._save(session)
            except OSError:
                pass  # the run goes on; only a kill after this too would miscount one row
        return held

    def restore_usage_total(self, session: dict, provider: str | None, held: dict | None) -> None:
        restore_usage_total(session, provider, held)
        if held is not None:
            self._save(session)

    def take_run_usage(
        self,
        session: dict,
        provider: str | None,
        *,
        thread_id: str | None,
        fresh: bool,
        usage: dict | None,
    ) -> dict | None:
        spent = take_run_usage(session, provider, thread_id=thread_id, fresh=fresh, usage=usage)
        self._save(session)
        return spent

    def record_run(self, session: dict, command: str) -> None:
        history = session.setdefault("history", {})
        runs = history.setdefault("runs", [])
        runs.append(
            {
                "command": command,
                "timestamp": self._now(),
            }
        )
        history["updated_at"] = self._now()
        self._save(session)

    def _save(self, session: dict) -> None:
        # The shared primitive, not a hand-rolled `<id>.tmp`: a fixed temp name let two
        # writers of one session clobber each other's temp file, and a bare `replace` lost
        # the provider thread id whenever a reader held the record open on Windows.
        atomic_write_json(self._path_for(session["session_id"]), session)

    def ensure_writable(self, session: dict) -> None:
        """Raise unless this session's record can be written right now.

        Called before a provider is spawned, so storage that cannot take the thread id
        fails the call before any work is paid for, instead of in the middle of it.
        """
        self._save(session)

    def _path_for(self, session_id: str) -> Path:
        safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)
        return self.session_dir / f"{safe_name}.json"

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()
