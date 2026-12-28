"""The options and help texts of the `exoma` command line.

One table defines every option. The main parser takes all of them, because the scripts and
hosts call it with any combination; the help of one command shows only those it reads.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from difflib import get_close_matches
from textwrap import fill

from exoma.config.settings import DEFAULT_JOB_POLL_INTERVAL_SECONDS, DEFAULT_JOB_POLL_TIMEOUT_SECONDS

_HOSTS = ("claude", "agy", "codex", "opencode")

# Option name -> (short alias, add_argument keywords), in the order help lists them.
_OPTIONS: dict[str, tuple[str | None, dict]] = {
    "prompt": ("-p", {"default": None, "help": "the task; for a runtime command, its argument"}),
    "prompt-file": (None, {"default": None, "help": "path to file containing the prompt (alternative to --prompt)"}),
    "session": ("-s", {"default": "default", "help": "main session ID"}),
    "fresh-session": (None, {"action": "store_true",
                             "help": "force a new main session ID and bypass evidence reuse"}),
    "work-dir": ("-w", {"default": None, "help": "project directory (default: current directory)"}),
    "model": ("-m", {"default": None, "help": "model override for the selected second_agent provider "
                                              "(e.g. provider/model_key for OpenCode)"}),
    "job-id": (None, {"default": None, "help": "job ID for status/result/cancel/worker"}),
    "job-command": (None, {"default": "explore",
                           "choices": ["explore", "plan", "analyze", "verify", "verify-browser"],
                           "help": "workflow command to execute asynchronously via submit"}),
    "poll-interval": (None, {"type": float, "default": DEFAULT_JOB_POLL_INTERVAL_SECONDS,
                             "help": "seconds between job status polls for await mode"}),
    "poll-timeout": (None, {"type": int, "default": DEFAULT_JOB_POLL_TIMEOUT_SECONDS,
                            "help": "max seconds to wait in await mode; 0 means wait forever"}),
    "pretty": (None, {"action": "store_true", "help": "pretty print output"}),
    "delegation-request": (None, {"help": "bind an await to a selected delegation generation"}),
    "main-host": (None, {"choices": _HOSTS, "default": None,
                         "help": "presentation host for first-party guidance only; does not select a provider "
                                 "or grant permission"}),
    "host": (None, {"choices": _HOSTS, "default": None,
                    "help": "the main-agent host running init, which picks that host's provider "
                            "seed (second_agent.seed.<host>.json) for the new project"}),
}

_DELEGATED = ("prompt", "prompt-file", "session", "fresh-session", "work-dir", "model", "main-host", "pretty")
_NEEDS_TASK = " Needs --prompt or --prompt-file."

# Command -> (description, options it reads). A command missing here is a runtime command.
COMMAND_HELP: dict[str, tuple[str, tuple[str, ...]]] = {
    "init": ("Create the .workflow directory for a project.", ("work-dir", "host", "pretty")),
    "upgrade": ("Refresh an existing project's .workflow directory.", ("work-dir", "pretty")),
    "doctor": ("Check whether this machine and project are ready.", ("session", "work-dir", "main-host", "pretty")),
    "clean": ("Remove stale jobs, facts and locks from a workspace.", ("work-dir", "pretty")),
    "provider": ("Show or change the project's second agent.", ("prompt", "prompt-file", "work-dir", "pretty")),
    "explore": ("Map code: entry points, files and owners." + _NEEDS_TASK, _DELEGATED),
    "plan": ("Plan a change from evidence, without editing code." + _NEEDS_TASK, _DELEGATED),
    "analyze": ("Explain behavior in depth, without editing code." + _NEEDS_TASK, _DELEGATED),
    "verify": ("Check a change and report a verdict." + _NEEDS_TASK, _DELEGATED),
    "verify-browser": ("Check a flow in a real browser." + _NEEDS_TASK, _DELEGATED),
    "sweep": ("Scan the uncommitted diff without the second agent. Needs --session.", ("session", "work-dir", "pretty")),
    "inspect": ("List the jobs of a session. Needs --session and --work-dir.",
                ("session", "work-dir", "job-id", "main-host", "pretty")),
    "report": ("Summarize the workspace's quality data.", ("work-dir", "pretty")),
    "audit": ("Show the audit trail.", ("work-dir", "pretty")),
    "status": ("Show a job's status. Needs --job-id.", ("job-id", "pretty")),
    "result": ("Show a finished job's result. Needs --job-id.", ("job-id", "pretty")),
    "cancel": ("Cancel a running job. Needs --job-id.", ("prompt", "session", "work-dir", "job-id", "pretty")),
}
_RUNTIME_DESCRIPTION = "Runtime command used by the generated .workflow scripts."
# Where a command reads a shared option its own way.
_OPTION_HELP = {
    ("provider", "prompt"): "PROVIDER, 'PROVIDER|MODEL' or 'PROVIDER|MODEL|EFFORT' to select; omit it to list the choices",
    ("provider", "prompt-file"): "path to a file containing the selection (alternative to --prompt)",
    ("cancel", "prompt"): "reason to record for the cancellation",
}
_EPILOGS = {
    "upgrade": "Create a workspace with exoma init. Update the installed package with exoma update.",
}

_OVERVIEW = """Commands
  Installation    install, update, check
  Workspace       init, upgrade, doctor, clean, provider, facts
  Workflow        explore, plan, analyze, verify, verify-browser, sweep
  Jobs & reports  jobs clean-stale, inspect, status, result, cancel, report,
                  audit, session export

