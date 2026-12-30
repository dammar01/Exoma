"""Cross-OS primitives. All platform-specific branches live here — nowhere else.

Windows + macOS + Linux. Stdlib only (no psutil).
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"


def _smbios_system_uuid():
    """Read the UUID in the SMBIOS Type 1 (System Information) record."""
    import ctypes

    query = ctypes.WinDLL("kernel32").GetSystemFirmwareTable
    provider = int.from_bytes(b"RSMB", "big")
    size = query(provider, 0, None, 0)
    if not 8 < size <= 16 * 1024 * 1024:
        return None
    buffer = ctypes.create_string_buffer(size)
    if query(provider, 0, buffer, size) != size:
        return None
    data = buffer.raw
    if int.from_bytes(data[4:8], "little") != size - 8:
        return None
    pos = 8
    while pos + 4 <= size:
        kind, length = data[pos:pos + 2]
        if length < 4 or pos + length > size:
            return None
        if kind == 1 and length >= 24:
            value = data[pos + 8:pos + 24]
            return value if value not in (bytes(16), b"\xff" * 16) else None
        end = data.find(b"\0\0", pos + length)
        if end < 0 or kind == 127:
            break
        pos = end + 2
    return None


def windows_boot_evidence() -> dict | None:
    """Identify this Windows installation, boot generation and UTC boot time.

    A boot GUID makes a wall-clock adjustment insufficient to prove a reboot.
    An unavailable firmware or kernel interface leaves the job usable without
    automatic reboot recovery. No raw hardware identifiers enter the store.
    """
    if not IS_WINDOWS:
        return None
    import ctypes
    import hashlib
    import uuid

    try:
        import winreg
        hardware = _smbios_system_uuid()
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            install = uuid.UUID(winreg.QueryValueEx(key, "MachineGuid")[0])
        if hardware is None or install.int in (0, (1 << 128) - 1):
            return None
        query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        environment = ctypes.create_string_buffer(32)  # SYSTEM_BOOT_ENVIRONMENT_INFORMATION
        times = ctypes.create_string_buffer(48)  # SYSTEM_TIMEOFDAY_INFORMATION
        returned = ctypes.c_ulong()
        if query(90, environment, len(environment), ctypes.byref(returned)) or returned.value < 16:
            return None
        if query(3, times, len(times), ctypes.byref(returned)) or returned.value < 16:
            return None
        boot_id = uuid.UUID(bytes_le=environment.raw[:16])
        boot, current = (int.from_bytes(times.raw[i:i + 8], "little") for i in (0, 8))
        epoch = 116444736000000000  # FILETIME ticks from 1601 to 1970
        if not epoch < boot <= current or not boot_id.int:
            return None
        return {"machine": hashlib.sha256(hardware + install.bytes).hexdigest(),
                "boot_id": boot_id.hex, "boot_us": (boot - epoch) // 10}
    except (AttributeError, ImportError, OSError, ValueError, TypeError):
        return None

# The oldest Python the code runs on: 3.11, for stdlib `tomllib` (the installer parses
# Codex's config.toml before it writes it). pyproject's requires-python says the same.
# main.py, install.py and check.py repeat it inline in their version guard, because a guard
# that imported this module would fail on the very interpreter it is meant to name, and the
# hook launchers repeat it in their PATH probe; tests/checks/os_resolvers.py keeps the
# copies equal.
MIN_PYTHON = (3, 11)

# PATH names tried for an interpreter, in order. `python3` first: on Linux and macOS it is
# often the only one; `python` is the usual Windows name; `py -3` is the Windows launcher.
_PYTHON_CANDIDATES: tuple[tuple[str, ...], ...] = (("python3",), ("python",), ("py", "-3"))
_VERSION_PROBE = "import sys; print('%d.%d' % sys.version_info[:2])"


# Where install.py records the interpreter it ran under (the one it installed the
# requirements into), so the hook launchers and the generated .workflow scripts run the
# same Python instead of each picking its own from PATH (DEC-068).
PINNED_PYTHON_FILE = "python.path"


def agent_home() -> Path:
    """The home the agent files live under: AGENT_HOME when set, else the user's home.

    One answer for the installer that writes ~/.claude and the runtime that reads back
    what it wrote — an install into AGENT_HOME pinned its interpreter there, and a lookup
    in the real home would embed the user's own pin instead (CASE-029).
    """
    override = os.environ.get("AGENT_HOME")
    return Path(override).expanduser() if override else Path.home()


def pinned_python_path(home: Path | None = None) -> Path:
    """~/.claude/hooks/python.path, beside the launchers that read it."""
    return Path(home or agent_home()) / ".claude" / "hooks" / PINNED_PYTHON_FILE


def pinned_python(home: Path | None = None) -> str | None:
    """The interpreter install.py pinned, while that file still exists; else None."""
    try:
        value = pinned_python_path(home).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if value and os.path.isfile(value) else None


def python_exe() -> str:
    """Resolve the python interpreter for generated scripts: the pinned one, else this one."""
    return pinned_python() or sys.executable or ("python" if IS_WINDOWS else "python3")


def _probe_python(argv: list[str]) -> tuple[int, int] | None:
    """The version an interpreter reports by RUNNING, or None. A name on PATH proves
    nothing: Windows ships `python3`/`python` aliases under WindowsApps that open the
    Store instead of running, and an old python3 can shadow a newer python."""
    try:
        # 5 s each, three candidates: a hung interpreter still leaves the caller inside the
        # shortest hook timeout (10 s) for the first two.
        done = subprocess.run(
            [*argv, "-c", _VERSION_PROBE], capture_output=True, text=True, timeout=5,
            **hidden_run_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        major, minor = done.stdout.strip().split(".")
        return int(major), int(minor)
    except ValueError:
        return None


def find_python(min_version: tuple[int, int] = MIN_PYTHON) -> list[str] | None:
    """argv of the first interpreter on PATH that runs and is at least `min_version`, or
    None. Tried as `python3`, `python`, `py -3`, each by running it."""
    for candidate in _PYTHON_CANDIDATES:
        exe = shutil.which(candidate[0])
        if not exe:
            continue
        argv = [exe, *candidate[1:]]
        version = _probe_python(argv)
        if version is not None and version >= min_version:
            return argv
    return None


def find_bash() -> str | None:
    """The bash that runs the hook and runner scripts, or None.

    POSIX: `bash` on PATH. Windows: Git Bash, found next to `git` — PATH there can also
    resolve `bash` to WSL's System32\\bash.exe or a WindowsApps alias, and neither runs
    these scripts against Windows paths. git.exe lives in `<Git>\\cmd`, or in
    `<Git>\\mingw64\\bin` when PATH comes from Git Bash itself, so the parents are walked.
    """
    if not IS_WINDOWS:
        return shutil.which("bash")
    git = shutil.which("git")
    if not git:
        return None
    for root in Path(git).parents:
        for candidate in (root / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"):
            if candidate.is_file():
                return str(candidate)
    return None


def _path_segments(path: str | Path | None) -> tuple[str, ...]:
    cleaned = str(path or "").strip().strip('"').replace("\\", "/").strip("/")
    return tuple(part.lower() for part in cleaned.split("/") if part)


def is_windowsapps_path(path: str | Path | None) -> bool:
    """True when `path` points to or inside a Windows Store `WindowsApps` directory."""
    return "windowsapps" in _path_segments(path)


def codex_pwsh_status(env_path: str | None = None) -> dict:
    """Inspect whether `pwsh` on Windows resolves to a Microsoft Store WindowsApps alias.

    Codex's Windows sandbox token can fail with `CreateProcessAsUserW failed: 5` when
    spawning Store `pwsh.exe`. Filtering `WindowsApps` entries out of the child PATH lets
    Codex fall back to a standalone `pwsh` or classic `powershell.exe` when one is present.
    """
    if not IS_WINDOWS:
        return {"affected": False, "pwsh": None, "fallback": None, "filtered_path": None}
    raw_path = os.environ.get("PATH", "") if env_path is None else env_path
    pwsh = shutil.which("pwsh", path=raw_path)
    if not pwsh or not is_windowsapps_path(pwsh):
        return {"affected": False, "pwsh": pwsh, "fallback": None, "filtered_path": None}
    kept = [
        entry
        for entry in raw_path.split(os.pathsep)
        if entry and not is_windowsapps_path(entry)
    ]
    filtered_path = os.pathsep.join(kept)
    fallback = (
        (shutil.which("pwsh", path=filtered_path) or shutil.which("powershell", path=filtered_path))
        if filtered_path
        else None
    )
    return {
        "affected": True,
        "pwsh": pwsh,
        "fallback": fallback,
        "filtered_path": filtered_path if fallback else None,
    }


def user_cache_dir() -> Path | None:
    """The per-user cache root: %LOCALAPPDATA% (else %APPDATA%) on Windows,
    $XDG_CACHE_HOME (else ~/.cache) elsewhere. None when Windows names neither."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return Path(base) if base else None
    xdg = os.environ.get("XDG_CACHE_HOME")
    return Path(xdg) if xdg else Path.home() / ".cache"


