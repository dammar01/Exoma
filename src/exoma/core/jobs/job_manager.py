import hashlib
import json
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from exoma.config.settings import (
    DEFAULT_IDLE_STALL_SECONDS,
    DEFAULT_JOB_MAX_RUNTIME_SECONDS,
    DEFAULT_MAX_GLOBAL_WORKERS,
    DEFAULT_STALL_THRESHOLD_SECONDS,
    DATA_DIR,
    JOB_DIR,
)
from exoma.core.workspace.workspace_paths import atomic_write_json, atomic_write_text, detect_project_root
from exoma.core.evidence import verify_followup
from exoma.core.jobs import terminal_index
from exoma.core.runtime import execution
from exoma.utils import osutil
from exoma.utils.path_guard import safe_path_component

ALIVE_PROGRESSING = "alive-progressing"  # PID up, heartbeat fresh, stream producing
ALIVE_STALLED = "alive-stalled"  # PID up but silent -> probe before judging
DEAD = "dead"  # PID gone
_CLAIM_STALE_SECONDS = 30.0
_MUTATION_WAIT_SECONDS = 5.0
# The recorded process is no longer the one the PID names: it exited, or the PID was reused.
_GONE = frozenset({osutil.PROCESS_DEAD, osutil.PROCESS_REUSED})
_CANCEL_WAIT_SECONDS = 10.0
_FILETIME_UNIX_EPOCH = 116444736000000000


