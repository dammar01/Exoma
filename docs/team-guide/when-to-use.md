# When to use it

You do not have to route every task through Exoma. Choose per task.

## Use the coding agent directly when

- the change is small and local,
- you already know the exact file or code path,
- it is a trivial bug fix, rename, or copy change,
- you need an answer in seconds.

## Use Exoma when

Exoma is designed for developers and teams who already use coding agents and want stronger
governance over scope, repository grounding, and verification — not as mandatory overhead for
every developer or every edit. It adds the most value when:

- the repository, or this part of it, is unfamiliar to you,
- several modules or components with shared dependencies are involved,
- the feature crosses domains (data, API, UI, jobs, permissions…),
- architectural conventions, acceptance criteria, and execution boundaries must hold,
- you are looking for a root cause and want traceable `file:line` evidence,
- work spans sessions and needs continuity of findings, scope, and verification state.

## Three modes

| Mode | You provide | What happens | Available |
| --- | --- | --- | --- |
| **Direct** | the exact change | the coding agent edits right away | yes |
| **Assisted** | an objective and constraints | the workflow explores and plans; you answer open questions and explicitly approve `/.execute`; then `/.verify` | yes — this is how Exoma works today |
| **Autonomous** | an outcome and constraints | explore, plan, implement, and verify without a checkpoint | **no** — `/.execute` always needs your explicit approval; by design |

## Benefits and costs

| Benefit | Cost |
| --- | --- |
| Broader awareness of the repository before code is written | Additional latency: a delegated call takes from under a minute to several minutes |
| Exploration happens outside your main conversation, so its context stays focused | Additional provider calls and compute |
| Findings come back as evidence with `file:line` anchors you can check | One more layer that can fail (see [troubleshooting](troubleshooting.md)) |
| Structured planning: risks, open questions, and options before implementation | More steps than a direct request |

The decision is yours to make per task: *"This change touches parts of the system I don't
know; a few extra minutes of exploration is worth it"*, or *"This is a two-line fix, I'll ask
the agent directly."* Both are correct uses.

Why the exploration goes to a separate second agent instead of one of Claude Code's own
subagents: [why-not-subagent.md](../why-not-subagent.md).

## A quick check

If you can already write the list of files you are going to change, go direct. If you
cannot, start with the workflow.

## What has been measured

Small paired runs compared plain Claude Code with Claude Code plus Exoma on Exoma's own
repository, three runs per case:

- **Analysis questions:** fewer primary-model tokens with Exoma, but a higher total cost once the
  second agent is counted.
- **Well-scoped edit plans that one prompt can finish:** more tokens, more cost and more waiting
  with Exoma, and blind quality scores within one point of each other. Go direct.
- **Multi-turn implementation:** Exoma finished in about a third of the wall time, at a higher
  cost. Both sides passed every acceptance check.
- **A staged session (analyse, plan, approve, verify, extend):** answer Exoma's clarifying
  questions. Unanswered, only one of three runs was accepted; answered, all three were, faster
  than plain Claude Code and at a higher cost.
- **Short requests:** mixed token and cost results. Exoma finished in about a third of the time
  and added fewer lines.

One repository and few runs, so treat these as hints. Figures and limits:
[Evaluation & metrics](../evaluation/metrics.md#companion-evidence-in-agent-workflow).

The advice on this page remains a set of heuristics, not measured thresholds. Known limitations of the runtime:
[limitations.md](../limitations.md).
