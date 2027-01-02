"""Codex-specific workspace installation.

The three functions `config/providers.py` dispatches through — `load_config`,
`merge_policy`, `install_project_config` — are the provider-facing contract. Everything
else here is codex's own business.

Codex's answer to those three is mostly "not applicable", and that is a design choice
rather than a stub:

* Codex keeps its config in `~/.codex/config.toml`. Every value in it can be overridden
  per invocation with `-c key=value`, and the sandbox has its own `-s` flag, so
  `adapters/codex_adapter.py` asserts the read-only boundary on EVERY call instead of
  writing it into a file once. A merged config file can be edited afterwards and nothing
  would notice; an argv flag cannot. There is therefore no global config to merge, and
  the bundle ships no template for one.
* Codex has no project-root config LAYER at all, so there is no project file to install
  either. `[permissions.<profile>.filesystem]` parses and is reachable through a `-c`
  override, so the read boundary follows the same route as the sandbox: asserted on every call.

  Whether it holds depends on the machine. Beside `--sandbox read-only` the profile stops
  nothing (codex-cli 0.147.0: that flag implies full read access). Without the flag, a sandbox
  that can express the rules refuses secret files to shell commands (0.173.0, elevated Windows
  sandbox); the adapter asks the installed sandbox first and each call's meta reports the
  answer (`secret_reads`). Nothing is known at install time, so `install_project_config`
  reports `not_enforceable` with a zero count: a report that overstates is worse than none.
"""

from pathlib import Path

from exoma.core.policy.secret_patterns import (
    CODEX_PERMISSION_PROFILE,
    codex_filesystem_permissions,
)
from exoma.core.workspace.workspace_paths import read_json_file


def load_config(path: Path):
    """Read a JSON config file this provider manages.

    Plain JSON only. Codex's own `config.toml` is deliberately outside what the installer
    manages (see the module docstring), so nothing routed here is ever TOML.
    """
    return read_json_file(path)


def merge_policy(current: dict, incoming: dict, warn) -> tuple[dict, int, int]:
    """Additive merge. Returns (merged, keys_added, permissions_enforced).

    `permissions_enforced` is always 0: codex's permissions are argv flags on every call,
    not file contents, so there is nothing in a config file for this layer to repair. An
    existing value is always the user's — this only backfills keys that are absent.
    """
    merged = dict(current or {})
    added = 0
    for key, value in (incoming or {}).items():
        if key not in merged:
            merged[key] = value
            added += 1
        elif isinstance(merged[key], dict) and isinstance(value, dict):
            nested, nested_added, _ = merge_policy(merged[key], value, warn)
            merged[key] = nested
            added += nested_added
    return merged, added, 0


def install_project_config(project_root: Path) -> dict:
    """No file is installed, and none holds on every machine — reported as `not_enforceable`.

    OpenCode's `<project_root>/opencode.json` denies `.env` and friends to its read tool.
    Codex cannot be given the same file: a `.codex/config.toml` sitting in a project root is
    not part of any config layer codex loads, verified by planting an unknown key in one and
    watching `--strict-config` accept the run without complaint.

    The two numbers below describe different things on purpose. `permissions_declared` is what
    rides on the argv; `permissions_enforced` is what an install can promise, which is 0: only
    the call itself learns whether this machine's sandbox holds the rules
    (`CodexAdapter._read_deny_gap`), and it reports that in its own meta.

    `path` stays None: nothing was written, and claiming a path would invite someone to go
    looking for it.
    """
    denies = codex_filesystem_permissions()
    warnings = [
        "codex does NOT enforce a read boundary on every machine: before its first call Exoma asks "
        "the installed sandbox to refuse a test `.env`. Where it does, secret files are denied to "
        "every shell command; where it cannot, the call runs with reads open. Each result says "
        "which (`secret_reads`: denied | not_enforced). Any other project file stays readable",
        f"each call sends its own `{CODEX_PERMISSION_PROFILE}` permission profile, which overrides "
        "`default_permissions`: a profile configured in ~/.codex/config.toml is not the one in "
        "effect while the second agent runs",
        "for a project whose secrets must stay unreadable by the second agent, use claude, or "
        "codex once a result shows `secret_reads: denied`",
    ]
    workspace_warnings = _workspace_config_warnings(project_root)
    return {
        "path": None,
        "status": "not_enforceable",
        "keys_added": 0,
        "permissions_enforced": 0,
        "permissions_declared": len(denies),
        "warnings": [*warnings, *workspace_warnings],
        # Apart as well: the rest of `warnings` is the same for every project.
        "workspace_warnings": workspace_warnings,
    }


def _workspace_config_warnings(project_root: Path) -> list[str]:
    """Settings this workspace carries that codex will not act on.

    Init is the moment a user is actually looking, so it is the moment worth saying it. A
    workspace switched over from opencode keeps every key it had — the backfill only adds
    what is missing — so `provider_agent: "plan"` and an `opencode/`-namespaced model sit
    there reading like configuration while codex ignores both.

    Nothing is rewritten here. A value the user set stays theirs; what changes is that they
    are told it is inert instead of discovering it by tuning a knob attached to nothing.
    """
    from exoma.config.settings import foreign_provider_values
    from exoma.core.workspace.workspace_paths import WORKFLOW_DIRNAME

    config_path = Path(project_root) / WORKFLOW_DIRNAME / "second_agent.json"
    try:
        config = read_json_file(config_path)
    except (OSError, ValueError):
        return []
    if not isinstance(config, dict):
        return []

    notes: list[str] = []
    inert_set = [key for key in inert_config_keys() if config.get(key) is not None]
    if inert_set:
        notes.append(
            "codex ignores these keys in second_agent.json: "
            + ", ".join(inert_set)
            + " (no persona to select, no bootstrap call to time, and the JSONL stream is "
            "read as it arrives rather than polled)"
        )
    notes.extend(
        f"{key} looks stale: {why}"
        for key, why in foreign_provider_values(config).items()
    )
    return notes


def inert_config_keys() -> tuple[str, ...]:
    """Keys `second_agent.json` accepts that mean nothing under codex.

    They are not errors and they are not removed — a workspace switched back to opencode
    needs them intact. They are reported so a user who tunes one and sees no effect learns
    why from doctor instead of from a long afternoon.

    * `provider_agent` — codex `exec` runs the model directly; it selects no named persona.
    * `bootstrap_timeout_seconds` — there is no bootstrap call to time out. Codex hands over
      its thread id in the first event of the run itself.
    * `job_poll_interval_seconds` / `job_poll_timeout_seconds` — nothing is polled; the
      adapter reads a JSONL stream as it arrives.
    """
    return (
        "provider_agent",
        "bootstrap_timeout_seconds",
        "job_poll_interval_seconds",
        "job_poll_timeout_seconds",
    )
