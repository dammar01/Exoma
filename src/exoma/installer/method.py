"""How this Exoma was installed, and how to add a package to that same environment.

Three managers put Exoma on a machine: `uv tool install`, `pipx install`, and `pip` into
some environment. uv and pipx build environments that need not carry pip, so
`python -m pip` fails there with `No module named pip` (field report: uv and pipx arms of
`--with-e2e`). The package step is chosen from the environment Exoma runs in, not from
what happens to be on PATH: an unrelated uv or pipx never changes the answer.

Stdlib only, like the rest of the runtime.
"""

import importlib.util
import json
import os
import re
import shlex
import shutil
import site
import sys
from pathlib import Path

from exoma.utils.osutil import agent_home, run_bounded

DETECTION_TIMEOUT_SECONDS = 10


class DetectionTimeout(TimeoutError):
    """The environment's package manager could not be determined within its deadline."""


# pipx writes this file at the root of every environment it creates.
PIPX_METADATA = "pipx_metadata.json"

# Methods `detect` names. `unknown`: no usable manager, or inconclusive detection.
METHODS = ("uv", "pipx", "pip", "unknown")


def uv_tool() -> str | None:
    """The uv executable when this interpreter is uv's `exoma` tool environment, else None."""
    uv = shutil.which("uv")
    if not uv:
        return None
    try:
        code, out, _err = run_bounded([uv, "tool", "dir"], DETECTION_TIMEOUT_SECONDS)
    except OSError:
        return None
    if code is None:
        raise DetectionTimeout(
            f"uv tool dir timed out after {DETECTION_TIMEOUT_SECONDS}s; "
            "package manager not determined (no fallback to pip)"
        )
    if code or not out.strip():
        return None
    tools_dir = Path(out.strip()).resolve()
    return uv if Path(sys.prefix).resolve() == (tools_dir / "exoma").resolve() else None


def pipx_venv(prefix: str | None = None) -> bool:
    """Whether this interpreter's environment was created by pipx."""
    return (Path(prefix or sys.prefix) / PIPX_METADATA).is_file()


def has_pip() -> bool:
    return importlib.util.find_spec("pip") is not None


def detect(*, raise_on_timeout: bool = False) -> tuple[str, str | None]:
    """(method, manager executable) for the environment this interpreter runs in.

    `("uv", <uv>)`, `("pipx", <pipx or None when it is not on PATH>)`, `("pip", None)`, or
    `("unknown", None)`. uv is asked first because it answers from its own tool directory;
    pipx is recognised by the metadata file it leaves in the environment. Callers that
    report installation failures can request the original detection timeout exception.
    """
    try:
        uv = uv_tool()
    except DetectionTimeout:
        if raise_on_timeout:
            raise
        return "unknown", None
    if uv:
        return "uv", uv
    if pipx_venv():
        return "pipx", shutil.which("pipx")
    if has_pip():
        return "pip", None
    return "unknown", None


def add_command(method: str, tool: str | None, requirements: Path, packages: list[str]) -> list[str] | None:
    """argv that installs `packages` (read from `requirements`) into this environment.

    None when the method has no usable command: pipx not on PATH, or no manager at all.
    """
    if method == "uv" and tool:
        return [tool, "pip", "install", "--python", sys.executable, "-r", str(requirements)]
    if method == "pipx" and tool:
        # inject records the packages in pipx's metadata, so `pipx upgrade exoma` keeps them.
        return [tool, "inject", "exoma", *packages]
    if method == "pip":
        return [sys.executable, "-m", "pip", "install", "-r", str(requirements)]
    return None


def manual_command(method: str, packages: list[str]) -> str:
    """The command a person runs to get `packages` into this install for good."""
    specs = " ".join(packages)
    if method == "uv":
        withs = " ".join(f"--with {p}" for p in packages)
        return f"uv tool install --reinstall {withs} exoma"
    if method == "pipx":
        return f"pipx inject exoma {specs}"
    if method == "pip":
        return f"{sys.executable} -m pip install {specs}"
    return (f"{sys.executable} -m ensurepip, then {sys.executable} -m pip install {specs} "
            "(or reinstall Exoma with uv tool or pipx)")


def user_site_install() -> bool:
    """Whether this Exoma was installed with `pip install --user`.

    `detect` calls it plain pip, but its files live in the user site, outside `sys.prefix`,
    and the update worker cannot serve it: with one system Python no runtime is independent
    of the target, and with a second one the worker's isolated (`-I`) probe, which ignores
    the user site, would fail only after pip had replaced the package.
    """
    if sys.prefix != sys.base_prefix:
        return False  # a virtual environment holds its own packages
    try:
        return Path(__file__).resolve().is_relative_to(Path(site.getusersitepackages()).resolve())
    except (OSError, TypeError, ValueError):
        return False


def shell_line(argv: list[str]) -> str:
    """`argv` as a line to paste into the user's shell: PowerShell on Windows, else POSIX.

    PowerShell runs a quoted program path only after the call operator `&`.
    """
    if os.name != "nt":
        return shlex.join(argv)
    parts = [f'"{arg}"' if re.search(r"[^\w:\\/.=-]", arg) or not arg else arg for arg in argv]
    return ("& " if parts[0].startswith('"') else "") + " ".join(parts)


