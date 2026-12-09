"""Config and state defaults, their merge rules, and the policy readers."""

from exoma.config.settings import DEFAULT_PROVIDER
from exoma.core.workspace.workspace_paths import CONFIG_VERSION
from exoma.core.workspace.workspace_paths import _tool_paths
from exoma.core.workspace.workspace_paths import read_json_file
from exoma.core.workspace.workspace_paths import slugify_project_name
from exoma.core.workspace.workspace_paths import workflow_paths
from pathlib import Path


VERIFY_MODES = ("delegated", "syntax")

def default_commands() -> dict:
    return {
        # --- prompt-only: read by main_agent, NOT by this runtime ---
        "allow_analyze_to_plan": True,
        "allow_explore_to_plan": True,
        "auto_sweep_after_execute": True,
        # whether /.execute chains into /.verify on its own. false => /.execute reports
        # `verification: not_run` and must never call itself done. The chain itself is
        # performed by main_agent: execute-end returns the fresh policy and next step,
        # but nothing in the runtime starts /.verify.
        "auto_verify_after_execute": False,
        # --- runtime-consumed ---
        # how deep /.verify goes when it does run:
        #   delegated -> full verification by second_agent
        #   syntax    -> local parse/name check on changed files, no test suite
        "verify_mode": "delegated",
        # tests /.verify may run (core/evidence/verify_tests.py): main_agent writes the
        # commands it chose to the session's verify/tests.json, and the runtime runs only
        # those starting with one of these prefixes, without a shell. Empty: nothing runs,
        # and a requested test is reported as not run.
        "verify_test_commands": [],
        # A command under those prefixes must name what it tests (a test file, `file::test`,
        # or a selector such as --filter/-k/-t/--grep/-run): a whole suite is the user's to
        # run by hand. Commands that take no target (typecheck, lint) are listed here exactly.
        "verify_untargeted_commands": [],
        "verify_test_timeout_seconds": 900,
        # what a `run.sh test` pass is reused under, besides the Git-visible tree and
        # .workflow/config.json (verify_tests.reuse_identity): environment variable name
        # patterns and project-root globs for inputs Git ignores. A change to any of them
        # makes /.verify run the test again.
        "verify_reuse_env": ["WORKFLOW_*", "EXOMA_*", "PYTEST_*", "CI", "NODE_ENV", "APP_ENV"],
        "verify_reuse_files": [".env", ".env.*"],
    }

