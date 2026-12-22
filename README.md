<div align="center">

<img src="https://raw.githubusercontent.com/dammar01/Exoma/main/docs/assets/banner.svg" alt="Exoma — Evidence-Governed Problem-Solving Environment for AI coding agents. Make coding agents accountable, not just capable. Five principles: Problem-Solving First, Context over Prescription, Evidence over Expectation, Effective Coordination, and Cognitive Extension." width="900">

# Exoma

**Evidence-governed problem-solving environment for AI coding agents.**

*Make coding agents accountable, not just capable.*

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen.svg)](docs/installation.md#requirements)
[![PyPI](https://img.shields.io/badge/pip-exoma-blue.svg)](docs/installation.md)
[![Version](https://img.shields.io/badge/version-1.4.3-informational.svg)](CHANGELOG.md)

**[Quick start](#quick-start)** · [Philosophy](docs/philosophy.md) · [Architecture](docs/architecture/README.md) · [Contributing](CONTRIBUTING.md) · [Docs](docs/README.md)

</div>

---

## Why Exoma?

When working on real repositories, coding agents often fail in predictable ways:

- They declare work "done" when tests were skipped, requirements remain unmet, or regressions slipped in.
- They edit files outside the agreed task scope.
- Developers end up manually re-checking almost everything the agent read, changed, and claimed.
- Agents guess conventions instead of grounding decisions in the actual codebase, and investigation context is lost across sessions.

**Exoma** is a zero-dependency Python runtime and CLI (`exoma`) that wraps your primary coding agent
(**Claude Code**, **Agy**, **Codex**, or **OpenCode**) with deterministic governance. It delegates
broad repository exploration to a secondary agent in a separate context, checks cited `file:line`
anchors, enforces plan/approval/scope boundaries, and separates agent completion claims from
runtime-backed verification evidence.

Exoma does not guarantee that a coding agent is always right. It makes the agent's work
**inspectable, bounded, traceable, and accountable**.

> **Give agents the context to solve, not the answer to repeat.**

### Four core values

1. **"Done" requires evidence, not an agent's claim.** Runtime verification tracks allowlisted test
   execution, finding continuity across rounds (`[FOLLOWUP]`), coverage gaps, and derived verdicts
   (`planned` ≠ `implemented` ≠ `verified`), while developers keep final acceptance authority.
2. **Changes stay within inspectable boundaries.** Execution scope (`plan-record` / `execute-begin` /
   `execute-end`), Git tree snapshots, `outside_scope` detection, and host file-write gates check
   boundaries in the runtime rather than relying on prompt instructions alone (supported by
   verification, since in-scope edits can still break behavior).
3. **Developers remain decision-makers, not process babysitters.** Exoma manages investigation
   delegation, test runs, and structured evidence so developers focus on goals, constraints,
   blocking `open_questions`, evidence review, and acceptance decisions.
4. **Agents work from repository context, not generic assumptions.** Delegated exploration,
   certified `file:line` anchors, anchored project facts, and promoted project knowledge ground
   decisions in the actual codebase (provenance shows where a claim came from; human/primary-agent
   evaluation still verifies its interpretation).

---

## Who is Exoma for?

Exoma is not meant for every developer or trivial edit — small, localized changes are faster directly
with your coding agent ([when to use](docs/team-guide/when-to-use.md)). Exoma is most useful when
complexity, risk, and verification needs require stronger control:

- Repositories with many interacting components, conventions, and cross-module dependencies.
- Teams using coding agents for cross-feature changes who need explicit approval and scope gates.
- Workflows where traceability, evidence continuity across sessions, and verifiable completion matter.

---

## How it works

<p align="center">
<img src="https://raw.githubusercontent.com/dammar01/Exoma/main/docs/assets/architecture.svg" alt="Exoma architecture. The developer briefs the primary agent (Claude Code, Agy, Codex, or OpenCode) with an objective and constraints and receives the plan, verdict, and questions back. The primary agent delegates to the Exoma runtime, which handles job, session, and lock, routing, context, and prompt, then sends a bounded task to the secondary agent. The secondary agent reads, searches, and traces the repository and returns candidate evidence; its intended role is read-only, and enforcement varies by provider. The runtime redacts it, checks the contract, shapes a digest with file:line anchors for the primary agent, and reads and writes sessions, facts, evidence, browser knowledge, usage, audit, and response artifacts in .workflow/data/ with source anchors and hashes. Evidence candidates are not ground truth." width="900">
</p>

<sub>Full verified flow, execution governance, browser pipeline, and storage boundaries: [docs/architecture](docs/architecture/README.md).</sub>

### Who owns what

| Participant | Primary authority | Role |
| --- | --- | --- |
| **Human** | Problem intent & authorization | Sets goals and constraints; approves execution (`/.execute -y`), trade-offs, and final acceptance |
| **Evidence sources** | Observable facts | Repository code, Git state, tests, browser artifacts, and project config |
| **Primary agent** | Semantic reasoning & edits | Evaluates evidence, weighs alternatives, writes code (`Claude Code`, `Agy`, `Codex`, `OpenCode`) |
| **Exoma runtime** | Deterministic governance | Routing, sessions, locks, redaction, anchor checks, scope/approval gates, test & browser execution |
| **Secondary agent** | Bounded investigation | Broad read-only repository exploration and review (`opencode`, `codex`, `agy`, `claude`); returns **evidence candidates**, not truth |

---

## Core philosophy

Exoma is grounded in five principles (explained in full in **[docs/philosophy.md](docs/philosophy.md)**):

1. **Problem-Solving First** — People define the problem and constraints; agents keep room to
   investigate, form hypotheses, and evaluate alternatives.
2. **Context over Prescription** — Govern critical boundaries (authorization, scope, security,
   verification) deterministically rather than micromanaging reasoning steps.
3. **Evidence over Expectation** — Ground claims in traceable, reviewable evidence; *experience
   should guide investigation, not replace evidence*.
4. **Effective Coordination over Unnecessary Complexity** — Coordinate agents, tools, and
   context only when the task benefits; more agents or context is not automatically better.
5. **Cognitive Extension** — Act as an external problem-solving environment (inspired by the
   *Extended Mind Thesis* and distributed cognition), without claiming human-like memory or
   cognition.

---

## What is implemented today

- **Context & knowledge support:** delegated exploration/analysis, optional Graphify file
  leads, anchored project facts (`.workflow/data/facts.jsonl`), whole-artifact evidence reuse
  (`evidence.jsonl`), and manually promoted Git-tracked project knowledge
  (`docs/project-knowledge/`, checked for validity and branch applicability).
- **Deterministic runtime & coordination:** detached async jobs with heartbeats and bounded
  recovery, per-session isolation and locks (`session-init`), provider routing across 4 hosts and 4
  secondary providers, compact `result.json` pointers, optional explicit `/.fanout` opt-in, secret
  redaction, and response-contract validation.
- **Execution & verification governance:** recorded plans (`plan-record`), user-approved
  execution scope (`execute-begin` / `execute-end` with Git tree snapshots), allowlisted
  runtime test execution with input-fingerprinted test reuse, execution-scoped `[FOLLOWUP]`
  finding tracking across verification rounds, and derived verification verdicts that keep
  *planned*, *implemented*, and *verified* distinct.
- **Browser verification & bounded experience:** `verify-browser` 3-stage pipeline (draft →
  supervised Playwright player → review), 4-origin failure classification (`app`, `harness`,
  `scenario`, `unknown`), and origin-scoped browser experience (`.workflow/data/e2e-knowledge.jsonl`,
  placeholder-only, no credentials).
- **Operational & evaluation telemetry:** `exoma report` and offline measurement tools covering
  usage/cost, verification outcomes, task streams, browser runs, and evidence/fact lifecycles.

---

## Quick start

```bash
uv tool install exoma        # or: pipx install exoma  (Python 3.11+, stdlib-only runtime)
exoma install --dry-run      # preview host/provider setup changes
exoma install                # choose primary host & secondary provider
```

Initialize inside a project (Claude Code / Agy: `/.init` & `/.doctor`; Codex: `$exoma-init` &
`$exoma-doctor`; OpenCode: `/exoma-init` & `/exoma-doctor`; or CLI with `--host <host>`, e.g.
`exoma init --work-dir . --host codex`):

```text
you:          where is the authentication logic in this project?
primary:      [INTENT] explore — location question
              (runs delegate-select, then .workflow/run.sh explore --session '<SESSION_ID>' --request '<GEN>' --task '...')
```

| Command | Type | Purpose |
| --- | --- | --- |
| `init` / `upgrade` / `doctor` / `session-init` | local | Set up `.workflow/`, refresh after updates, check readiness, register sessions |
| `sweep` / `clean` | local | Inspect working-tree changes / prune old jobs, facts, sessions |
| `explore` / `analyze` / `plan` | delegated | Map code, investigate causes, gather planning evidence (opt-in `/.fanout`) |
| `verify` / `verify-browser` | delegated | Verify changes with review + runtime tests / real Playwright run |
| `promote-*` | local | Turn verified evidence into Git-tracked `docs/project-knowledge/` |

Implementation (`/.execute -y`) stays in the primary agent and opens a scope-tracked runtime
execution. Full install, update, uninstall, and recovery steps:
[docs/installation.md](docs/installation.md) and [docs/reference.md](docs/reference.md).

---

## Limitations & evidence discipline

Exoma is not free, does not guarantee correctness, and avoids unsubstantiated claims:

- **Latency & cost:** delegated calls take seconds to minutes; localized edits are often faster
  directly ([when to use](docs/team-guide/when-to-use.md)).
- **No unverified token-saving or superiority claims:** delegating to a second agent spends
  secondary-provider tokens; Exoma does not claim net counterfactual token savings or general
  superiority over other harnesses without controlled evidence ([metrics](docs/evaluation/metrics.md),
  [why a second agent](docs/why-not-subagent.md)). In small paired runs against plain Claude Code,
  total API-equivalent cost was higher with Exoma in all but one comparison
  ([results and limits](docs/evaluation/metrics.md#companion-evidence-in-agent-workflow)).
- **Provenance ≠ semantic truth:** verified `file:line` anchors, passing runtime checks, and
  derived verdicts do not prove an implementation meets all requirements or eliminate model
  hallucinations; developers retain final review and acceptance authority.
- **Uneven host & provider enforcement:** read-only boundaries, shell-write hooks, and sandbox
  grants differ by host and provider ([Security](docs/security.md)).
- **Partial telemetry & stale persistence:** stored facts/knowledge can drift; task telemetry
  is not a complete semantic history of how a problem was solved.

Full technical list: **[docs/limitations.md](docs/limitations.md)**. Real-use cohorts, ticket
replays, and verification experiments (including negative and incomplete outcomes) are published
in [agent-workflow](https://github.com/dammar01/agent-workflow/blob/main/docs/evaluation/README.md)
([CASE-035](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-035-ticket-publication-and-held-out-replay-results.yaml),
[CASE-036](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-036-real-use-exoma.yaml),
[EXP-022](https://github.com/dammar01/agent-workflow/blob/main/docs/research/experiments/EXP-022-first-failure-at-verification-boundaries.yaml))
and [docs/evaluation/verify-followup.md](docs/evaluation/verify-followup.md).

---

## Contributing

Contributions of every kind are welcome — bug fixes, reliability improvements, tests, provider
compatibility, performance work, and documentation clarity.

- Start with **[CONTRIBUTING.md](CONTRIBUTING.md)** for repository layout, isolated local
  setup, test commands, and review expectations, and follow our **[Code of Conduct](CODE_OF_CONDUCT.md)**.
- File reproducible bugs or bounded proposals using our **[Issue templates](.github/ISSUE_TEMPLATE/config.yml)**,
  use the **[Pull Request template](.github/PULL_REQUEST_TEMPLATE.md)**, and report security issues
  privately via **[SECURITY.md](SECURITY.md)**.
- Exoma is the implementation source of truth; [agent-workflow](https://github.com/dammar01/agent-workflow)
  is its companion research and release-staging repository ([relationship policy](docs/development.md#development-and-research-relationship)).

---

## Documentation

| Document | Purpose |
| --- | --- |
| [docs/philosophy.md](docs/philosophy.md) | Core principles, participant authority, knowledge vs. task state vs. experience |
| [docs/architecture/README.md](docs/architecture/README.md) | Verified request flow, execution governance, browser pipeline, storage |
| [docs/installation.md](docs/installation.md) | Requirements, install, per-project setup, updating, uninstalling |
| [docs/team-guide/README.md](docs/team-guide/README.md) | Day-to-day usage: when to use, task framing, examples, troubleshooting |
| [docs/reference.md](docs/reference.md) | Authoritative technical reference: commands, config, jobs, hosts, sessions |
| [docs/runtime-contracts.md](docs/runtime-contracts.md) | Enforced vs. non-enforced `.workflow/config.json` contracts |
| [docs/security.md](docs/security.md) | Per-provider read/write boundaries and redaction |
| [docs/limitations.md](docs/limitations.md) | Known epistemic, host, provider, and operational limits |
| [docs/evaluation/metrics.md](docs/evaluation/metrics.md) | Implemented metric categories, versioned registry, and interpretation limits |
| [CONTRIBUTING.md](CONTRIBUTING.md) / [docs/development.md](docs/development.md) | External contribution guide and maintainer/staging workflow |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) / [SECURITY.md](SECURITY.md) | Community standards and private vulnerability disclosure policy |
| [CHANGELOG.md](CHANGELOG.md) / [RELEASE.md](RELEASE.md) | Release history and release procedure |

Full index and documentation rules: [docs/README.md](docs/README.md).

---

## License

Apache License 2.0 — see [LICENSE](LICENSE).

```text
Copyright 2026 dammar01
```
