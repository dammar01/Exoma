# Troubleshooting

## Setup and runtime errors

Start with `doctor` (`/.doctor`, or the runner call in the [reference](../reference.md#command)) and
read its recommended fixes. The common cases are in the [installation
guide](../installation.md#when-something-is-wrong); commands and their options are in the
[reference](../reference.md#command).

| Symptom | What to do |
| --- | --- |
| A warning that `.workflow` was built by an older tool version | Run `upgrade` for that project |
| The provider CLI is not found | Install it and make sure it is on `PATH` |
| codex on Windows fails with `sandbox_unavailable` | Codex's own Windows sandbox would not start. Start a new session (`/clear`) and repeat the request; if new sessions fail too, update codex and run `codex` once by itself to approve its sandbox setup; meanwhile switch the secondary agent with `/.provider`. The error's next action lists these steps, and `doctor` shows the codex version to quote in a bug report ([reference](../reference.md)) |
| A delegated call fails with `network_denied` (`os error 10013`) | The secondary agent was refused the network, usually because Codex is your main agent and its sandbox has network off. Approve the runner call when Codex asks to run it outside the sandbox (approve the suggested rule so it asks only once); Codex's approval policy must allow it to ask. Without a sandboxed main agent, check a firewall or proxy ([reference](../reference.md)) |
| Commands fail after you moved the tool checkout | Run `upgrade` from the new location |
| In Agy, `/.<command>` does nothing, the runner asks for approval every time, or it fails with `No such file or directory`, `NtCreateDirectoryObject` or `Access is denied` | Run `/.doctor` in Agy: it names the missing file and the part Agy did not load. A missing skill or hook means the install did not include Agy; install again choosing Agy. A prompt every time means Agy's permission rules were turned off at install; turn them back on with the installer option. What doctor reports, where hook errors are logged: [reference, Hosts](../reference.md#hosts); the installer options: [Installer details](../reference.md#installer-details) |
| In Agy on Windows, a runner call exits 1 with no output at all, or doctor reports `provider config unreadable` | The runner ran inside Agy's sandbox, which stops Git Bash before the script starts and denies the home directory. Run the runner call with the sandbox bypassed (`BypassSandbox`); the permission rules approve the call but do not lift the sandbox ([reference, Hosts](../reference.md#hosts)) |
| The runner answers `no session for '<command>'` or `usage: run.sh ...` | The call did not name its session, or a shell dropped an empty argument. Name the session and leave the task out when there is none; the exact call form is in the [reference, Daily usage](../reference.md#daily-usage) |
| Empty-looking `.lock` files in `.workflow/data` | `evidence.jsonl.lock` and the `.guard`/`.reclaim` files hold one invisible byte and stay between uses: normal. Other lock files are removed on release, so an empty one left behind is a writer that crashed and is reclaimed later. Do not delete any while something runs ([which ones and why](../runtime-contracts.md)) |

## "PROXY FAILED" (before v0.2.0: "PROXY GAGAL")

The primary agent stops and asks before doing anything else when the secondary agent returns no
usable evidence (an error, empty output, or a refusal instead of findings). This is
deliberate: it will not quietly fall back to reading the code itself. Answer `yes` to
continue locally without the secondary agent, or `no` to stop and fix the provider first.

## "EXECUTION GATE" / an edit or commit was blocked

The approval rules are checked by host hooks (Claude Code, Agy, Codex, or OpenCode), not
only asked of the agent. A block
means one of three things: the agent tried to edit a file its approved plan does not list,
to write into another project, or to commit in a turn where you did not ask for a commit.
The message says which. The usual fix is a revised plan and a new `/.execute -y`, or asking
for the commit yourself. A project can soften the enforcement or allow writes to named
paths outside it; the settings are in the
[configuration reference](../reference.md#workflowconfigjson). A "STATUS GUARD" note warns on
Claude Code and Codex (and triggers one continuation check on Agy) when `[EXECUTION RESULT]`
claims completion while `verification: not_run`.

## It is slow

It is slow because the secondary agent reads the code. That is the work you are delegating,
not overhead around it. What you can do:

**Measure first.** Your own numbers are better than anyone's estimate. The `report` command
summarizes how long delegated calls took in your project (mean, median, and how many calls
were not measured); per-call detail is kept in the workspace too. How to run it and where
the per-call files live: [reference, command table](../reference.md#command) and
[workspace layout](../reference.md#workspace-layout).

**Then reduce it:**

- **Skip the workflow for small tasks.** See [when-to-use.md](when-to-use.md). This avoids
  unnecessary delegation latency and provider calls when you already know the exact change.
- **Keep verify's tests targeted.** Verify no longer lets the secondary agent run your test
  suite: the primary agent picks the tests that cover the change and the runtime runs only those.
  Tell the project which test commands may run (an allowlist in the project's workflow
  config, see [reference, Verify mode](../reference.md#verify-mode)); without it no test runs and
  verify reports the tests as not run.
- **Do something else while it runs.** A delegated call runs as a background job, and
  the primary agent hands control back to you while it works. You cannot continue *that* line of
  reasoning until the result arrives, but you can review, write, or start another task.
- **Use the local commands.** `sweep` and `doctor` never call the secondary agent.
- **Scope the request.** "How does checkout validate addresses" finishes sooner than "explain
  checkout".
- **Let reuse work.** A repeated question can be answered from stored evidence. A follow-up in
  the same session (analyze, then plan) starts from what the earlier command found, as long as
  no file or branch changed in between. So ask related questions before you start editing.
  Forcing a fresh session turns both off; do it only when you know the earlier evidence is
  stale. The option is in the [CLI reference](../reference.md#direct-cli).
- **Slow right after an implementing turn, on a large project?** That used to be the graph
  refresh running inside the turn. It now runs in the background, so the turn ends first
  and the graph catches up a little later; the `report` command shows what each refresh
  cost. How it works: [Graphify in the reference](../reference.md#graphify).
- **Use the quick verify mode when parsing is all you need.** A project can switch
  `/.verify` to parse checks only, without the secondary agent. It is much faster, but it
  proves only that files parse — **not** that the behavior is correct. The setting and what
  each mode checks: [verify modes in the reference](../reference.md#verify-mode).

If a task is worth delegating but still too slow to be practical, say so in an issue: that
feedback is worth more than a workaround.

## "It feels the same as the normal agent"

Usually a sign that the request was procedural: you had already decided the steps, so there
was nothing left for the workflow to discover. Try the same task with an objective-oriented
request — [task-framing.md](task-framing.md), and the side-by-side in
[examples.md](examples.md). If it still adds nothing for that kind of task, that is a valid
result: use the agent directly for it.