def default_policies() -> dict:
    return {
        # --- prompt-only ---
        "workflow_prefix": "/.",
        "chat_mode_for_plain_text": True,
        "fallback_requires_confirmation": True,
        "max_active_job_per_session": 1,
        # --- runtime-consumed (core/evidence/fact_store.py) ---
        "fact_relevant_limit": 3,
        # per-role limit; a role absent here falls back to fact_relevant_limit
        "fact_relevant_limits": {"exploration": 3, "reasoning": 4},
        # weighted overlap a fact needs to be served: identifier 2, word 1, path-only 0.5
        "fact_min_relevance": 2.0,
        "fact_recurrence_threshold": 5,
        # claims longer than this are refused at ingest, never truncated
        "fact_max_claim_chars": 400,
        # store ceiling; past it the least-used, least-recent facts go first
        "fact_max_facts": 500,
        # Area 3/4 conservative fact applicability & outcome lifecycle policies
        "fact_scope_strict": True,
        "fact_demotion_enabled": True,
        "fact_demotion_min_harmful": 3,
        "fact_demotion_score_penalty": 0.5,
        "fact_demotion_recovery_helpful": 1,
        # Ranking-only decay for facts served but not cited. A fact's consecutive uncited
        # serves (reset by any citation) fall into tiers; the tier's factor scales the rank
        # score, never the floor, so decay reorders and never drops. Tiers instead of a
        # per-call slope keep the served order, and so the reuse fingerprint, stable.
        # Calibrated for 1.4.0 by the agent-workflow lifecycle replay (2026-12-09): the
        # highest citation precision whose false-eviction rate against undecayed ranking
        # stays within 5% (docs/releases/v1.4.0.md).
        "fact_uncited_decay_enabled": True,
        "fact_uncited_decay_thresholds": [5, 10, 15],
        "fact_uncited_decay_factors": [0.9, 0.8, 0.6],
        # --- runtime-consumed (core/graph/graph_index.py, graph_refresh.py) ---
        # inject a ranked file shortlist from graphify-out/graph.json into evidence prompts
        "graph_leads_enabled": True,
        # minimum seconds between runtime graphify update runs at execute_end
        # (verify_pass is not rate-limited); 0 turns the cooldown off
        "graph_refresh_cooldown_seconds": 30,
        # --- runtime-consumed (core/knowledge/) ---
        # the branch /.promote treats as production. Promotion is refused anywhere else:
        # promoted knowledge describes what is live, and a hypothesis written on a
        # feature branch would enter the shared repository wearing that authority.
        "production_branch": "main",
        # where promoted knowledge files live, relative to the project root. Tracked by
        # Git on purpose — this is the one workflow artifact that is NOT under the
        # gitignored .workflow/ tree, because its whole value is being shared.
        "knowledge_dir": "docs/project-knowledge",
        # how many promoted knowledge documents may ride along in one delegated prompt.
        "knowledge_relevant_limit": 3,
        # character budget for the knowledge.json sidecar (summaries plus claims, as
        # serialized). Whole claims past the budget are dropped, never cut mid-claim.
        # 0 = no budget: off until measured sidecar sizes justify a number.
        "knowledge_max_chars": 0,
        # --- hook-consumed (execution-gate.py, status-guard.py; DEC-067) ---
        # hybrid: deterministic gates block (write outside root, write outside an active
        # execution's scope, git commit the user did not ask for) and the done-claim
        # guard warns; warn: everything only reports; off: no enforcement hooks act.
        "enforcement": "hybrid",
        # paths outside the project root a write may land in, beyond the temp dir and
        # ~/.claude. The user adds a path here once they have approved writing there.
        "write_allowed_outside_root": [],
        # --- runtime-consumed (core/prompt/prompt_builder.py) ---
        # opt-in via policies.subagent_fanout_enabled and the dedicated /.fanout skill.
        # Defaults OFF so explore/plan/analyze stay a single serial reader unless enabled.
        "subagent_fanout_enabled": False,
    }

def default_e2e() -> dict:
    """Project-level defaults for /.verify-browser, mirroring the request contract.

    Single source: the shipped values live in `core/evidence/e2e/request.py`, and this
    section is what a project pins so a run needs no interview. The import is lazy
    because request.py reads this file's section back — module-level it would cycle.
    """
    from exoma.core.evidence.e2e.request import default_settings

    return default_settings()


def _tunable_sections() -> tuple[tuple[str, dict], ...]:
    """The user-tunable config sections and the defaults each is checked against."""
    return (
        ("commands", default_commands()),
        ("policies", default_policies()),
        ("e2e", default_e2e()),
    )


def _rewrite_superseded_keys(config: dict) -> bool:
    """Carry a config written by an earlier build onto the current key names.

    Additive backfill alone cannot do this: it would leave the retired key in place next
    to its replacement, and the user could not tell which one the runtime obeys.
    """
    commands = config.get("commands")
    if not isinstance(commands, dict) or "autoverify" not in commands:
        return False
    # `autoverify` was the single boolean that later split into two settings.
    legacy = commands.pop("autoverify")
    commands.setdefault("verify_mode", "delegated" if legacy else "syntax")
    policies = config.get("policies")
    if isinstance(policies, dict) and policies.get("fact_recurrence_threshold") == 3:
        # This compatibility rewrite only affects the short-lived schema that shipped
        # the old default; current user values are otherwise preserved.
        policies["fact_recurrence_threshold"] = default_policies()[
            "fact_recurrence_threshold"
        ]
    return True

