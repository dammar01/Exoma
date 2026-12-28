# Changelog

This file is the index only: one row per version, a one-line theme, and a link. Each
version's notes are their own file, `docs/releases/v<version>.md`. Behavior itself is
described in `docs/reference.md` and `docs/runtime-contracts.md` — the notes say what
changed and link there rather than repeating it.

Exoma is forked from agent-workflow v3.9.0; history before the fork stays in that project.

Release procedure: `RELEASE.md`.

| Version | Notes | Theme |
|---------|-------|-------|
| 1.4.5 | [docs/releases/v1.4.5.md](docs/releases/v1.4.5.md) | Hooks leave projects without an Exoma workspace alone, provider threads are kept whatever their size and Codex usage is counted per run, verify says why it is `incomplete` and accepts a test that already passed as proof of a new assertion, Codex failures carry Codex's own message, and `exoma COMMAND --help` and `doctor` are readable in a terminal |
| 1.4.4 | [docs/releases/v1.4.4.md](docs/releases/v1.4.4.md) | Session evidence pool (`explore`, `analyze` and `plan` start from what earlier commands found while the code is unchanged), answers whose code changed mid-run are never reused, `exoma update` explains `pip --user` installs, refusals and blocking jobs, and BOM/CRLF runner scripts are detected and repaired |
| 1.4.3 | [docs/releases/v1.4.3.md](docs/releases/v1.4.3.md) | Project test commands run by shell are refused while an execution is active, verify preparation goes through `verify-prepare` only and verify judges every file of a patch, provider contracts separate `supporting_gaps` from `not_verified`, and the Claude model list adds Opus 5.6, Sonnet 5.6 and Fable 5.2 |
| 1.4.2 | [docs/releases/v1.4.2.md](docs/releases/v1.4.2.md) | `plan-record` and `promote-*` accept the JSON document as well as its path (`--task-file` and inline), with refusals that name both forms instead of printing the JSON as a file name |
| 1.4.1 | [docs/releases/v1.4.1.md](docs/releases/v1.4.1.md) | Claude usage rows count cache reads and writes (statusline headline and `Saved`), `/.verify-browser` re-dispatch after a draft no longer refused as a replay, and approvals recorded in command-only mode |
| 1.4.0 | [docs/releases/v1.4.0.md](docs/releases/v1.4.0.md) | Knowledge governance (evidence reuse quality gate, knowledge attribution stream, recoverable fact lifecycle with uncited decay and `exoma facts`), runtime graph refresh, continuation and verify-marker fixes, and test runner progress and failure reporting |
| 1.3.3 | [docs/releases/v1.3.3.md](docs/releases/v1.3.3.md) | Windows Store `pwsh.exe` guard for Codex (`PATH` fallback, zero-exit shell-launch surfacing, `doctor` check) and updated provider `stable_version` baselines (OpenCode `1.19.6`, Codex `0.173.0`, Agy `1.5.23`, Claude `2.1.336`) |
| 1.3.2 | [docs/releases/v1.3.2.md](docs/releases/v1.3.2.md) | Windows post-reboot stale-job cleanup tolerates up to 10s backward clock-sync skew against Kernel-Boot Event ID 27 while keeping matching windows disjoint |
| 1.3.1 | [docs/releases/v1.3.1.md](docs/releases/v1.3.1.md) | Targeted verify tests (`verify_untargeted_commands`), execution-scoped verify identity, `concurrent_scope` attribution, Windows gate recovery after failed verify, attachment path detection (POSIX, UNC, sentence-final), and Windows process-tree stale-parent filtering |
| 1.3.0 | [docs/releases/v1.3.0.md](docs/releases/v1.3.0.md) | Execution-scoped verification follow-up (`[FOLLOWUP]`), explicit `/.fanout` opt-in, runtime thread/pointer hardening, and 4-host workflow/session gates |
| 1.2.3 | [docs/releases/v1.2.3.md](docs/releases/v1.2.3.md) | Update from ordinary directories, clean stale jobs by process identity, and find CLI commands by purpose |
| 1.2.2 | [docs/releases/v1.2.2.md](docs/releases/v1.2.2.md) | Preserve concurrent edits during installer recovery and improve gate diagnostics, browser references and session retention reporting |
| 1.2.1 | [docs/releases/v1.2.1.md](docs/releases/v1.2.1.md) | `exoma jobs clean-stale` previews stale jobs and can release matching locks after a verified Windows reboot while preserving job history |
| 1.2.0 | [docs/releases/v1.2.0.md](docs/releases/v1.2.0.md) | Risk-based test selection across workers and browser retry evidence that preserves missing assertions through the CLI exit status |
| 1.1.2 | [docs/releases/v1.1.2.md](docs/releases/v1.1.2.md) | Darwin cleanup inventory retains terminal process identity and birth lineage without executable lookup; conservative ownership checks and native release gates retained |
| 1.1.1 | [docs/releases/v1.1.1.md](docs/releases/v1.1.1.md) | Updater guardian tolerates the macOS post-exit EPERM only with proof the group is gone; native Windows handoff is a mandatory release-staging gate and CI skips only the GitHub-hosted Windows handoff step |
| 1.1.0 | [docs/releases/v1.1.0.md](docs/releases/v1.1.0.md) | Native Codex host workflows, centralized verification preparation, automatic browser verification, and tested Codex CLI 0.168.0 |
| 1.0.2 | [docs/releases/v1.0.2.md](docs/releases/v1.0.2.md) | Bounded updater waits, live manager output, elapsed heartbeat, cancellation recovery and Windows cleanup fallback |
| 1.0.1 | [docs/releases/v1.0.1.md](docs/releases/v1.0.1.md) | Python 3.11 minimum, automatic Codex reviewer context, runtime and verification hardening, bounded research and metric interpretation |
| 1.0.0 | [docs/releases/v1.0.0.md](docs/releases/v1.0.0.md) | Stable release: `exoma install <host>` writes without `--apply`, OpenCode as a main-agent host, Claude Code as a second agent, one second-agent question for every host from the live model catalog, `exoma session export` for studies on real work, OpenCode subagents renamed `exm-*`, `run.sh test` passes reused by verify, tree snapshots on plan and execution, Codex hooks that launch on Windows, pre-flight escape files guarded, install under pipx and uv |
| 1.0.0b1 | [docs/releases/v1.0.0b1.md](docs/releases/v1.0.0b1.md) | Historical pre-release of 1.0.0 (superseded by 1.0.0+); installed only when asked for (`exoma==1.0.0b1`, `--pre`); the version stamp reads pre-release suffixes |
| 0.3.0 | [docs/releases/v0.3.0.md](docs/releases/v0.3.0.md) | Agy as a host chosen at install and kept under `~/.gemini`, a shared hook policy and pre-flight decision, named runner options with a wider session guard (run `/.upgrade`), bundle laid out by role (`hosts/`, `providers/`), the agy second agent as an Agy custom agent, macOS path drift and `AGENT_HOME` pin fixes |
| 0.2.0 | [docs/releases/v0.2.0.md](docs/releases/v0.2.0.md) | Provider choice confirmed at selection (no opt-in variable), secret files named by doctor and watched by the agy guard, threat model, `EXOMA_*` environment variables, English bundle, no console flash on Windows |
| 0.1.0 | [docs/releases/v0.1.0.md](docs/releases/v0.1.0.md) | First Exoma release: agent-workflow v3.9.0 repackaged as the pip-installable `exoma` library and CLI, with automatic migration of existing workspaces |
