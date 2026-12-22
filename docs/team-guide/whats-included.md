# What's included

Everything an install gives you, grouped by what you would use it for. Each entry says when to
reach for it; exact behavior is in the [reference](../reference.md#command) and the
[runtime contracts](../runtime-contracts.md).

## Commands that ask the secondary agent

These delegate the reading to the secondary agent and come back with evidence. They take
minutes and spend the secondary agent's quota.

| Command | Reach for it when | You get |
| --- | --- | --- |
| `/.explore` | you need to know where something lives or how it flows | a map: entry points, files, callers |
| `/.analyze` | you need to know why something happens, or whether a change is safe | a causal explanation with sources, no code changes |
| `/.plan` | you are about to build or change something | steps, risks, open questions, and the real alternatives |
| `/.fanout` | you explicitly opt in to parallel sub-agent fan-out for `explore`, `plan`, or `analyze` (requires `policies.subagent_fanout_enabled: true`) | sharded exploration/analysis evidence from parallel sub-agents; with `claude` as the secondary agent the slices are read one after another, because it cannot start sub-agents |
| `/.verify` | something was just changed and you want proof it is right | a verdict (pass, fail, incomplete) with evidence |
| `/.verify-browser` | the proof has to come from a real browser | a browser run reviewed by the secondary agent |

## Commands the primary agent runs itself

| Command | Reach for it when |
| --- | --- |
| `/.execute -y` | a plan is agreed and you want it implemented (the `-y` is your approval) |
| `/.sweep` | you want to see what the current changes touch before verifying or committing |
| `/.commit` | you want your changes committed: it stages them when nothing is staged (secret-looking files skipped), proposes the message, and asks before committing |
| `/.local` | the secondary agent is unavailable, or you want the primary agent to gather evidence itself |
| `/.promote` | verified findings should become shared, Git-tracked project knowledge |
| `/.memory` | a lesson should be kept in your personal notes across projects |
| `/.provider` | you want a different secondary agent, model, or reasoning effort |
| `/.doctor` | a project's workflow setup seems broken, or before relying on a new one |
| `/.init`, `/.upgrade` | setting up a project, or refreshing it after updating Exoma |
| `/.caveman` | you want shorter answers |
| `/.help` | you want the command list in the terminal |

In auto-intent mode you can ask in plain language and the primary agent picks the command; in
command-only mode you type the command (`/.<name>` in Claude Code/Agy, `$exoma-<name>` in
Codex, `/exoma-<name>` in OpenCode). A refactor is planned and executed like any other change
(`/.plan`, then `/.execute -y`); for other host-native tools, use your host's own commands.
See [installation](installation.md#choose-a-mode-always-on-or-only-when-called).

## Hooks: what runs without being asked

Claude Code runs the full hook set plus task telemetry, a graph refresh hook, and the
status line. Agy, Codex, and OpenCode run a subset covering session binding, prompt routing,
and tool/execution gates without task events, the graph refresh hook, or the status line
([reference, Hosts](../reference.md#hosts)). On every host the runtime also refreshes an existing
code graph itself after a passing verify, or after an execution that changed files when
auto-verify is off.

| Hook | What it does for you |
| --- | --- |
| Session binding | gives each session an identity, so two sessions in one project do not collide |
| Pre-flight intent gate | stops the primary agent from bulk-reading the codebase itself while a delegated command is armed, until the secondary agent's result is collected |
| Execution & commit gate | blocks supported file-write tools outside the approved plan's scope or project root, blocks `git commit` without explicit user approval, and refuses project test commands run directly in the shell while a plan is being executed |
| Status guard | warns (Claude Code, Codex) or requests one continuation check (Agy) when `[EXECUTION RESULT]` claims completion while `verification: not_run` (not registered on OpenCode) |
| Task events (Claude Code) | records which skills ran, which files were edited and which commits followed, so `report` can track task outcomes |
| Graph refresh (Claude Code) | after an implementing turn, rebuilds the code graph in the background so the next request finds the new code |
| Status line (Claude Code) | shows the secondary agent's token use and fresh-input proxy in this session |

When a hook fails internally, it fails open (skips without crashing the session); when active,
the pre-flight and execution gates intentionally block unapproved tool calls.

## Reports

`report` in a project summarises its recorded history: how often verification passes, what
delegated calls cost, how often stored evidence was reused, and how tasks ended. It reads
local files only and sends nothing anywhere. See [reference](../reference.md#direct-cli).

## Not included

The workflow does not commit, push or deploy on its own, and never writes a project's
`.workflow/` into Git.