def merge_config_defaults(config: dict) -> tuple[dict, bool]:
    """Keep config.json current WITHOUT writing defaults into it.

    config.json holds only what the user chose. The tunable sections (`commands`,
    `policies`, `e2e`) are overrides: a key that is absent means the shipped default, which
    every reader applies itself (`verify_mode`, `_policy`, `request.config_settings`, ...).
    Backfilling the defaults used to freeze each project at the build that first wrote
    them, so a default changed in a later release never reached it, and an `e2e` section
    that merely held defaults looked like a project somebody had configured.

    What still changes here: retired key names are carried onto their replacements, and
    the derived version stamps follow the running build.
    """
    changed = _rewrite_superseded_keys(config)
    if config.get("version") != CONFIG_VERSION:
        config["version"] = CONFIG_VERSION
        changed = True

    # tool_version is derived, not a user setting: left alone it pins an upgraded
    # workspace to the version that first wrote it, and `doctor` then reports a
    # tool version the runtime is no longer running.
    from exoma.config.settings import COMPONENT_VERSIONS, TOOL_VERSION

    runtime = config.get("runtime")
    if isinstance(runtime, dict):
        if runtime.get("tool_version") != TOOL_VERSION:
            runtime["tool_version"] = TOOL_VERSION
            changed = True
        # runtime_version is derived like tool_version; backfill so an existing config
        # gains the component stamp the lazy-upgrade gate reads.
        if runtime.get("runtime_version") != COMPONENT_VERSIONS["runtime"]:
            runtime["runtime_version"] = COMPONENT_VERSIONS["runtime"]
            changed = True
    return config, changed

def effective_section(config: dict, section: str) -> dict:
    """One tunable section as the runtime applies it: shipped defaults, then overrides."""
    defaults = dict(dict(_tunable_sections())[section])
    current = config.get(section)
    if isinstance(current, dict):
        defaults.update({k: v for k, v in current.items() if k in defaults})
    return defaults


def strip_to_overrides(config: dict) -> list[str]:
    """Remove what an override-only config.json must not hold. Returns what was removed.

    Two kinds of key go: a value identical to the shipped default (it overrides nothing,
    and left in place it would silently pin the project if that default ever changes), and
    a key the tunable section does not know (a retired or misspelled knob that does
    nothing). A section left empty is removed too. Used by the upgrade migration, which
    reports every removal.
    """
    removed: list[str] = []
    for section, defaults in _tunable_sections():
        current = config.get(section)
        if not isinstance(current, dict):
            continue
        for key in list(current):
            if key not in defaults:
                removed.append(f"{section}.{key} (unknown or retired)")
                del current[key]
            elif current[key] == defaults[key]:
                removed.append(f"{section}.{key} (same as the shipped default)")
                del current[key]
        if not current:
            del config[section]
    return removed


def diverged_defaults(config: dict) -> list[dict]:
    """Settings whose stored value differs from what this build ships as the default.

    Reported, never rewritten. A value already in the file may be a deliberate choice
    or may just be the previous build's default frozen in place, and this code cannot
    tell them apart — the backfill is additive precisely so it never has to guess. What
    it can do is stop the difference from being invisible: a default that changed
    between builds otherwise reaches only projects that never ran the old one.
    """
    out: list[dict] = []
    for section, defaults in _tunable_sections():
        current = config.get(section)
        if not isinstance(current, dict):
            continue
        for key, shipped in defaults.items():
            if key in current and current[key] != shipped:
                out.append(
                    {
                        "key": f"{section}.{key}",
                        "yours": current[key],
                        "shipped_default": shipped,
                    }
                )
    return out

def validate_config(config: dict) -> list[str]:
    """Structural sanity of config.json's user-tunable sections.

    Two silent failure modes this surfaces: an UNKNOWN key (a misspelled knob does nothing,
    yet reads as "configured"), and a TYPE mismatch (a bool knob set to a string is ignored
    by the reader that expects a bool, again silently). Reported, never fatal or rewritten —
    same posture as diverged_defaults; the runtime readers all fall back safely. Only
    commands/, policies/ and e2e/ are user knobs; version/project/runtime are structural.
    """
    warnings: list[str] = []
    for section, section_defaults in _tunable_sections():
        current = config.get(section)
        if current is None:
            continue  # an absent section means every key is at its shipped default
        if not isinstance(current, dict):
            warnings.append(f"{section}: {type(current).__name__}, expected object")
            continue
        for key, value in current.items():
            if key not in section_defaults:
                warnings.append(
                    f"{section}.{key}: unknown key (typo? the runtime ignores it)"
                )
                continue
            default = section_defaults[key]
            # bool is a subclass of int, so an int knob set to True (or a bool knob set to
            # 0/1) would slip past a plain isinstance — compare bool-ness explicitly.
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    warnings.append(
                        f"{section}.{key}: {type(value).__name__}, expected bool"
                    )
            elif isinstance(value, bool) or not isinstance(value, type(default)):
                warnings.append(
                    f"{section}.{key}: {type(value).__name__}, expected {type(default).__name__}"
                )
    commands = config.get("commands")
    if isinstance(commands, dict):
        mode = commands.get("verify_mode")
        if mode is not None and mode not in VERIFY_MODES:
            warnings.append(
                f"commands.verify_mode: '{mode}' not in {VERIFY_MODES} (falls back to delegated)"
            )
    return warnings