Examples
  exoma update                  Update the package and any current workspace
  exoma upgrade --work-dir DIR  Refresh an existing workspace
  exoma jobs clean-stale        Clean stale jobs and show totals
  exoma jobs clean-stale --dry-run
                                Preview cleanup totals"""


def unknown_command_message(name: str, known: Iterable[str]) -> str:
    """What to print for a first word that is no command, naming the closest one if any."""
    # "session" is the closest spelling, but never what a person typing "version" wants.
    close = ["exoma --version"] if name == "version" else get_close_matches(name, known, n=1, cutoff=0.6)
    hint = f" Did you mean '{close[0]}'?" if close else ""
    return f"exoma: unknown command '{name}'.{hint}\nRun exoma --help to see every command."


def asks_for_help(arguments: Sequence[str]) -> bool:
    """Whether `--help` or `-h` is a flag here, not the missing value of the option before it."""
    takes_value = {flag for name, (alias, keywords) in _OPTIONS.items() if "action" not in keywords
                   for flag in (f"--{name}", alias) if flag}
    return any(argument in ("--help", "-h") and before not in takes_value
               for before, argument in zip(["", *arguments], arguments))


def add_options(parser: argparse.ArgumentParser, names: Iterable[str] | None = None, command: str = "") -> None:
    """Add the named options, or every option, in the table's order."""
    wanted = set(_OPTIONS if names is None else names)
    for name, (alias, keywords) in _OPTIONS.items():
        if name in wanted:
            text = _OPTION_HELP.get((command, name), keywords.get("help"))
            parser.add_argument(f"--{name}", *([alias] if alias else []), **{**keywords, "help": text})


def command_parser(command: str) -> argparse.ArgumentParser:
    """The parser whose help describes one command."""
    description, names = COMMAND_HELP.get(command, (_RUNTIME_DESCRIPTION, None))
    parser = argparse.ArgumentParser(prog=f"exoma {command}", description=description, epilog=_EPILOGS.get(command))
    add_options(parser, names, command)
    return parser


def overview_parser(commands: Sequence[str]) -> argparse.ArgumentParser:
    """The parser every call goes through; its help lists the commands."""
    runtime = ", ".join(command for command in commands if command not in COMMAND_HELP)
    parser = argparse.ArgumentParser(
        prog="exoma", usage="exoma COMMAND [OPTIONS]", formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_OVERVIEW,
        epilog="Use exoma COMMAND --help for options or exoma --version for the version.\n\n"
               + fill("Runtime commands: " + runtime, width=78, subsequent_indent="  ", break_on_hyphens=False),
    )
    parser.add_argument("--command", "-c", required=True, choices=commands, metavar="COMMAND",
                        help="alternate spelling for a workflow or runtime command")
    add_options(parser)
    return parser