def _start_identity(value):
    """Decode only the generation formats produced by osutil.process_identity."""
    if not isinstance(value, str) or len(value) > 96:
        return None
    if match := re.fullmatch(r"native:([1-9][0-9]{0,19})", value):
        ticks = int(match[1])
        return ("native", ticks) if _FILETIME_UNIX_EPOCH < ticks < 2**64 else None
    if match := re.fullmatch(
        r"proc:(unknown-boot|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}):(0|[1-9][0-9]{0,19})", value
    ):
        ticks = int(match[2])
        boot = match[1]
        if boot.replace("-", "") in ("0" * 32, "f" * 32) or ticks >= 2**64:
            return None
        return ("proc", boot, ticks)
    if value.startswith("ps:"):
        try:
            return ("ps", datetime.strptime(value[3:], "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            pass
    return None


class CapacityGuardTimeout(TimeoutError):
    """Another process kept the shared capacity guard for the whole wait.

    Raised only while waiting for that guard, so nothing the caller guards has started and
    the same command can simply be retried. Timeouts of inner guards stay `TimeoutError`.
    """


class JobCancellation(BaseException):
    """Deliberate control flow through adapter finally blocks, never a callback error."""


def uv_update_install_active() -> bool:
    """Recognize the target-side install stage, including the released 1.1.2 worker."""
    token = os.environ.get("WORKFLOW_UPDATE_OWNER")
    if not token:
        return False
    reservation = (JOB_DIR / ".update-reservation.json").resolve()
    try:
        with osutil.open_snapshot(reservation) as stream:
            claim = json.load(stream)
    except FileNotFoundError:
        return False
    if not isinstance(claim, dict) or claim.get("token") != token:
        return False
    operation = Path(claim["operation"]).resolve()
    if operation.parent.parent != (DATA_DIR / "updates").resolve():
        raise ValueError("unexpected update operation directory")
    with osutil.open_snapshot(operation / "request.json") as stream:
        request = json.load(stream)
    with osutil.open_snapshot(operation / "state.json") as stream:
        state = json.load(stream)
    if not (request["token"] == token and Path(request["reservation"]) == reservation
            and request["operation_id"] == state["operation_id"] == operation.name
            and Path(request["prefix"]).resolve() == Path(sys.prefix).resolve()
            and state["phase"] == "install"):
        return False
    package = request["package"]
    return (package[1:] == ["tool", "upgrade", "exoma"]
            and Path(package[0]).name.lower() in ("uv", "uv.exe"))


def _cleanup_unconfirmed(job):
    return bool((job.get("cancellation") and not job["cancellation"].get("cleanup_confirmed")) or
                (job.get("ownership") and not job["ownership"].get("cleanup_confirmed")))


class WorkerOwnership:
    """Owned descendants must be gone before a worker acknowledges cancellation."""
    def __init__(self):
        from exoma import _update_worker as native
        self.native = native
        if os.name == "nt":
            self.api = native.Win32()
            self.job = native.ChildJob(self.api, "worker-" + secrets.token_hex(16))
            try:
                self.api.require(self.api.k.AssignProcessToJobObject(self.job.handle, self.api.k.GetCurrentProcess()))
            except BaseException:
                self.job.close()
                raise
            # Do not close a job containing ourselves before publishing the result.
            # The OS closes this non-inheritable handle on worker process exit.
        else:
            self.owner = native.DescendantOwner()

    def cleanup(self):
        if os.name != "nt":
            self.owner.cleanup()
            return
        import ctypes
        from ctypes import wintypes
        deadline = time.monotonic() + 5
        while self.job.active() > 1:
            size = 8192
            while True:
                data = ctypes.create_string_buffer(size)
                if self.api.k.QueryInformationJobObject(self.job.handle, 3, data, size, None):
                    break
                if ctypes.get_last_error() != 234 or size >= 1048576:
                    raise ctypes.WinError(ctypes.get_last_error())
                size *= 2
            count = wintypes.DWORD.from_buffer(data, 4).value
            pids = (ctypes.c_size_t * count).from_buffer(data, 8)
            for pid in pids:
                if pid == os.getpid():
                    continue
                handle = self.api.k.OpenProcess(0x1000 | 0x100001, False, pid)
                if not handle:
                    # Terminating processes may deny OpenProcess while still
                    # appearing in the accounting snapshot. Only active()==1
                    # confirms cleanup; a persistent refusal times out below.
                    continue
                try:
                    member = wintypes.BOOL()
                    self.api.require(self.api.k.IsProcessInJob(handle, self.job.handle, ctypes.byref(member)))
                    if member.value:  # The handle pins this job-owned generation.
                        self.api.k.TerminateProcess(handle, 1)
                finally:
                    self.api.close(handle)
            if time.monotonic() >= deadline:
                raise OSError("worker-owned descendants did not terminate")
            time.sleep(0.01)

# --- What in this file is load-bearing, and for whom -------------------------------------
#
# This is a job scheduler for one person on one machine, and the size is fair to question.
# The answer is not uniform, so it is written down rather than re-derived each time someone
# reads the line count and reaches for a rewrite.
#
# Earns its place even single-user:
#   _acquire_session_lock  - two Claude sessions on ONE project root is the case that forced
#                            per-session state to exist; without it their jobs overwrite each
#                            other. This is the concurrency that actually happens.
#   capacity_guard /
#   active_worker_count    - a burst of parallel main-agents would otherwise spawn unbounded
#                            opencode processes. The ceiling has to be enforced across
#                            processes to be a ceiling at all.
#   claim_recovery         - bounded restart after a dead worker. One attempt, then it stops.
#   liveness               - alive-but-silent and dead need opposite responses; collapsing
#                            them either kills working jobs or waits forever on dead ones.
#
# Costs more than it returns HERE, kept because it is cheap and correct where it does apply:
#   osutil.process_generation
#                          - the `unverifiable` outcome exists for platforms that expose no
#                            process generation. Callers must still handle it; a kill
#                            treats it as a different process (_kill_worker).
#   _exclusive_file_guard  - cross-process advisory locking on mutation files. Single-process
#                            runs never contend for these.
#   the retry loop in _acquire_session_lock
#                          - contention it retries against needs a second live main-agent.
#
# Nothing above is dead code, and none of it should be deleted on those grounds alone. If
# single-user ever becomes a first-class configuration, the second group is what a flag
# would gate — not a rewrite.
# -----------------------------------------------------------------------------------------


class JobManager:
    capacity_wait_seconds = 30.0

    def __init__(
        self,
        job_dir: Path = JOB_DIR,
        stall_threshold_seconds: int = DEFAULT_STALL_THRESHOLD_SECONDS,
        max_runtime_seconds: int = DEFAULT_JOB_MAX_RUNTIME_SECONDS,
        idle_stall_seconds: int = DEFAULT_IDLE_STALL_SECONDS,
        max_global_workers: int = DEFAULT_MAX_GLOBAL_WORKERS,
        *, initialize: bool = True,
    ) -> None:
        self.job_dir = Path(job_dir).resolve()
        self.lock_dir = self.job_dir / "locks"
        self.beat_dir = self.job_dir / "beats"
        self.recovery_dir = self.job_dir / "recovery"
        self.mutation_dir = self.job_dir / "mutations"
        self.log_dir = self.job_dir / "logs"
        if initialize:
            for directory in (self.lock_dir, self.beat_dir, self.recovery_dir, self.mutation_dir, self.log_dir):
                directory.mkdir(parents=True, exist_ok=True)
        self.stall_threshold_seconds = stall_threshold_seconds
        self.max_runtime_seconds = max_runtime_seconds
        self.idle_stall_seconds = idle_stall_seconds
        self.max_global_workers = max_global_workers
        self._recovery_claim_tokens: dict[str, str] = {}

    def create_job(
        self,
        workflow_command: str,
        task: str | None,
        session_id: str,
        work_dir: str | None,
        model: str | None,
        allow_reuse: bool = True,
    ) -> dict:
        task = task or ""
        request_hash = self._request_hash(
            workflow_command, task, session_id, work_dir, allow_reuse, model
        )

        # Idempotency: identical request already active on this session → reuse it.
        existing = self.active_job_for_session(session_id)
        if existing and existing.get("request_hash") == request_hash:
            return existing

        job_id = self._new_job_id()
        origin = self._attempt_origin()
        lock_token = self._acquire_session_lock(session_id, job_id, origin)
        job = {
            "job_id": job_id,
            "request_hash": request_hash,
            "command": workflow_command,
            "task": task,
            "session_id": session_id,
            "lock_token": lock_token,
            "attempt_origin": origin,
            "work_dir": work_dir,
            "model": model,
            "allow_reuse": bool(allow_reuse),
            "status": "pending",
            "worker_pid": None,
            "worker_identity": None,
            "reservation_owner_pid": os.getpid(),
            "reservation_owner_create_time": osutil.pid_create_time(os.getpid()),
            "reservation_owner_identity": osutil.process_identity(os.getpid()),
            "recovery_attempt": 0,
            "created_at": self._now(),
            "started_at": None,
            "completed_at": None,
            "output": None,
            "error": None,
        }
        try:
            if workflow_command == "verify":
                root = detect_project_root(work_dir)
                job["verify_round"] = verify_followup.admission(root, execution.current_execution(root, session_id), job_id)
            self._save(job)
        except Exception:
            self._release_session_lock(job)
            raise
        return job

    def claim_recovery(
        self, job_id: str, max_attempts: int = 1, stale_after_seconds: float = 30.0
    ) -> dict:
        """Claim one bounded restart of a dead worker without releasing its session lock."""
        claim_path = self.recovery_dir / f"{self._safe(job_id)}.claim"
        token = secrets.token_hex(16)
        try:
            fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            existing = self._read_side(claim_path)
            if not self._claim_is_stale(claim_path, stale_after_seconds, existing):
                return {"action": "wait", "job": self.get_job(job_id)}
            try:
                self._release_claim_path(
                    claim_path,
                    expected_token=(existing or {}).get("token"),
                    force=existing is None,
                )
                fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except (FileNotFoundError, FileExistsError, OSError):
                return {"action": "wait", "job": self.get_job(job_id)}

        payload = {
            "job_id": job_id,
            "claimed_at": self._now(),
            "owner_pid": os.getpid(),
            "owner_create_time": osutil.pid_create_time(os.getpid()),
            "owner_identity": osutil.process_identity(os.getpid()),
            "token": token,
        }
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file)
            file.flush()
            os.fsync(file.fileno())
        self._recovery_claim_tokens[job_id] = token

        with self._job_mutation(job_id):
            job = self.get_job(job_id)
            if not job:
                self.release_recovery_claim(job_id)
                return {"action": "missing", "job": None}
            if ("verify_checkpoint" in job or _cleanup_unconfirmed(job) or job.get("cancellation")
                    or job.get("status") not in {"pending", "running", "recovering"}):
                self.release_recovery_claim(job_id)
                return {"action": "attach", "job": job}
            worker_pid = job.get("worker_pid")
            worker_generation = osutil.process_generation(
                worker_pid,
                job.get("worker_create_time"),
                job.get("worker_identity"),
            )
            if worker_pid and worker_generation not in _GONE:
                self.release_recovery_claim(job_id)
                return {"action": "attach", "job": job}
            initial_orphan = (
                job.get("status") == "pending"
                and job.get("worker_pid") is None
                and not job.get("recovery_in_progress")
            )
            if initial_orphan:
                owner_pid = job.get("reservation_owner_pid")
                owner_generation = osutil.process_generation(
                    owner_pid,
                    job.get("reservation_owner_create_time"),
                    job.get("reservation_owner_identity"),
                )
                if owner_generation == osutil.PROCESS_MATCHED:
                    self.release_recovery_claim(job_id)
                    return {"action": "wait", "job": job}
                age = self._age_seconds(job.get("created_at"))
                if age is None or age < stale_after_seconds:
                    self.release_recovery_claim(job_id)
                    return {"action": "wait", "job": job}

            attempt = int(job.get("recovery_attempt") or 0)
            stale_before_spawn = (
                job.get("recovery_in_progress") is True
                and job.get("worker_pid") is None
            )
            counts_as_restart = not stale_before_spawn and not initial_orphan
            if counts_as_restart and attempt >= max_attempts:
                job["status"] = "failed"
                job["completed_at"] = self._now()
                job["error"] = f"worker died again after {attempt} recovery attempt(s)"
                job["reaped"] = True
                job.pop("recovery_in_progress", None)
                self._save(job)
                exhausted = True
            else:
                if counts_as_restart:
                    job["recovery_attempt"] = attempt + 1
                job["status"] = "pending"
                job["recovery_in_progress"] = True
                job["recovery_started_at"] = self._now()
                if initial_orphan or (
                    stale_before_spawn
                    and job.get("recovery_reason") == "pre_spawn_orphan"
                ):
                    job["recovery_reason"] = "pre_spawn_orphan"
                else:
                    job["recovery_reason"] = "worker_died"
                job["previous_worker_pid"] = job.get("worker_pid")
                job["worker_pid"] = None
                job["worker_registered"] = False
                job["worker_create_time"] = None
                job["worker_identity"] = None
                job["reservation_owner_pid"] = os.getpid()
                job["reservation_owner_create_time"] = osutil.pid_create_time(
                    os.getpid()
                )
                job["reservation_owner_identity"] = osutil.process_identity(os.getpid())
                job["error"] = None
                job["output"] = None
                job.pop("reaped", None)
                path = self._lock_path(job["session_id"])
                with self._exclusive_file_guard(path.with_suffix(".lock.guard")):
                    claim = self._read_lock(path)
                    if (not claim or claim.get("cleanup_required") or not job.get("lock_token")
                            or claim.get("token") != job["lock_token"] or claim.get("job_id") != job_id
                            or claim.get("session_id") != job["session_id"]):
                        self.release_recovery_claim(job_id)
                        return {"action": "wait", "job": self._load(job_id)}
                    job["attempt_origin"] = self._attempt_origin()
                    atomic_write_json(path, {**claim, "attempt_origin": job["attempt_origin"]})
                self._save(job)
                exhausted = False

        if exhausted:
            self._release_session_lock(job)
            self.release_recovery_claim(job_id)
            return {"action": "exhausted", "job": job}

        for side in (self._beat_path(job_id), self._probe_path(job_id)):
            try:
                side.unlink()
            except FileNotFoundError:
                pass
        return {"action": "recover", "job": job}

    def release_recovery_claim(self, job_id: str) -> None:
        token = self._recovery_claim_tokens.pop(job_id, None)
        if token:
            self._release_claim_path(
                self.recovery_dir / f"{self._safe(job_id)}.claim",
                expected_token=token,
            )

    def set_worker_pid(self, job_id: str, pid: int | None) -> None:
        with self._job_mutation(job_id):
            job = self._load(job_id)
            if job.get("status") not in {"pending", "running", "recovering"}:
                return
            # A manually invoked worker can register from another machine/boot.
            # Invalidate any old proof before it can start descendants.
            origin = job.get("attempt_origin")
            if origin:
                observed = osutil.windows_boot_evidence() or {}
                previous = origin.get("boot") if isinstance(origin, dict) else None
                if (not isinstance(previous, dict) or not observed or
                        any(observed[k] != previous.get(k) for k in ("machine", "boot_id"))):
                    job["attempt_origin"] = None
            job["worker_pid"] = pid
            job["worker_registered"] = True
            job["worker_create_time"] = osutil.pid_create_time(pid)
            job["worker_identity"] = osutil.process_identity(pid)
            job.pop("reservation_owner_pid", None)
            job.pop("reservation_owner_create_time", None)
            job.pop("reservation_owner_identity", None)
            self._save(job)

    def set_launcher_pid(self, job_id, pid):
        with self._job_mutation(job_id):
            job = self._load(job_id)
            if job.get("status") not in {"pending", "running", "recovering"}:
                return job
            job.update(launcher_pid=pid, launcher_create_time=osutil.pid_create_time(pid),
                       launcher_identity=osutil.process_identity(pid))
            if not job.get("worker_registered"):
                job.update(worker_pid=pid, worker_create_time=job["launcher_create_time"],
                           worker_identity=job["launcher_identity"])
            self._save(job)
            return job

    def _worker_ownership(self, job_id, *, confirmed=False, error=None):
        with self._job_mutation(job_id):
            job = self._load(job_id)
            if job.get("worker_pid") != os.getpid() or osutil.process_generation(
                    os.getpid(), job.get("worker_create_time"), job.get("worker_identity")) != osutil.PROCESS_MATCHED:
                raise ValueError("ownership update is not from the registered worker")
            path = self._lock_path(job["session_id"])
            with self._exclusive_file_guard(path.with_name(path.name + ".guard")):
                claim = self._read_lock(path)
                if not claim or claim.get("job_id") != job_id or claim.get("token") != job.get("lock_token"):
                    raise ValueError("worker session ownership changed")
                if not confirmed:
                    # The lock retains proof even if a later job-record read fails.
                    atomic_write_json(path, {**claim, "cleanup_required": True, "work_dir": job.get("work_dir")})
                job["ownership"] = {"cleanup_confirmed": confirmed, "at": self._now(), "error": error}
                self._save(job)
                if confirmed:
                    atomic_write_json(path, {**claim, "cleanup_required": False})
            return job

    def begin_worker_ownership(self, job_id):
        return self._worker_ownership(job_id)

    def confirm_worker_cleanup(self, job_id):
        return self._worker_ownership(job_id, confirmed=True)

    def retain_worker_cleanup(self, job_id, error):
        from exoma.core.evidence.contract import make_error
        job = self._worker_ownership(job_id, error=error)
        return make_error("cleanup_pending", "Worker descendant cleanup is unconfirmed: " + str(error),
                          next_action="Inspect owned processes; do not recover or restart automatically.",
                          meta={"job_id": job_id, "recoverable": False, "ownership": job["ownership"]})

    def _kill_worker(self, job: dict) -> dict:
        """Terminate a worker by PID — only while the PID provably still hosts it.

        Centralises the reuse guard so every by-PID kill path is protected. Fail-closed:
        a PID whose process cannot be compared with the recorded one (`unverifiable`) is
        treated like a reused one and left alone. A missed kill leaves a stray worker that
        heartbeat and max-runtime reaping already fail the job for; a wrongful kill takes
        out someone else's process. A dead PID has nothing left to kill.
        """
        pid = job.get("worker_pid")
        if not pid:
            return osutil.terminate_tree(None, pid=pid)
        if pid == os.getpid():
            # Never terminate the current process. A worker_pid set to (or recycled into)
            # this runtime's own PID must not let a reap take the runtime down — and on
            # Windows terminate_tree runs `taskkill /T`, which would also kill our children.
            return {"method": "skipped", "ok": False, "reason": "self_pid", "pid": pid}
        generation = osutil.process_generation(
            pid, job.get("worker_create_time"), job.get("worker_identity")
        )
        if generation != osutil.PROCESS_MATCHED:
            reason = {
                osutil.PROCESS_REUSED: "pid_reuse_detected",
                osutil.PROCESS_DEAD: "worker_dead",
            }.get(generation, "identity_unverifiable")
            return {"method": "skipped", "ok": False, "reason": reason, "pid": pid}
        # The check above and the kill are separate moments; passing the recorded creation
        # time lets terminate_tree repeat the check on a handle that pins the PID (Windows).
        return osutil.terminate_tree(None, pid=pid, expected_create_time=job.get("worker_create_time"))

    def touch_heartbeat(self, job_id: str, progress: dict | None = None) -> None:
        """Record one beat from the worker's poll loop.

        Written to a SIDE FILE, never into the job record. The job JSON is
        read-modify-written by whoever calls get_result (a different process), and a
        beat lands every couple of seconds: folding the beat into the job record let a
        late write resurrect a job that had just been reaped, wiping its terminal state.
        One writer per file removes the race instead of narrowing it.

        Best-effort: a failed heartbeat write must never abort the call it is watching.
        """
        payload = {"at": self._now()}
        if progress is not None:
            payload["progress"] = progress
        try:
            self._write_side(self._beat_path(job_id), payload)
        except OSError:
            pass

    def read_heartbeat(self, job_id: str) -> dict | None:
        return self._read_side(self._beat_path(job_id))

    def mark_running(self, job_id: str) -> dict:
        with self._job_mutation(job_id):
            job = self._load(job_id)
            if job.get("status") not in {"pending", "recovering"}:
                return job
            job["status"] = "running"
            job["started_at"] = job["started_at"] or self._now()
            self._save(job)
            return job

    def complete_verify_round(self, job_id, attempt, output, *, recover=False):
        """Checkpoint after cleanup, then publish while cancellation and other attempts are excluded."""
        with self._job_mutation(job_id):
            job = self._load(job_id)
            if (job.get("status") != "running" or job.get("recovery_attempt", 0) != attempt
                    or job.get("cancellation") or _cleanup_unconfirmed(job)):
                return job
            checkpoint = job.get("verify_checkpoint")
            if recover:
                claim = self._read_lock(self._lock_path(job["session_id"]))
                if (checkpoint is None or self.liveness(job) != DEAD or not claim or claim.get("cleanup_required")
                        or claim.get("job_id") != job_id or claim.get("session_id") != job["session_id"]
                        or not job.get("lock_token") or claim.get("token") != job["lock_token"]):
                    raise ValueError("verification checkpoint recovery ownership could not be confirmed")
            if checkpoint is None:
                checkpoint = {"attempt": attempt, "output": output, "digest": verify_followup.digest(output)}
                job["verify_checkpoint"] = checkpoint
                self._save(job, durable=True)
                try:
                    from exoma.core.evidence import verify_tests

                    verify_tests.clear_job_checkpoint(detect_project_root(job.get("work_dir")), job["session_id"], job_id)
                except ValueError:
                    pass
            if (not isinstance(checkpoint, dict) or not isinstance(checkpoint.get("output"), dict)
                    or checkpoint.get("attempt", attempt) != attempt
                    or verify_followup.digest(checkpoint["output"]) != checkpoint.get("digest")):
                raise ValueError("verification checkpoint integrity error")
            # Mutate a separate object so that the durable checkpoint remains replayable.
            result = json.loads(json.dumps(checkpoint["output"]))
            pin = job["verify_round"]
            if "legacy_identity" in pin:
                expected = tuple(pin["legacy_identity"])
                pin = None
            else:
                expected = pin["execution_id"]
            try:
                execution.record_verification(detect_project_root(job.get("work_dir")), job["session_id"],
                                              result, expected=expected, pin=pin, legacy_job_id=None if pin else job_id)
            except ValueError as exc:
                execution.reject_verification(result, str(exc))
            status = "completed" if result.get("ok") else "failed"
            job.update(status=status, completed_at=self._now(), output=result,
                       error=None if status == "completed" else result.get("content") or "verification failed")
            job.pop("verify_checkpoint")
            job.pop("recovery_in_progress", None)
            self._save(job, durable=True)
        self._release_after_finish(job_id, job)
        return job

    def complete_job(self, job_id: str, output: dict) -> dict:
        # Release in `finally`, outside the mutation: a failed save used to raise past the
        # release, leaving the job "running" AND its session locked until a reaper ran. The
        # release is token-checked, so freeing it after a failed save cannot free a lock a
        # newer job holds.
        job = None
        try:
            with self._job_mutation(job_id):
                job = self._load(job_id)
                if "verify_checkpoint" in job or job.get("status") == "completed":
                    pass
                elif _cleanup_unconfirmed(job) or job.get("cancellation") or job.get("reaped") or job.get("status") == "failed":
                    job["late_output"] = output
                    self._save(job)
                else:
                    job["status"] = "completed"
                    job.pop("recovery_in_progress", None)
                    job["completed_at"] = self._now()
                    job["output"] = output
                    job["error"] = None
                    self._save(job)
        finally:
            self._release_after_finish(job_id, job)
        return job

    def _release_after_finish(self, job_id: str, job: dict | None) -> None:
        """Release a finished job's session lock, even when its record could not be read.

        A missing or corrupt job file used to leave `job` unset, so the release was
        skipped and the session stayed locked. The lock file itself names its job, so the
        lock is found by that and released with the token it carries — still never a lock
        some other job holds.
        """
        if job is not None:
            if "verify_checkpoint" in job or _cleanup_unconfirmed(job):
                return  # Publication or cleanup still owns this session.
            self._release_session_lock(job)
            return
        for path in sorted(self.lock_dir.glob("*.lock")):
            current = self._read_lock(path)
            if current and current.get("job_id") == job_id:
                self._release_lock_path(
                    path, expected_job_id=job_id, expected_token=current.get("token")
                )

    def fail_job(
        self,
        job_id: str,
        error: str,
        output: dict | None = None,
        reaped: bool = False,
    ) -> dict:
        job = None
        try:
            with self._job_mutation(job_id):
                job = self._load(job_id)
                self._apply_failure(job, error, output, reaped)
        finally:
            # Same reasoning as complete_job: the lock is released even when the save fails.
            self._release_after_finish(job_id, job)
        return job

    def _apply_failure(
        self, job: dict, error: str, output: dict | None, reaped: bool
    ) -> None:
        if "verify_checkpoint" in job:
            return
        if _cleanup_unconfirmed(job):
            job["late_output"] = output
            self._save(job)
            return
        if job.get("status") == "completed":
            pass
        elif job.get("status") == "failed":
            changed = False
            if output is not None and job.get("output") is None:
                job["output"] = output
                changed = True
            if reaped and not job.get("reaped"):
                job["reaped"] = True
                changed = True
            if changed:
                self._save(job)
        else:
            job["status"] = "failed"
            job.pop("recovery_in_progress", None)
            job["completed_at"] = self._now()
            job["error"] = error
            if output is not None:
                job["output"] = output
            if reaped:
                job["reaped"] = True
            self._save(job)

    def cancel(self, job_id: str, session_id: str, work_dir: str, reason="requested by user") -> dict:
        """Serialize explicit intent with completion; release only after confirmed cleanup."""
        from exoma.core.evidence.contract import make_error
        with self._job_mutation(job_id):
            job = self._load(job_id)
            if job.get("session_id") != session_id or not job.get("work_dir") or (
                    Path(job["work_dir"]).resolve() != Path(work_dir).resolve()):
                return make_error("job_submit_error", "Cancellation ownership mismatch",
                                  next_action="Use the job's bound project and session.")
            if job.get("status") in {"completed", "failed"}:
                return {"ok": True, "content": "Job already terminal; outcome preserved", "meta": {"job_id": job_id}}
            if "verify_checkpoint" in job:
                return make_error("runtime_lock", "verification is already publishing its checkpoint",
                                  next_action="Collect or recover the original job result.")
            request = job.setdefault("cancellation", {"source": "explicit_cli", "actor_pid": os.getpid(),
                "requested_at": self._now(), "reason": reason, "cleanup_confirmed": False})
            self._publish_cancellation(job, {"ok": False, "reason": "requested"})
            # Intent and retained-lock proof are durable BEFORE any termination.
            if not job.get("worker_pid"):
                output = self._publish_cancellation(job, {"ok": True, "reason": "not_started"})
                self._release_session_lock(job)
                return output
        # The worker needs its mutation guard to acknowledge adapter cleanup. Never
        # hold that guard while waiting for it or while terminating processes.
        deadline = time.monotonic() + _CANCEL_WAIT_SECONDS
        while True:
            current = self._load(job_id)
            if (current.get("cancellation") or {}).get("cleanup_confirmed"):
                return current["output"]
            if osutil.process_generation(job["worker_pid"], job.get("worker_create_time"),
                                         job.get("worker_identity")) != osutil.PROCESS_MATCHED:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        with self._job_mutation(job_id):
            current = self._load(job_id)
            if current["cancellation"].get("cleanup_confirmed"):
                return current["output"]
            known = current["cancellation"].setdefault("targets", [])
            if osutil.process_generation(job["worker_pid"], job.get("worker_create_time"),
                                         job.get("worker_identity")) == osutil.PROCESS_MATCHED:
                for row in osutil.process_tree(job["worker_pid"]):
                    target = {"worker_pid": row["pid"], "worker_create_time": osutil.pid_create_time(row["pid"]),
                              "worker_identity": osutil.process_identity(row["pid"])}
                    if target not in known:
                        known.append(target)
            self._save(current)  # Preserve known generations for an explicit retry.
        kills = [self._kill_worker(target) for target in reversed(known)]
        kills.append(self._kill_worker(job))
        with self._job_mutation(job_id):
            current = self._load(job_id)
            if current["cancellation"].get("cleanup_confirmed"):
                return current["output"]
            # A snapshot plus forced termination cannot exclude a concurrent spawn.
            # Only the worker's lifecycle acknowledgment can release this session.
            return self._publish_cancellation(current, {"ok": False, "reason": "worker_cleanup_unacknowledged", "kills": kills})

    def _publish_cancellation(self, job, cleanup):
        from exoma.core.evidence.contract import make_error
        request = job["cancellation"]
        request.update(cleanup=cleanup, cleanup_confirmed=cleanup.get("ok") is True)
        output = make_error("cancelled" if request["cleanup_confirmed"] else "cancellation_pending",
                            "Cancelled by explicit request" if request["cleanup_confirmed"] else "Cancellation requested; cleanup unconfirmed",
                            next_action="Inspect the job snapshot; do not recover or restart it automatically.",
                            meta={"job_id": job["job_id"], "cancellation": request})
        if request["cleanup_confirmed"]:
            job.update(status="failed", completed_at=self._now(), output=output, error=output["content"])
        path = self._lock_path(job["session_id"])
        with self._exclusive_file_guard(path.with_name(path.name + ".guard")):
            claim = self._read_lock(path)
            owned = claim and claim.get("job_id") == job["job_id"] and claim.get("token") == job.get("lock_token")
            if owned and not request["cleanup_confirmed"]:
                atomic_write_json(path, {**claim, "cleanup_required": True, "work_dir": job.get("work_dir")})
            self._save(job)
            if owned and request["cleanup_confirmed"]:
                atomic_write_json(path, {**claim, "cleanup_required": False})
        return output

    def acknowledge_cancellation(self, job_id, cleanup):
        with self._job_mutation(job_id):
            job = self._load(job_id)
            if job.get("worker_pid") != os.getpid() or osutil.process_generation(
                    os.getpid(), job.get("worker_create_time"), job.get("worker_identity")) != osutil.PROCESS_MATCHED:
                raise ValueError("cancellation acknowledgment is not from the registered worker")
            if not job.get("cancellation"):
                raise ValueError("no explicit cancellation was requested")
            output = self._publish_cancellation(job, cleanup)
            if cleanup.get("ok") is True:
                self._release_session_lock(job)
            return output

    def get_job(self, job_id: str) -> dict | None:
        path = self._path(job_id)
        if not path.exists():
            return None
        return self._load(job_id)

    def get_result(self, job_id: str) -> dict:
        job = self.get_job(job_id)
        if not job:
            return {"ok": False, "job_id": job_id, "status": "not_found", "meta": {}}

        if job.get("cancellation") and job.get("status") in {"pending", "running", "recovering"}:
            return {"ok": False, "job_id": job_id, "status": job["status"],
                    "content": "Cancellation requested; cleanup unconfirmed",
                    "meta": {"error_type": "cancellation_pending", "recoverable": False,
                             "cancellation": job["cancellation"]}}
        if job.get("ownership") and not job["ownership"].get("cleanup_confirmed") and (
                job["ownership"].get("error") or self.liveness(job) == DEAD):
            return {"ok": False, "job_id": job_id, "status": job["status"],
                    "content": "Worker descendant cleanup is unconfirmed",
                    "meta": {"error_type": "cleanup_pending", "recoverable": False, "ownership": job["ownership"]}}

        if job["status"] in {"pending", "running"}:
            state = self.liveness(job)
            if "verify_checkpoint" in job:
                # Cleanup already finished. A collector can replay the durable result
                # under the original attempt's mutation guard without another worker.
                if state == DEAD:
                    try:
                        if os.environ.get("WORKFLOW_AGENT_ROLE", "").strip().lower() == "second_agent":
                            raise ValueError("verification publication requires the original main host")
                        job = self.complete_verify_round(job_id, job.get("recovery_attempt", 0), None, recover=True)
                    except (ValueError, OSError) as exc:
                        return {"ok": False, "job_id": job_id, "status": job["status"], "content": str(exc),
                                "meta": {"error_type": "runtime_lock", "reason": "verify_checkpoint_pending",
                                         "next_action": "Collect the original job after checking its session claim."}}
            elif state == DEAD:
                attempt = int(job.get("recovery_attempt") or 0)
                if attempt >= 1:
                    from exoma.core.evidence.contract import make_error

                    message = f"worker died again after {attempt} recovery attempt(s)"
                    output = make_error(
                        "worker_died",
                        message,
                        next_action=(
                            "The session lock was released. Report the interruption or "
                            "start a clean run; do not continue automatically."
                        ),
                        meta={
                            "reason": "recovery_exhausted",
                            "recovery_attempt": attempt,
                            "worker_pid": job.get("worker_pid"),
                        },
                    )
                    job = self.fail_job(
                        job_id,
                        message,
                        output=output,
                        reaped=True,
                    )
                else:
                    return {
                        "ok": False,
                        "job_id": job_id,
                        "status": job["status"],
                        "content": "worker process died; identical request can recover it once",
                        "meta": {
                            "error_type": "worker_died",
                            "recoverable": True,
                            "recovery_attempt": attempt,
                            "worker_pid": job.get("worker_pid"),
                            "next_action": (
                                "Invoke the same runner command with the same session and task "
                                "to resume through the saved provider session."
                            ),
                        },
                    }
            elif self._exceeded_max_runtime(job):
                self._kill_worker(job)
                job = self.fail_job(
                    job_id,
                    f"job exceeded max runtime {self.max_runtime_seconds}s (reaped)",
                    reaped=True,
                )
            elif state == ALIVE_STALLED:
                # Alive but silent. Report it — never reap on suspicion alone.
                beat = self.read_heartbeat(job_id) or {}
                probe = self.read_probe(job_id) or {}
                return {
                    "ok": False,
                    "job_id": job_id,
                    "status": job["status"],
                    "content": (
                        f"job {job_id} is running but has produced no progress for "
                        f">{self.stall_threshold_seconds}s"
                    ),
                    "meta": {
                        "error_type": "worker_stalled",
                        "liveness": probe.get("liveness") or ALIVE_STALLED,
                        "next_action": (
                            "Probe the second agent to tell a rate limit from a hang; "
                            "do not resubmit blindly."
                        ),
                        "worker_pid": job.get("worker_pid"),
                        "last_heartbeat": beat.get("at"),
                        "idle_seconds": self._idle_seconds(job),
                        "progress": beat.get("progress"),
                        "probe": probe.get("probe"),
                    },
                }

        return self.result_snapshot(job)

    def result_snapshot(self, job):
        """Render a persisted job without recovery or liveness side effects."""
        job_id = job["job_id"]
        if job["status"] == "completed":
            return {
                "ok": True,
                "job_id": job_id,
                "status": "completed",
                "output": job["output"],
            }
        if job["status"] == "failed":
            stored = job.get("output")
            if isinstance(stored, dict) and stored.get("meta"):
                return {
                    "ok": False,
                    "job_id": job_id,
                    "status": "failed",
                    "content": stored.get("content")
                    or job.get("error")
                    or "job failed",
                    "meta": dict(stored.get("meta") or {}),
                }
            return {
                "ok": False,
                "job_id": job_id,
                "status": "failed",
                "content": job.get("error") or "job failed",
                "meta": {"error_type": self._failure_type(job.get("error"))},
            }
        return {
            "ok": False,
            "job_id": job_id,
            "status": job["status"],
            "content": f"job {job_id} not completed yet",
            "meta": {},
        }

    def release_stale_session_locks(self) -> dict:
        """Release session locks whose owning job can never finish.

        The lock is deliberately released by job state, not by a timer — a long delegated
        call must not have its lock stolen while it works. The gap that leaves: a worker
        that DIES keeps the lock, because get_result reports `worker_died` as recoverable
        and never fails the record. The identical request recovers it, and since v3.8.2 a
        DIFFERENT request on the same session releases it too (release_dead_session_lock),
        but a caller who simply stops leaves it held until this runs.

        Only provably-finished owners are cleared: a missing record, a terminal status, or
        a worker PID that is gone. A live or merely silent worker is left alone — that is
        the case the lock exists for.
        """
        released: list[dict] = []
        kept = 0
        for path in sorted(self.lock_dir.glob("*.lock")):
            outcome = self._release_if_stale(path, "clean")
            if outcome is None:
                kept += 1
            else:
                released.append(outcome)
        return {"released": released, "kept": kept}

    def release_dead_session_lock(self, session_id: str, job_id: str) -> bool:
        """Free one session for a new request when its job's worker is provably gone.

        Narrower than `release_stale_session_locks` on purpose: only this session, only
        the job the caller saw, and only a DEAD worker. A record mid-recovery has no
        worker PID, so liveness cannot call it dead and it is never taken. Callers hold
        `capacity_guard`, the same guard `claim_recovery` runs under, so an identical
        request cannot be claiming the job while it is released. The old job is failed
        (reaped), not recovered: the session moved on to a different request.
        """
        outcome = self._release_if_stale(
            self._lock_path(session_id),
            "a different request on the session",
            dead_worker_only=True,
            expected_job_id=job_id,
        )
        return outcome is not None

    def _release_if_stale(
        self,
        path: Path,
        released_by: str,
        dead_worker_only: bool = False,
        expected_job_id: str | None = None,
    ) -> dict | None:
        """Release the lock at `path` if its owner can never finish. None when kept.

        `expected_job_id` pins the decision to the job the caller saw: the lock is read
        once here and everything after — the liveness verdict, `fail_job`, the token-checked
        release — follows that read, so a lock that changed hands is left alone instead of
        failing a job the caller never looked at.
        """
        data = self._read_lock(path) or {}
        job_id = data.get("job_id") or ""
        if expected_job_id is not None and job_id != expected_job_id:
            return None
        if job_id:
            # Cancellation and completion use this same mutation guard. A reclaim
            # decision made before taking it can race a durable cancellation intent.
            with self._job_mutation(job_id):
                return self._release_stale_owner(path, data, released_by, dead_worker_only)
        return self._release_stale_owner(path, data, released_by, dead_worker_only)

    def _release_stale_owner(self, path, data, released_by, dead_worker_only):
        job_id = data.get("job_id") or ""
        job = self.get_job(job_id) if job_id else None
        if job and ("verify_checkpoint" in job or _cleanup_unconfirmed(job)):
            return None
        if job is None:
            reason = "no_job_record"
        elif job.get("status") not in {"pending", "running", "recovering"}:
            reason = f"job_{job.get('status')}"
        elif self.liveness(job) == DEAD:
            reason = "worker_died"
        else:
            return None
        if dead_worker_only and reason != "worker_died":
            return None
        if reason == "worker_died":
            try:
                self._apply_failure(
                    job,
                    f"worker died and the session lock was released by {released_by}",
                    output=None,
                    reaped=True,
                )
            except OSError:
                # A job file that cannot be written stays as it is; the lock is still
                # released, which is what the caller asked for. Narrowed from a bare
                # Exception: a non-I/O failure here means fail_job itself is broken, and
                # silently continuing hid that.
                pass
        outcome = {"session_id": path.stem, "job_id": job_id, "reason": reason}
        if not path.exists():
            return outcome
        if self._release_lock_path(
            path,
            expected_job_id=data.get("job_id"),
            expected_token=data.get("token"),
            force=job is None,
        ):
            return outcome
        return None

    def prune_jobs(self, ttl_days: int = 7, keep_last: int = 50) -> dict:
        """Delete terminal jobs older than ttl_days, always keeping the newest keep_last."""
        files = sorted(
            (p for p in self.job_dir.glob("job_*.json")),
            key=lambda p: p.name,
            reverse=True,
        )
        cutoff = time.time() - ttl_days * 86400
        removed = 0
        logs_removed = 0
        for index, path in enumerate(files):
            if index < keep_last:
                continue
            try:
                with osutil.open_snapshot(path) as file:
                    job = json.load(file)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(job, dict) or job.get("status") not in ("completed", "failed"):
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    # A stale-cleanup apply can be between its terminal write and
                    # lock release. Keep the record required to resume that repair.
                    with self._job_mutation(path.stem):
                        current = self._load(path.stem)
                        if (current != job or path.stat().st_mtime >= cutoff
                                or any(current.get(k) is not None and not isinstance(current[k], dict)
                                       for k in ("ownership", "cancellation"))
                                or _cleanup_unconfirmed(current)):
                            continue
                        lock = self._lock_path(current.get("session_id", ""))
                        with self._exclusive_file_guard(lock.with_suffix(".lock.guard")):
                            try:
                                with osutil.open_snapshot(lock) as stream:
                                    claim = json.load(stream)
                            except FileNotFoundError:
                                pass
                            except (OSError, ValueError):
                                continue  # An unreadable claim can still retain the repair.
                            else:
                                if (not isinstance(claim, dict) or not isinstance(claim.get("job_id"), str)
                                        or not claim["job_id"]):
                                    continue
                                if claim["job_id"] == path.stem and (
                                        "reboot_cleanup" in current or claim.get("cleanup_required")):
                                    continue
                            path.unlink()
                    # Side files outlive their job otherwise: they are never rewritten
                    # after it ends, so nothing else would ever clean them up.
                    for side in (
                        self._beat_path(job.get("job_id", "")),
                        self._probe_path(job.get("job_id", "")),
                        self.log_path(job.get("job_id", "")),
                    ):
                        try:
                            side.unlink()
                            if side.parent == self.log_dir:
                                logs_removed += 1
                        except OSError:
                            pass
                    removed += 1
            except OSError:
                continue

        for log_path in self.log_dir.glob("*.log"):
            if self._path(log_path.stem).exists():
                continue
            try:
                if log_path.stat().st_mtime < cutoff:
                    log_path.unlink()
                    logs_removed += 1
            except OSError:
                continue
        return {
            "removed": removed,
            "kept": len(files) - removed,
            "logs_removed": logs_removed,
        }

    def _worker_dead(self, job: dict) -> bool:
        return self.liveness(job) == DEAD

    def liveness(self, job: dict) -> str | None:
        """Tri-state worker health, or None when there is nothing to judge yet.

        Three signals, in order of how much they can be trusted:

        1. PID gone            -> DEAD. Unambiguous.
        2. Stream idle         -> ALIVE_STALLED. The adapter reports how long it has
           been since opencode emitted a byte. This is the only one that catches a
           rate-limited agent: its PID is up and its heartbeat is fresh, because the
           poll loop that emits the beat keeps turning while nothing comes back.
        3. Heartbeat stale     -> ALIVE_STALLED. Catches a worker that stopped beating
           entirely (crashed loop, blocked thread) rather than one that beats emptily.

        Stream idleness is checked before heartbeat age because a polling loop can
        keep emitting fresh heartbeats while provider output is stalled.
        """
        pid = job.get("worker_pid")
        if pid is None:
            return None  # not yet spawned; nothing to reap
        generation = osutil.process_generation(
            pid, job.get("worker_create_time"), job.get("worker_identity")
        )
        if generation in _GONE:
            return DEAD

        idle = self._idle_seconds(job)
        if (
            self.idle_stall_seconds
            and idle is not None
            and idle > self.idle_stall_seconds
        ):
            return ALIVE_STALLED

        age = self._heartbeat_age_seconds(job)
        if age is None:
            # No beat yet: fall back to how long the job has been running, so a worker
            # that died before its first tick still gets classified instead of hanging.
            age = self._age_seconds(job.get("started_at") or job.get("created_at"))
        if age is not None and age > self.stall_threshold_seconds:
            return ALIVE_STALLED
        return ALIVE_PROGRESSING

    def _idle_seconds(self, job: dict) -> float | None:
        """Seconds since opencode last produced output, per the latest beat.

        None when the beat predates this field (a worker still running from an older
        build) — absence must not be read as zero, or an old worker would look busy.
        """
        beat = self.read_heartbeat(job.get("job_id") or "")
        progress = (beat or {}).get("progress")
        if not isinstance(progress, dict):
            return None
        if progress.get("semantic_progress_supported") is True:
            semantic = progress.get("work_idle_seconds")
            if isinstance(semantic, (int, float)) and semantic >= 0:
                return float(semantic)
        idle = progress.get("idle_seconds")
        if idle is None:
            return None
        try:
            reported = float(idle)
        except (TypeError, ValueError):
            return None
        # The beat itself may be stale; the idle window has kept growing since it was
        # written. Add that gap, otherwise a worker that stopped beating mid-wait looks
        # like it is only as idle as it was at its last beat.
        drift = self._age_seconds((beat or {}).get("at")) or 0.0
        return reported + max(0.0, drift)

    def _heartbeat_age_seconds(self, job: dict) -> float | None:
        beat = self.read_heartbeat(job.get("job_id") or "")
        stamp = beat.get("at") if beat else job.get("last_heartbeat")
        return self._age_seconds(stamp)

    @staticmethod
    def _age_seconds(stamp: str | None) -> float | None:
        if not stamp:
            return None
        try:
            when = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - when).total_seconds()

    def _exceeded_max_runtime(self, job: dict) -> bool:
        """Backstop for the OOM case: the box ran out of RAM, the worker went down in a
        way the PID check can miss (or the PID got reused), and the job would otherwise
        sit in `running` forever."""
        if not self.max_runtime_seconds or self.max_runtime_seconds <= 0:
            return False
        age = self._age_seconds(job.get("started_at") or job.get("created_at"))
        return age is not None and age > self.max_runtime_seconds

    def record_probe(self, job_id: str, probe: dict) -> dict:
        """Attach a liveness-probe verdict without mutating the job record.

        Side file for the same reason as the heartbeat: the worker may complete the job
        at any moment, and a probe written into the job record could overwrite that.
        """
        payload = {
            "probe": probe,
            "liveness": (
                "stalled_no_progress" if probe.get("alive") else "stalled_on_limit"
            ),
            "at": self._now(),
        }
        try:
            self._write_side(self._probe_path(job_id), payload)
        except OSError:
            pass
        return payload

    def read_probe(self, job_id: str) -> dict | None:
        return self._read_side(self._probe_path(job_id))

    def reap_stalled(
        self,
        job_id: str,
        error_type: str,
        message: str,
        next_action: str,
        probe: dict | None = None,
        *,
        observed: dict | None = None,
    ) -> dict:
        """Terminate a stalled worker and fail its job with a typed reason.

        The kill is not optional. `fail_job` releases the session lock, so without it
        the detached worker keeps burning quota against a job nobody is waiting for,
        and a later `complete_job` would resurrect a record the caller already treated
        as terminal. Best-effort: an unkillable worker still gets its job failed —
        reporting a stall the caller can act on beats blocking on a process kill.

        `observed` is the record the caller read before deciding to reap. It is used only
        when the job's own storage cannot be locked or read: then termination still goes
        through `_kill_worker` and its process-generation check, nothing is published, and
        no session lock is released — a newer job may own it. Without a usable snapshot
        the result says the kill was skipped; a worker is never chosen by job ID alone.
        """
        from exoma.core.evidence.contract import make_error

        save_error = None
        try:
            with self._job_mutation(job_id):
                job = self._load(job_id)
                if job.get("cancellation") and not job["cancellation"].get("cleanup_confirmed"):
                    # A probe started before cancel must not publish a terminal
                    # outcome or free ownership after cancellation wins the guard.
                    return self.get_result(job_id)
                if "verify_checkpoint" in job or job.get("status") not in {"pending", "running", "recovering"}:
                    terminal = True
                else:
                    if job.get("ownership") and not job["ownership"].get("cleanup_confirmed"):
                        job["ownership"]["error"] = message
                    else:
                        job["status"] = "failed"
                    job["reaped"] = True
                    job["completed_at"] = self._now()
                    job["error"] = message
                    job.pop("recovery_in_progress", None)
                    try:
                        self._save(job)
                    except Exception as exc:
                        # Persistence failure cannot make termination optional.
                        save_error = f"{type(exc).__name__}: {exc}"
                    terminal = False
        except Exception as exc:  # noqa: BLE001 — storage failure, reported below
            return self._reap_without_record(
                job_id, error_type, message, next_action, probe, observed,
                f"{type(exc).__name__}: {exc}",
            )

        if terminal:
            result = self.get_result(job_id)
            if result.get("status") == "completed":
                return {
                    "ok": True,
                    "job_id": job_id,
                    "status": "completed",
                    "output": result.get("output"),
                }
            return result

        kill = self._kill_worker(job)
        meta = {
            "worker_pid": job.get("worker_pid"),
            "kill": kill,
            "idle_seconds": self._idle_seconds(job),
            "stall_threshold_seconds": self.stall_threshold_seconds,
            "idle_stall_seconds": self.idle_stall_seconds,
        }
        if probe is not None:
            meta["probe"] = probe
        if save_error:
            meta["job_record_error"] = save_error
        output = make_error(error_type, message, next_action=next_action, meta=meta)

        try:
            failed = self.fail_job(job_id, message, output=output, reaped=True)
        except Exception as exc:
            output["meta"]["job_record_error"] = f"{type(exc).__name__}: {exc}"
            failed = {"status": "failed"}
        return {**output, "job_id": job_id, "status": failed.get("status", "failed")}

    def _reap_without_record(
        self,
        job_id: str,
        error_type: str,
        message: str,
        next_action: str,
        probe: dict | None,
        observed: dict | None,
        storage_error: str,
    ) -> dict:
        """reap_stalled when the job record cannot be locked or loaded.

        Only a snapshot of this same job, still active when it was read, licenses a kill,
        and the kill is `_kill_worker`'s (generation-checked, never this process). The
        record is not written and the session lock is not touched: the storage that failed
        is the one both live in. The next poll retries the reap against real state.
        """
        from exoma.core.evidence.contract import make_error

        usable = (
            isinstance(observed, dict)
            and observed.get("job_id") == job_id
            and observed.get("status") in {"pending", "running", "recovering"}
        )
        if usable:
            kill = self._kill_worker(observed)
        else:
            kill = {"method": "skipped", "ok": False, "reason": "no_trusted_worker_record"}
        meta = {
            "worker_pid": observed.get("worker_pid") if usable else None,
            "kill": kill,
            "job_record_error": storage_error,
            "job_record_written": False,
        }
        if probe is not None:
            meta["probe"] = probe
        output = make_error(error_type, message, next_action=next_action, meta=meta)
        return {**output, "job_id": job_id, "status": "failed"}

    def active_worker_count(self) -> int:
        """Workers in flight across ALL sessions (global concurrency).

        Counts live startup reservations and live workers. A pending/running record whose
        recorded process generation is gone does not consume capacity, so it can recover
        without deadlocking on its own stale slot.
        """
        n = 0
        for path in terminal_index.unsettled_paths(self.job_dir):
            try:
                with osutil.open_snapshot(path) as file:
                    rec = json.load(file)
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or rec.get("reaped"):
                continue
            status = rec.get("status")
            if status in {"pending", "recovering"}:
                worker_pid = rec.get("worker_pid")
                if worker_pid:
                    generation = osutil.process_generation(
                        worker_pid,
                        rec.get("worker_create_time"),
                        rec.get("worker_identity"),
                    )
                    if generation == osutil.PROCESS_MATCHED:
                        n += 1
                    elif generation == osutil.PROCESS_UNVERIFIABLE:
                        age = self._age_seconds(
                            rec.get("recovery_started_at") or rec.get("created_at")
                        )
                        if age is None or age <= _CLAIM_STALE_SECONDS:
                            n += 1
                    continue

                owner_pid = rec.get("reservation_owner_pid")
                owner_generation = osutil.process_generation(
                    owner_pid,
                    rec.get("reservation_owner_create_time"),
                    rec.get("reservation_owner_identity"),
                )
                if owner_generation == osutil.PROCESS_MATCHED:
                    n += 1
                elif owner_generation == osutil.PROCESS_UNVERIFIABLE and owner_pid:
                    age = self._age_seconds(
                        rec.get("recovery_started_at") or rec.get("created_at")
                    )
                    if age is None or age <= _CLAIM_STALE_SECONDS:
                        n += 1
            elif status == "running":
                generation = osutil.process_generation(
                    rec.get("worker_pid"),
                    rec.get("worker_create_time"),
                    rec.get("worker_identity"),
                )
                if generation not in _GONE:
                    n += 1
        return n

    def active_job_for_session(self, session_id: str) -> dict | None:
        lock_path = self._lock_path(session_id)
        if not lock_path.exists():
            return None
        data = self._read_lock(lock_path)
        if not data:
            return None
        job = self.get_job(data.get("job_id", ""))
        if job and job.get("status") in {"pending", "running", "recovering"}:
            return job
        return None

    def _path(self, job_id: str) -> Path:
        return self.job_dir / f"{self._safe(job_id)}.json"

    def _beat_path(self, job_id: str) -> Path:
        return self.beat_dir / f"{self._safe(job_id)}.beat.json"

    def _probe_path(self, job_id: str) -> Path:
        return self.beat_dir / f"{self._safe(job_id)}.probe.json"

    def _mutation_path(self, job_id: str) -> Path:
        return self.mutation_dir / f"{self._safe(job_id)}.claim"

    def log_path(self, job_id: str) -> Path:
        return self.log_dir / f"{self._safe(job_id)}.log"

    @contextmanager
    def _exclusive_file_guard(self, path: Path, timeout: float = 30.0, error=TimeoutError):
        """Cross-process advisory lock backed by a persistent one-byte file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = osutil.open_lock_file(path)
        deadline = time.monotonic() + timeout
        locked = False
        try:
            while not locked:
                try:
                    osutil.lock_file(handle)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise error(f"timed out waiting for guard {path}")
                    time.sleep(0.01)
            yield
        finally:
            if locked:
                osutil.unlock_file(handle)
            handle.close()

    @contextmanager
    def capacity_guard(self):
        """Serialize worker admission and workspace upgrades across processes.

        Call `refresh_terminal_index` first: scans under this guard then open only records
        that can still matter, and other sessions do not wait on finished history.
        """
        with self._exclusive_file_guard(self.job_dir / ".capacity.guard",
                                        timeout=self.capacity_wait_seconds,
                                        error=CapacityGuardTimeout):
            yield

    def refresh_terminal_index(self) -> None:
        terminal_index.refresh(self.job_dir)

    def assert_update_admission(self):
        path = self.job_dir / ".update-reservation.json"
        if path.exists():
            with osutil.open_snapshot(path) as file:
                claim = json.load(file)
            if not isinstance(claim, dict) or not claim.get("token") or os.environ.get("WORKFLOW_UPDATE_OWNER") != claim["token"]:
                raise ValueError("package update owns admission; inspect its operation before submitting jobs")

    def retained_cleanup_claims(self, workspace=None):
        """Shared mutation admission: lock proof survives missing job records."""
        target = Path(workspace).resolve() if workspace is not None else None
        def relevant(work_dir):
            if target is None or not isinstance(work_dir, str) or not work_dir:
                return True  # Unknown scope must not become permission to mutate.
            try:
                if not Path(work_dir).is_absolute():
                    return True  # Stored relative paths belong to an earlier caller's cwd.
                root = Path(work_dir).resolve()
                return root == target or root.is_relative_to(target) or target.is_relative_to(root)
            except (OSError, ValueError):
                return True
        def read(path):
            try:
                with osutil.open_snapshot(path) as file:
                    value = json.load(file)
            except FileNotFoundError:
                return None  # A concurrent confirmed completion can remove its record.
            except (OSError, ValueError) as exc:
                raise ValueError(f"cannot establish cleanup admission from {path}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"unreadable cleanup admission record: {path}")
            return value
        retained = {}
        for path in self.lock_dir.glob("*.lock"):
            claim = read(path)
            if claim and claim.get("cleanup_required") and relevant(claim.get("work_dir")):
                key = claim.get("job_id") or path.name
                retained[key] = {"job_id": key, "command": "cleanup_pending", "work_dir": claim.get("work_dir")}
        for path in terminal_index.unsettled_paths(self.job_dir):
            job = read(path)
            if job and _cleanup_unconfirmed(job) and relevant(job.get("work_dir")):
                retained[job.get("job_id") or path.stem] = job
        return list(retained.values())

    def assert_cleanup_admission(self, workspace=None):
        retained = self.retained_cleanup_claims(workspace)
        if retained:
            raise ValueError("unconfirmed Exoma cleanup owns admission: " +
                             ", ".join(str(row["job_id"]) for row in retained[:3]))

    def admission_records(self, *, skip_settled=False):
        """Read each record independently so one unreadable claim has its own finding.

        `skip_settled` leaves out finished history that cannot block admission. Repair and
        reporting need every record and keep the default.
        """
        # Claims first: consumers can join each job to its owner without buffering
        # the task text and output of every historical job in the store.
        for directory, pattern in ((self.lock_dir, "*.lock"), (self.job_dir, "job_*.json")):
            try:
                if skip_settled and directory == self.job_dir:
                    paths = terminal_index.unsettled_paths(directory)
                else:
                    paths = sorted(p for p in directory.iterdir() if p.match(pattern))
            except FileNotFoundError:
                continue
            except OSError as exc:
                yield directory, None, str(exc)
                continue
            for path in paths:
                try:
                    with osutil.open_snapshot(path) as stream:
                        record = json.load(stream)
                    if not isinstance(record, dict):
                        raise ValueError("expected a JSON object")
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    yield path, None, str(exc)
                else:
                    yield path, record, None

    def update_job_blockers(self, *, after_retirement=False):
        """Global job preflight shared by package update and reboot recovery."""
        blockers = {}
        for path, record, error in self.admission_records(skip_settled=True):
            if error:
                blockers[path.name] = f"unreadable admission record: {error}"
                continue
            if path.parent == self.lock_dir:
                if record.get("cleanup_required"):
                    blockers[str(record.get("job_id") or path.name)] = "session lock retains cleanup"
                continue
            try:
                decision = self.mutation_admission(record)
            except (ValueError, TypeError) as exc:
                blockers[path.name] = str(exc)
                continue
            if decision == "block" or (after_retirement and decision == "retire_startup"):
                reason = ("verification awaiting publication" if "verify_checkpoint" in record
                          else "job is active or cleanup is unconfirmed")
                blockers.setdefault(path.stem, reason)
            elif decision == "retire_startup" or self._startup_retired(record):
                reason = self._startup_ownership_error(path, record)
                if reason:
                    blockers[path.stem] = reason
        return blockers

    def describe_update_blockers(self, blockers: dict) -> list[str]:
        """One line per blocker: what it is, where it runs, and what clears it.

        Read again rather than carried by `update_job_blockers`, whose `{id: reason}` other
        callers count. A record that vanished in between is described by its reason alone.
        """
        records: dict[str, dict] = {}
        for path, record, error in self.admission_records():
            if error:
                continue
            if path.parent == self.lock_dir:
                records.setdefault(str(record.get("job_id") or path.name), record)
            else:
                records[path.stem] = record  # the job says more than its lock
        lines = []
        for blocker, reason in blockers.items():
            job = records.get(blocker) or {}
            facts = [str(job[key]) for key in ("command", "work_dir") if job.get(key)]
            if job.get("status"):
                since = job.get("started_at") or job.get("created_at")
                facts.append(str(job["status"]) + (f" since {since}" if since else ""))
            lines.append(f"{blocker}: {', '.join([*facts, str(reason)])}; {self._blocker_advice(job)}")
        return lines

    def _blocker_advice(self, job: dict) -> str:
        states = {
            self.admission_process_state(job, prefix)
            for prefix in ("worker", "launcher") if job.get(prefix + "_pid") is not None
        }
        if (not states and job.get("status") == "pending" and not job.get("worker_registered")
                and not job.get("cancellation") and not _cleanup_unconfirmed(job)
                and job.get("reservation_owner_pid") is not None):
            # Submitted, worker not registered yet: only the submitting process is known.
            owner = self.admission_process_state(job, "reservation_owner")
            age = self._startup_age(job)
            if owner == "gone" and age is not None and age < _CLAIM_STALE_SECONDS:
                return f"its submitter is gone; try again in {_CLAIM_STALE_SECONDS:.0f} seconds"
            states = {owner}
        if job.get("status") in {"pending", "running", "recovering"}:
            if "alive" in states:
                return "wait for it to finish"
            if "unknown" in states:
                return "wait for it to finish; if it already has, inspect it with `exoma jobs clean-stale --dry-run`"
        if "verify_checkpoint" in job:
            return "collect its verification result"
        return "inspect it with `exoma jobs clean-stale --dry-run`"

    @staticmethod
    def _startup_retired(job):
        return (isinstance(job, dict) and job.get("status") == "failed"
                and job.get("error") == terminal_index.STARTUP_RETIRED_ERROR)

    def _startup_ownership_error(self, path, job):
        if (job.get("job_id") != path.stem or not isinstance(job.get("session_id"), str)
                or not job["session_id"] or not isinstance(job.get("lock_token"), str) or not job["lock_token"]):
            return "cannot establish orphan reservation ownership"
        claim = self._read_lock(self._lock_path(job["session_id"]))
        if claim and claim.get("job_id") == path.stem and claim.get("token") != job["lock_token"]:
            return "startup reservation ownership token differs"
        return None

    @staticmethod
    def admission_process_state(job, prefix):
        """Classify a recorded generation without folding an OS error into death."""
        pid = job.get(prefix + "_pid")
        max_pid = 0xffffffff if osutil.IS_WINDOWS else 0x7fffffff
        if type(pid) is not int or not 0 < pid <= max_pid:
            return "unknown"
        try:
            state = osutil.process_state(pid)
        except (OSError, ValueError, OverflowError):
            return "unknown"
        if state == "dead":
            return "gone"
        if state != "alive":
            return "unknown"
        identity = job.get(prefix + "_identity")
        if identity is not None:
            recorded = _start_identity(identity)
            if recorded is None:
                return "unknown"
            observed = _start_identity(osutil.process_identity(pid))
            if observed is None or observed[0] != recorded[0]:
                return "unknown"
            birth = job.get(prefix + "_create_time")
            if birth is not None and (type(birth) is not int or recorded != ("native", birth)):
                return "unknown"
            if recorded == observed:
                return "alive"
            # ps renders local wall time. A timezone change can alter lstart
            # for a process that is still alive.
            if recorded[0] == "ps" or (recorded[0] == "proc" and "unknown-boot" in
                    (recorded[1], observed[1]) and recorded[2] == observed[2]):
                return "unknown"
            return "gone"
        birth = job.get(prefix + "_create_time")
        if type(birth) is not int or not _FILETIME_UNIX_EPOCH < birth < 2**64:
            return "unknown"
        current = osutil.pid_create_time(pid)
        if type(current) is not int or not _FILETIME_UNIX_EPOCH < current < 2**64:
            return "unknown"
        return "alive" if current == birth else "gone"

    def _admission_process_gone(self, job, prefix):
        return self.admission_process_state(job, prefix) == "gone"

    def _startup_age(self, job):
        return self._age_seconds(job.get("recovery_started_at") if job.get("recovery_in_progress")
                                 else job.get("created_at"))

    def mutation_admission(self, job):
        """Read-only classification; an orphan is eligible, never permission by itself.

        Package/workspace mutation must retire eligible startup records under the
        capacity and job guards before relying on this advisory decision.
        """
        if not isinstance(job, dict):
            raise ValueError("unreadable job admission record")
        for field in ("cancellation", "ownership"):
            if job.get(field) is not None and not isinstance(job[field], dict):
                raise ValueError("unreadable cleanup admission metadata")
        if _cleanup_unconfirmed(job):
            return "block"
        status = job.get("status")
        if not isinstance(status, str):
            raise ValueError("unreadable job admission status")
        if status in {"completed", "failed"}:
            return "ignore"
        if "verify_checkpoint" in job:
            return "block"
        if status not in {"pending", "running", "recovering"} or job.get("cancellation"):
            return "block"
        processes = [prefix for prefix in ("worker", "launcher") if job.get(prefix + "_pid") is not None]
        if processes:
            return "ignore" if all(self._admission_process_gone(job, prefix) for prefix in processes) else "block"
        if status != "pending" or job.get("worker_registered"):
            return "block"
        age = self._startup_age(job)
        if age is None or age < _CLAIM_STALE_SECONDS:
            return "block"
        return "retire_startup" if self._admission_process_gone(job, "reservation_owner") else "block"

    def retire_startup_reservations(self, workspace=None):
        """Caller holds capacity_guard until its mutation/reservation is complete.

        A terminal record fences a child spawned just before its parent died:
        set_worker_pid/set_launcher_pid/mark_running cannot revive that child.
        Re-read under the same job guard used by registration and recovery.
        """
        self.assert_cleanup_admission(workspace)
        target = Path(workspace).resolve() if workspace is not None else None
        for path in terminal_index.unsettled_paths(self.job_dir):
            try:
                with osutil.open_snapshot(path) as file:
                    job = json.load(file)
            except FileNotFoundError:
                continue  # `clean` prunes finished history without the capacity guard.
            retired = self._startup_retired(job)
            if self.mutation_admission(job) != "retire_startup" and not retired:
                continue
            if target is not None:
                work_dir = job.get("work_dir")
                if not isinstance(work_dir, str) or not Path(work_dir).is_absolute():
                    raise ValueError("cannot establish orphan workspace admission")
                root = Path(work_dir).resolve()
                if root != target and not root.is_relative_to(target) and not target.is_relative_to(root):
                    continue
            reason = self._startup_ownership_error(path, job)
            if reason:
                raise ValueError(reason)
            if retired:
                self._release_retired_startup_lock(job)
                continue
            job_id = job.get("job_id")
            with self._job_mutation(job_id):
                job = self._load(job_id)
                self.assert_cleanup_admission(workspace)
                if self.mutation_admission(job) != "retire_startup":
                    continue
                job.update(status="failed", reaped=True, completed_at=self._now(),
                           error=terminal_index.STARTUP_RETIRED_ERROR)
                job.pop("recovery_in_progress", None)
                self._save(job)  # Persistence must succeed BEFORE releasing ownership.
            self._release_retired_startup_lock(job)
        self.assert_cleanup_admission(workspace)

    def _release_retired_startup_lock(self, job):
        self._release_session_lock(job)
        try:
            with osutil.open_snapshot(self._lock_path(job["session_id"])) as file:
                claim = json.load(file)
        except FileNotFoundError:
            return
        if not isinstance(claim, dict) or claim.get("job_id") == job["job_id"]:
            raise ValueError("cannot release retired startup ownership; inspect its session lock")

    def reserve_update(self, operation, token):
        self.refresh_terminal_index()
        with self.capacity_guard():
            self.assert_update_admission()
            self.retire_startup_reservations()
            if self.update_job_blockers(after_retirement=True):
                raise ValueError("active Exoma jobs exist; collect pending verification results or confirm cleanup before updating")
            path = self.job_dir / ".update-reservation.json"
            atomic_write_json(path, {"token": token, "operation": str(operation), "owner_pid": os.getpid()})
            return path

    @staticmethod
    def _publish_mutation_claim(path, payload, *, reclaim):
        """Publish a complete claim without replacing a concurrent legacy writer."""
        if path.exists():
            raise FileExistsError(path)
        staged = path.with_suffix(".claim.pending")
        # Caller owns the OS guard. Discard any staging name left by its last
        # holder before writing, including a hard link to a published claim.
        staged.unlink(missing_ok=True)
        try:
            with staged.open("x", encoding="utf-8") as stream:
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name == "nt":
                os.rename(staged, path)  # Windows rename refuses an existing destination.
            else:
                try:
                    os.link(staged, path)
                except FileExistsError:
                    raise
                except OSError as exc:
                    import errno
                    if not reclaim or exc.errno not in (errno.EOPNOTSUPP, errno.EPERM, errno.ENOSYS):
                        raise
                    # Preserve ordinary POSIX job submission on volumes without
                    # links. Strict reboot recovery never uses partial publication.
                    stream = path.open("x", encoding="utf-8")
                    try:
                        with stream:
                            json.dump(payload, stream)
                            stream.flush()
                            os.fsync(stream.fileno())
                    except BaseException:
                        path.unlink(missing_ok=True)
                        raise
        finally:
            staged.unlink(missing_ok=True)

    @contextmanager
    def _job_mutation(self, job_id: str, *, reclaim=True):
        path = self._mutation_path(job_id)
        token = secrets.token_hex(16)
        deadline = time.monotonic() + _MUTATION_WAIT_SECONDS
        payload = {
            "job_id": job_id,
            "owner_pid": os.getpid(),
            "owner_create_time": osutil.pid_create_time(os.getpid()),
            "owner_identity": osutil.process_identity(os.getpid()),
            "created_at": self._now(),
            "token": token,
            "guarded_mutation": True,
        }

        # Hold the existing release guard for the entire transition. Acquiring it
        # proves a prior guarded writer has left, including after a process crash.
        # Older writers release through this guard but do not hold it while working.
        guard = path.with_suffix(".claim.guard")
        while True:
            with self._exclusive_file_guard(guard, timeout=_MUTATION_WAIT_SECONDS):
                try:
                    self._publish_mutation_claim(path, payload, reclaim=reclaim)
                except FileExistsError:
                    existing = self._read_side(path)
                    if ((existing or {}).get("guarded_mutation") is True or
                            (reclaim and self._claim_is_stale(path, _CLAIM_STALE_SECONDS, existing))):
                        path.unlink(missing_ok=True)
                        continue
                else:
                    try:
                        yield
                    finally:
                        path.unlink(missing_ok=True)
                    return
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting to update job {job_id}")
            time.sleep(0.01)

    @staticmethod
    def _claim_is_stale(
        path: Path, stale_after_seconds: float, payload: dict | None
    ) -> bool:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return False
        if age <= stale_after_seconds:
            return False
        if payload:
            pid = payload.get("owner_pid")
            generation = osutil.process_generation(
                pid,
                payload.get("owner_create_time"),
                payload.get("owner_identity"),
            )
            if generation == osutil.PROCESS_MATCHED:
                return False
        return True

    def _release_claim_path(
        self,
        path: Path,
        expected_token: str | None = None,
        force: bool = False,
    ) -> bool:
        guard_path = path.with_name(f"{path.name}.guard")
        with self._exclusive_file_guard(guard_path):
            if not force:
                current = self._read_side(path)
                if not current or current.get("token") != expected_token:
                    return False
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False

    def _write_side(self, path: Path, payload: dict) -> None:
        # The shared primitive (unique temp name, `os.replace` retried while a reader holds
        # the target on Windows). A fixed `<id>.tmp` plus a bare replace failed a real run
        # with WinError 5 whenever `check.py` or a waiting runner was reading the record.
        atomic_write_json(path, payload)

    @staticmethod
    def _read_side(path: Path) -> dict | None:
        try:
            with osutil.open_snapshot(path) as file:
                data = json.load(file)
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _lock_path(self, session_id: str) -> Path:
        return self.lock_dir / f"{self._safe(session_id)}.lock"

    def _load(self, job_id: str) -> dict:
        with osutil.open_snapshot(self._path(job_id)) as file:
            return json.load(file)

    def _save(self, job: dict, *, durable=False) -> None:
        path = self._path(job["job_id"])
        if durable:
            atomic_write_text(path, json.dumps(job, indent=2), fsync=True)
        else:
            atomic_write_json(path, job)

    def _attempt_origin(self):
        boot = osutil.windows_boot_evidence()
        if boot:
            return {"boot": boot, "attempt": secrets.token_hex(16), "at": self._now()}
        return None

    def _acquire_session_lock(self, session_id: str, job_id: str, origin=None) -> str:
        lock_path = self._lock_path(session_id)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(16)
        payload = {
            "session_id": session_id,
            "job_id": job_id,
            "attempt_origin": origin,
            "created_at": self._now(),
            "owner_pid": os.getpid(),
            "owner_create_time": osutil.pid_create_time(os.getpid()),
            "owner_identity": osutil.process_identity(os.getpid()),
            "token": token,
        }

        for _ in range(3):
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                existing = self._read_lock(lock_path)
                if not existing:
                    if not self._claim_is_stale(lock_path, _CLAIM_STALE_SECONDS, None):
                        raise ValueError(
                            f"session {session_id} lock is being initialized"
                        )
                    self._release_lock_path(lock_path, force=True)
                    continue

                existing_job = self.get_job(existing.get("job_id", ""))
                if existing_job and existing_job.get("status") in {
                    "pending",
                    "running",
                    "recovering",
                }:
                    if "verify_checkpoint" in existing_job:
                        raise ValueError(f"session {session_id} has a verification awaiting publication")
                    if self._worker_dead(existing_job):
                        self.fail_job(
                            existing_job["job_id"],
                            "worker process died before completing (reaped)",
                            reaped=True,
                        )
                    elif self._exceeded_max_runtime(existing_job):
                        self._kill_worker(existing_job)
                        self.fail_job(
                            existing_job["job_id"],
                            f"job exceeded max runtime {self.max_runtime_seconds}s (reaped)",
                            reaped=True,
                        )
                    else:
                        raise ValueError(
                            f"session {session_id} already has active job {existing_job['job_id']}"
                        )
                else:
                    if existing_job or self._claim_is_stale(
                        lock_path, _CLAIM_STALE_SECONDS, existing
                    ):
                        self._release_lock_path(
                            lock_path,
                            expected_job_id=existing.get("job_id"),
                            expected_token=existing.get("token"),
                        )
                    else:
                        raise ValueError(
                            f"session {session_id} lock has no job record yet"
                        )
        else:
            raise ValueError(f"session {session_id} lock changed during acquisition")

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(payload, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
        except Exception:
            self._release_lock_path(
                lock_path, expected_job_id=job_id, expected_token=token, force=True
            )
            raise
        return token

    def _release_session_lock(self, job: dict) -> None:
        self._release_lock_path(
            self._lock_path(job["session_id"]),
            expected_job_id=job.get("job_id"),
            expected_token=job.get("lock_token"),
        )

    def _release_lock_path(
        self,
        path: Path,
        expected_job_id: str | None = None,
        expected_token: str | None = None,
        force: bool = False,
    ) -> bool:
        guard_path = path.with_name(f"{path.name}.guard")
        with self._exclusive_file_guard(guard_path):
            current = self._read_lock(path)
            if current and current.get("cleanup_required"):
                return False
            if not force:
                if not current or current.get("job_id") != expected_job_id:
                    return False
                if expected_token and current.get("token") != expected_token:
                    return False
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False

    @staticmethod
    def _read_lock(path: Path) -> dict | None:
        try:
            with osutil.open_snapshot(path) as file:
                data = json.load(file)
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    @staticmethod
    def _failure_type(error: str | None) -> str:
        text = error or ""
        if "max runtime" in text:
            return "job_expired"
        if "reaped" in text:
            return "worker_died"
        return "unknown"

    @staticmethod
    def request_hash(
        command: str,
        task: str | None,
        session_id: str,
        work_dir: str | None,
        allow_reuse: bool = True,
        model: str | None = None,
    ) -> str:
        raw = "|".join(
            [
                (command or "").strip().lower(),
                (task or "").strip(),
                session_id,
                work_dir or "",
                "reuse" if allow_reuse else "fresh",
                model or "",
            ]
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    _request_hash = request_hash

    @staticmethod
    def _safe(value: str) -> str:
        return safe_path_component(value)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _new_job_id(self) -> str:
        return f"job_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}"
