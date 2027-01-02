# Metrics

## Implemented metric categories

Exoma currently records operational and evaluation signals across six categories. Some figures
are versioned in the benchmark registry below (`core/audit/metrics.py`); others are
operational report or per-run metadata fields produced alongside them (`core/audit/telemetry.py`,
`core/audit/task_telemetry.py`, `core/evidence/verify_tests.py`, `core/evidence/e2e/runner.py`).

| Category | What is currently recorded | Where it appears |
| --- | --- | --- |
| **Operational metrics** | Delegated command counts (`runtime.command@1`), provider invocations (`runtime.provider_call@2`), command duration (`runtime.time_to_completion@1`), graph activity, and availability/hook diagnostics | `exoma report` (`telemetry.py`, `task_telemetry.py`) |
| **Usage & cost metrics** | Input/output token totals (`runtime.cost_tokens@1`, measured vs. estimated `token_source`), cache/reasoning splits, effort/thread breakdowns, and context proxies (`runtime.context_avoided@1`, `outcome.context_saved@2`) | `exoma report`, `measure_task_outcomes.py` |
| **Task metrics** | Session-level task event runs (`runtime.workflow_task@1`), hook diagnostics, transcript activity (`real_use.*`), and offline Git-landing outcomes (`outcome.*`) | `exoma report`, `measure_real_use.py`, `measure_task_outcomes.py` |
| **Verification metrics** | Judged acceptance (`runtime.accepted_task@1`), first-pass rate (`runtime.first_pass_correctness@1`), rework (`runtime.rework@1`), recorded security/test-suite pass rates, and per-verify test reuse/coverage (`meta.runtime_tests`) | `exoma report`, per-verify metadata |
| **Browser metrics** | Browser run and draft aggregates split by project/smoke/fake, stage usage joined by `prompt_id`, verdicts, failure origins, repeatability, and delegated-verify baseline | `exoma report` browser section (`telemetry.py`), per-run metadata |
| **Evidence & knowledge lifecycle metrics** | Whole-artifact reuse (`runtime.evidence_reuse_rate@1`), fact-store ingest/serve/drop counts (`runtime.fact_lifecycle@1`), offline fact-retrieval replay (`replay.*`), and per-run browser knowledge updates/offers | `exoma report`, `replay_facts.py`, per-run metadata |

**Scope boundary:** these telemetry streams record operational, verification, and lifecycle
signals — **not** a complete semantic history of how an agent reasoned through or solved a
problem.

## Finding continuity

Measure false closures against the original finding, independently discovered defects
against the labeled code changes, and false blocks against clean controls. Report the
number of evaluable live pairs, missing observations, times and provider-reported
tokens. Keep replay outcomes and human or reviewer judgments separately attributable.
[Two-round fixture and measurement protocol](verify-followup.md)

## Comparing risk-based test selection

Pair the same fixture and labeled defect (or clean control) on the 1.1.2 baseline
`6c0b98e42d6540717ddb818f55162ac649d6646f` and the wheel built from the final
candidate SHA. Include a bounded edit, a cross-component contract defect, and an
edit whose affected callers cannot be bounded. Hold host, provider/model, configuration,
fixture inputs and cache conditions constant. Repeat each pair in alternating order.

Record elapsed wall time from execute-begin to the final verify verdict, including
selection, queuing, provider work and tests. Report median, range, number of pairs,
fresh and reused commands, detected and missed defects, and clean controls incorrectly
blocked. An auto-off execution that stops before verify has no latency observation.
Keep release-only checks visible in the receipt. A defect caught on baseline and missed
by the candidate blocks promotion. Claim a speed improvement only for measured pairs.

The calculation contract for every benchmark figure this project reports. The registry in
`core/audit/metrics.py` is the source; this page renders it, and a test keeps the two in step.

- **Cite a figure as `<id>@<version>`**, for example `outcome.solved@1`. A change to how a metric
  is computed bumps its version; the old figure keeps meaning what it meant.
