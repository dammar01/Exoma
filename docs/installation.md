# Installation

Install Exoma on a machine, enable it per project, keep it up to date, and remove
it again. Every installer flag, target file and hook is listed in the
[reference](reference.md#detail-installer); this page is the path through them.

> **Read this before installing.** The installer changes configuration that **every**
> Claude Code session and every project on the machine reads, not just one repository:
>
> - **`~/.claude/CLAUDE.md`** gains the workflow's marked block. Your own text outside the
>   markers is never changed, but in auto-intent mode the block changes how Claude Code
>   answers ordinary requests (routing, output format, style). Command-only mode limits it to
>   `/.<command>` runs.
> - **`~/.claude/settings.json`** gains the workflow's hooks and status line. Hooks run on
>   every prompt, on several tool calls and at the end of each turn. In either mode, one of them
>   **blocks** reading tools from the moment a delegated command is typed or selected until its
>   result has been collected and acknowledged.
> - **`~/.claude/skills`, `commands`, `hooks`** receive the workflow's files.
> - **`CLAUDE_CONFIG_DIR` is not supported.** Exoma installs into `~/.claude` only, and warns
>   when the variable names another folder: Claude Code does not load Exoma there.
> - **The secondary agent's own configuration** gains a marked block in its `AGENTS.md`
>   (opencode, codex) or its own Exoma file (agy, claude) and, for opencode, a merged permission
>   policy in `opencode.json`. OMP receives a separate second-agent contract under
>   `~/.omp/agent/exoma/`; its tool restrictions and configuration overlay apply per delegated
>   call, not as host hooks.
> - **Agy, when you choose it as a host:** `~/.gemini/GEMINI.md`
>   gains the `EXOMA-HOST` block and `~/.gemini/config/hooks.json` the `exoma` hook, so Agy
>   can be the primary agent too. Agy loads both on every run, its own sessions included
>   ([reference, "Hosts"](reference.md#hosts)).
> - **The secondary agent reads your source code**, and how strictly it is confined depends
>   on the provider ([Security](security.md)).
>
> These files can change again on every upgrade, as the workflow changes. Each install keeps
> backups and a receipt, and a rollback restores them, but only if you have not edited the
> files since. `exoma install --dry-run` shows every change first.

## Requirements

| Requirement | Required | Notes |
| --- | --- | --- |
| **Python 3.11+**, 3.14 recommended | Yes | CI tests Exoma on Python 3.14 only; other versions from 3.11 on are accepted but not tested. On Windows, `pip install exoma` of 1.4.4 or older fails under Python 3.15 ([troubleshooting](#when-something-is-wrong)). The runtime needs no third-party packages. An older Python is refused with a message naming the version found and how to reinstall under a supported one. Optional browser verification uses Playwright (the `e2e` extra) |
| **uv**, **pipx**, or **pip** | Yes | To install the `exoma` package. `uv tool install` and `pipx install` keep it in its own environment; on Linux and macOS prefer one of them, since a distribution-managed Python refuses `pip install` (PEP 668) |
| **A secondary-agent CLI** | Yes | `codex` (reference setup), `opencode` (default with a stricter read boundary), `agy`, `claude` (Claude Code), or `omp`, on `PATH`. Each workflow release names a baseline CLI release; `/.doctor` names it when yours differs ([provider releases](reference.md#provider-releases)) |
| **git** | Recommended | Used by `sweep`, `syntax` verify mode, and the workspace guard |
| **bash** | Yes | Hooks and the `.workflow/` runner are bash scripts on every OS. On Windows that is Git Bash, from Git for Windows; the installer finds it next to `git.exe` and refuses to install without it |
| **Claude Code**, **Agy**, **Codex**, **OpenCode**, or **OMP** | Recommended | The primary agent's host; name it with `exoma install <host>` ([hosts](reference.md#hosts)) |

The reference setup uses Claude Code as host and Codex as second agent. Choose OpenCode
when the second agent must be prevented from reading project secret files. Host and
second-agent choices are independent; Claude Code, Agy, Codex, OpenCode, or OMP can serve in either role.
When OMP is the second agent, its read-only tool allowlist
is **not an OS or network sandbox**: accessible secrets, files outside the project, URLs,
archives and databases remain readable, and the CLI receives the full environment.

## Install on a machine (once)

### 1. Install the package

```bash
uv tool install --python 3.14 exoma   # or: pipx install exoma   (or: pip install exoma)
exoma --version
```

`--python 3.14` selects the version CI tests; uv downloads it when it is missing. `pipx` and `pip`
use the Python they run under.

`exoma` is the CLI; `python -m exoma` is the same entry point.

On Linux and macOS, use uv or pipx. The Python that Debian, Ubuntu, or Homebrew ship is
"externally managed" (PEP 668): `pip install exoma` into it fails with
`externally-managed-environment`, and so would `exoma update` on such an install. pipx and uv
each give Exoma its own environment, and `exoma update` upgrades through whichever of them
built it. pip remains fine inside a virtual environment you manage yourself.

For `/.verify-browser`, run `exoma install --with-e2e` (next step). It adds the pinned
Playwright through the manager of Exoma's environment (`uv pip`, `pipx inject`, or pip) and
downloads Chromium, and exits nonzero with the command to run when either step fails. With uv,
`uv tool install "exoma[e2e]"` (or `uv tool install --reinstall --with playwright==<pin> exoma`)
keeps Playwright across `uv tool upgrade`; with pipx, `pipx inject` already does.

When you run `exoma update` in a uv tool that includes Playwright, the new Exoma
installer checks regular Chromium and launches its headless shell. It downloads the
browser for the Playwright version selected by uv if the executable is missing.
Set `PLAYWRIGHT_BROWSERS_PATH` to the same absolute location for updates and browser
verification when using a custom shared cache. Core-only installations skip this step.

Running `uv tool upgrade exoma` directly skips Exoma's refresh. If Chromium is missing
afterward, use the Python executable from the Exoma tool environment to run
`-I -m playwright install chromium`. This preserves the resolved Playwright version.
If uv removed an older `uv pip` injection and the tool has no Playwright requirement,
use `exoma install --with-e2e` to restore Exoma's pinned package and Chromium.

### 2. Install for your host

```bash
exoma install claude --dry-run      # optional: prints every change, writes nothing
exoma install claude                 # or agy, codex, opencode, omp, all
```

An install writes; `--dry-run` previews it. Then pick how the workflow switches on:

| You want | Install with |
| --- | --- |
| The workflow as the default way of working: plain requests are routed to commands | `exoma install <host> --auto-intent` |
| Your own setup untouched until you type a `/.<command>` | `exoma install <host> --only-command` |

On a terminal the installer asks once which secondary agent every chosen host should use and
lists the models that agent's CLI offers now; `--provider`/`--model` skip the question. One
project can switch later with `/.provider`. If unsure, choose
opencode, the only provider that also denies secret-file reads ([Security](security.md)). The host, the mode and each
host's second agent are remembered for later upgrades; run the other flag to switch. The browser
extra for `/.verify-browser` is installed only with `--with-e2e`.

**Using OMP for both roles?** Run `exoma install omp`, choose OMP as the secondary agent,
then select a model. If the catalog is empty, type a configured `provider/model` selector.
For a non-interactive install, copy a `selector` from the first command into the second:

```bash
omp models --json --no-extensions
exoma install omp --provider omp --model '<provider/model>' --no-input
```

Restart OMP in the same profile. In the project, run `/skill:exoma-init`, then
`/skill:exoma-doctor`. To change an existing project's model without reinstalling, use
`/skill:exoma-provider omp <provider/model>` or `bash .workflow/run.sh provider --task 'omp|<provider/model>'`.
To keep Claude Code as host, replace `install omp` with `install claude` and use `/.provider` instead.
The [reference](reference.md#provider-model-catalog) covers discovery, effort and route
selection; the [security boundary](security.md#what-each-provider-enforces) remains the
same when the model changes.

Choosing Codex as a host (`exoma install codex`, the terminal menu, or `all`) also installs
the Exoma authorization context in `auto_review.policy`, alongside the contract,
skills, instructions and hooks. No extra flag or context prompt is needed; noninteractive
updates use the same default. An explicit `--no-codex-auto-review-context` opt-out is
remembered; `--codex-auto-review-context` clears it. Old boolean-only `false` states migrate
to the automatic default. See [compatibility and migration](reference.md#codex-auto-review-context).
Review and trust the installed Codex hooks with `/hooks` before using the host gates.

After installing for OpenCode, restart it: it loads Exoma's plugin at startup.

> **Do not skip this step.** It installs the skills, the hooks and the secondary agent's own
> configuration. For `opencode` that includes the permission block: without it, `opencode` runs
> without write restrictions. `codex` and `claude` are kept from writing on every call either
> way (for `codex`, unless you change the sandbox through `CODEX_SANDBOX`), and `agy` is not kept from writing at all ([Security](security.md)).

Pick command-only if you already rely on your own CLAUDE.md, or share the machine's Claude
Code with work unrelated to this workflow. Either way, the secondary agent's instructions
apply only to calls the workflow makes; using codex or opencode directly is unaffected.

## Enable it in a project (once per project, per person)

Open the primary agent you installed in the project and run
the host's init skill:

```text
/.init
```

In Codex, invoke `$exoma-init` instead; in OpenCode, `/exoma-init`. The readiness check below is
`$exoma-doctor` in Codex and `/exoma-doctor` in OpenCode.
For [OMP](reference.md#omp-host), restart the profile where you installed Exoma, then use
`/skill:exoma-init` and `/skill:exoma-doctor`. The extension must be loaded for host gates to run.

It creates `.workflow/` in the project: config overrides, the provider selection, the entry
scripts (`run`, `inspect`, `check`), live progress in `current/` and internal data in
`data/`, plus an `opencode.json` that denies secret-file reads. `.workflow/` is added to
`.gitignore`.

If the project already has a `.workflow/` from an older release, run `/.upgrade` instead:
it refreshes the workspace and keeps its config and sessions.

Then check it:

```text
/.doctor
```

`/.doctor` must report **`READY`**. `NOT_READY` lists what to fix in `recommended_fixes`.
Warnings (an empty test allowlist for `/.verify`, an untested provider release, a leftover
header in your CLAUDE.md) do not block it, but each tells you what to change.

> **Do not commit `.workflow/`.** The generated scripts hold absolute paths from your
> machine. Each team member runs `/.init` themselves.

Without a primary agent, or from a script, the skills run the same command:
`exoma init --work-dir <project>` (and `exoma upgrade`). Name the host when it is not Claude Code,
for example `exoma init --work-dir . --host codex`.

## Update

From the project you are updating, run:

```bash
exoma update
```

This updates the installed package with `uv tool upgrade exoma` when the running Exoma is
an uv tool, `pipx upgrade exoma` when it runs from a pipx environment, or
`python -m pip install --upgrade exoma` in its current Python environment otherwise.
`--manager uv`, `--manager pipx` or `--manager pip` selects a manager explicitly; `uv` and
`pipx` are accepted only when the running Exoma belongs to that installation. When pip refuses
an externally managed Python (PEP 668), the update stops and points to pipx or uv. An Exoma
installed with `pip install --user` into a system Python cannot update itself: the update stops
before changing anything and prints the commands to run instead. The update
stays in the running Python: under Python 3.10 the package manager cannot install a release
that requires 3.11+, and what it reports instead depends on the manager. Moving to such a
release means installing Exoma under Python 3.11+ (see the troubleshooting table below). The command then runs
the **new** Exoma process to refresh the global host configuration. If cwd is inside a
project with `.workflow/`, it upgrades that workspace too. It runs `exoma install --check`
last. The operation observer returns a nonzero status when any step fails. Without `.workflow/`, no workspace
is created. A missing, unreadable, or malformed workspace `config.json` is reported before
the package is changed. Global configuration keeps the last host, mode, and provider choices.

A configured workspace can be found from a subdirectory. A bare `.workflow/` in
an unrelated ancestor such as the home directory is ignored. Running directly
at an incomplete workspace root still reports its missing configuration.
`exoma upgrade` refreshes an existing workspace and requires its `.workflow/`.

If job ownership blocks an update, run `exoma jobs clean-stale` to retire
confirmed stale jobs, then check the reported `update_blockers` count.
`--dry-run` previews the totals. When an older installation cannot update to
obtain the new cleaner, use a temporary copy of the released cleaner with the
same user and Exoma store. For example, after v1.2.3 is published:

```sh
uvx --from exoma==1.2.3 exoma jobs clean-stale
exoma update
```

Run the older updater from a directory outside any bare ancestor `.workflow/`
if it diagnoses a missing workspace configuration there.

`exoma update` uses the same asynchronous handoff on Windows, Linux and macOS.
A verified Python runtime and immutable worker snapshot outside the target installation
own one operation: preflight/reservation, READY/COMMIT/ACCEPTED, caller exit, package,
fresh-target import/version probe, install, check, and terminal journal. The update lock
spans cwd and storage overrides. New delegated jobs are refused while update admission is
reserved; the owning installer can refresh its workspace without blocking itself.

Launch exit **3 means accepted/running, not complete**, with an operation ID and
`completed:false`. This replaces both Windows acceptance-0 and POSIX synchronous update.
Use the printed `observer_argv` with its external runtime and copied snapshot to wait
for completion without reopening the target executable. `cancel_argv` records an explicit
cancellation request; interrupting observation merely stops observing. Terminal observer
codes are 0 succeeded, 1 failed, 4 unknown, and 130 confirmed cancellation; arguments use 2.
After replacement, `exoma update --status` reads the last admitted operation offline.
An attempt refused before admission is kept apart, in `last_refusal.json` (`refused_at`,
`installed`, `manager`, `reason`, `next_steps`), until a later update is accepted or another
version is installed: `--status` adds it as
`last_refusal` to an admitted operation's result, or reports it alone with
`status_scope: last_refused_attempt` and exit 4 when no update was ever admitted.
Unacknowledged COMMIT, stale helpers and cleanup-pending state must not imply success.
Never replay an uncertain package stage automatically.

Only native lifecycle primitives differ. Windows pins process generations and launcher
ancestry, requires the helper outside inherited Job Objects, and creates manager children
atomically in its own kill-on-close job. Runtime discovery re-probes the native executable
image so a uv/Python redirector is not mistaken for an independent interpreter. Remaining
job membership refuses before mutation. POSIX uses native file ownership locks, process
identities, isolated stage groups and a control-pipe guardian that retains the lock.
Linux adopts and reaps orphaned descendants, including children in another session.
macOS refuses to confirm cleanup if new processes cannot be attributed safely; it does
not kill unrelated processes. A durable installation claim blocks later updates across
storage overrides when a guardian acknowledgment is missing or cleanup is uncertain.
The reported `recovery_argv` requires a dead supervisor and a durable cleanup receipt,
or a changed native boot generation; dead leaders alone never prove descendant cleanup.
Session detachment does not
escape arbitrary cgroup/container termination. Neither platform changes host job limits.
If no independent runtime can be proved, finish/exit Exoma and use its manager manually.

`--check` queries the installed
distribution and latest non-yanked stable public release; exit 0 means the query succeeded,
including when a newer release exists. Unsupported version formats and checkout shadowing
are explicitly unknown. A non-yanked public post-release or other unsupported format
makes `latest_public` unknown; `latest_supported_stable` is only the newest comparable
numeric release. Recognized alpha/beta/rc/dev previews are excluded from stable results.
It does not resolve uv constraints, custom indexes or Python
compatibility, so it cannot promise that the public release is installable. The flags
are mutually exclusive; neither runs an installer or writes update state.

The shared updater journals preflight and each stage; stage output is written to the
reported log directory. Journal heartbeats show liveness, not useful work progress. Each package, refresh
and check step has its own 900-second deadline. For a slow connection or workspace, set
a larger positive finite limit, for example:

```bash
exoma update --timeout 1800
```

Output and heartbeat messages do not reset that deadline. uv manager detection has a
separate 10-second deadline; if it times out, update stops without falling back to pip.
Optional dependency installation reports the detection timeout explicitly and does not
suggest pip setup from an inconclusive result.
These deadlines cover the child processes, not the total command or filesystem preflight.
On timeout, Exoma attempts to stop the process tree and skips later steps. Cleanup may
take additional time and is best-effort where OS permissions or Windows job assignment
prevent descendant access. Explicit observer cancellation returns 130 only after confirmed
cleanup. Ctrl+C while observing detaches the observer and leaves the update running.
Children receive no interactive input; update retains the stored installer choices.
The Windows helper redirects stage output to separate logs and records a heartbeat in
atomic state. It has separate bounded handoff/caller-exit waits; `--timeout` applies to
each subsequent child stage. Child processes enter a worker-owned kill-on-close job
before executing. Ctrl+C before COMMIT cancels the request. After COMMIT the helper may
continue, even if the caller has not yet observed ACCEPTED; that interval is an unknown
handoff outcome. After observed acceptance the independent helper continues.
Lost acknowledgment after commit means an unknown outcome,
so inspect state before retrying. Failed or interrupted package operations are never
automatically replayed from the journal.

If install or check fails after the package step, update reports that the result is incomplete.
It names any new install receipt and the exact command to undo that receipt's global writes.
Repair the reported error, then rerun `exoma install` and `exoma install --check`.
Workspace migration is outside the global receipt; use `exoma upgrade --work-dir <project>`
if the workspace still needs recovery. The package manager step is not automatically reversed.

The manual sequence remains available: update the package with its manager, then run
`exoma install` from the project to refresh the global configuration and that
workspace in one pass. Use `exoma upgrade --work-dir <project>` when only the workspace
needs refreshing.

If an older updater hangs, first stop it and confirm its package-manager child has exited
before starting another upgrade. Run the manager directly for that installation, for example:

```bash
uv tool upgrade exoma --verbose     # uv installation; pipx installations use pipx upgrade exoma
exoma --version
exoma install --no-input
exoma install --check
```

For a pip installation, use its own Python with `-m pip install --upgrade exoma` instead.
An interrupted package command can leave package state uncertain; inspect its output and
installed version before retrying. A newly installed updater supervises the next invocation:
the invocation that upgraded it still runs the old parent code.

In every other project, open the primary agent and run `/.upgrade`. It refuses while a delegated
   command is running in that project; wait for it to finish. Do not skip it: the skills of a new
   release can call the runner in a form an older `.workflow/run.sh` does not read (0.3.0 moved
   it to named options), and every workflow command fails in that project until it is upgraded.

Run `/.doctor` in each project. `NEEDS_UPGRADE` or `run_script_drift` means that project's upgrade was
   missed there; a provider warning names the CLI release this workflow version was tested
   on. `exoma install --update-providers` brings an npm-installed codex or
   opencode to that release; anything else is reported, not changed
   ([provider releases](reference.md#provider-releases)).

Read the release notes ([CHANGELOG](../CHANGELOG.md)) before step 2: a release can change
behavior you rely on, and the notes say what to set afterwards.

## Undo

- **The last install went wrong:** `exoma install --rollback` (dry run), then
  `--rollback --apply`. It refuses if a file changed since the install, instead of
  overwriting your edits.
- **Remove the workflow:** `exoma install --uninstall` (dry run), then
  `--uninstall --apply`. It removes the workflow's block from each instruction file and keeps
  your text, removes only the files it installed and you did not edit, and takes its hooks
  and status line out of `settings.json`. The Agy host's two files are receipted like any
  other install write, so `--rollback` restores them. An uninstall can itself be rolled back. Project
  `.workflow/` folders and the per-user data directory (job records and the secondary-agent
  seed, see [workspace layout](reference.md#workspace-layout)) are left for you to remove,
  then `uv tool uninstall exoma` (or `pip uninstall exoma`).

## When something is wrong

| Symptom | Likely cause | Action |
| --- | --- | --- |
| `/.doctor` reports `NOT_READY` / `run_script_drift`, or a command fails with `argument --prompt/-p: expected one argument` | Tool updated, workspace scripts not | `/.upgrade` in that project |
| `/.doctor` reports bundle drift | The package was updated, the global install was not | `exoma install` |
| Provider not found | The agent CLI is not on `PATH` | Install it, then check `<cli> --version` |
| Delegated calls fail after a provider update | The provider release broke something | Pin it back to the release `/.doctor` names ([provider releases](reference.md#provider-releases)) |
| Commands fail after reinstalling Exoma or changing Python | Baked absolute paths are stale | `/.upgrade` in that project |
| `Exoma needs Python 3.11 or newer`, or `/.doctor` reports a pinned interpreter older than 3.11 | Exoma or its pin is still under Python 3.10 | Install Exoma under Python 3.11+ (e.g. `uv tool install --python 3.11 exoma`), run `exoma install` from it, then `/.upgrade` in each project |
| `pip install exoma` stops with `Blocked import of 'encodings.cp437'` | pip on Windows under Python 3.15 cannot install the package files of Exoma 1.4.4 and older (seen with Python 3.15.3 and pip 26.3 and 26.3.1) | Install a newer Exoma release, use `uv tool install --python 3.14 exoma`, or run pip or pipx under Python 3.14 |
| `exoma install` refuses a CLAUDE.md or AGENTS.md | Its workflow markers do not pair up | Fix or remove the broken marker lines by hand, then re-run |

More: [troubleshooting](team-guide/troubleshooting.md).

## Good practice

- Read the dry run every time; the installer writes configuration every project reads.
- Run `exoma install --check` after an upgrade, and `/.doctor` in a project before
  relying on it.
- Keep your own rules outside the workflow's markers; anything inside is replaced on the
  next install.
- One install per machine. Exoma and agent-workflow install hooks and skills under the same
  names in `~/.claude`; whichever installed last owns them.
- Tell each project which test commands `/.verify` may run (`commands.verify_test_commands`
  in `.workflow/config.json`). Verify runs only targeted tests (a test file or a filter);
  list commands that take no target, such as a typecheck or lint, in
  `commands.verify_untargeted_commands`. A full suite stays yours to run
  ([reference](reference.md#workflowconfigjson)).
- An empty allowlist means no tests run, not that verification must fail. If no test applies,
  a [review-only pass](reference.md#mode-verify) requires actual review checks and an explicit
  `verify/tests.json` request with `commands: []` and a one-line reason. The request itself
  does not count as a check. A missing or invalid request leaves verification incomplete.
- Keep the secondary agent on the release this workflow version was tested with.
- To see what the workflow does for you over weeks of use:
  [measure your use](team-guide/measure-your-use.md).