def has_display() -> bool:
    """Whether a headed window has a screen to open on. Only Linux can lack one in the
    normal case (CI, a container, SSH without X11 or Wayland); Windows and macOS always
    have a session."""
    if not sys.platform.startswith("linux"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def split_command(command: str) -> list[str]:
    """Tokens of a command line by this OS's rules: POSIX quoting elsewhere; on Windows
    backslashes are kept (non-POSIX shlex), so a path like C:\\x\\y.exe survives. Raises
    ValueError on unbalanced quotes, as shlex does."""
    import shlex

    return shlex.split(command, posix=not IS_WINDOWS)


def user_env_location(home: Path) -> tuple[str, str]:
    """Where a persistent per-user environment variable is written: ("registry",
    "HKCU\\Environment") on Windows, ("profile", <~/.zshrc or ~/.bashrc>) elsewhere."""
    if IS_WINDOWS:
        return "registry", r"HKCU\Environment"
    shell = os.environ.get("SHELL", "")
    return "profile", str(home / (".zshrc" if shell.endswith("zsh") else ".bashrc"))


def set_registry_user_env(name: str, value: str) -> str | None:
    """Write a user environment variable to HKCU\\Environment and broadcast the change.
    Windows only. Returns None, or why the broadcast was skipped (the value is written
    either way; without the broadcast it is live only after the next logon)."""
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    try:
        import ctypes

        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
    except Exception as exc:  # pragma: no cover - cosmetic refresh only
        return str(exc)
    return None


def _which_exe(name: str) -> str | None:
    if not IS_WINDOWS or os.path.splitext(name)[1]:
        return shutil.which(name)
    # OMP needs a native executable for its multiline contract, unlike npm providers.
    if os.path.basename(name).lower() == "omp":
        return shutil.which(f"{name}.exe") or shutil.which(name)
    return shutil.which(f"{name}.cmd") or shutil.which(name)


def resolve_exe(name: str) -> str:
    """Resolve an executable, honoring the provider's Windows shim policy."""
    return _which_exe(name) or name


def provider_callable(command_name: str) -> tuple[bool, str]:
    """Is a provider CLI on PATH? Returns (ok, resolved path or reason).

    Presence check ONLY — never invoked. `<cli> --help` can resolve to a native .exe shim
    that false-negatives ("not compatible with this Windows version") while the `.cmd` the
    workflow actually spawns works fine.

    Lives here, not in a provider's install module. The check is `shutil.which` and nothing
    else — there is nothing opencode-shaped about it — but importing it from
    `adapters.install.opencode_install` meant core/ reached into one provider's module to test
    every provider's binary.
    """
    resolved = _which_exe(command_name)
    if IS_WINDOWS and resolved and Path(resolved).name.lower() in ("omp.cmd", "omp.bat"):
        return False, "OMP requires native omp.exe, not a command shim"
    if resolved:
        return True, resolved
    return False, f"{command_name} not found in PATH"


def make_executable(path: Path) -> None:
    """chmod +x on POSIX; no-op on Windows."""
    if IS_WINDOWS:
        return
    try:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | 0o111)
    except OSError:
        pass