def verification_settings(project_root: Path) -> tuple[dict, list[str]]:
    """Typed verification settings shared by preparation and execution.

    Diagnostics name fields, never raw configuration values. Invalid policy cannot
    expand the test allowlist or silently opt into automatic verification.
    """
    keys = ("verify_mode", "auto_verify_after_execute", "verify_test_commands",
            "verify_untargeted_commands", "verify_test_timeout_seconds")
    defaults = default_commands()
    settings = {key: defaults[key] for key in keys}
    warnings = []
    try:
        config = read_json_file(workflow_paths(project_root)["config"])
    except FileNotFoundError:
        return settings, warnings
    except (OSError, ValueError):
        return settings, ["config: unreadable or invalid JSON; verification defaults applied"]
    if not isinstance(config, dict):
        return settings, ["config: expected object; verification defaults applied"]
    commands = config.get("commands", {})
    if not isinstance(commands, dict):
        return settings, ["commands: expected object; verification defaults applied"]
    for key in keys:
        if key not in commands:
            continue
        value = commands[key]
        if key == "verify_mode":
            valid = isinstance(value, str) and value in VERIFY_MODES
        elif key == "auto_verify_after_execute":
            valid = isinstance(value, bool)
        elif key in ("verify_test_commands", "verify_untargeted_commands"):
            valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
        else:
            valid = isinstance(value, int) and not isinstance(value, bool) and value > 0
        if valid:
            settings[key] = value
        else:
            warnings.append(f"commands.{key}: invalid type or value; default applied")
    return settings, warnings


def verify_mode(project_root: Path) -> str:
    """An unclear setting must not silently downgrade verification."""
    return verification_settings(project_root)[0]["verify_mode"]

def auto_verify_after_execute(project_root: Path) -> bool:
    """Fresh typed policy; the agent performs the requested continuation."""
    return verification_settings(project_root)[0]["auto_verify_after_execute"]

def graph_leads_enabled(project_root: Path) -> bool:
    """policies.graph_leads_enabled. Defaults to on; an unreadable config must not
    silently disable the shortlist (a missing graph already degrades to no leads)."""
    try:
        config = read_json_file(workflow_paths(project_root)["config"])
    except (OSError, ValueError):
        return True
    policies = config.get("policies")
    if not isinstance(policies, dict):
        return True
    return bool(policies.get("graph_leads_enabled", True))


def graph_refresh_cooldown_seconds(project_root: Path) -> int:
    """policies.graph_refresh_cooldown_seconds, floored at 0."""
    value = _policy(
        project_root,
        "graph_refresh_cooldown_seconds",
        default_policies()["graph_refresh_cooldown_seconds"],
    )
    return max(0, int(value))

def _policy(project_root: Path, key: str, fallback):
    """One policy value, falling back rather than failing.

    An unreadable config must not decide policy by accident: every reader here follows
    graph_leads_enabled's precedent and degrades to the declared default, so a malformed
    file changes what the user can fix, not what the runtime silently does.
    """
    try:
        config = read_json_file(workflow_paths(project_root)["config"])
    except (OSError, ValueError):
        return fallback
    policies = config.get("policies")
    if not isinstance(policies, dict):
        return fallback
    value = policies.get(key, fallback)
    # `bool` subclasses `int`, so a plain isinstance check accepts `true` where an integer
    # is expected and hands back 1 — a config that reads as "on" silently becoming a limit
    # of one document. The int case has to exclude bool explicitly; nothing else can.
    if isinstance(fallback, bool):
        acceptable = isinstance(value, bool)
    elif isinstance(fallback, int):
        acceptable = isinstance(value, int) and not isinstance(value, bool)
    else:
        acceptable = isinstance(value, type(fallback))
    return value if acceptable else fallback


