<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dammar01/Exoma/main/docs/assets/banner-dark.svg">
  <img src="https://raw.githubusercontent.com/dammar01/Exoma/main/docs/assets/banner.svg" alt="Exoma: open-source infrastructure designed to make AI coding workflows more effective through persistent knowledge, governed execution, and evidence-backed verification. You work with your coding agent; Exoma sits between it and a second agent." width="900">
</picture>

# Exoma

**Open-source infrastructure designed to make AI coding workflows more effective through
persistent knowledge, governed execution, and evidence-backed verification.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/dammar01/Exoma/blob/main/LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen.svg)](https://github.com/dammar01/Exoma/blob/main/docs/installation.md#requirements)
[![PyPI](https://img.shields.io/badge/pip-exoma-blue.svg)](https://pypi.org/project/exoma/)
[![Version](https://img.shields.io/badge/version-1.4.5-informational.svg)](https://github.com/dammar01/Exoma/blob/main/CHANGELOG.md)

**[Quick start](#quick-start)** · [When to use it](https://github.com/dammar01/Exoma/blob/main/docs/team-guide/when-to-use.md) · [Docs](https://github.com/dammar01/Exoma/blob/main/docs/README.md)

</div>

Keep the coding agent you already use. Exoma works around **Claude Code**, **Codex**,
**OpenCode**, and **Agy**.

## What you get

- **Less starting from zero.** Project facts and earlier evidence can be reused in later tasks.
- **Work within boundaries.** You approve the plan and its scope before the agent carries it out.
  While it runs, supported file-write tools are refused outside that scope.
- **Evidence, not just "done".** Findings cite `file:line` so you can check them, and *planned*,
  *implemented*, and *verified* stay separate.

Exoma also lowers the second agent's stated confidence when its citations do not check out. From
a real analysis of this repository:

```text
confidence_reported:   high      (what the second agent said)
confidence:            medium    (after Exoma's check)
confidence_capped_by:  2 of 135 cited anchors could not be verified in this project
```

## Quick start

You need Python 3.11+ (3.14 recommended), bash (Git Bash on Windows), a supported coding agent, and a second-agent
CLI that is signed in and has quota: `codex`, `opencode`, `agy`, or `claude`. For Claude Code:

```bash
uv tool install exoma                           # or: pipx install exoma
exoma install claude --only-command --dry-run   # preview every change
exoma install claude --only-command             # requests are routed only when you type a command
```

The installer changes your agent's **global** configuration, including hooks that stay registered
in every project. In projects you initialize, some safety gates stay on without a command: edits
outside the project and unrequested commits are refused. The installer keeps backups of the files
it changes. Read
[what changes and how to undo it](https://github.com/dammar01/Exoma/blob/main/docs/installation.md)
first; the same page covers the other agents.

Then open your project in Claude Code:

```text
/.init
/.doctor
/.explore where is the authentication logic?
```

The second agent searches the code, and your agent answers with source locations. Expect this to
take from under a minute to several minutes.

When you want a change, continue with:

```text
/.plan add rate limiting to the login endpoint
/.execute -y      approve the plan and its scope
/.verify          check the result
```

`/.verify` runs only the test commands you allow, so
[set them first](https://github.com/dammar01/Exoma/blob/main/docs/installation.md).

## When it helps

Use Exoma for unfamiliar code, cross-module changes, and work that needs review. For a small edit
you can already point to, use your agent directly.

In small paired runs on one repository, the main agent read less code itself, but total cost was
usually higher. Longer runs ended sooner with Exoma because it leaves the full test suite to you;
without test time it took longer. In one staged session where Exoma's questions went unanswered,
only 1 of 3 runs was accepted, against 3 of 3 without Exoma. These are early results, not a general
claim: see the [figures and limits](https://github.com/dammar01/Exoma/blob/main/docs/evaluation/metrics.md#context-cost-time-and-evidence).

Exoma does not guarantee correct code. You keep the final review.

## Learn more

- **Use it:** [getting started](https://github.com/dammar01/Exoma/blob/main/docs/team-guide/getting-started.md) · [examples](https://github.com/dammar01/Exoma/blob/main/docs/team-guide/examples.md)
- **Understand it:** [architecture](https://github.com/dammar01/Exoma/blob/main/docs/architecture/README.md) · [philosophy](https://github.com/dammar01/Exoma/blob/main/docs/philosophy.md) · [reference](https://github.com/dammar01/Exoma/blob/main/docs/reference.md)
- **Check the limits:** [security](https://github.com/dammar01/Exoma/blob/main/docs/security.md) · [limitations](https://github.com/dammar01/Exoma/blob/main/docs/limitations.md)
- **Take part:** [contributing](https://github.com/dammar01/Exoma/blob/main/CONTRIBUTING.md) · [research in agent-workflow](https://github.com/dammar01/agent-workflow)

Apache License 2.0. See [LICENSE](https://github.com/dammar01/Exoma/blob/main/LICENSE).