def detached_popen_kwargs() -> dict:
    """Kwargs to spawn a fully detached background worker, per OS.

    Windows: a new process group with its own hidden console, NOT `DETACHED_PROCESS`.
    Windows ignores `CREATE_NO_WINDOW` when `DETACHED_PROCESS` is set, so the worker used to
    run with no console at all — and a console program it started without flags of its own
    allocated a fresh, visible one. A venv's `python.exe` is such a program: a launcher that
    starts the base interpreter, so every worker spawned through a venv flashed a terminal
    window. A hidden console is inherited by the whole tree, and the worker still shares
    nothing with the caller's console.
    """
    if IS_WINDOWS:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
        return {
            "startupinfo": startupinfo,
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        }
    # POSIX: new session detaches from the controlling terminal/parent group.
    return {"start_new_session": True}


def hidden_run_kwargs(*, inherit_console: bool = False) -> dict:
    """Kwargs to run a foreground subprocess without flashing a console (Windows).

    On Windows the child is also placed in its own process group so the whole tree
    can be terminated later — `opencode` is a `.cmd` shim that spawns node, and
    killing only the shim leaves the node process orphaned (RAM leak per timeout).
    `inherit_console=True` shares an existing parent console; a caller without a
    console still hides the child. The default remains hidden execution everywhere.
    """
    if IS_WINDOWS:
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        if inherit_console:
            import ctypes

            if ctypes.windll.kernel32.GetConsoleCP():
                flags &= ~subprocess.CREATE_NO_WINDOW
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        return {
            "startupinfo": startupinfo,
            "creationflags": flags,
        }
    # POSIX: own process group so killpg reaches grandchildren too.
    return {"start_new_session": True}