def production_branch(project_root: Path) -> str:
    """policies.production_branch. The only branch /.promote will write from."""
    return _policy(project_root, "production_branch", default_policies()["production_branch"])


def knowledge_relevant_limit(project_root: Path) -> int:
    """policies.knowledge_relevant_limit, floored at zero (0 turns the sidecar off)."""
    value = _policy(
        project_root, "knowledge_relevant_limit", default_policies()["knowledge_relevant_limit"]
    )
    return max(0, int(value))


def knowledge_max_chars(project_root: Path) -> int:
    """policies.knowledge_max_chars, floored at zero (0 = no budget). Bad values read as 0."""
    value = _policy(project_root, "knowledge_max_chars", default_policies()["knowledge_max_chars"])
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def subagent_fanout_enabled(project_root: Path) -> bool:
    """policies.subagent_fanout_enabled. Defaults to OFF."""
    try:
        config = read_json_file(workflow_paths(project_root)["config"])
    except (OSError, ValueError):
        return False
    policies = config.get("policies")
    if not isinstance(policies, dict):
        return False
    return bool(policies.get("subagent_fanout_enabled", False))

def default_config(project_root: Path, agent_workflow_path: str | None = None) -> dict:
    project_name = project_root.name
    tool = _tool_paths(agent_workflow_path)
    return {
        "version": CONFIG_VERSION,
        "project": {
            "name": project_name,
            "slug": slugify_project_name(project_name),
            "root": str(project_root),
        },
        "runtime": {
            "python": tool["python"],
            "package_root": tool["package_root"],
            "tool_version": tool["tool_version"],
            "runtime_version": tool["runtime_version"],
            # Live selector as of v3.4.3, not a label: adapters.contract.registry resolves the
            # adapter from this value.
            "second_agent": DEFAULT_PROVIDER,
            "main_agent": "agnostic",
            "provider_config": ".workflow/second_agent.json",
            "sessions_dir": ".workflow/data/sessions",
            "per_session_layout": "sessions/<session_id>/: state.json, scope.json, command-cache.json, runtime/{prompt.txt,response.last.md,prompt.meta.json,lock}, logs/",
        },
        # Overrides only: an absent key is the shipped default, applied by each reader.
        # Nothing here is copied from default_commands()/default_policies()/default_e2e().
        "commands": {},
        "policies": {},
    }

def default_state(project_root: Path) -> dict:
    project_name = project_root.name
    return {
        "version": 1,
        "project": {
            "name": project_name,
            "root": str(project_root),
            "slug": slugify_project_name(project_name),
        },
        "session": None,
        "workflow": {
            "stage": "initialized",
            "last_command": None,
            "objective": None,
            "plan_readiness": "unknown",
        },
        "context": {
            "evidence_summary": [],
            "affected_files": [],
            "affected_symbols": [],
            "assumptions": [],
            "risks": [],
            "open_questions": [],
        },
        "guards": {
            "state_version": 1,
            "scope_version": 0,
            "last_prompt_id": None,
        },
    }

def default_scope() -> dict:
    return {
        "session_id": None,
        "editable_scope": [],
        "readable_scope": [],
        "impact_radius": [],
        "out_of_scope": [],
        "verification_targets": [],
        "post_edit_checks": [
            "git_diff",
            "changed_symbol_reference_search",
            "caller_callee_check",
            "type_contract_check",
            "config_flag_check",
            "ui_api_consumer_check",
        ],
    }

def default_command_cache() -> dict:
    return {
        "session_id": None,
        "last_explore_result": None,
        "last_analyze_result": None,
        "last_plan_result": None,
        "last_execute_diff": None,
        "last_sweep_result": None,
    }
