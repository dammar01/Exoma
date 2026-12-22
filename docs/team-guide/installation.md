# Installation

The steps (requirements, install, per-project setup, updating, uninstalling) are in the
[installation guide](../installation.md), which also lists what the installer changes on
your machine. This page covers the decisions it asks of you.

## Choose the host: Claude Code, Agy, Codex, OpenCode, OMP, or all

The host is the CLI you talk to. Name it when you install — `exoma install claude`,
`exoma install opencode`, and so on — or run plain `exoma install` from a terminal and it asks.
Its host files go only to the host you pick, and later upgrades keep that choice; the
second-agent provider bundles are installed for every provider regardless of host. Pick the one you
actually work in. Choose `all` if you use several: each gets its own files and can work side by
side. Dropping one later takes Exoma's files back out of it
([reference, Host choice](../reference.md#detail-host-choice)).

After installing for OpenCode, restart it: it loads Exoma's plugin only when it starts.
For [OMP](../reference.md#omp-host), restart the same profile and run `/skill:exoma-init`
in the project. The extension runs the checks; the skills alone do not.

## Choose the second agent

The installer asks once which second agent to delegate to, and lists the models that agent's
CLI offers right now. The answer applies to every host you install. A project starts from it
when `/.init` runs; `/.provider` changes it for one project later, for example to let one
project delegate to Claude Code while the rest use Codex.

If unsure, choose opencode: it is the only second agent that cannot read the project's secret
files. Codex, Agy and Claude Code can read every file in the project; Claude Code and Codex
cannot write, Agy can.

The browser extra for `/.verify-browser` is never installed unless you ask for it
([reference, Installer details](../reference.md#installer-details)).

With Agy, the installer also adds two narrow permission rules (one script, one data directory)
so the workflow's runner does not stop for approval on every call. They apply to all your Agy
sessions, and only those two are ever removed again. If you would rather approve each call,
turn them off when installing; the choice is kept
([reference, Installer details](../reference.md#installer-details)). The rules do not lift Agy's sandbox:
on Windows the runner only works with the sandbox bypassed, and the workflow's instructions tell
Agy to do that for the runner call alone. After installing for Agy, open it in a project and run
`/.doctor`: in Agy it also checks that the session itself is wired.

## Choose a mode: always on, or only when called

This setting applies across all hosts: it
controls whether Exoma's rules and intent gating are active on every turn or only when you
invoke a workflow command ([reference, Hosts](../reference.md#hosts)).

| | Auto-intent (default) | Command-only |
| --- | --- | --- |
| How you start a workflow command | Plain language ("where is…", "why does…") or `/.<command>` | `/.<command>` only (`$exoma-<command>` in Codex, `/exoma-<command>` in OpenCode, `/skill:exoma-<command>` in OMP) |
| Ordinary chat | Follows the workflow's rules (style, output format, next-step hints) | Follows **your own** instructions; the workflow stays out of it |
| Evidence gate | Enforced by a hook as well as by the instructions | Enforced the same way once you call a delegated command |
| Good for | People who use the workflow for most coding work | People with their own host setup who want the workflow as a tool they pick up |

Pick command-only if you already have host instructions you rely on, or if you share the
machine's CLI with work that has nothing to do with this workflow. You can switch at any time;
the installer remembers your choice across upgrades. The two install lines are in the
[installation guide](../installation.md#2-install-for-your-host).

The secondary agent's instructions apply only to delegated calls Exoma makes; using `codex`,
`opencode`, `agy`, or `claude` directly outside Exoma host integration is unaffected.

## Which secondary agent

`opencode` is the only provider whose secret-file read boundary is enforced; `codex`, `agy`,
and `claude` are trusted providers that can read every file in the project, `.env` included.
If unsure, choose `opencode`.
Details: [security](../security.md).