def _windows_process_rows() -> list[dict]:
    """List processes through Toolhelp, which does not need CIM or taskkill access."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if not handle or handle == ctypes.c_void_p(-1).value:
        return []
    rows = []
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(ProcessEntry)
        if kernel32.Process32FirstW(handle, ctypes.byref(entry)):
            while True:
                rows.append({"ProcessId": entry.th32ProcessID,
                             "ParentProcessId": entry.th32ParentProcessID,
                             "Name": entry.szExeFile})
                if not kernel32.Process32NextW(handle, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(handle)
    return rows


def process_tree(pid: int | None) -> list[dict]:
    """Descendants of `pid` as [{'pid': int, 'name': str}].

    Windows: Toolhelp snapshot, minus any edge whose child was created before its parent
    (a stale parent PID that a reused PID now holds). POSIX: `ps`. Returns [] when the platform tool is missing
    or errors — callers treat an empty list as "unknown", never as "no children". Windows
    termination also uses this snapshot to reach descendants when taskkill is denied.
    """
    if not pid or pid <= 0:
        return []
    try:
        if IS_WINDOWS:
            rows = _windows_process_rows()
            children: dict[int, list[int]] = {}
            names: dict[int, str] = {}
            for row in rows:
                child = int(row.get("ProcessId") or 0)
                parent = int(row.get("ParentProcessId") or 0)
                if not child:
                    continue
                names[child] = str(row.get("Name") or "")
                children.setdefault(parent, []).append(child)
        else:
            out = subprocess.run(
                ["ps", "-eo", "pid=,ppid=,comm="],
                capture_output=True,
                text=True,
                timeout=20,
            ).stdout
            children = {}
            names = {}
            for line in (out or "").splitlines():
                parts = line.split(None, 2)
                if len(parts) < 2:
                    continue
                child, parent = int(parts[0]), int(parts[1])
                names[child] = parts[2] if len(parts) > 2 else ""
                children.setdefault(parent, []).append(child)
    except Exception:
        return []

    # Windows keeps a process's parent PID after the parent exits, and a later process can
    # be handed that PID: the orphan then looks like the newcomer's child. A real child is
    # never created before its parent, so an edge whose child is older is dropped. An edge
    # whose times cannot both be read is kept; the kill path treats an unidentifiable
    # descendant as unconfirmed and never kills it. POSIX re-parents orphans, so only
    # Windows needs this.
    created: dict[int, int | None] = {}

    def _created(node: int) -> int | None:
        if node not in created:
            created[node] = pid_create_time(node)
        return created[node]

    found: list[dict] = []
    stack = [pid]
    seen = {pid}
    while stack:
        node = stack.pop()
        for child in children.get(node, []):
            if child in seen:
                continue
            if IS_WINDOWS:
                child_created, node_created = _created(child), _created(node)
                if child_created is not None and node_created is not None and child_created < node_created:
                    continue
            seen.add(child)
            found.append({"pid": child, "name": names.get(child, "")})
            stack.append(child)
    return found


_WIN_KERNEL32 = None


def _windows_kernel32():
    """A private kernel32 with declared signatures and its own last-error slot, so the
    declarations do not leak into other callers of `ctypes.windll.kernel32`."""
    global _WIN_KERNEL32
    if _WIN_KERNEL32 is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        filetime = ctypes.POINTER(wintypes.FILETIME)
        kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, filetime, filetime, filetime, filetime)
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CreateFileW.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        _WIN_KERNEL32 = kernel32
    return _WIN_KERNEL32


def _windows_open(pid: int) -> tuple[int | None, bool]:
    """(handle, gone) for `pid` with terminate and query access.

    An open handle pins the PID: Windows does not reuse it until the handle is closed.
    `gone` is True only when Windows reports no such process (ERROR_INVALID_PARAMETER);
    any other failure, such as access denied, leaves the process's state unknown.
    """
    import ctypes

    # PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = _windows_kernel32().OpenProcess(0x0001 | 0x1000 | 0x00100000, False, pid)
    if handle:
        return handle, False
    return None, ctypes.get_last_error() == 87


def _windows_kill_handle(handle: int) -> bool:
    """Terminate the process behind `handle`; one that already exited counts as killed
    (TerminateProcess refuses an exited process)."""
    kernel32 = _windows_kernel32()
    if kernel32.TerminateProcess(handle, 1):
        return True
    return kernel32.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0: it has exited


def _windows_handle_create_time(handle: int) -> int | None:
    """The creation FILETIME of the process behind `handle`, as `pid_create_time` returns it."""
    import ctypes
    from ctypes import wintypes

    times = [wintypes.FILETIME() for _ in range(4)]
    if not _windows_kernel32().GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
        return None
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def _windows_gone(pid: int) -> bool:
    """True only when Windows confirms `pid` hosts no process; unknown is not gone."""
    handle, gone = _windows_open(pid)
    if handle:
        _windows_kernel32().CloseHandle(handle)
    return gone


def _windows_terminate_pid(pid: int, created: int | None = None) -> bool:
    """Terminate by process handle when taskkill is denied by the host sandbox.

    True when the process meant is gone afterwards. `created` is the creation time
    `pid_create_time` recorded for the PID. It is compared on the same handle that
    terminates, so a PID recycled since then is left running; that counts as success,
    because the recorded process is already gone.
    """
    handle, gone = _windows_open(pid)
    if not handle:
        return gone
    kernel32 = _windows_kernel32()
    try:
        if created is not None:
            current = _windows_handle_create_time(handle)
            if current is None:
                return False
            if current != created:
                return True
        return _windows_kill_handle(handle)
    finally:
        kernel32.CloseHandle(handle)


def terminate_tree(
    proc: "subprocess.Popen | None",
    pid: int | None = None,
    expected_create_time: int | None = None,
) -> dict:
    """Kill a process AND every descendant. Returns {'method', 'ok'}.

    Plain `proc.kill()` is not enough: on Windows it terminates the `.cmd` shim
    while node keeps running; on POSIX it misses grandchildren. Best-effort —
    a failure here must never mask the original error the caller is handling.

    Windows, by PID alone (no `proc`): a PID names whatever holds it now, so the target
    is killed only when its creation time equals `expected_create_time`, compared on a
    handle held open until the kill is over. Absent or different, nothing is touched and
    the result carries `method: skipped` and a `reason`. A `Popen` pins its PID itself.
    """
    target = pid if pid is not None else (proc.pid if proc else None)
    if not target:
        return {"method": "none", "ok": False}

    method, ok = "none", False
    unconfirmed: list[dict] = []
    try:
        if IS_WINDOWS:
            pin, gone = _windows_open(target)
            try:
                target_created = _windows_handle_create_time(pin) if pin else None
                if proc is None:
                    if gone:
                        return {"method": "skipped", "ok": True, "reason": "gone"}
                    if expected_create_time is None or target_created is None:
                        return {"method": "skipped", "ok": False, "reason": "identity_unverifiable"}
                    if target_created != expected_create_time:
                        return {"method": "skipped", "ok": False, "reason": "pid_reuse_detected"}
                # From here the PID is pinned (by `pin` or by the Popen), so it still names
                # the process meant and its tree can be walked. Each descendant is recorded
                # with its creation time, so the fallback never kills a reused PID.
                pinned = pin is not None or proc is not None
                method = "taskkill"
                tree = process_tree(target)
                names = {c["pid"]: c["name"] for c in tree}
                descendants = [(c["pid"], pid_create_time(c["pid"])) for c in tree]
                try:
                    ok = subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(target)],
                        capture_output=True,
                        timeout=20,
                        **hidden_run_kwargs(),
                    ).returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    ok = False
                if not ok:
                    method = "winapi"
                    # A failed taskkill may have killed part of the tree, and the tree may
                    # have grown since: keep the first snapshot (orphans drop out of a new
                    # walk) and add what a second one finds.
                    if pinned:
                        known = {child for child, _created in descendants}
                        for c in process_tree(target):
                            if c["pid"] not in known:
                                names[c["pid"]] = c["name"]
                                descendants.append((c["pid"], pid_create_time(c["pid"])))
                    # Children first: killing the parent can orphan them before the snapshot.
                    for child, created in reversed(descendants):
                        if created is None:
                            # Not ours to identify, so never killed; only a confirmed exit is done.
                            child_done = _windows_gone(child)
                        else:
                            child_done = _windows_terminate_pid(child, created)
                        if not child_done:
                            unconfirmed.append({"pid": child, "name": names.get(child, "")})
                    if pin:
                        target_ok = _windows_kill_handle(pin)
                    else:
                        target_ok = gone
                    if not target_ok:
                        unconfirmed.append({"pid": target, "name": "target"})
                    ok = not unconfirmed
            finally:
                if pin:
                    _windows_kernel32().CloseHandle(pin)
        else:
            import signal

            method = "killpg"
            try:
                os.killpg(os.getpgid(target), signal.SIGKILL)
                ok = True
            except (ProcessLookupError, PermissionError, OSError):
                os.kill(target, signal.SIGKILL)
                ok = True
    except Exception:
        ok = False

    if proc is not None:
        try:  # reap the direct child so it does not linger as a zombie
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    result = {"method": method, "ok": ok}
    if unconfirmed and not ok:
        # Which processes the Windows fallback could not confirm ended, so a failed kill
        # names what it left behind instead of only reporting `ok: False`.
        result["unconfirmed"] = unconfirmed
    return result


class _WinJob:
    """A Windows job object holding a child and everything it spawns afterwards.

    `taskkill /T` walks the tree from a live parent; once the direct child has exited, its
    orphans need the native traversal with the Popen-pinned root PID. The job still
    holds them even after intermediate parents exit. Best-effort and fail-open:
    any failure leaves `handle` None and the caller falls back to taskkill. A descendant
    spawned in the instant between Popen and the assignment is not in the job.
    """

    def __init__(self, proc: "subprocess.Popen"):
        self.handle = None
        if not IS_WINDOWS:
            return
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            if not kernel32.AssignProcessToJobObject(ctypes.c_void_p(handle), ctypes.c_void_p(int(proc._handle))):
                kernel32.CloseHandle(ctypes.c_void_p(handle))
                return
            self.handle = handle
        except Exception:
            self.handle = None

    def terminate(self) -> bool:
        if not self.handle:
            return False
        try:
            import ctypes

            return bool(ctypes.windll.kernel32.TerminateJobObject(ctypes.c_void_p(self.handle), 1))
        except Exception:
            return False

    def close(self) -> None:
        if not self.handle:
            return
        try:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self.handle))
        except Exception:
            pass
        self.handle = None


class _WindowsDescendants:
    """Pin observed descendants while their intermediate parents still exist.

    Only used without a job object. Polling is best-effort, not containment: a branch
    that disappears between samples can still be missed. A second snapshot after
    opening handles proves each pinned PID's current parent before accepting it.
    """

    def __init__(self, proc: "subprocess.Popen"):
        self.pid = proc.pid
        self.handles: dict[int, tuple[int, int]] = {}
        try:
            self.created = _windows_handle_create_time(int(proc._handle))
        except Exception:
            self.created = None

    def sample(self) -> None:
        if self.created is None:
            return
        pending: dict[int, tuple[int, int]] = {}
        try:
            roots = {self.pid: self.created, **{pid: item[1] for pid, item in self.handles.items()}}
            rows = _windows_process_rows()
            children: dict[int, list[int]] = {}
            for row in rows:
                children.setdefault(row["ParentProcessId"], []).append(row["ProcessId"])
            seen = set(roots)
            stack = list(roots)
            while stack:
                for pid in children.get(stack.pop(), ()):
                    if pid in seen:
                        continue
                    seen.add(pid)
                    stack.append(pid)
                    handle, _gone = _windows_open(pid)
                    if handle:
                        created = _windows_handle_create_time(handle)
                        if created is None:
                            _windows_kernel32().CloseHandle(handle)
                        else:
                            pending[pid] = (handle, created)
            # PIDs can be reused between the first snapshot and OpenProcess. All
            # candidates are now pinned; recheck ancestry and creation ordering before
            # granting permission to terminate them. Unproven handles are just closed.
            parents = {row["ProcessId"]: row["ParentProcessId"] for row in _windows_process_rows()}
            while pending:
                accepted = []
                for pid, (handle, created) in pending.items():
                    parent = parents.get(pid)
                    if parent in roots and created >= roots[parent]:
                        self.handles[pid] = (handle, created)
                        roots[pid] = created
                        accepted.append(pid)
                if not accepted:
                    break
                for pid in accepted:
                    del pending[pid]
        except Exception:
            pass  # unavailable ancestry never grants permission to kill
        finally:
            for handle, _created in pending.values():
                _windows_kernel32().CloseHandle(handle)

    def terminate(self) -> bool:
        import time

        if not self.handles:
            return True
        kernel32 = _windows_kernel32()
        ok = True
        for handle, _created in reversed(list(self.handles.values())):
            try:
                ok = _windows_kill_handle(handle) and ok
            except Exception:
                ok = False
        # A successful TerminateProcess is a request, not proof of completed exit.
        # Wait at most five seconds across all observed processes, not per process.
        deadline = time.monotonic() + 5
        for handle, _created in self.handles.values():
            wait_ms = max(0, int((deadline - time.monotonic()) * 1000))
            try:
                ok = (kernel32.WaitForSingleObject(handle, wait_ms) == 0) and ok
            except Exception:
                ok = False
        return ok

    def close(self) -> None:
        for handle, _created in self.handles.values():
            try:
                _windows_kernel32().CloseHandle(handle)
            except Exception:
                pass
        self.handles.clear()


def _kill_leftovers(proc: "subprocess.Popen", job: _WinJob, descendants=None) -> None:
    """Kill what is left of an EXITED child's tree: descendants still holding its pipes."""
    if IS_WINDOWS:
        if not job.terminate():
            if descendants is not None:
                descendants.sample()
            # Popen still pins the exited parent's PID. Native Toolhelp traversal can
            # find its descendants even when taskkill cannot walk an exited root.
            terminate_tree(proc)
            if descendants is not None:
                descendants.terminate()
        return
    import signal

    try:  # the child led its own group (start_new_session); the group outlives the leader
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