- **Same word, different ID.** "Task" is three different things here (`runtime.accepted_task`,
  `runtime.workflow_task`, `outcome.coding_task`), and so is "saved" (`runtime.context_avoided`,
  `outcome.context_saved`, and the status line's own figure). They are not interchangeable.
- **Each producer stamps its output** with a `provenance` block: registry version, the metric
  versions it computed, the tool's commit (`+dirty` when uncommitted; `null` when the install
  is not the top of its own work tree or `git status` fails, since a failed status cannot
  prove a clean tree), its parameters, and a hash over its inputs (contents only, no paths).
- **Recount:** on the machine holding the inputs only: inputs are private transcripts, usage streams and git history; the method is public, the data is not.
- **Measuring your own use.** Any user can run the offline tools over their own projects; the
  figures are theirs. `--export <file>` writes a copy that may be shared (aggregates and the
  provenance stamp). It is checked against an allowlist: values are numbers, booleans, null
  or identifier-shaped strings (`[A-Za-z0-9_.:+-]`, at most 64), keys likewise plus single
  spaces, and the fixed `recount`/`producer` texts only where the stamp writes them; anything
  else is refused naming its JSON path, never its value. A contributing project's name found
  as whole words in a value is refused too, at any length (`ui` as well as `shop-api`; `ui`
  does not match `build`). Under `per_project` and `by_project` every key must be a project
  label the tools write (`PA`, `Project AB`), so a folder name there is refused by shape. How to run them:
  [Measure your own use](../team-guide/measure-your-use.md).
- The statistics differ between producers on purpose: unifying them would change figures
  already recorded. Each metric names its convention below.

Registry version: **2**.

Availability diagnostics are separate from benchmark values. Scope-width measurements
with failed inputs expose `measurement: partial|unknown`, nullable totals, and observed
partial counts; they must not be counted as zero changes. Task-stream reports and session
exports describe invalid/missing input separately. When `.workflow/data/task-hook/diagnostics.jsonl`
is present, `telemetry.report()` includes its raw bytes in the provenance input hash while
`tasks.hook_diagnostics` summarizes only rows inside the active lookback window. Test-run
`fingerprint_reason` explains why an outcome is unbound; such an outcome remains ineligible for
reuse. These fields do not turn missing events or unavailable provider usage into measured data.

## Interpretation boundaries

These metrics describe observable runtime and transcript-derived signals. They should not
be interpreted beyond what their measurement methods establish.

- Runtime task acceptance and completion metrics (`runtime.accepted_task@1` and
  `runtime.workflow_task@1`) reflect runtime-derived verification outcomes, not an
  independently captured final acceptance decision by the primary agent or proof of
  substantive task correctness.
- Context avoided and context saved figures (`runtime.context_avoided@1` and
  `outcome.context_saved@2`) are measurement proxies based on output-size and token-count
  differences. They do not establish counterfactual token savings, actual time saved, or
  improved task quality. The former estimates answer-to-digest size reduction using
  characters divided by four; the latter subtracts estimated returned-output tokens from
  measured fresh secondary-agent input, with fixed instruction overhead still included.
- Session activity derived from transcript timestamps (`real_use.active_minutes@1`) is not
  equivalent to measured human working time.
- Pattern-matched corrections (`real_use.rebuttal@1`) capture only a subset of human
  intervention: a heuristic lower bound, not a complete intervention count. Questions,
  clarifications, approvals, rejections, and reasoning corrections may not all be
  represented.

A metric becoming available does not automatically establish the effectiveness of the
mechanism it measures.

### Companion evidence in `agent-workflow`

