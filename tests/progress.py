"""Progress lines for tests/run.py: what is running now, how long things took, and where
the checks' own output went.

A full run is the single `scenario` suite, about a quarter of an hour, and the runner used
to print nothing until it ended. This prints a start line per suite, one line per check the
scenario sequence dispatches, and a heartbeat that names what is still running after a
stretch of silence.

Many checks drive error paths on purpose, and the code under test reports them: `FAIL`
rows, `PROBLEM` lines, refusals, stale-workspace warnings. Printed between progress lines
they read as failures of a run that passed. So each check's stdout and stderr are captured
and appended to one log file for the run; a check that fails has its output replayed on
the terminal, right before the runner's FAIL block.

Plumbing, not a check: `tests/checks/runner_output.py` lists this file in `_PLUMBING`, so
a wrapper frame never shows up in a failure's check chain.

Three things the checks do shape how this writes:
- Some swap `sys.stdout` for a buffer and parse it. Progress lines go to the stream saved
  when the Progress was made, never to whatever `sys.stdout` is at that moment, and the
  capture wraps only the check call, so a check's own redirect still receives its text.
- Some patch `time.monotonic` and `time.sleep` on the shared `time` module. The clock is
  taken once at import, and the heartbeat waits on an Event, not on `time.sleep`.
- `tests/run.py` runs its own `main()` again from inside the suite. Wrapping is marked, so
  a second Progress leaves an already wrapped check alone and restores only its own.

Two kinds of output escape the capture, which follows `sys.stdout`/`sys.stderr` only for
the length of one check call:
- a child process that writes straight to the inherited fd 1/2 reaches the terminal;
- a thread the check started that writes after the call returned reaches the restored
  streams (the terminal), and text it writes into the capture buffer after the call
  returned is not filed. Checks join their threads before returning when that matters.
Capturing at the fd level would cover the first, at the cost of the progress stream and
nested runs sharing those fds; it is not done.
"""

import functools
import io
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

_now = time.monotonic
HEARTBEAT_SECONDS = 30.0
_ORIGINAL = "_progress_original"


class Progress:
    def __init__(
        self,
        stream=None,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        *,
        quiet: bool = False,
        log_path: Path | None = None,
    ) -> None:
        """`quiet` drops the `..` lines and the heartbeat; `log_path` None leaves output live."""
        self._stream = stream if stream is not None else sys.stdout
        self._heartbeat = 0 if quiet else heartbeat_seconds
        self._quiet = quiet
        self._log_path = Path(log_path) if log_path is not None else None
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._wrapped: list[tuple[object, str, object]] = []
        self._suite = ""
        self._label = ""
        self._label_since = _now()
        self._last_output = _now()

    def _write(self, text: str) -> None:
        with self._lock:
            try:
                self._stream.write(text)
                self._stream.flush()
            except (OSError, ValueError):  # a closed or broken stream must not fail the run
                pass
            self._last_output = _now()

    def line(self, text: str) -> None:
        if not self._quiet:
            self._write(f"  ..  {text}\n")

    def _set_label(self, label: str) -> None:
        with self._lock:
            self._label = label
            self._label_since = _now()

    def start(self, suite: str, description: str) -> None:
        """Announce a suite and start the heartbeat."""
        self._suite = suite
        self._set_label(suite)
        self.line(f"start  {suite}: {description}")
        if self._heartbeat > 0:
            self._thread = threading.Thread(target=self._beat, name="test-progress-heartbeat", daemon=True)
            self._thread.start()

    def _beat(self) -> None:
        poll = max(0.01, self._heartbeat / 5)
        while not self._stopped.wait(poll):
            with self._lock:
                silent = _now() - self._last_output
                label, running = self._label, _now() - self._label_since
            if silent >= self._heartbeat:
                self.line(f"still running: {label}  ({running:.0f}s)")

    def _log(self, name: str, status: str, seconds: float, text: str) -> None:
        if self._log_path is None or not (text or status != "ok"):
            return
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8", errors="replace") as log:
                log.write(f"=== {name} ({status}, {seconds:.1f}s)\n{text}")
                if text and not text.endswith("\n"):
                    log.write("\n")
        except OSError:  # the log is a convenience; losing it must not fail the run
            pass

    def _captured(self, name: str, function, args: tuple, kwargs: dict):
        """Run `function` with its output captured; return (result, whether it wrote)."""
        if self._log_path is None:
            return function(*args, **kwargs), False
        buffer = io.StringIO()
        started = _now()
        try:
            with redirect_stdout(buffer), redirect_stderr(buffer):
                result = function(*args, **kwargs)
        except BaseException:
            text = buffer.getvalue()
            self._log(name, "failed", _now() - started, text)
            if text.strip():
                indented = "".join(f"        {line}\n" for line in text.rstrip("\n").splitlines())
                self._write(f"  ..  output of {name}:\n{indented}")
            raise
        text = buffer.getvalue()
        self._log(name, "ok", _now() - started, text)
        return result, bool(text.strip())

    def call(self, name: str, function, *args, **kwargs):
        """Run a whole suite with its output captured like a single check's."""
        return self._captured(name, function, args, kwargs)[0]

    def wrap(self, module) -> None:
        """Replace each `_test_*` global of `module` with a wrapper that reports its time.

        The sequence looks its checks up by name when it calls them, so this reaches every
        dispatched check without changing the sequence itself.
        """
        for name, check in list(vars(module).items()):
            if name.startswith("_test_") and callable(check) and not hasattr(check, _ORIGINAL):
                setattr(module, name, self._wrapper(name, check))
                self._wrapped.append((module, name, check))

    def _wrapper(self, name: str, check):
        @functools.wraps(check)
        def wrapper(*args, **kwargs):
            self._set_label(name)
            started = _now()
            result, wrote = self._captured(name, check, args, kwargs)
            note = ", output in log" if wrote else ""
            self.line(f"{name}  ({_now() - started:.1f}s{note})")
            self._set_label(f"{self._suite} steps after {name}")
            return result

        setattr(wrapper, _ORIGINAL, check)
        return wrapper

    def stop(self) -> None:
        """Stop the heartbeat and put back every check this Progress wrapped."""
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        for module, name, check in reversed(self._wrapped):
            setattr(module, name, check)
        self._wrapped.clear()