class _PipeCapture:
    """Keep both ends of a verbose stream without ever blocking the writer."""

    def __init__(self, limit: int | None):
        self.limit = limit
        self.data = bytearray()
        self.dropped = 0

    def append(self, chunk: bytes) -> None:
        self.data.extend(chunk)
        # Compact in blocks even when the child writes one byte at a time.
        if self.limit is not None and len(self.data) > self.limit + 65536:
            self.dropped += len(self.data) - self.limit
            del self.data[self.limit // 2:len(self.data) - (self.limit + 1) // 2]

    def text(self, name: str, status: dict | None) -> str:
        data = self.data
        if self.limit is not None and (self.dropped or len(data) > self.limit):
            # Never present an orphaned token suffix to the redactor as a clean line.
            half = self.limit // 2
            end = max(data.rfind(b"\n", 0, half), data.rfind(b"\r", 0, half)) + 1
            boundary = re.compile(rb"\r\n?|\n").search(data, len(data) - (self.limit - half))
            start = boundary.end() if boundary else len(data)
            if status is not None:
                status[name + "_omitted_bytes"] = self.dropped + start - end
            data = data[:end] + b"[... output omitted ...]\n" + data[start:]
        decoded = data.decode("utf-8", errors="replace")
        return decoded.replace("\r\n", "\n").replace("\r", "\n")


def _pipe_reader(stream, chunks: _PipeCapture):
    """Drain on a daemon thread so an orphan holding a pipe cannot block the caller."""
    import threading

    def read() -> None:
        try:
            for chunk in iter(lambda: stream.read1(65536), b""):
                chunks.append(chunk)
        except Exception:
            pass

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread


def _join_readers(readers: list, seconds: float) -> bool:
    """Wait at most `seconds` in total for the pipe readers; True when both reached EOF."""
    import time

    deadline = time.monotonic() + max(0.0, seconds)
    for thread in readers:
        thread.join(max(0.0, deadline - time.monotonic()))
    return not any(thread.is_alive() for thread in readers)


def _wait_child(proc: "subprocess.Popen", timeout: float) -> bool:
    """Wait up to `timeout`; True when the child exited.

    On Windows this waits in bounded native chunks instead of calling Popen.wait(timeout).
    On Python 3.11 an interrupt during that wait makes its Ctrl+C fallback pass a negative
    timeout to WaitForSingleObject, which Windows treats as INFINITE and hangs cleanup.
    """
    import time

    if not IS_WINDOWS:
        try:
            proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False
    deadline = time.monotonic() + timeout
    while True:
        if proc.poll() is not None:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        milliseconds = max(1, min(100, int(remaining * 1000)))
        result = _windows_kernel32().WaitForSingleObject(int(proc._handle), milliseconds)
        if result == 0:  # WAIT_OBJECT_0
            return proc.poll() is not None
        if result != 0x102:  # WAIT_TIMEOUT
            raise OSError(f"WaitForSingleObject failed: {result}")


def run_bounded(
    args: list[str],
    timeout: float,
    cwd: str | None = None,
    drain_seconds: float = 5,
    on_tick=None,
    tick_seconds: float = 20.0,
    *,
    inherit_output: bool = False,
    env: dict[str, str] | None = None,
    drain_status: dict | None = None,
    capture_limit: int | None = None,
) -> tuple[int | None, str, str]:
    """Run `args` to completion or `timeout`; (returncode, stdout, stderr). None = timed out.

    `subprocess.run(timeout=...)` is not bounded: on timeout it kills only the direct child
    and then waits on the pipes with no limit, so a grandchild still holding stdout (a test
    runner's worker, a `.cmd` shim's node) hangs the caller on Windows. Here the child runs in
    its own process group, the whole tree is killed on timeout, and the output already
    written is collected for at most `drain_seconds` before giving up on it.

    The direct child's exit is what ends the run, not EOF on its pipes. A runner that exits
    0 but leaves a dev server or watcher holding stdout used to wait out the whole timeout
    and come back as a timeout (a false fail), leaking the orphan. Now, once the child has
    exited, the pipes get `drain_seconds`; whatever still holds them is killed — its process
    group on POSIX, its job object on Windows — and the child's real returncode is returned.

    `on_tick(elapsed_seconds)`, when given, is called about every `tick_seconds` while the
    child runs, so a caller can keep a heartbeat alive; an exception from it is ignored.

    `capture_limit` bounds each stream before decoding; omitted raw byte counts are
    reported in `drain_status` as stdout_omitted_bytes and stderr_omitted_bytes.

    With `inherit_output=True`, stdout/stderr go directly to the caller's handles. No
    pipes are captured or drained, and the returned output strings are empty. Deadline,
    heartbeat and process-tree cleanup still apply. Cleanup can outlast the deadline.
    """
    import time

    proc = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=None if inherit_output else subprocess.PIPE,
        stderr=None if inherit_output else subprocess.PIPE,
        **hidden_run_kwargs(inherit_console=inherit_output),
    )
    job = _WinJob(proc)
    descendants = _WindowsDescendants(proc) if IS_WINDOWS and not job.handle else None
    stdout = _PipeCapture(capture_limit)
    stderr = _PipeCapture(capture_limit)

    try:
        readers = [] if inherit_output else [
            _pipe_reader(proc.stdout, stdout), _pipe_reader(proc.stderr, stderr)
        ]
        started = time.monotonic()
        deadline = started + timeout
        next_tick = started + tick_seconds
        timed_out = False
        while True:
            if descendants is not None:
                descendants.sample()
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                break
            wake = min(deadline, next_tick) if on_tick is not None else deadline
            if descendants is not None:
                wake = min(wake, now + 0.02)
            if _wait_child(proc, max(0.01, wake - now)):
                break
            if on_tick is not None and time.monotonic() >= next_tick:
                try:
                    on_tick(round(time.monotonic() - started, 1))
                except Exception:
                    pass
                next_tick += tick_seconds
        if drain_status is not None:
            drain_status["pipe_incomplete"] = False
        if timed_out:
            if descendants is not None:
                descendants.sample()
            job.terminate()
            terminate_tree(proc)
            if descendants is not None:
                descendants.terminate()
            if not _join_readers(readers, drain_seconds) and drain_status is not None:
                drain_status["pipe_incomplete"] = True
        elif inherit_output:
            # No pipes to drain, but an exited child may still have live descendants.
            _kill_leftovers(proc, job, descendants)
        elif not _join_readers(readers, drain_seconds):
            # Exited, but something it started still holds a pipe: kill it, then give the
            # readers a moment to see EOF. One outside the tree keeps its pipe; given up on.
            _kill_leftovers(proc, job, descendants)
            if not _join_readers(readers, drain_seconds) and drain_status is not None:
                drain_status["pipe_incomplete"] = True
        return (None if timed_out else proc.returncode,
                stdout.text("stdout", drain_status), stderr.text("stderr", drain_status))
    except BaseException:
        if descendants is not None:
            descendants.sample()
        job.terminate()
        terminate_tree(proc)
        if descendants is not None:
            descendants.terminate()
        raise
    finally:
        if descendants is not None:
            descendants.close()
        job.close()