def user_site_update_steps() -> list[str]:
    """The commands that update a `pip install --user` Exoma, in order."""
    pip = [sys.executable, "-m", "pip", "install", "--user", "--upgrade", "exoma"]
    return [shell_line(pip), "exoma install --no-input", "exoma install --check"]


def user_site_notice() -> str | None:
    """One line for `install --check` and doctor, or None when self-update applies."""
    if not user_site_install():
        return None
    return ("installed with `pip install --user`, which `exoma update` cannot update; run: "
            + "; then ".join(user_site_update_steps()))


def claude_config_dir_notice(home: Path | None = None) -> str | None:
    """One line when Claude Code reads another folder than the one Exoma installs into, or None.

    Exoma writes the Claude host's files to `<home>/.claude` only. A `~` in the value is not
    expanded: the shell already did that where it applies, and Claude Code takes the value as
    written.
    """
    value = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if not value.strip():
        return None
    installed = (home or agent_home()) / ".claude"
    try:
        same = os.path.normcase(Path(value).resolve()) == os.path.normcase(installed.resolve())
    except (OSError, RuntimeError, ValueError):
        same = False  # an unreadable path is not shown to be the installed one
    if same:
        return None
    return (f"CLAUDE_CONFIG_DIR is {value}, but Exoma installs its Claude Code files into {installed} "
            "and does not support another folder. Claude Code sessions that use this variable do not "
            "load Exoma's hooks and skills; unset it for the sessions that should")


def update_descriptor() -> dict:
    """Describe the target and prove a stdlib runtime outside its mutation footprint.

    This is separate from detection: existing callers keep their current contracts.
    A copied python.exe alone is not a standalone runtime.
    """
    prefix = Path(sys.prefix).resolve()
    names = ("Scripts/python.exe", "python.exe") if os.name == "nt" else ("bin/python", "bin/python3")
    relative = next((name for name in names if (prefix / name).is_file()), None)
    if relative is None:
        raise ValueError("target interpreter is unavailable")
    interpreter = prefix / relative
    probe = ("import sys,os,json; image=sys.executable; "
             "exec(\"if os.name == 'nt':\\n import ctypes\\n from ctypes import wintypes as w\\n "
             "k=ctypes.WinDLL('kernel32',use_last_error=True)\\n k.GetCurrentProcess.restype=w.HANDLE\\n "
             "k.QueryFullProcessImageNameW.argtypes=[w.HANDLE,w.DWORD,w.LPWSTR,ctypes.POINTER(w.DWORD)]\\n "
             "n=w.DWORD(32768); b=ctypes.create_unicode_buffer(n.value)\\n "
             "if not k.QueryFullProcessImageNameW(k.GetCurrentProcess(),0,b,ctypes.byref(n)): raise ctypes.WinError(ctypes.get_last_error())\\n "
             "image=b.value\\n\"); "
             "print(json.dumps(dict(executable=sys.executable,image=image,prefix=sys.prefix,"
             "stdlib=os.__file__,paths=sys.path,version=list(sys.version_info[:2]))))")
    candidates = [getattr(sys, "_base_executable", ""), str(Path(sys.base_prefix) / ("python.exe" if os.name == "nt" else "bin/python3")),
                  shutil.which("python3"), shutil.which("python")]
    seen = set()
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        executable = Path(candidate).resolve()
        if str(executable) in seen:
            continue
        seen.add(str(executable))
        if executable.is_relative_to(prefix) or (os.name == "nt" and executable.suffix.lower() != ".exe") or any(
                part.lower() == "windowsapps" for part in executable.parts):
            continue
        code, output, _ = run_bounded([str(executable), "-I", "-S", "-B", "-c", probe],
                                      DETECTION_TIMEOUT_SECONDS)
        try:
            info = json.loads(output)
            physical = Path(info.get("image") or info["executable"]).resolve()
            if physical != executable:
                # uv/venv redirectors can put an otherwise independent helper in a job.
                # Re-probe the native image directly; never assume a copied wrapper is independent.
                if physical.is_file() and not physical.is_relative_to(prefix):
                    candidates.append(str(physical))
                continue
            paths = [info["executable"], info["prefix"], info["stdlib"], *info["paths"]]
            if code != 0 or info["version"] < [3, 11] or any(
                    Path(path).resolve().is_relative_to(prefix) for path in paths if path):
                continue
            if os.path.normcase(str(executable)) != os.path.normcase(str(Path(info["executable"]).resolve())):
                continue
        except (ValueError, KeyError, TypeError):
            continue
        entrypoints = [interpreter.with_name("exoma.exe" if os.name == "nt" else "exoma")]
        argument = Path(sys.argv[0]).resolve()
        if argument.name.lower() in ("exoma", "exoma.exe"):
            entrypoints.append(argument.with_suffix(".exe"))
        return {"prefix": str(prefix), "python_relative": relative,
                "runtime": str(executable), "entrypoints": [os.path.normcase(str(p)) for p in entrypoints]}
    raise ValueError("no verified independent Python runtime; after Exoma exits, run its package manager directly")