The companion [agent-workflow evaluation suite](https://github.com/dammar01/agent-workflow/blob/main/docs/evaluation/README.md)
tracks observational use and controlled replays alongside Exoma:

- **Real-use cohort ([CASE-036](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-036-real-use-exoma.yaml) & [real-use-benchmark.md](https://github.com/dammar01/agent-workflow/blob/main/docs/evaluation/real-use-benchmark.md)):** 328 Claude Code sessions (246 coding tasks across 16 private projects of one maintainer). Descriptive size-weighting, `S`/`M`/`L` diff tiers, and per-turn wait times (`wait_per_turn_active_sec`, `wait_per_turn_raw_sec`) were added to `agent-workflow`'s `measure_task_outcomes.py` and are **not** yet ported into this repository's `tools/maintain/measure_task_outcomes.py`. Observational only without a non-workflow control arm; high `incomplete` verification counts alongside `0` failed tests show the runtime withholds `pass` when coverage is incomplete rather than stamping "done". That strictness has a cost, described under verification verdicts below.
- **Held-out ticket replays ([CASE-035](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-035-ticket-publication-and-held-out-replay-results.yaml)):** illustrates why closing an `incomplete` verification as "done" fails held-out checks (`BENCH3R3`) and exercises positive write-detection controls (`H-026`, a local draft in agent-workflow, not published).
- **Verification continuity ([EXP-022](https://github.com/dammar01/agent-workflow/blob/main/docs/research/experiments/EXP-022-first-failure-at-verification-boundaries.yaml)):** motivated Exoma's interrupted test-reuse invalidation and execution-scoped finding follow-up ([verify-followup.md](verify-followup.md)).
- **Plain Claude Code against Claude Code with Exoma ([EXP-035 to EXP-039](https://github.com/dammar01/agent-workflow/blob/main/docs/evaluation/research-closure-2026-12-11/README.md#1-native-claude-code-vs-exoma-140-exp-035-to-exp-039)):** paired runs on Exoma's own repository with Exoma 1.4.0, an Opus primary agent and a Sonnet second agent, three runs per cell. Four hypotheses that Exoma would cut premium-model load were rejected and one was inconclusive. Ratios are Exoma ÷ plain:

  | Task kind | Opus tokens | Total API-equivalent cost | Wall time, plain / Exoma | Outcome |
  | --- | --- | --- | --- | --- |
  | Two one-turn analyses | 0.90, 0.65 | 1.86, 1.91 | 1.0–1.7 / 2.5–4.2 min (all four one-turn tasks) | Blind quality within one point |
  | Two one-turn edit plans | 2.41, 2.62 | 2.64, 2.31 | as above | Blind quality within one point |
  | Two multi-turn implementations | 1.64, 1.68 | 2.03, 1.63 | 43 / 14, 24 / 7 min | Accepted 3/3 on both sides |
  | Staged session, Exoma's questions unanswered | 0.84 | 1.15 | 57 / 15 min | Accepted 3/3 plain, 1/3 Exoma |
  | Same session, questions answered by a model | 1.37 | 1.70 | 57 / 23 min | Accepted 3/3 on both sides |
  | Three short requests | 2.15, 0.75, 0.97 | 2.30, 0.93, 1.29 | 34 / 11, 48 / 14, 37 / 12 min | Accepted 3/3 on both sides |

  In the one-turn set the plain runs were allowed Claude Code's own subagents and started none. In the short requests, median lines added were 35, 417 and 445 for plain Claude Code and 30, 168 and 144 with Exoma; plain made its own commits in 4 of 9 runs, Exoma in none. That scope measure was added after the first runs, so it is exploratory, and the plain runs had no user instructions, which may explain part of it.

  The unanswered session's lower token count partly reflects work that was refused, not saved. The figures were recounted with the same collector, not by an independent method. They come from one repository and do not answer whether external exploration is worth its cost overall ([RQ-01](https://github.com/dammar01/agent-workflow/blob/main/docs/research/questions/RQ-01-net-value-of-external-exploration.yaml), unanswered).
- **Verification verdicts ([CASE-009](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-009-verify-rarely-passes-and-evidence-is-never-reused.yaml), [CASE-014](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-014-provider-less-browser-runs-counted-as-verifies.yaml), [CASE-032](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-032-incomplete-verify-verdicts-follow-the-reviewers-own-limits-not-unfinished-work.yaml), [ablation pilots](https://github.com/dammar01/agent-workflow/blob/main/docs/evaluation/ablation-pilot-2026-12-12/README.md)):** `pass` is uncommon. On agent-workflow 3.7.3, 19 of 639 delegated verify rows passed. In a later count in one repository, 7 of 86 verdicts were `pass` and 49 were `incomplete`; the reviewer had said `DONE` in all 49. In the 1.4.2 pilots, 7 of 8 runs with delegated verification ended `incomplete` on a change that passed its hidden acceptance test. An `incomplete` rate is therefore not a defect rate. These counts predate the provider instructions that move unavailable external checks to `supporting_gaps`; the effect of that change has not been measured.

The companion research's [RQ-02](https://github.com/dammar01/agent-workflow/blob/main/docs/research/questions/RQ-02-objective-delegation-and-orchestration-overhead.yaml)
describes transcript-event collection and semantic classification while retaining limits
on objective linkage, semantic coverage, and treatment comparison. It does not establish a
complete measure of human intervention or a reduction in orchestration burden. Its
[Research Methodology](https://github.com/dammar01/agent-workflow/blob/main/docs/research/methodology.md#evidence-tiers)
also separates observations, designed comparisons, and independent evaluation; bounded
audit acceptance, implementation validation, and answers to research questions remain
distinct.

### Context, cost, time and evidence

These figures were re-read on 2027-01-02 from the stored transcripts of the paired runs above.
Invalid attempts were left out, and the token, main-agent cost and wall-time medians match the
published ones. Values are medians of three runs, plain / Exoma, unless marked. Medians of parts
do not always add up to the median of the whole.

#### Working context

An agent is stateful: what it can use at any moment is its active context. **Working context** is
the context of the session's last call minus that of its first call, so the instructions each side
starts with (24–25k plain, 42–50k with Exoma) are left out. **All calls** adds up input, cache
and output over every Opus call, which reads the same context again each time.

| Task | Working context | Peak context, range | All calls, Exoma ÷ plain | All calls without the starting context |
| --- | --- | --- | --- | --- |
| Long session, questions answered | 179k / 219k | 174–228k / 232–272k | 1.37 | 1.19 |
| Long session, unanswered | 179k / 163k | 174–228k / 174–217k | 0.84 | 0.67 |
| First multi-turn implementation | 45k / 69k | 101–114k / 135–164k | 1.64 | 1.25 |
| Second multi-turn implementation | 88k / 93k | 106–113k / 132–156k | 1.68 | 1.29 |
| Short request 1, a local bug | 60k / 91k | 69–94k / 126–156k | 2.15 | 1.82 |
| Short request 2, across modules | 146k / 125k | 164–181k / 156–189k | 0.75 | 0.56 |
| Short request 3, a small feature | 122k / 115k | 116–185k / 156–165k | 0.97 | 0.76 |
| One-turn analyses | 63k / 45k, 72k / 33k | 83–116k / 78–91k | 0.90, 0.65 | 0.46, 0.21 |
| One-turn edit plans | 26k / 36k, 36k / 40k | 46–62k / 72–89k | 2.41, 2.62 | 2.20, 1.58 |

The starting instructions are still billed on every call, so the full ratio stays in the table. In
the Exoma runs 88–98% of the tokens over all calls were cache reads, priced at 0.05 times fresh
input, so token and cost ratios differ.

#### Cost

API-equivalent dollars, not a subscription bill. The second agent has its own context and its own
model, so it is listed as an additional cost. You pay both: the last column is the published total.

| Task | Main agent | Main agent, ratio | Second agent, additional | Total, ratio |
| --- | --- | --- | --- | --- |
| Long session, questions answered | 5.42 / 6.73 | 1.24 | 2.23 | 1.70 |
| Long session, unanswered | 5.42 / 4.61 | 0.85 | 1.76 | 1.15 |
| First multi-turn implementation | 2.98 / 4.57 | 1.53 | 1.47 | 2.03 |
| Second multi-turn implementation | 2.12 / 2.86 | 1.35 | 0.67 | 1.63 |
| Short request 1, a local bug | 1.47 / 2.86 | 1.95 | 0.58 | 2.30 |
| Short request 2, across modules | 4.60 / 3.57 | 0.78 | 0.89 | 0.93 |
| Short request 3, a small feature | 3.07 / 3.06 | 0.99 | 0.94 | 1.29 |
| One-turn analyses | 0.89 / 0.85, 1.00 / 0.74 | 0.95, 0.74 | 0.82, 1.28 | 1.86, 1.91 |
| One-turn edit plans | 0.42 / 0.81, 0.55 / 0.94 | 1.91, 1.71 | 0.33, 0.40 | 2.64, 2.31 |

#### Time

Minutes. The plain runs started the full test suite and waited for it. The Exoma runs did not:
its instructions allow targeted tests only and leave the full suite to the user. **Wall time is
therefore not a speed comparison.** Without test time, Exoma took longer at the median on every task,
and much of its time went to waiting for the second agent and the runner.

| Task | Wall time | Waiting for tests | Everything else | Of that, second agent and runner |
| --- | --- | --- | --- | --- |
| Long session, questions answered | 56.8 / 22.6 | 44.4 / 0 | 12.4 / 22.6 | 10.5 |
| Long session, unanswered | 56.8 / 15.3 | 44.4 / 0 | 12.4 / 15.3 | 6.5 |
| First multi-turn implementation | 42.6 / 14.0 | 36.5 / 0 | 6.9 / 13.9 | 5.5 |
| Second multi-turn implementation | 24.2 / 7.3 | 18.9 / 0 | 5.3 / 7.3 | 2.9 |
| Short request 1, a local bug | 34.4 / 11.2 | 30.1 / 0.1 | 4.3 / 11.1 | 6.0 |
| Short request 2, across modules | 47.7 / 14.2 | 36.5 / 0 | 10.6 / 14.2 | 7.2 |
| Short request 3, a small feature | 37.4 / 11.5 | 30.7 / 0 | 10.0 / 11.4 | 4.0 |

Test time counts test and version-check commands and other background shell commands. The one-turn
tasks ran no suite: 1.0–1.7 minutes plain, 2.5–4.2 with Exoma.

Leaving the suite out had a price. In the first multi-turn implementation and in the answered long
session, one of three Exoma runs failed a regression check (`registry`), which is part of that suite. No
plain run failed one.

#### What evidence replaces

Thousands of characters of tool output. The second agent reads files in its own context and returns
evidence; the main agent holds the evidence instead of the files.

| Task | Code the main agent read | Evidence it received | Workflow files and commands | Read by the second agent |
| --- | --- | --- | --- | --- |
| Long session, questions answered | 212k / 69k | 135k | 71k | 541k |
| Long session, unanswered | 212k / 45k | 137k | 49k | 467k |
| First multi-turn implementation | 193k / 73k | 122k | 79k | 349k |
| Second multi-turn implementation | 120k / 35k | 70k | 46k | 123k |
| Short request 1, a local bug | 71k / 19k | 66k | 45k | 120k |
| Short request 2, across modules | 202k / 55k | 89k | 50k | 167k |
| Short request 3, a small feature | 163k / 41k | 64k | 48k | 271k |
| One-turn analysis 1 | 138k / 24k | 61k | 3k | 259k |
| One-turn analysis 2 | 165k / 5k | 64k | 3k | 438k |
| One-turn edit plan 1 | 56k / 10k | 32k | 9k | 88k |
| One-turn edit plan 2 | 86k / 21k | 41k | 9k | 83k |

- **The main agent read less code in every task.** Evidence was smaller than what the second agent
  read to produce it.
- **It pays off when the reading is broad.** In the second analysis, 438k characters read outside
  became 64k inside, and working context fell from 72k to 33k tokens.
- **It does not when the task is small.** For the local bug, evidence and workflow output were larger
  than the code they replaced. The same happened in the long
  session and in both multi-turn implementations.

Commands are sorted by pattern, so the split is approximate. Whether evidence kept from earlier
turns saves work on a follow-up was not measured.

#### Real sessions

**Real sessions are larger than most of these tests.** `tools/maintain/measure_context_size.py`
read one maintainer's sessions with Exoma from 2026-11-30 to 2027-01-01, without work on Exoma
itself or agent-workflow: 340 sessions in 17 project folders, over several Exoma versions.

| Measure | Value |
| --- | --- |
| Peak context, median (middle half) | 261k (149–382k) |
| Peak under 100k / 100–300k / over 300k | 15.0% / 44.4% / 40.6% of sessions |
| Model calls per session, median | 68 |
| Main-model tokens that were cache reads | 98.0% |
| Main-model tokens spent in calls at 100k or more | 95.4% |

There is no comparison group, so these figures show session size and not what Exoma added or
saved. They come from different sessions than the cohort of 328 above. The long session is the
paired test closest to this use. No paired test **started** at 100–300k, none went past 300k, and
all used Exoma 1.4.0, so the ratio for such work on a current version is unknown.

## Running the tools

Run the tools from the clone. Each reads the inputs and prints one JSON object.
The examples select historical agent-workflow 3.8.0 sessions by their transcript banner.
For Exoma sessions, supply the version recorded in their banner.

```bash
# Real use of one version over every project under a folder (real_use.*)
python tools/maintain/measure_real_use.py --projects-root <folder> --version 3.8.0

# Coding outcomes: what reached main, fixes within 24 h, context saved (outcome.*)
python tools/maintain/measure_task_outcomes.py --projects-root <folder> --labels <labels.json> --version 3.8.0

# The same, also written to a file that may be shared (refused if it would carry a path or a project name)
python tools/maintain/measure_real_use.py --projects-root <folder> --version 3.8.0 --export real-use.json

# Main-agent context size over every session with an Exoma banner; takes no project root or version
python tools/maintain/measure_context_size.py --until 2027-01-01

# Fact retrieval replayed over archived calls, one-token against weighted (replay.*)
python tools/maintain/replay_facts.py --projects-root <folder>

# The same with the weighted arm capped at N facts for every role
python tools/maintain/replay_facts.py --projects-root <folder> --weighted-limit 3
```

`--transcripts` points at another transcript folder (default `~/.claude/projects`);
`--exclude <dir>` leaves a project out (default: the `exoma` and `agent-workflow` checkouts). The
labels file maps a transcript file name to its category: `{"<session>.jsonl": "feature"}`.
`--export` cannot be combined with `--show-names` or, for real use, `--sample-rebuttals`.

## Statistic conventions

| Name | Method |
| --- | --- |
| `median_interpolated` | statistics-style median (mean of the two middle values), rounded to 2 decimals |
| `nearest_rank` | sorted values, index round(p * (n - 1)) with Python's half-to-even round; rounded to 1 decimal |
| `median_stdlib` | statistics.median, rounded to 1 decimal |
| `p90_floor` | sorted values, index floor(0.9 * (n - 1)) |
| `count` | a count; no statistic |
| `rate` | numerator / denominator, rounded to 3 decimals; None when the denominator is 0 |
| `sum` | a sum over the unit |

## Metrics

The 3.8.0 event-history references and the 3.8.4 one-token replay baseline in the tables below
refer to agent-workflow releases. Metric suffixes such as `@1` identify calculation versions.

### Runtime report (`--command report`)

| ID | Unit | Statistic | Definition | Denominator | Missing data |
| --- | --- | --- | --- | --- | --- |
| `runtime.command@1` | command | `count` | A delegated command: usage rows grouped by prompt_id (a continuation is one); a row without prompt_id is its own command. Report key `calls`/`commands`. | - | Rows of a provider-less browser run (no prompt_id, provider or tokens) are dropped before counting. |
| `runtime.provider_call@2` | provider invocation | `count` | One usage row excluding `reused_evidence` or `provider_call_avoided` rows, including legacy reuse-only flags. Continuations count per invocation. Report key `provider_calls`. | - | As runtime.command. Historical @1 counted all usage rows, including reuse. |
| `runtime.cost_tokens@1` | tokens | `sum` | Input plus output per row: the provider's actual count when present, else characters // 4. Cached input and reasoning are inside these counts, never added. Report key `cost`. | - | `token_source` says which rows were estimated. |
| `runtime.accepted_task@1` | correlation_id | `count` | A correlation id (plan chain or derived task id) with at least one verify row whose derived verdict is pass. Report key `accepted_tasks`. | correlation ids with at least one judged verify | Never-verified ids are outside the denominator, not counted as failures. |
| `runtime.first_pass_correctness@1` | correlation_id | `rate` | Share of judged correlation ids whose first judged verify passed. | correlation ids with at least one judged verify | As runtime.accepted_task. |
| `runtime.rework@1` | correlation_id | `rate` | A judged correlation id whose judged verify rounds, ordered by recorded_at, hold a round that did not pass (fail or incomplete) followed by another round. extra_verification_rounds counts the rounds after that first failure. All-pass rounds (a plan verified phase by phase) are not rework. Report key `rework`. | correlation ids with at least one judged verify | As runtime.accepted_task. |
| `runtime.time_to_completion@1` | seconds per command | `median_interpolated` | Summed provider duration_seconds of one command's rows. Browser time (browser_seconds) and runtime test time (tests_seconds) are not included. | commands with at least one measured duration | Unmeasured commands are counted apart, never averaged in. |
| `runtime.evidence_reuse_rate@1` | command | `rate` | Exploration and reasoning commands served from a stored artifact. verify-browser drafts are not eligible. | exploration and reasoning commands | Rows without a role are named, not placed. |
| `runtime.fact_lifecycle@1` | command | `sum` | Facts offered (candidates), served (injected), dropped as stale or below the relevance floor, and added or refused at ingest, summed per exploration/reasoning command. Report key `facts`. | commands whose final row carries fact counts | Commands recorded before the fact fields are counted as unrecorded_commands, never as zeros. |
| `runtime.knowledge_attribution@3` | knowledge item | `sum` | Per-item knowledge/evidence candidates considered (claim-level for promoted knowledge), injected or rejected with reasons and estimated tokens (`chars // 4`), referenced/used in output, shortcuts (`source_cited: false` on a used item: promoted knowledge with sources, echoed in the grounded block while none of its sources is cited), reuse classification (`exact_context_reuse`, `stale_context`, `context_changed`, `no_prior_evidence`, `cache_miss`), and downstream verify outcome linkage (`helpful_candidate`, `harmful_candidate`, `neutral`, `unattributable`, `call_failed`; including linked `explore`/`analyze` calls, through a plan chain or, for a verify without one, the session's investigations since its last verify) from `knowledge_attribution.jsonl`. The latest verdict wins for every call a verify names, and counts once per item per verify: an item served by several calls one verify judged is one outcome, helpful/harmful when any of them used or cited it; outcomes without a verdict and `call_failed` stay one per call item. Report key `knowledge_attribution`. Version 3: one outcome per item per verify (v2: one per linked call item, so a verify linked to N calls counted an item N times). Version 2: source-less knowledge is matched on whole words minus stopwords (v1: any substring of two words of four or more characters), `shortcut`/`shortcut_rate` and `call_failed` added, last verdict wins for linked calls (v1: first). | injected items for `reference_rate` and `use_rate`; used items for `shortcut_rate` | Calls before attribution logging leave no rows; non-injected placeholders are excluded from counts; items recorded before `source_cited` existed are never shortcuts. |
| `runtime.context_avoided@1` | tokens | `sum` | (answer characters - digest characters) // 4 on the row carrying the digest. Report key `premium_context_avoided`. | - | Rows without a digest contribute nothing. |
| `runtime.workflow_task@1` | event run in one MAIN_SESSION_ID | `count` | Events from a session's first event to a verify whose derived verdict is pass after an edit. States completed, open, read_only, unknown. | - | Events without a session are `unknown`; older events carry no derived verdict and stay open. |

### Real use (`tools/maintain/measure_real_use.py`)

| ID | Unit | Statistic | Definition | Denominator | Missing data |
| --- | --- | --- | --- | --- | --- |
| `real_use.session@1` | Claude Code transcript | `count` | One transcript file whose last bundle banner names the requested version, with at least one human prompt. | - | Transcripts without a banner are excluded. |
| `real_use.prompts_per_session@1` | prompt | `nearest_rank` | Human turns, excluding interrupts, compaction summaries, shell echoes and argument-less built-in slash commands. | sessions | - |
| `real_use.rebuttal@1` | follow-up prompt | `count` | A follow-up whose first 800 characters match the CORRECTION pattern (Indonesian and English). Recall is low: a lower bound. | follow-up prompts | - |
| `real_use.active_minutes@1` | minutes per session | `nearest_rank` | Sum of gaps between consecutive transcript timestamps no longer than --idle-minutes (default 15). | sessions | - |
| `real_use.delegated_call@2` | prompt answered by a provider | `count` | Distinct prompt_id (else correlation_id) among a session's usage rows that name a provider. A usage row belongs to one session: the earliest-starting transcript that binds its MAIN_SESSION_ID (@1 joined it to every such transcript; identical on all data recorded up to 2026-10-04, where no id was bound twice). Its `delegated_runtime` block is per row, not per command. | - | - |

### Task outcomes (`tools/maintain/measure_task_outcomes.py`)

| ID | Unit | Statistic | Definition | Denominator | Missing data |
| --- | --- | --- | --- | --- | --- |
| `outcome.coding_task@1` | labelled transcript | `count` | A real_use.session labelled with a coding category (feature, bug, performance, migration, refactor) in the labels file. | - | Unlabelled sessions are counted apart (`unlabelled_sessions`). |
| `outcome.solved@1` | coding task | `rate` | The first first-parent state of `main`, from session start to end + --search-days (30), holding at least --solved-share (0.8) of the lines the session left (Edit/Write/MultiEdit lines of 8+ characters it did not itself remove). 0.3 to 0.8 is partial; below is not in main. | coding tasks | A repository without `main` grades every task not_in_main. |
| `outcome.solved_fixed@1` | solved task | `count` | A solved task whose lines changed on main within --fix-hours (24) of landing, in a commit by an author of the commits that brought them in (author window: -5 min before start, +1 min after landing). | - | - |
| `outcome.feature_segment@1` | correlation id within one session | `count` | A coding task's tasks.jsonl events split by the correlation id of the verify that judged them: a verify's prompt_id joined to usage.jsonl (`direct`), through a verify-browser run's provider_prompt_ids in quality.jsonl (`browser`), or, without a prompt_id, the nearest verify usage row of the same session within 120 s (`inferred`); else `unlinked`. Edits join the next verify of their session; edits after the last one join the last segment, or `unverified`. Report keys `segments_per_task_median`, `segment_links`. | - | Sessions before 3.8.0 wrote no task events and have no segments. |
| `outcome.solved_fixed_outside_feature@1` | solved task | `count` | An outcome.solved_fixed@1 task whose fix no continuation explains. A task continues an earlier one of the same project when it starts at most --link-hours (72) after that one ended and edits a file that one left lines in; with several such earlier tasks it is `ambiguous` and continues none. A fix is explained when a continuation of the task started within --fix-hours of landing and edited every file whose lines were lost. No author check: transcripts carry none. | - | - |
| `outcome.continuation_cost@1` | coding task | `median_stdlib` | Delegated calls (distinct prompt_id with a provider) and their input tokens (actual, else estimated) recorded before the session's first edit in tasks.jsonl. Reported for continuations and for tasks that continue nothing. Report keys `ramp_up_*`. | tasks with a recorded edit | Tasks without task events (before 3.8.0) are left out. |
| `outcome.context_final@1` | tokens | `median_stdlib` | input + cache_read + cache_creation of the task's last main-agent message. p90 uses p90_floor. | tasks with usage | Tasks without usage are left out of the statistic. |
| `outcome.context_saved@2` | tokens per task | `median_stdlib` | Second agent's fresh input (input - cached) minus what returned to the main agent (response characters // 4), floored at 0; reasoning is reported apart, not counted. Usage rows belong to the earliest-starting transcript that binds their MAIN_SESSION_ID. p90 uses p90_floor. (@1 computed the same net, joined rows to every binding transcript, and its definition text wrongly added reasoning.) | coding tasks | Rows without provider counts add nothing to fresh input; the returned-output estimate is still subtracted, and such tasks are counted in context_saved_partly_estimated_tasks. The fallback estimate is used only in the separate badge figure. |

### Fact replay (`tools/maintain/replay_facts.py`)

| ID | Unit | Statistic | Definition | Denominator | Missing data |
| --- | --- | --- | --- | --- | --- |
| `replay.call@1` | archived exploration/reasoning call | `count` | A logs/<prompt_id>/ folder whose call.meta.json role is exploration or reasoning, with a [TASK] block in prompt.md and a non-empty output.raw.md. | - | Folders lacking any of the three are counted in `skipped` by reason, never replayed. |
| `replay.injection_rate@1` | fact offered to a call | `rate` | Facts an arm serves over the candidates both arms see: stored facts captured before the call's recorded_at whose every anchor still places today. Arms: one-token (3.8.4: any shared [a-z0-9_]{3,} token of task and claim+file, limit 3) and weighted (current fact_store.relevance, floor and per-role limit). | candidates summed over replayed calls | Facts evicted or pruned since the call are absent from both arms (counterfactual store). |
| `replay.served_fact_use_rate@1` | served fact | `rate` | Served facts whose file:line the call's output.raw.md cites: same normalized path and the line equal to a cited line or inside a cited range. Reported per arm, and as `recorded` for calls whose call.meta.json lists served_facts (exact, not replayed). | facts served by the arm | Citations without a line are not matched. |