def process_alive(pid: int | None) -> bool:
    """True if `pid` is a live process. Cross-OS, stdlib only.

    POSIX: signal 0 probe. Windows: OpenProcess via ctypes.
    Conservative: unknown/None -> False (treat as dead so the reaper can act).
    """
    if not pid or pid <= 0:
        return False
    if IS_WINDOWS:
        return _win_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def _win_process_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def process_state(pid: int | None) -> str:
    """`"alive"`, `"dead"` or `"unknown"` for `pid`. Cross-OS, stdlib only.

    The three-way answer `process_alive` folds into a bool. That one counts unknown as
    dead, on purpose: the job reaper must be able to act on a worker it cannot see. This
    one is for callers that must only act on a PROVEN death, such as clearing another run's
    `run.sh test` marker (core/evidence/verify_tests.py): a process that exists but cannot
    be opened (Windows ERROR_ACCESS_DENIED, POSIX EPERM) is alive, and anything the OS will
    not say is unknown.
    """
    if not pid or pid <= 0:
        return "dead"
    if IS_WINDOWS:
        return _win_process_state(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "alive"  # exists, owned by someone else
    except OSError:
        return "unknown"
    return "alive"


def _win_process_state(pid: int) -> str:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5
    ERROR_INVALID_PARAMETER = 87  # no process with this id

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == ERROR_ACCESS_DENIED:
                return "alive"
            return "dead" if error == ERROR_INVALID_PARAMETER else "unknown"
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return "unknown"
            return "alive" if exit_code.value == STILL_ACTIVE else "dead"
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError, ValueError):
        return "unknown"


def pid_create_time(pid: int | None) -> int | None:
    """Process creation time as an opaque comparable integer, or None if unknowable.

    Windows: the 64-bit creation FILETIME (100ns ticks) via GetProcessTimes — unique per
    (pid, launch) so it survives PID recycling. Non-Windows or any failure: None. This is
    NOT a wall-clock value; its only use is proving a PID still hosts the process we
    recorded before we kill it.
    """
    if not pid or pid <= 0 or not IS_WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_t = wintypes.FILETIME()
        kernel_t = wintypes.FILETIME()
        user_t = wintypes.FILETIME()
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        )
        if not ok:
            return None
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    except Exception:
        return None
    finally:
        kernel32.CloseHandle(handle)


def process_identity(pid: int | None) -> str | None:
    """Process start identity, stable across PID reuse, or None if unknowable.

    Windows: the native creation FILETIME. Linux: boot id plus start ticks from `/proc`.
    Other POSIX (macOS, BSD): the start time `ps -o lstart=` prints. The value is opaque;
    its only use is comparing it with one recorded earlier for the same PID.
    """
    if not pid or pid <= 0:
        return None
    native = pid_create_time(pid)
    if native is not None:
        return f"native:{native!r}"
    if IS_WINDOWS:
        return None
    try:
        # The process name in it is any bytes the program chose; only the fields after it count.
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        start_ticks = stat_text.rsplit(")", 1)[1].split()[19]
        try:
            boot_id = (
                Path("/proc/sys/kernel/random/boot_id")
                .read_text(encoding="ascii")
                .strip()
            )
        except OSError:
            boot_id = "unknown-boot"
        return f"proc:{boot_id}:{start_ticks}"
    except (OSError, IndexError):
        pass
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **hidden_run_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    started = (result.stdout or "").strip()
    return f"ps:{started}" if result.returncode == 0 and started else None


PROCESS_MATCHED = "matched"  # the PID still hosts the process we recorded
PROCESS_REUSED = "reused"  # the PID is live but proven to host a different process
PROCESS_DEAD = "dead"  # no process has the PID
PROCESS_UNVERIFIABLE = "unverifiable"  # live, but nothing recorded or readable to compare


def boot_unknown(current: object, expected: object) -> bool:
    """Same start ticks, but one side could not read the boot id: no proof either way."""
    if not isinstance(current, str) or not isinstance(expected, str):
        return False
    sides = [value.split(":") for value in (current, expected)]
    return (
        all(len(side) == 3 and side[0] == "proc" for side in sides)
        and "unknown-boot" in (sides[0][1], sides[1][1])
        and sides[0][2] == sides[1][2]
    )


def process_generation(
    pid: int | None,
    expected_create_time: int | None = None,
    expected_identity: str | None = None,
) -> str:
    """Which process a recorded PID names now: one of the PROCESS_* values.

    The recorded identity is compared when there is one, else the recorded create time.
    Anything that cannot be compared is `unverifiable`, never `matched`: a caller that is
    about to kill must treat it as a different process (see JobManager._kill_worker).
    """
    if not process_alive(pid):
        return PROCESS_DEAD
    if expected_identity is not None:
        current = process_identity(pid)
    elif expected_create_time is not None:
        current, expected_identity = pid_create_time(pid), expected_create_time
    else:
        return PROCESS_UNVERIFIABLE
    if current is None:
        return PROCESS_UNVERIFIABLE
    if current == expected_identity:
        return PROCESS_MATCHED
    return PROCESS_UNVERIFIABLE if boot_unknown(current, expected_identity) else PROCESS_REUSED


def open_snapshot(path: Path, *, binary: bool = False):
    """Open a read-only snapshot compatible with publisher DELETE access on Windows.

    Plain Python opens omit FILE_SHARE_DELETE. They can both block a publisher's
    rename and fail while a publisher already has DELETE access. Sharing deletion
    fixes that reader conflict; a publisher may still need to wait for readers to
    close before replacing an existing destination with MoveFileEx.
    Real access failures propagate; this does not retry or change file permissions.
    """
    path = Path(path)
    if not IS_WINDOWS:
        return path.open("rb") if binary else path.open("r", encoding="utf-8")

    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = _windows_kernel32()
    handle = kernel32.CreateFileW(
        str(path), 0x80000000, 0x1 | 0x2 | 0x4, None, 3, 0x80, None,
    )  # GENERIC_READ; SHARE_READ | WRITE | DELETE; OPEN_EXISTING.
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.WinError(ctypes.get_last_error())
        error.filename = str(path)
        raise error
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise
    # open_osfhandle transfers ownership: only the descriptor/stream closes it now.
    try:
        return os.fdopen(fd, "rb") if binary else os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def open_lock_file(path: Path):
    """Open `path` for a byte-0 advisory lock, giving an empty file the byte to lock."""
    handle = path.open("a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
    except OSError:
        handle.close()
        raise
    return handle


def lock_file(handle, blocking: bool = False) -> None:
    """Exclusive advisory lock on byte 0 of an open file. Raises OSError while held.

    Per open handle on both platforms (LockFileEx on Windows, flock on POSIX), so two
    threads of one process exclude each other as two processes do. Blocking on Windows
    is msvcrt's: it retries for about ten seconds, then raises OSError.
    """
    handle.seek(0)
    if IS_WINDOWS:
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock_file(handle) -> None:
    """Release the lock `lock_file` took on `handle`."""
    handle.seek(0)
    if IS_WINDOWS:
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class ReplacementInterrupted(OSError):
    """The destination changed; keep the captured bytes for recovery."""

    def __init__(self, recovery_path: Path, cause: OSError):
        super().__init__(f"{cause}; displaced contents retained at {recovery_path}")
        self.recovery_path = recovery_path


def replace_preserving_displaced(src: Path, dst: Path, displaced: Path) -> bool:
    """Atomically replace `dst` with `src`, capturing the actual displaced file at `displaced`.

    Returns True when `displaced` holds the replaced file (Windows ReplaceFileW, Linux
    renameat2 RENAME_EXCHANGE, macOS renamex_np RENAME_SWAP). Refuse before replacing
    if capture is unsupported. A partial replacement identifies the surviving copy.
    """
    src, dst, displaced = Path(src), Path(dst), Path(displaced)
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        replace_file = kernel32.ReplaceFileW
        replace_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.LPVOID,
        ]
        replace_file.restype = wintypes.BOOL
        if not replace_file(str(dst), str(src), str(displaced), 0, None, None):
            err = ctypes.get_last_error()
            exc = ctypes.WinError(err)
            exc.filename = str(dst)
            if displaced.exists():
                raise ReplacementInterrupted(displaced, exc) from exc
            raise exc
        return True

    if sys.platform.startswith("linux") or sys.platform == "darwin":
        import ctypes
        import errno

        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux"):
            fn = getattr(libc, "renameat2", None)
            if fn is not None:
                fn.argtypes = [
                    ctypes.c_int, ctypes.c_char_p,
                    ctypes.c_int, ctypes.c_char_p,
                    ctypes.c_uint,
                ]
                fn.restype = ctypes.c_int
                res = fn(-100, os.fsencode(src), -100, os.fsencode(dst), 2)  # AT_FDCWD, RENAME_EXCHANGE
            else:
                res = None
        else:
            fn = getattr(libc, "renamex_np", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
                fn.restype = ctypes.c_int
                res = fn(os.fsencode(src), os.fsencode(dst), 0x00000002)  # RENAME_SWAP
            else:
                res = None
        if res == 0:
            try:
                os.replace(src, displaced)
            except OSError as exc:
                raise ReplacementInterrupted(src, exc) from exc
            return True
        if res is not None:
            err = ctypes.get_errno()
            if err not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)):
                raise OSError(err, os.strerror(err), str(dst))

    raise OSError(f"atomic replacement with recovery is unsupported for {dst}")
