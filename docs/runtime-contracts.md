# Runtime contracts

## Cross-platform package self-update

`exoma update` uses the same asynchronous handoff on Windows, Linux and macOS.
A verified Python runtime and immutable worker snapshot outside the target installation
own one operation: preflight/reservation, READY/COMMIT/ACCEPTED, caller exit, package,
fresh-target import/version probe, install, check, and terminal journal. The update lock
spans cwd and storage overrides. New delegated jobs are refused while update admission is
reserved; the owning installer can refresh its workspace without blocking itself.

During a uv package update the applied `install --no-input` stage checks Chromium when
the target interpreter contains Playwright. The installer matches the active reservation,
operation, stage, package command and target prefix. It provisions a missing browser
with that interpreter and checks the resulting headless launch. A warm cache needs no
download. A driver or system-library error fails the install stage and is reported in
`install.log`. The package may already have changed. Ordinary unattended installs,
drift checks and dry runs keep their existing dependency behavior. The explicit
`--with-e2e` option installs the bundled package pin and its browser.

Launch exit **3 means accepted/running, not complete**, with an operation ID and
`completed:false`. This replaces both Windows acceptance-0 and POSIX synchronous update.
Use `observer_argv` from the JSON output with its external runtime and copied snapshot to wait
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

Guardian receipts preserve legacy cleanup authority while adding optional versioned
diagnostics: original guardian failure, ordered cleanup failures, nullable observed child
return code, reap outcome, release request, observed exit and group signals attempted.
Observed child exit after cleanup signalling is not proof of normal manager completion.
Ancestry diagnostics project only the classifier's existing baseline/current observations;
they retain generation-query failures without changing classification or adding queries.
Selection is bounded to 8 rejected PIDs, 32 records, 8 parent hops and 256 characters per
new string, with a 7,168-byte total receipt envelope including newline. Omitted details and
diagnostic failures are explicit. New error metadata is allowlisted and excludes exception
payloads, argv, environment, tokens and image paths. Negative receipts remain rejected;
diagnostics never substitute for cleanup proof, admission release or recovery authority.

Guardian exit observation, each group signal, bounded child wait and remaining-descendant
verification have independent error boundaries. A failed signal cannot suppress the final
group-signal attempt or reap; the PID/PGID remains pinned until that last attempt. Ordered
errors and observed return/reap evidence survive all steps. A successful reap never clears
a signal error or makes an unconfirmed cleanup positive, even when the child return code is
zero, with one narrow exception: an EPERM from the final SIGKILL (macOS reports it for a
group that holds only an exited, unreaped leader) is discarded only when the child's exit
was observed before that signal, the reap succeeded, and a following signal-0 probe of the
group raises ESRCH. A present group, a denied or failed probe, a failed reap, a missing
exit observation or any non-EPERM signal error keeps the negative receipt. Signal 0 is the
only signal sent after the reap.

The CI artifact matrix covers Windows/Linux/macOS, Python 3.14 and uv/pipx/pip
(one macOS cell on pull requests, all of them on pushes and tags)
venvs: real candidate A-to-B, fresh provenance, install/check, user data and separate no-op.
Console and module entrypoints use the same state/order assertions. Contained fixtures
exercise stages but cannot attest independence. Windows CI may select supported runner
labels through the JSON repository variable `EXOMA_WINDOWS_UPDATE_RUNNER`. GitHub-hosted
Windows runs contained transitions; Linux/macOS run strict handoff. Native Windows strict
handoff remains a maintainer-run release gate under the coverage policy in `RELEASE.md`:
Windows launch/ownership/runtime/entrypoint/integration/support changes require all three
strict cells. A platform-specific change with reviewed unchanged Windows behavior may use
one current strict uv/Python 3.14 cell alongside the earlier full Windows matrix and current
CI coverage. Earlier reports retain their original SHA; they never become new-commit
receipts. `tools/maintain/native_update_gate.py check-cell` validates a named cell, while
`matrix` collects all three and `validate` still requires the complete strict native matrix
(see `docs/reference.md`). Run native qualification outside the bounded test wrapper's
Windows Job Object. Receipts are not host-authenticated and stay out of Git; `publish.yml`
cannot enforce this staging gate. Restrictive-host refusal is never converted into a
positive gate, and production admission is unchanged.

The artifact poller treats `cleanup_pending` as a failed acceptance gate immediately,
while production observation still reports that operation as unknown (exit 4). It must
not wait for the polling deadline or report uncertain cleanup as a completed update.
Failure diagnostics retain the operation's state path, last observed phase, heartbeat,
stages and cleanup error, plus bounded log tails; a timeout also retains the last read
error without resetting its deadline. A positive handoff report requires verified worker
independence; a successful contained transition cannot satisfy that assertion.

## Darwin inventory capability investigation

The standalone production worker has a compiler-free `ctypes` process-table reader
for one measured ARM64/little-endian/64-bit ABI.
Native run [44284715093](https://github.com/dammar01/Exoma/actions/runs/44284715093)
measured the 648-byte record and field layout with the runner SDK. Selection uses a
bounded capability check, not a list of kernel versions or OS builds. The existing
transport queries `KERN_PROC_PID` for the current process and requires a successful
fill of exactly one 648-byte record naming that PID. Size-only estimates include spare
capacity and never establish record size. Precise generation, parent and status must
agree with independent combined libproc observations before and after capture; native
lifetime/lineage fields must remain consistent across those observations.

Unsupported process architecture, byte order or pointer width retains the existing
conservative `ps` collector. Once the ARM64 capability check is attempted, native
errors, malformed records or disagreement stop the operation. They do not silently
downgrade to legacy evidence. A parent/status transition during validation also refuses
the check. The same failure behavior applies to later native enumeration/decoding.
PID zero is the explicit kernel-record exclusion;
positive PIDs with invalid generations/statuses, duplicate PIDs and partial records fail.
This validates observed fields of the one measured layout, not every future SPI semantic
or architecture. A real ABI change can still require maintenance; an OS build-string
change alone requires no new whitelist entry. No offsets are discovered heuristically.

The reader captures precise generation, parent and status before optional libproc
enrichment. Combined-query enrichment must match that generation. Lineage-only queries
are bound by a matching generation in one follow-up native table for the batch; a changed
generation is a conflict, and an absent follow-up record never attaches unbound lineage.
The original precise record remains available after ESRCH. These observations do not
authorize ignoring missing identity or inventing ownership: the classifier, parent-version
checks and escaped-descendant uncertainty remain unchanged.

The manual `darwin-inventory-probe.yml` workflow investigates native enumeration;
it runs no package update and cannot authorize cleanup.
Its SDK-compiled helper obtains `kinfo_proc` field layout from the runner's headers
and retains precise start time as part of enumeration. The coordinator compares
selected, probe-owned lifetimes with libproc and the production reader, captures a child
before reaping it and querying its now-missing PID, and demonstrates a parent exiting
while a child in a separate session remains alive. Fixture control pipes and alarms
bound those lifetimes; only direct children are killed/reaped by the coordinator.
For the disappearance case, the coordinator reaps its held child between production
table capture and enrichment, then requires both actual enrichment calls to report
ESRCH while retaining the captured precise generation. Production decoding validates
the full returned table before only selected rows are projected into the report.
A separate controlled case forces a combined-query denial
for one owned fixture to exercise real lineage-only lookup and generation binding.

Capability reports use schema 2 of the separate kind `exoma-darwin-inventory-capability`, name
the clean source commit and source hashes, record OS/kernel/SDK/compiler and measured
layout, and include selected fixture observations and aggregate counts. They exclude
raw table buffers, pointers, process command lines, environments and executable paths.
Memory, allocation attempts and subprocess waits are bounded. Failed/partial native
fills, unsupported platforms, permission failures and compilation errors produce
non-success results and a report instead of a successful skip.

`capability_verified=true` means only that the recorded cases and buffer/layout
contract passed on that runner. Reports always state `release_acceptance=false` and
`global_atomic=false`. A complete returned buffer is not complete fork/exit history;
neither repeated snapshots nor repeated ESRCH can erase unresolved ancestry. These
artifacts never substitute for strict transition/no-op or other release evidence.
Earlier schema-1 SDK-only artifacts cannot establish the new production-reader comparison.
Production acceptance still requires review and new-commit native/strict update evidence.

Focused local validation includes the existing global subprocess scanner:

```sh
python tests/run.py --only hidden-spawn --only self-update --only jobs --only job-cancellation --only native-update-gate --only registry --only deps --only manifest --traceback
```

On a clean native checkout, the equivalent commands are:

```sh
python tools/maintain/darwin_inventory_probe.py run --report /tmp/exoma-darwin-capability.json
python tools/maintain/darwin_inventory_probe.py validate /tmp/exoma-darwin-capability.json --commit "$(git rev-parse HEAD)"
```

The initial engineering bounds are four allocation attempts and a 16 MiB native
buffer, applied separately to each production table observation (including a lineage
binding follow-up and the selected-self capability query). A five-second deadline is checked between native calls and after
decoding; it cannot interrupt an in-progress system call. The coordinator's
ten-second subprocess timeout also bounds a blocking helper. Compilation has a
45-second timeout. Controlled Python fixtures self-terminate after 20 seconds if
their coordinator stops making progress. These limits are recorded/configured bounds,
not performance measurements or additional cleanup authority.

## Live provider diagnostics and explicit cancellation

Provider heartbeat, stream activity and recognized work activity are separate observations.
Session startup, retry and error output do not advance work activity. Supported event
schemas use work-idle for stalled detection; unknown schemas retain output-idle fallback.
The heartbeat carries last diagnostic, first/last error time, retry count and diagnostic
location without turning transient transport text into an immediate termination decision.
Existing total deadlines, bounded probes and backoff remain in force.

Per-attempt provider diagnostic JSONL is written during capture, decoded/redacted before
storage, bounded in memory/on disk, and records drops/truncation/storage failure. Oversized
or incomplete events are discarded at fragment boundaries. First-error evidence is retained
separately from the recent tail. These are redacted diagnostic events, not a byte-for-byte
archive; `output.raw.md` and final evidence hashes/reuse retain their existing meaning.

`bash .workflow/inspect.sh --session <id> [--job-id <id>]` reads a bounded snapshot while the
same runner remains active. It bypasses eager managers, filters project/session ownership,
creates no files or locks, and performs no probe, reap, recovery or provider call. Missing
or concurrently published files are reported as unavailable. This inspection is permitted
without selecting local fallback; a failed proxy still requires the existing fallback choice.

`exoma cancel --job-id <id> --session <id> --work-dir <project>` records explicit intent
before identity-aware termination. Completion and cancellation serialize on job mutation.
The worker consumes durable intent through its progress callback, unwinds adapter cleanup,
and acknowledges only after native ownership confirms descendants have stopped. The caller
waits outside the mutation guard. Forced escalation records known process generations and
keeps cancellation pending without that acknowledgment; a snapshot cannot exclude a racing spawn.
Launcher registration is separate from the actual interpreter's authoritative worker identity.
Native ownership is recorded before provider dispatch. Cleanup uncertainty on ordinary completion
or exception also retains the session lock and blocks reclaim, recovery and update; it reports
`cleanup_pending` without inventing cancellation provenance. The lock carries that requirement
even if the job record becomes unreadable.

Windows submissions and recovery attempts bind a random attempt ID, timestamp,
machine fingerprint and boot generation to both the job and its session claim.
The fingerprint combines the installation ID and SMBIOS system UUID. Recovery
uses the current kernel boot GUID and verifies that startup follows the attempt.
When the GUID repeats, two distinct Kernel-Boot cold-start records must identify
the prior and current startups. Their record IDs must be ordered, their time
windows disjoint (allowing up to 10 seconds of backward clock-sync skew between
each kernel boot timestamp and its event record), and the earlier event must
precede or coincide with the job reservation. Missing log history leaves cleanup unresolved. The recorded process
generations and machine identity are checked in either case.
Under the capacity, job mutation and session guards, `jobs clean-stale`
checks ownership again, retains admission, persists the terminal job and its
`reboot_cleanup` entry, then removes the matching claim. A retry after a failed
release reuses the entry. Ordinary history retention applies after release.

A running job with a confirmed dead or reused worker PID can also be retired
on the same boot when descendant ownership is clear. This path records
`pid_cleanup`. An absent lock allows recovery from the job record. A conflicting
or unreadable lock keeps ownership unresolved. Dry run applies the same
classification and leaves the store untouched.

Only confirmed cleanup publishes typed `cancelled` (exit 130) and releases ownership;
unconfirmed cleanup remains active and blocks recovery/update. Completed jobs stay completed,
late output cannot erase intent, and an unmarked external taskkill remains unattributed.

On Windows, descendants come from a Toolhelp snapshot of parent PIDs. An orphan keeps its
exited parent's PID, and Windows may hand that PID to a later process, so the walk drops any
edge whose child was created before its parent; an edge whose two creation times cannot both
be read is kept, and the kill fallback never kills a descendant it cannot identify. Both the
`terminate_tree` fallback and cancellation targets use this walk. When the fallback cannot
confirm that every process ended, its result is `{"method": "winapi", "ok": false}` plus
`unconfirmed`, one `{pid, name}` per process left (the target itself is named `target`);
cancellation keeps these results in its `kills`. A successful result carries no
`unconfirmed`.

## State and transport hardening

Graph source normalization is shared by ranked leads, communities, entry points,
subgraphs and provenance. It parses Windows and POSIX spelling explicitly, anchors
relative locations at the project root, and validates resolved file existence and
containment before returning a repo-relative POSIX location. Windows drive paths may
map to WSL only through the matching `/mnt/<drive>` root and the same project path,
including its case on POSIX, unless filesystem identity proves that the case-only root
alias is the same directory. Identity lookup failure or a different directory leaves the
source unmapped. Entry point limits apply after dropping unmapped locations;
source resolution stops once the requested number of valid entry points is available.
No basename/suffix search or arbitrary checkout relocation is allowed. Unsupported
absolute roots, ambiguous Windows relative roots/drives, URI/device paths, traversal
and resolved escapes remain unmapped. Rejected provenance stays unverifiable; a graph
containing no usable source locations returns no leads rather than fabricated paths.

Verification preparation is runtime-owned. `verify-prepare` reads effective policy and
the named session's pending request before provider dispatch, without claiming/consuming
the request, removing the delegated marker, running tests, or publishing a verdict.
The agent supplies test relevance and the request; runtime policy remains authoritative
when verify actually runs. Preparation does not read an earlier job's claimed request.
Prepare, worker selection and test reuse compute the Git tree ID in temporary object
storage with read access to the project's objects. Plan and execution snapshots retain
their trees so later scope checks can compare them. While the session has an execution,
the verify identity (selection input, reuse, follow-up pin) hashes only the files under that
execution's `scope` (`tree_fingerprint.scope_fingerprint`), so another session's edit
elsewhere in the shared tree does not invalidate it; execution snapshots stay whole-tree.
Prepare refuses a request naming a command without a target (a directory or a bare prefix)
or an assertion that does not resolve, unless `execute-end` already bound that assertion.
For a request it accepts, `meta.request.uncoverable` names the verify obligations the run is
bound to leave open. It is a forecast: coverage and the verdict are still decided by the run.

Successful `execute-end` preserves its existing content and execution metadata and adds
fresh `meta.policy` (`auto_verify_after_execute`, `verify_mode`), `meta.config_warnings`,
and `meta.next_step`: `action` (`verify_prepare` or `offer_verify`), `required`, `session_id`,
`execution_id`, and `automatic: false`. Identity comes from the execution just closed.
True auto-verify requires the agent to continue through preparation and explicit verify;
false offers verification. Runtime does not auto-chain or change `verification: not_run`.
Policy diagnostics cannot turn a successfully closed execution into a close failure.

Both `execute-begin` and `verify-prepare` advertise `meta.selection_version = 1`.
`execute-end --task-file <file>` accepts an optional UTF-8 selection object.
It validates the execution ID before atomically closing the execution with its
selection. An invalid selection leaves the execution active for correction.
Preparation returns `execution_id`, `execution_selection`, `selection_input`
(the current test input fingerprint, nullable), and the resolved pending request path.
The verify request can carry `selection` and `selection_input` alongside `commands`
and `reason`. The worker checks the claimed selection against the current execution and
input fingerprint. A later job needs its own request. Legacy requests continue to run,
with outstanding W3 obligations reported as unchecked. An execution with no historic
selection has unknown historical coverage.

The primary agent assigns targeted, integration, full, or none from the diff and its
consumers. A selection ties each behavior to a verify or release deadline and a list of
exact commands. Verify can add evidence requirements and fill a previously empty list.
It preserves the existing behaviors, commands and verify deadlines. The runtime reports
each obligation under `meta.runtime_tests.coverage` and retains verification snapshots in
`execution.json` (`coverage_history`). An open verify obligation produces an incomplete
verdict on a clean review and CLI exit 2. Fresh commands can run without a Git
fingerprint, but cannot establish coverage for one known input state. Browser-only
success preserves the browser outcome and reports any outstanding execution coverage
in the combined verdict. An open release obligation remains visible for staging.
Each verify reassesses coverage using its actual outcomes and eligible reuse. Syntax
reports outstanding behaviors under `meta.unchecked_selection`; auto-off leaves them in
the closed execution. The release procedure continues to require the full suite.

Execution mutations and standalone approval writers coordinate through the session's
`runtime/execution.state.guard`, a byte-0 advisory lock. Acquisition is bounded to ten
seconds; it covers state transactions, never provider inference. A plan re-record still
does not close an existing execution. Each new execution has an `execution_id` and
`plan_revision`; end/verification publication checks the execution it targeted. A stale
verification reports `meta.execution_state_error` and leaves the replacement untouched.

Pre-claim approval comparison requires exact non-path binding fields before any identity
query, then filesystem proof that both absolute runtime paths name the same directory.
Aliases are accepted only through `samefile`; no POSIX case-folding is applied. Missing,
non-directory, malformed or unverifiable identity refuses approval without consuming it.
The token format and hook producer are unchanged. Atomic claiming, exact claimed-token
reread, exact post-claim plan recheck, the TTL and single-use/session isolation still apply.

Provider deadlines include stdin write/close through a feeder thread. Capture reads are
bounded even for a single oversized line; `capture_truncated` identifies dropped earlier
output. An undrained/failed reader is `output_complete: false` and cannot become a
successful evidence response. Interrupts propagate after owned-process cleanup is attempted.

`scope_width.measurement` is `complete`, `partial`, or `unknown`. Incomplete inputs make
`files`, `lines`, `outside_scope`, and `wide` null; `observed_files`/`observed_lines` retain
partial observations and `measurement_errors` lists safe reason codes. Unknown is not zero.
Unbound test outcomes carry `fingerprint_reason`: `identity_before_unavailable`,
`identity_after_unavailable`, or `inputs_changed_during_test`.

Runtime test outcomes expose first-run diagnostic artifacts through `log_ref`, an absolute
path under the named session's `verify/test-output/test-*.json`. Read that JSON file to
inspect the original captured stdout and stderr without rerunning the test. Both the CLI
`test` response and delegated verify include the reference in text and outcome metadata;
both ledger-writing paths retain it with exit/status and `log_output`. Reused passes carry
their earlier reference, not a new log. Existing ledger rows without diagnostics remain
valid for reuse under the existing identity rules.

Each stream is redacted with the existing credential-shape rules **before** persistence
or tail slicing, then retains its first 256 KiB of UTF-8 payload. `log_output.stdout` and
`.stderr` report captured/redacted/stored/omitted byte counts, truncation and redaction
kinds/counts. JSON escaping adds bounded envelope overhead. Byte counts describe decoded,
newline-normalized capture, not original wire bytes; redaction is heuristic, not a
guarantee that arbitrary sensitive text is recognized. Display tails remain short and
can contain later output omitted by the artifact cap. Timeout artifacts retain whatever
partial output the process runner returned; this is not a guarantee of complete pipe
drainage. This retention cap does not bound the existing process runner's memory capture.

Artifacts have unique exclusive filenames, are not overwritten by concurrent runs, and
new files request owner-only permissions on POSIX; effective permissions depend on the
filesystem and its ACL/mount policy (including WSL files on Windows drives).
No new API accepts an arbitrary path for
retrieval. `log_error` explicitly reports unavailable diagnostics, with no `log_ref` and
zero stored bytes, when storage fails; the test's exit status and pass-reuse invalidation
remain authoritative. Zero stored bytes means no usable published payload, not proof that
the filesystem contains no partial file. After a failed write, `log_cleanup.status` is
`removed` when deletion completed or `uncertain` with `path` and error type when cleanup
also failed. The latter is reported in text and both ledgers; its path is not advertised
as a readable JSON `log_ref`. There is no automatic expiry: artifacts remain until their session
data is removed. Preserve required evidence before cleanup; a retained ledger reference
cannot restore a deleted artifact. No diagnostics change turns a failed test into a pass.

Task reports expose `event_stream.status` and `invalid_rows`; malformed JSON and wrong-type
events are isolated without discarding valid following rows. Session-export manifests
describe each stream as available, missing, or unreadable with malformed/matched row counts.
These diagnostics do not prove that every intended event was successfully written.

Atomic text/JSON/bytes replacement preserves an existing target's permission mode; an
explicit bytes-writer mode takes precedence. New files retain the creation-mode/umask
policy. This does not promise preservation of ownership or ACLs.

`python tests/run.py --only package-artifacts` is an explicit build smoke: it requires uv,
builds a temporary copy of the current source, and installs the wheel and sdist into
separate temporary environments. It checks bundled hashes and CLI init/inspect without
installing into the user's home. The default source suites do not invoke this build.

Which parts of `.workflow/config.json` the Python runtime actually obeys, and which
contracts it structurally cannot enforce. Both lists once lived in the since-removed
`core/workflow_runtime.py` as tuples no code ever read — documentation wearing a data
structure — and were moved here during the folder restructure. Shipped defaults now live
in `core/runtime/config_defaults.py`.

## Keys the runtime reads

config.json holds OVERRIDES only. An absent key in `commands`, `policies` or `e2e` is the
shipped default, applied by the reader; nothing writes defaults into the file, so a default
changed in a later build reaches every project (`config_defaults.merge_config_defaults`,
`effective_section`). The upgrade to layout 2 strips values equal to a default and unknown
or retired keys, and reports each.

The keys below change what this process does. Everything else under `commands` and
`policies` is an instruction to main_agent only: inert here, so renaming one changes
nothing in Python. The list is kept explicit so that "configured" is never mistaken for
"enforced"; defaults and meaning are in
[reference.md, "`.workflow/config.json`"](reference.md#workflowconfigjson).

- `commands.verify_mode` (`delegated` | `syntax`; anything else warns and falls back to `delegated`)
- `commands.verify_test_commands`, `commands.verify_untargeted_commands`, `commands.verify_test_timeout_seconds`, `commands.verify_reuse_env`, `commands.verify_reuse_files` (`core/evidence/verify_tests.py`; the host shell gates also read `verify_test_commands`, for `execute_direct_test`)
- `policies.fact_relevant_limit`, `policies.fact_relevant_limits`, `policies.fact_min_relevance`
- `policies.fact_recurrence_threshold`, `policies.fact_max_claim_chars`, `policies.fact_max_facts`
- `policies.enforcement`, `policies.write_allowed_outside_root` (read by the `execution-gate` and `status-guard` hooks and the Agy host wrapper `agy-host.py`, not by Python)
- `policies.prompt_sources` (read by the `intent-gate-set` hook, not by Python)
- `policies.graph_leads_enabled`
- `policies.subagent_fanout_enabled`
- `policies.production_branch`, `policies.knowledge_dir`, `policies.knowledge_relevant_limit` (promote and the knowledge sidecar)

`commands.auto_verify_after_execute` sits between the two: the runtime reads it and returns
it in `meta.policy`, including a structured next step from `execute-end`; the agent still
invokes verification (see the table below). The execute path
itself (plan record, `-y` approval, scope, verification status) is runtime state since agent-workflow 3.9.0 —
see [reference.md, "Plan and execution state"](reference.md#plan-and-execution-state).

`/.verify-browser` reads one section of config.json, `e2e`, as the project's default
settings; everything else about a run travels in a per-session request (see below).

Timeout, stall, and probe settings are **not** here. They are provider settings in the
project's `.workflow/second_agent.json` (`timeout_seconds`, `stall_threshold_seconds`,
`idle_stall_seconds`, `probe_timeout_seconds`, …; defaults in
`config.settings.default_provider_config`), where the adapter and the job manager read them.

## Contracts the runtime cannot enforce

Written down because the absence of enforcement keeps getting read as an oversight to fix
rather than as a property of where the data lives. In every case the runtime never sees
the bytes it would have to check.

| Contract | Why it is unreachable from Python |
| --- | --- |
| `[OPTIONS]` block and the confidence triple in `/.plan` | Appear in main_agent's **output**. Since agent-workflow 3.9.0 their mechanical half is checked when main_agent records the plan (`plan-record`: one to three options, each with a `minus`, exactly one recommended; all three confidence levels, each `low`/`medium`/`high` or that level followed by a dash or colon and a reason, recorded as the level with the reason in `confidence_reasons`; a `proceed` with open questions or `solution_path` below `high` is refused). What the prose says is still unreachable. |
| Per-claim attribution tags | Output-side, never routed back through the runtime. |
| Intent detection without the `/.` prefix | Matches on the **user's** message. No Python path receives one. |
| The words main_agent uses before verify ("done" while `verification: not_run`) | Prose, which no hook reads. The `status-guard` Stop hook reads only the reply's `[EXECUTION RESULT]` fields (`status`, `verification`) and warns when they claim more than not_run; it cannot block a message that has already been written. Opening an execution (plan `proceed` + the user's `-y` token), its file scope, project-root writes and `git commit` approval ARE enforced since agent-workflow 3.9.0 — see [reference.md, "Plan and execution state"](reference.md#plan-and-execution-state). |
| `commands.auto_verify_after_execute` | Whether main_agent chains `/.verify` after an execution is still its own behavior; the runtime records the verdict once a verify runs. |
| `/.verify-browser` interview | The questions happen in main_agent's thread, and only after a draft reports the target unconfigured or unreachable. The runtime only sees the request file written afterwards. |
| Proxy-failure hard gate | Stopping, printing `[PROXY FAILED]`, and waiting for a yes/no before any local fallback is main_agent behavior after it reads `ok:false`. The runtime returns the failure; it cannot stop main_agent from gathering on its own. |
| Output contracts (RELAY vs SYNTHESIS, mandatory fields) | Output-side, like `[OPTIONS]`. |
| Main agent leaves `graphify update` to the Stop hook and the runtime, and reads the graph as stale while `graphify-out/.refresh.lock` is held | Main agent runs graphify and reads graph.json through its own tools. The runtime honours the lock only for its own reads (`core.graph.graph_index.load_graph`). |

### Delegation selection and collection (v1.2.2)

An explicit delegated command arms preflight on a bound host. A natural-language hint is advisory.
After a main-host prompt hook records the session binding, dispatching a delegated command with
the bound session selects the request and admits the job in one session transaction. This includes
a dispatch chosen from natural language. If preparation is needed, call `delegate-select` first
and dispatch with the returned generation in `--request`. The session transaction binds it to one admitted
job and task. Ordinary prompts preserve that selection. A new fork has its own binding.
Legacy callers that start an unselected job keep their original output contract.

| Runtime phase | Main host action |
| --- | --- |
| Armed or selected | Read instructions, prepare verify or browser input where applicable, dispatch the selected request. |
| Running | Wait on the original transport, inspect the bound session, or request authorized cancellation. The gate answers "Wait for the original runner" and refuses reads of the result. |
| Terminal job on disk | Collect the original output. If transport was lost, `delegate-result` with the generation retrieves the same owned job. For a direct dispatch whose generation was never delivered, `delegate-select` for the same pending command returns its generation. |
| Returned | Pass the result to the main turn: open `output_path` with the file-read tool, or `cat`/`head`/`tail` on that one file (an interpreter is never a read). Send `delegate-ack` with the receipt from `meta.delegation` in a subsequent call. The gate's guidance names these steps, not the receipt. A verify pointer carries `meta.verdict`: `ok: true` means the run completed, not that it passed (exit 2 for a non-pass verdict). |
| Collected | Assess the evidence. Report an error result and obtain user authorization before local fallback. |

Dispatch replies carry the selected request ID in `meta.generation`, including admission
errors, timeouts and recoverable worker exits. If the entire response is lost, call
`delegate-select` with the original session and command. Use its generation to poll the
admitted job or retry the identical dispatch with `--request` when admission or worker
recovery is required. Polling, cancellation pending cleanup, and terminal publication leave project reads restricted.
An acknowledged receipt can be retried. A later generation rejects the old receipt. For a host
denial before admission, `delegate-abort` takes the selected generation. Browser preparation
and subsequent invocations each have separate generations. The second-agent role cannot run
the collection controls. They grant no execution, commit, or browser permission.

Hook enforcement applies to intercepted calls with the host binding and applicable enforcement mode.
The private routing decision before selection, returning a nested result to the main turn, and
assessing its meaning also require the shared prompt protocol. Legacy hooks and launchers need
upgrading together. If selection or request flags are unsupported, report the mixed installation.
Doctor records observed refusals and skips. A quiet log alone does not show enforcement.

The Claude Code hooks are the same on every OS: `<hook>.sh` is a bash launcher (Git Bash
on Windows, named by absolute path in `settings.json`, which also sets
`env.CLAUDE_CODE_GIT_BASH_PATH`) that runs the Python pinned in `~/.claude/hooks/python.path`
(else resolves a Python 3.11+ by running it) and execs `workflow_hooks.py <hook>`, which reads
the payload from stdin as UTF-8 and runs `<hook>.py` with it in memory — never through the
environment, which Windows caps at 32767 characters per variable; no `.ps1` ships. Agy runs no launcher: its hooks.json names the interpreter and `agy-host.py`
directly ([reference, "Hosts"](reference.md#hosts)). The full prompt-layer list, with what each contract requires, is in
[reference.md, "Kontrak lapisan prompt"](reference.md#kontrak-lapisan-prompt).

What *is* checkable is the second agent's output, because it comes back through the
runtime: see `core.evidence.contract.contract_warnings`. Those are reported, never fatal.

The `execution-gate` hook and the pre-flight gate hooks (`intent-gate-check`, `agy-host`,
`codex-host`, `opencode-host`) record their refusals: one line per block or warning in the
bound session's `runtime/gate-blocks.jsonl` (`at`, `hook`, `rule`, `tool`, `mode`, `exit`,
`plan_id`; never the path, command, or prompt), fail-open, with best-effort compaction above
256 KiB. A project test command run by shell during an active execution is recorded as
`execute_direct_test` on all four hosts. Recognised malformed calls to `.workflow/{run,check,inspect}.sh` (pipes, redirects,
chaining, double quotes, or shell expansion outside single quotes) are classified as
`runner_malformed` rather than generic `preflight` or `session_binding`, while well-formed
session-scoped calls with a missing, duplicate, or mismatched `--session` report
`session_binding` across all four hosts' armed pre-flight paths. `--command doctor` aggregates
recent `gate-blocks.jsonl` rows under `checks.gate_blocks` using bounded per-file and total
scan limits, a seven-day window, allowlisted hook/rule labels (unknown values bucketed as
`other`), and explicit `none` / `ok` / `partial` / `unavailable` status without marking normal
refusals as readiness issues. Whether a recorded block was legitimate is still judged from the
transcript.

Claude's execution gate also records checks it could not perform: missing helper, payload,
session/workspace, or an exception. These remain fail-open and emit an unavailable warning.
Without a runtime directory, a minimal fallback uses `~/.claude/gate-skips.jsonl`; new rows
carry a project `root_digest` rather than its raw path. Doctor accepts both that form and
older `root` rows. Intentional enforcement `off` is recorded separately without a warning.
`checks.execution_gate` reports configured mode and recent failures independently; an
`unconfirmed` observation proves neither that hooks ran nor that they are trusted. A missing
Python interpreter prevents this fallback from running at all. The global hook stays
silent outside an Exoma workspace. Subdirectory observations use the owning workflow's
root digest, stopping discovery at a separate repository boundary. Claude sessions are
bound to the nearest workspace under the same boundary rule, and the approval writers and
enforcement share that root ([reference, Hosts](reference.md#hosts)).

Codex runner invocation follows the host's current permissions. Escalation is conditional,
and forbidden escalation arguments are omitted. A host denial before process creation is
reported from the tool result; Exoma cannot return JSON for a process that never started.
No shell/prefix substitution or weaker policy is a recovery path for an explicit denial.
See [reference, Hosts](reference.md#hosts) for authorization and failure distinctions.

Codex contracts and skills display `$exoma-<command>` throughout their rendered body and
metadata. Shared source command tokens are rendered before skill frontmatter; command-only
selection also applies to help. Hook hint/binding helpers accept an optional host profile,
with legacy defaults for existing callers. Codex supplies its own profile explicitly.

`run.sh ... --main-host codex` forwards an optional presentation context to the CLI.
The CLI formats an allowlist of first-party guidance fields, leaving delegated content,
digests and protocol identities untouched. This option neither selects the child provider
nor grants permissions. Upgrade an older workspace through `exoma upgrade --work-dir <root>`
before using it. In Codex, continue an `exec_command` session with `write_stdin`; a code-mode
cell ID is instead resumed with `functions.wait`. The tool schema determines available
wait parameters; no fixed initial ten-minute tool timeout is assumed.

On the bound Codex hook path, stateful runner calls must supply the authoritative session,
even without an armed delegated marker. Named and legacy positional arguments are parsed
before dispatch; task text is never interpreted as options. Duplicate or missing session
options fail the binding check. Other hosts keep their existing behavior through optional
expected-session context. This check cannot establish enforcement on paths where hooks are
absent, untrusted, disabled, or not delivered.

Rule levels describe capabilities. Registration checks, `trust_status: unknown`, and
`observation_status: unconfirmed` remain separate facts. Warn mode reports without blocking.
Neither complete registration nor the absence of recorded failures proves active protection.

Knowledge retrieval verifies current sources per claim before injection, retaining separate
document applicability. Unusable claims and their summary text are excluded; working-tree
edits invalidate committed-source shortcuts. Applicability includes staged, unstaged, and
untracked paths and does not assume detached HEAD is production. Index entries flagged
`assume-unchanged`/`skip-worktree` count as changed, Git names are decoded from bytes with the
file system encoding, and a source reached through a symlink is checked (ignore, secret
pattern, applicability) by its in-project target and never takes the commit/blob shortcut.
The knowledge document schema is unchanged; served claims add `freshness` metadata.

## Execution-scoped verification findings

A standard delegated verify binds a round to the current execution, its history revision
and input fingerprint. The runtime assigns finding IDs at publication. The reviewer gets
a round-specific sidecar before dispatch with up to 32 open findings, previous diagnostic
references, recent resolved findings and planned checks. Open findings beyond this window
stay open and rotate into later reviews. Runtime tests run after the review. The result
exposes the reviewer's blockers separately from the merged verdict. A runtime test that
fails or cannot run is a blocking finding; one cut off by the time limit is a
`not_verified` gap, so the verdict is `incomplete` rather than `fail` (the finding history
still records the timed-out check). A `fail` verdict leaves the execution read-only to
the host gates, which still pass the runner's recovery calls: an unchanged execution is
re-verified, and a fix needs a revised plan and a new execution.

The optional `[FOLLOWUP]` block carries one JSON object per line before `[VERIFICATION]`.
A reviewer associates a new blocker with a behavior using its one-based blocker index and
selection obligation ID. For an existing finding the reviewer echoes the exact ID and
explains the diagnosis, strategy, current evidence and outcome. Missing, duplicate or
unusable rows leave the finding open. Repeated experiments on identical inputs require
a reason to close a finding. A fresh outcome for a required command updates the retry
baseline when the run has an input fingerprint and a diagnostic receipt. A refused,
unrelated, reused, or missing check preserves the previous observation. An unknown
prior input requires an explicit repeat reason for closure. A regressed finding references a current blocker and retains
its first origin. Independent discoveries receive new IDs.

Publication writes verdict, coverage, finding records and round observations together in
the execution transaction. A worker pins the round at admission. Its completion checks
attempt ownership and cancellation after cleanup. A durable job checkpoint precedes the
execution write. Recovery of that checkpoint commits or reuses the same round, then
finishes the job. A collector can publish a dead worker's checkpoint under the same
attempt. The selected host collects outside the execution lock and revalidates ownership
and the terminal digest before issuing its receipt. Repeated collection of the same
terminal result returns the same receipt. Stale cleanup preserves a checkpoint.
Package update and upgrade of the affected workspace wait for result collection.
A competing request leaves ownership with that job. Publication rejected
because the execution, inputs, or history changed returns an incomplete verdict
and a nonzero verify exit. The diagnostic retains the review content and test receipts.
Legacy jobs bind to the plan and execution timestamps present at admission.
Ordinary terminal collection reads the saved result. A crash before the checkpoint can
still lose a consumed test request and produce an incomplete review on recovery.

The effective verify verdict follows the normal routing and coverage policy. The follow-up
assessment is advisory. For a deployment decision, maintainers examine confirmed
introduced defects, verify- and release-due obligations, and outstanding technical debt.
Record the owner, scope and rationale of any accepted debt in the release evidence.
The initial ledger models blocker closure and recurrence. Risk acceptance remains a
separate maintainer decision. Syntax checks, browser-only reviews and standalone verify do not
establish finding closure. Older executions without history start at revision zero.

## /.verify-browser

`--command verify-browser` is a **delegated** command: listed in the DELEGATED registry of
the shipped `CLAUDE.md` and in `intent-map.json`, so the pre-flight gate applies to it as it
does to `verify`. Division of work: the secondary agent drafts the spec (stage 1) and reviews
the browser evidence (stage 3); the browser itself is driven by the **runtime player**, a
child process this runtime starts (stage 2). Neither main_agent nor the secondary agent
(read-only sandbox) runs the browser.

It is a background command like `verify`, dispatched from
`Executor.execute()` to `core/evidence/e2e/runner.py` under the one runtime lock the call
holds. Stages that need a provider go through `Executor._run_delegated` directly — never
back through `execute()`, whose fact ingest, evidence indexing and fan-out bookkeeping
belong to public commands.

The request is `.workflow/data/sessions/<session>/e2e/request.json` (`.workflow/sessions/…` in a workspace not yet on layout 2)
(`core/evidence/e2e/request.py`):

```json
{"version": 1, "phase": "auto", "settings": {...}}
```

`auto` is the skill's default: one invocation prepares a fresh spec, validates it, then
continues through the player and review under the same runtime lock. It consumes the
preparation directly in memory, never a persisted draft. `scenario`, `existing_tests` and
`spec_notes` are refused on an auto request, so an old manual handoff cannot replace the
current preparation. Invalid/blocked preparation, missing credentials (`env_missing`) and
unapproved read-only proposals (`read_only_approval_required`, with `meta.e2e.read_only_pending`)
return a draft without starting the player or review. Approved endpoints are compared using
the player's normalized scheme, host, port and exact path. After supplying missing material
or approvals, invoke auto again: it prepares afresh rather than replaying an earlier draft.

Explicit `draft` and `run` remain compatible: draft prepares only, while run takes a required
`scenario` object and optional `existing_tests`/`spec_notes` lists. They are not the normal
skill handoff any more.

Settings resolve in three layers, each overriding the one before it: the shipped defaults
in `default_settings()`, the project's `e2e` section in `.workflow/config.json`
(`request.config_settings()`), then the request's own `settings`. The middle layer is what
lets a configured project run without being interviewed again. The two layers are validated
differently on purpose: a malformed value in `config.json` is a WARNING that falls back to
the shipped default (named in `meta.e2e.config_warnings`), because config.json is shared by
every command and one typo there must not stop work that never reads it; the same value in a
request is `request_invalid`, because the user confirmed it for this run.

Five keys skip the request layer entirely (`CONFIG_ONLY_SETTINGS`): `allow_remote`,
`allowed_origins`, `existing_test_command`, `existing_test_allowlist`,
`existing_test_timeout_s`. They are policy over the request — which origins a run may reach
off loopback, and which argv the runtime executes with the user's environment — and the
request is written by an agent, so a request able to set them would authorise itself. They
resolve from the defaults and `config.json` only; a request naming one is `request_invalid`
with a message pointing at `config.json`, never a silently dropped value. `base_url` stays a
request key: a run may pick its target, and that target is judged by the config's origin
policy.

`settings` keys (defaults are smoke-test starting points, not calibrated limits):
`base_url`, `browser`, `headless`, `slow_mo_ms` (pause after each browser action for a
watchable headed run; 0..5000, counts against `total_timeout_s`), `nav_timeout_ms`,
`step_timeout_ms`, `idle_timeout_s`, `total_timeout_s`, `probe_max_elements`,
`allow_remote` and `allowed_origins` (config-only), `allow_side_effects` (judged by the addresses the write
hosts resolve to; see below), `allow_local_side_effects` (default `true`: non-destructive
writes to loopback, `*.localhost` and `.test` need no further opt-in; see below),
`allowed_read_only_requests` (`"POST /path"` or `"POST http(s)://host/path"`,
exact path, no wildcard or query, at most 20; see below), `allowed_destructive_requests`
(`"DELETE /path"` or a full URL, route templates such as `/api/items/:id` allowed,
wildcards are not, at most 20; see below), `secrets_profile` (a
`secrets.json` profile name; empty = the file's `default`), `secrets_template_profiles`
(profile names a newly created `secrets.json` gets; at most 20, unique),
`fail_on_console_error`, `max_retries` (how many extra browsers one run may start; see
below), `ignore_repeat_brake` (see below), `keep_created_data` (default `false`; with
`allow_side_effects`, lets a `creates_test_data` step carry `no_cleanup_reason` instead of a
cleanup, reported as cleanup `not_planned`), `artifact_max_mb`, `existing_test_command` (config-only; an argv template run
without a shell; `{files}` and `{base_url}` expand), `existing_test_allowlist` and
`existing_test_timeout_s` (both config-only). An unknown key or a wrong type is `request_invalid`, not a silent
fallback; `allowed_mutation_paths`, removed, is `request_invalid` with a message naming
what replaced it. Hybrid review is not a setting: it always runs.

| Phase | Stage | Command / route | Reply contract | Ends when |
| --- | --- | --- | --- | --- |
| all | request | — | — | missing or malformed → `incomplete: request_missing | request_invalid` (not recorded) |
| all | preflight | — | — | `base_url` policy, write policy (`allow_side_effects` with a write host that is not loopback or `.test` and resolves public, link-local or nowhere → `spec_invalid`), Playwright, browser, or URL reachability fails → draft/auto `blocked`, explicit run `incomplete` with that reason |
| auto | 1 | `e2e_spec` | validated preparation | ready and all input/permission gates clear → stages below in the same invocation; otherwise return `[E2E DRAFT]` without a verification verdict |
| draft | 1 | `e2e_spec` (internal route, role exploration; refused by `main.run()` and absent from the CLI) | standard `[EVIDENCE]` … `[DIGEST]` with an `[E2E SPEC]` section inside | a proxy failure (returned as-is); otherwise always — `[E2E DRAFT]` with status `ready` or `invalid` (spec missing after one targeted continuation, still invalid after one repair, refused by policy, ungrounded) |
| run | spec | the request's `scenario` | — | refused by validation → `incomplete: spec_invalid`; malformed secrets.json, an unknown profile, or several profiles and none selected → `secrets_invalid`; an unresolved `${ENV}` → `env_missing` |
| auto/run | existing tests | `config.json e2e.existing_test_command` over allow-listed files | exit code | never by itself — covered claims become proven (exit 0) or `unknown` (anything else) |
| auto/run | 2 | runtime player child process (`python -m core.evidence.e2e.player` → `browser.run_scenario`) | JSONL events (`progress`, `request`, `cleanup`, `observation`, `artifact`, `harness`, `heartbeat`, `result`; shapes in `classify.py`) | never by itself — its report decides; skipped when the scenario has no steps; retried under the rules below |
| auto/run | 3 | `verify` with an `[E2E EVIDENCE]` block in the prompt | ordinary `[VERIFICATION]` | skipped when the browser could not finish; a failed review is a declared gap, never a softer verdict |
| auto/run | normalise | — | canonical `[VERIFICATION]` on `result.content`; `meta.verdict` set before `_finalize_verify_result` | — |

Stage 1 gets at most two follow-ups in the same provider thread, each at most once. A reply
with evidence and no `[E2E SPEC]` gets the targeted continuation (`spec.spec_continuation_prompt`).
A section that arrived but did not validate — the scenario outside its fence, invalid JSON, a
value outside an enum such as `side_effect`, a retired selector key, a policy or grounding
refusal — gets one repair (`spec.spec_repair_prompt`) quoting the validator's messages (at
most `MAX_REPAIR_ERRORS`) and asking for the complete corrected section; the repair reply
replaces the first section and is validated from scratch. Still invalid after that, the
draft is `invalid`. `meta.e2e.repair` records `{attempted, errors, recovered}`; without a
`provider_session_id` nothing is asked and it says `reason: no_provider_session`. Before this,
every section that arrived broken ended the draft on its first attempt, which is the shape
first drafts most often have.

Origin and write policy are two different questions, answered by two different things
(`core/evidence/e2e/preflight.py`). WHERE a run may point is about names: a loopback host, a
`.test` name (reserved for local development by RFC 6761, so it cannot be a public host, and
therefore needs no `allow_remote`), or an origin listed in `allowed_origins` behind
`allow_remote`. Crossing to any other origin mid-run still needs that origin listed,
whatever class base_url belongs to.

WHAT may be written to treats loopback and `.test` alike (`is_local_dev_host`): both are
local development by definition, take writes with no lookup, and get no pin — the one thing
that can still point a `.test` name elsewhere is the user's own resolver. Every other write
host is judged by address: with `allow_side_effects` true, `write_network()` resolves
base_url's host and every allow-listed origin's, and refuses the run (`spec_invalid`) if any
of them has a public address, a link-local one (169.254.0.0/16 is the cloud metadata
service), or none at all. A name that resolves to both private and public addresses is
refused on the public one. Each approved name is pinned to the address it resolved to —
including a name that resolved to loopback, such as `127.0.0.1.nip.io`, whose owner can
answer differently on the browser's own lookup; only a loopback NAME is left unpinned. The
approved names and pins travel to the player as `write_hosts` and `host_pins`; chromium is
launched with `--host-resolver-rules` (an IPv6 pin in brackets) so a name cannot resolve
elsewhere between the check and the write, and a browser whose resolver cannot be pinned is
refused a pinned write for exactly that reason. The guard never resolves anything itself —
asking DNS a second time is what rebinding exists to exploit.

Redirects never reach the route handler: Chromium follows them itself (measured against
Playwright 1.60 — a POST answered 307 re-sent its body to the new address unseen). So an
approved write is not continued but fetched by the guard with `route.fetch(max_redirects=0)`.
A 307/308, which keeps the method and body, is judged by the same write rule before each hop
is sent (at most `browser.MAX_WRITE_REDIRECTS`); a 301/302/303 is handed back to the browser
as a GET once its target passes the navigation policy; a refused hop aborts the request and
enters the ledger as blocked with the reason. `route.fetch` runs outside Chromium's resolver
rules, so a pinned host over http is fetched at its pinned address with its name in `Host`,
and a pinned host over https — which cannot be held to an address that way — is refused
unsent. A TOP-LEVEL navigation redirected off policy cannot be stopped this way without
breaking the page URL: it is detected from the `request` event after the browser followed it
and fails the step as `navigation_blocked`, saying so.

Tag proposals (`core/evidence/e2e/tagging.py`): after a run, every step that PASSED whose
winning selector had provenance `source` and a `selector_provenance.ref` of `path:line`
becomes a proposal to add `data-e2e="<step id>"` to that line. Each is validated against the
repository as it is — inside the project root, a template suffix, not git-ignored, the line
exists, holds exactly ONE opening tag and no commented-out markup (a line addresses a line,
not an element, so `<div><button>` is refused rather than resolved as the div), and does not
already carry the attribute — and the whole
plan, `ready` and `skipped` with reasons, is written to `tag-proposals.json` and summarised
in `meta.e2e.tags`. The runtime never edits a template: the user confirms the batch and the
main agent applies `old_line` → `new_line`. `apply()` re-checks both the line AND the path: the
plan was made before the user was asked, which is time enough for the path to become a symlink
out of the project. Selector VALUES never enter the event stream resolved: `selection` carries
key names only, and what a step expected (`selector`, `text`, readiness `unmet`, `contains` /
`equals` / `matches`) is reported from the PLACEHOLDER scenario the runner hands the player
as `display_scenario`, since a value can be a resolved credential shorter than
`redact.MIN_SCRUB_CHARS` and therefore unscrubbable. Elements found by
heuristic or by probing the live DOM are never proposed — there is no map from a runtime
selector back to the template that rendered it, and the rendered DOM is framework output,
not source. `knowledge_claims()` turns applied tags into anchored claims for `/.promote`.

Retry (stage 2 only, `runner.RETRYABLE_REASONS`): a run that ends `incomplete` for an
environmental reason — `harness_error`, `unknown_origin`, `stuck`, `timeout`,
`output_truncated`, `launch_failed` — starts the browser again, up to `settings.max_retries`
(default 2, hard ceiling `runner.MAX_RETRIES`). Two consecutive attempts whose verdict,
reason and per-step outcomes all match stop the loop and are marked `stable`: the run is
reproducible, not flaky, which is the one thing a retry was there to establish. Never
retried: a `fail` verdict (the application broke the claim, and re-rolling a real bug until
it hides is what this package exists to prevent), the reasons a rerun cannot change
(`playwright_missing`, `browser_missing`, `base_url_unreachable`, `spec_invalid`,
`env_missing`, `player_unavailable`, `scenario_error`), and any run with `allow_side_effects` true — its
first attempt's write may already have reached the server. Attempt 1 owns the run's `e2e/`
directory; each retry writes to `e2e/retry<n>/`, and `meta.e2e.attempts` lists them. One
`artifact_max_mb` budget covers the run directory and every `retry<n>/` together.

That loop lives inside one invocation. Across invocations there is a second brake, keyed on
origin and failure BUCKET in the session state (`state.note_e2e_outcome`): three runs in a
row against the same origin ending the same way reach the limit, and a run is refused before
a browser starts, `incomplete` with reason `repeat_failure` and the streak in
`meta.e2e.repeat`. Which run that is depends on the gate that counted the third. A browser
run is counted after its report, so the one refused is the NEXT invocation. A preflight
failure is counted at the gate and read straight back, so the invocation that writes the
third streak is itself the one refused — not a fourth. It is checked twice, in the two places a limit can be reached: at the
preflight gate, which is where a repeating environment failure actually lives, and again
once preflight has PASSED, before anything starts a browser. It used to be checked before all of them, which cost it
the only evidence that the counted problem was gone: three runs with Playwright missing
reach the limit, the user installs Playwright, and the fourth is refused before preflight
can notice. The streak is cleared by a run that passes, and the brake was standing in
front of the run that would have cleared it. The bucket is one of three (`classify.repeat_bucket`): `timeout` for a
run that ran out of time, `harness` for one the environment stopped, `app` for one the
application failed. Coarse, because one obstacle answers to several reasons in turn —
`base_url_unreachable`, then `stuck`, then `harness_error` — and an exact-reason key started
a fresh streak of one at every rename. The three rungs are three different things to do
next: wait or raise a limit; fix the environment; fix the application. An app failure has no
`reason` of its own — the failing app IS the verdict — so keyed on reason it was the one
outcome that could never accumulate, which is the outcome most worth braking on. The latest
reason still travels in the record as the detail the refusal quotes back.

Since agent-workflow 3.7.3 the `app` bucket is narrowed by a failure signature
(`classify.failure_signature`, versioned `v1:<digest>`). An `app` streak continues
only when the new failure has the same signature: the same page (`url_after` through
`sanitize_endpoint`, query and fragment dropped, identifier segments folded to `:id`), the
same action, the same field (the step's `selector`/`selector_candidates`/`within` as the
placeholder scenario wrote them), and the same condition (the error kind, the step's
`contains`/`equals`/`matches`/`text`/`value` except on `fill`, and the unmet readiness
conditions). It excludes the step id, so renaming a step is not a fix, and the free-text
detail, so a timestamp in a message does not make every run new. A `fail` with no failed
step is signed by the run's reason. Different app failures on one origin are different
things to fix, not one loop: keyed on the bucket alone, a login form that had not rendered, a
redirect the runtime itself held back, and that redirect again became one streak, and the
fourth run was refused. `timeout` and `harness` carry no signature and stay coarse, for the
reason above. An `app` record written before signatures existed (no `signature` field) is
read as no streak.

When a short resolved input hides the observed URL, the runner computes the signature from
the player's original URL in memory. Query strings and volatile identifiers still fold
into the same route. If the normalized route itself needs redaction, the session record
stores a `private-v1:<HMAC>` scoped to the project, session and origin using the private
browser receipt key. Without that key, a hidden route cannot accumulate a streak. The
public failure report continues to show `[withheld]` for the hidden URL.

Every counted outcome also records `runtime`, the runtime's own identity
(`runner.runtime_identity()`: `TOOL_VERSION` plus a digest of `core/evidence/e2e/*.py`). A
streak at the limit written by a different runtime is released before braking, with
`meta.e2e.repeat_released: {by: runtime_changed, …}`. The project fingerprint below cannot see
the runtime, and a fix made during development does not bump the version. A record without
`runtime` says nothing either way and is not released by this rule.

A run is counted at two points, not one. After a browser report, keyed on that report's own
verdict and reason; and at the preflight gate, which a refused run never gets past — an
outcome written only after a browser report left `base_url_unreachable` and
`playwright_missing` counting for nothing, however many times the same missing dependency
stopped the same run, so the streak stayed at zero and the brake never fired against the
shape it was built for. By reason, not by "preflight failed": `runner._REPEATABLE_PREFLIGHT`
is `playwright_missing`, `browser_missing`, `base_url_unreachable` — what the environment
owns. Everything else is the caller's own input, including the `spec_invalid` that preflight
itself returns for a base-URL or write policy the request named, and `secrets_invalid` and
`env_missing` from the gates above it. Coming back with those corrected is the fix working
rather than a loop, so braking there would lock someone out on the third attempt at a
password and leave a new session as the only way to try a fourth. A draft is never counted —
it starts no browser, so repeating it costs nothing — and neither is `repeat_failure` itself,
which would extend the streak it has just reported. Nor is a browser run whose every
undecided failure was the scenario's own (`scenario_error`, `classify.NOT_COUNTED_REASONS`):
a guessed selector that matched nothing or too much, a write or navigation the run's own
policy refused. The next run is a different scenario, so it is not a repeat, and it neither
adds to a standing streak nor clears one — a scenario typo must not erase a streak of real
environment failures behind it (`meta.e2e.repeat_not_counted`).
For the environment buckets: bucket rather than step outcomes, deliberately — the loop this catches
edits the scenario between attempts, so a step-level key would reset every time and count to
one forever. What twelve such runs have in common is never the steps; it is the environment,
the data or the credentials underneath them. A `pass` clears the streak, and so does a new
session. So does a change to the project: every counted failure stores the project's
fingerprint (`fingerprint.project_fingerprint` — HEAD, the tracked diff and the untracked,
non-ignored files, all outside `.workflow/`), the newest one kept. Before braking, a streak
at the limit is compared with the project as it is now; a different fingerprint means the
application changed since the last failure, the record is cleared, and the run goes ahead
with `meta.e2e.repeat_released: {by: change_detected, …}`. Scenario and request edits live
under `.workflow/` and leave this fingerprint unchanged. Outside Git there is no
fingerprint and this release never fires. When the brake refuses, the record is also written
to the browser knowledge store as a `repeat_failure` entry (origin, bucket, reason, streak,
fingerprint, signature — one entry per distinct app signature), offered first to every later draft for that origin, in any session; a passing
run against the origin with no outstanding assertion gaps retires it (`meta.e2e.repeat_failures_resolved`). A hint, never a
gate. So does a preflight that passes, for a streak preflight itself
wrote — one whose recorded `source` is `preflight`. Neither the bucket nor the reason can
carry that. Not the bucket, because `harness` and `timeout` are where a browser run’s own
incompletes land too, so clearing by bucket retired a streak of real timeouts every time
preflight managed to reach the host, which it does on every run. Not the reason either,
because the player emits `playwright_missing` and `browser_missing` of its own when a
launch fails — the same words preflight uses. So the gate that wrote the streak is
recorded on it. A streak both gates wrote is `mixed` and is nobody’s to retire, as is a
record from a build before the field existed; what clears those is a run that passes.
Preflight is evidence about what preflight wrote and nothing else. A streak already at the limit is never overwritten either — an
`app` streak used to be replaced by the first `playwright_missing` that came along, bucket
`harness` and the count back at one, so a missing dependency retired the brake that was
holding a broken application at bay. A localized app failure also records a versioned
strategy from the validated placeholder scenario. At the limit, the runtime compares
the candidate through the failed step, including the ordered prerequisites, action,
selectors, scope and effective conditions. A material edit or deletion admits a browser
run. Step renames and edits confined to the unreached tail keep the brake in place.
`run` uses the validated request. `auto` prepares a fresh ready draft before this
comparison. A brake with a missing or unsupported strategy retains its previous behavior.
The decision precedes existing test commands and browser playback.
The runtime reserves the ordered step fingerprints through the failed action before
dispatch. Until an outcome replaces that failure record, it retains every reservation.
After an interruption, a candidate sharing the reserved prefix stays blocked. An
ambiguous boundary or an old reservation without comparable steps also keeps the brake.
The runner reserves project tests immediately before launching their command, then
reserves the browser prefix before playback. Project test reservations use a scoped
HMAC of the expanded command for each file and the registered credential inputs.
Within the same origin, changing the base URL affects the reservation only when
the command expands `{base_url}` into an argument. After an interruption, a batch
containing any reserved test with the same inputs stays blocked even if the
browser steps or the file order change.
Pending project tests are stored per session and origin. Before a runtime upgrade
can release an old failure streak, the runner moves its pending test reservations
into this history. It checks the history before every project-test launch, including
after a runtime change or an explicit repeat-brake override. HTTP port 80 and HTTPS
port 443 may be explicit or implicit. Legacy receipts are compared using the origin
spelling that produced their HMAC. A terminal result and its stored report release
that run's reservation. After a forced timeout, cleanup is best effort and the
reservation stays pending even if the direct child has exited. That invocation records
an incomplete timeout report and skips browser playback and retries while cleanup is
unconfirmed. Browser-only runs and completed unrelated tests
leave earlier interruptions pending. An old receipt whose key cannot be compared
keeps project tests blocked for its session and origin. Inspect the previous run's
side effects before starting a fresh session.
Unreadable reservation or coverage history yields a blocked draft during preparation
(including the preparation stage of auto). A run returns an incomplete verification.

`meta.e2e.repeat_released` records `by: strategy_changed`, the original run and attempt,
and the steps affected. Assertions from the failed receipt remain outstanding until
observed, even if a later timeout replaces the failure streak. For DOM and title
assertions the runtime compares fingerprints of the observed page, and for DOM it
also matches the winning selector candidate. For a URL assertion it checks the
original predicate on the origin of the URL sample that decided the assertion.
A repaired redirect can change path. A later navigation cannot replace that sample.
An unknown historical target keeps a removed assertion in `coverage_gaps`.
When every candidate in a DOM assertion matched zero elements on the observed page,
an uninterrupted assertion can recover through a unique match in the same ordered
candidate list, scope and page. An incomplete search or a run on a different page
cannot retire that evidence. A previously identified winning candidate still has to match.

For assertions whose predicate, preceding actions, DOM waits or readiness checks use placeholders, the runtime
compares a session-, project- and origin-specific HMAC of the relevant inputs.
An older receipt without a required input binding leaves the obligation open.
For pages with a credential in the URL, the runtime derives a versioned HMAC from
the observed URL before redaction. Reports continue to use the redacted URL.
The user key lives outside the project in the private Exoma profile and is protected
by user permissions on POSIX and DPAPI on Windows. Losing the key leaves earlier
obligations open. Missing evidence in an older receipt stays unknown. For a title
or DOM predicate, navigation during the observation prevents a target match.
The reviewer evidence and canonical `not_verified` include outstanding gaps, even when
the browser passed every step of the shorter scenario. A claim-level existing test
cannot discharge the missing browser observation.
An outstanding runtime assertion declares `INCOMPLETE` with exit 2 on direct, awaited
and stored verification results. An application failure keeps its failing verdict.

After an external fix, `settings.ignore_repeat_brake` admits a run explicitly.
Off by default, and the refusal names it. Pinned in a project’s `config.json` it is
not one run but every run, which is a project deciding it does not want this brake. A run that
PASSES only on a later attempt is not a clean pass: the verdict carries a gap naming the
reasons the earlier attempts ended on (`passed only on attempt N of N`), so it is
`incomplete` — `timeout` and `not_ready` are also what an intermittently broken app looks like.

Headed is the default. On a Linux machine with neither `DISPLAY` nor `WAYLAND_DISPLAY` set
(CI, a container, SSH) a headed run is launched headless instead, with a
`meta.e2e.config_warnings` entry; Windows and macOS always have a session to open a window in.

A job running `verify-browser` whose worker dies is not recovered: recovery would replay the
whole scenario, writes included, on top of what the dead attempt already sent. The worker
fails the job with `worker_died`, `meta.reason: not_recoverable`, and releases the lock.

A draft's `meta.command` is `verify-browser`: it carries no verdict, exits like any
non-verify command, is finalised under its own name (never counted as a verification),
and writes `draft.json` beside the request as an audit artifact. Auto consumes that
invocation's preparation in memory; it never reads the file back. A run's `meta.command` is
`verify` with `meta.invocation: verify-browser`, so its verdict, exit code, and acceptance
metrics are the ones every verification uses.

Credentials: `${NAME}` placeholders resolve from one profile of `.workflow/e2e/secrets.json`,
then from the process environment. The names are a registry in code
(`core/evidence/e2e/request.py` `CREDENTIAL_KEYS`: `E2E_USER`, `E2E_PASS`); another
credential is a new registry entry, never a name a scenario or second_agent invents:

```json
{"default": "qa",
 "profiles": [{"name": "qa", "credentials": {"E2E_USER": "...", "E2E_PASS": "..."}},
              {"name": "admin", "credentials": {"E2E_USER": "...", "E2E_PASS": "..."}}]}
```

`profiles` is a list of uniquely named profiles; `credentials` holds registered names with
string values; `default` names a listed profile. The pre-list object shape
(`"profiles": {"qa": {...}}`) is `secrets_invalid` with the new shape in the message — it
is never read and never converted. The request selects a profile by name
(`settings.secrets_profile`); empty means the file's `default`, or its only profile. Several
profiles with neither is `secrets_invalid`, never a guess — trying another account is
another run with another name. An empty string is an unfilled slot, not an empty
credential. When a draft finds a placeholder unset and the file does not exist, the draft
creates it from code — the registry's names, empty, in one profile per
`secrets_template_profiles` name (the selected profile first; `default` when none), with a
JSON serializer — and says so. Creation writes a private temporary file and publishes it
with a hard link, which fails if the name exists, so an existing file, one saved meanwhile,
or one a concurrent draft created first is never rewritten. Errors name a profile, a
credential position, or a JSON line — never a value, and never a key that failed validation
(a value pasted into the key slot is what that error reports), except that a registered
name in the wrong case is pointed at its spelling. The process environment is consulted for
registered names only. The whole selected profile reaches the existing-test command's
environment and is scrubbed from its output. The resolved values reach the player only
inside the scenario on stdin. A resolved value shorter than the scrubber's 4-character
threshold suppresses page HTML. The credential name appears in
`meta.e2e.secrets.unscrubbable`. Live events, reviewer evidence, project-test output
and stored diagnostics withhold text containing short resolved inputs, including
encoded page echoes. The player evaluates assertions against the original values.

Literal credentials in agent-written input. The task, the stage-1 draft, and the request
are written by agents, and a credential sometimes arrives typed out instead of as
`${NAME}`. Before anything else uses them, the runner looks each one up against the same
lookup the player resolves from (the selected profile plus registered environment names)
and puts the placeholder back (`core/evidence/e2e/redact.py` `scrub_literals`; the
page-echo scrubber `scrub_resolved` likewise leaves `step_id`, `id`, `claim_id`, `cleans`,
`action`, `type`, `kind` and `after_step` in player events untouched): a string
that IS a value of 4 or more characters is replaced wherever it sits; a value inside a
longer string only when it stands as its own token and is at least 8 characters for a
letters-only value, or at least 4 for any other value (digits, `@`, symbols) (not
glued to a letter, digit, `-` or `_`), so a credential that is an ordinary word never
rewrites an identifier such as the step id `fill-password`; structural fields (`id`,
`claim_id`, `cleans`, `action`, `side_effect`, `severity`, `version`, `covers`, `kind`,
`type`) are never rewritten at all, and in selector fields (`css`, `text`, `label`, `name`,
`role`, `e2e`) a value made only of letters (a plain word) is matched only as the whole
text, while any other value (an email, digits, symbols) is still found as a token inside it; a value under 4 characters only when it is
the whole of a `value` (or `password`/`secret`/`token`) field — what a `fill` types — and
never in an enum, an id, or a key. Keys are never rewritten. The task is scrubbed before the stage-1 and
stage-3 prompts are built, the draft after parsing and before validation and `draft.json`,
and `request.json` is rewritten in place on disk. The run continues — the placeholder
resolves back to the same value for the player — and is flagged: `meta.e2e.secret_literals`
maps `task` | `draft` | `request` to the credential names found, and a `config_warnings`
line says the same. Values never appear in either. Independently of the lookup, a `fill`
into a field whose selector names a password (`password`, `passwd`, `passcode`, `pwd`) must
carry a placeholder; a literal there is `spec_invalid`, which catches a password the lookup
does not know yet. Not covered: the raw provider reply archived before parsing
(`response.last.md`, `output.raw.md`), job records that store the task before the runner
sees it, and a value shorter than 4 characters anywhere but a whole `value` field.

`[E2E SPEC]` sections: `claims` (`id | severity | description | source_refs`),
`existing_tests` (`path | covers | confidence`), `coverage_gap`, `scenario_json` (a
fenced JSON scenario), `spec_uncertainties`. Validation runs in both phases, before any
`${ENV}` value is resolved or any browser exists (`core/evidence/e2e/spec.py`):

- actions from the allowlist `goto click fill select press wait_dom expect_dom
  expect_url expect_title probe`; every assertion names a `claim_id`; every claim is
  asserted at least once unless an existing test that will actually run covers it (a
  scenario may then have no steps at all);
- every claim carries `source_refs`: `path[:line[-line]]` naming a file and line that
  exist in the project, or `req:<id>`;
- `goto` targets are relative paths under `base_url`, or absolute URLs on its origin or in
  `allowed_origins` (a remote origin also needs `allow_remote`; a `.test` origin does not);
  backslashes, whitespace and non-http schemes are refused. The player applies the same rule
  at runtime to top-level navigations: a click that leaves the origin is blocked before the
  request goes out, and a redirect that does is detected after the browser followed it —
  both fail the step as `navigation_blocked` (origin `scenario`);
- every step and cleanup step has an `id` (kebab, unique across both lists); events, the
  request ledger and the report refer to it;
- a step that changes data declares `side_effect` (`creates_test_data`,
  `modifies_test_data`, `deletes_test_data`), `test_environment_required: true`,
  `test_data.marker` (the value that tells this run's data apart), optionally `request`
  (`{"method": POST|PUT|PATCH|DELETE, "path": "/items/:id"}`, `:name` matching one segment),
  and is still refused unless `allow_side_effects` is true. A descriptive `cleanup` string
  on the step is refused with the new shape named. Cleanup is the scenario's `cleanup`
  list: executable steps under the same rules, each `cleans: <step id>` naming a
  side-effect step, each group ending in at least one assertion (no `claim_id`: it proves
  the cleanup, not a claim). Created data must have a cleanup group; modified or deleted data
  needs one or a `no_cleanup_reason`. That declaration is the scenario's own word, so the
  player does not rely on it. While `allow_side_effects` is true a request whose method is
  not `GET`, `HEAD` or `OPTIONS` passes only when the request's own host is loopback
  (`localhost`, `*.localhost`, 127.0.0.0/8, `::1`), a `.test` name, or a host preflight
  approved and pinned — this catches an API on a remote host called from a local page, and
  its redirects are followed by the guard (above). While it is false a `POST`, `PUT` or
  `PATCH` — those three and nothing else, `spec.WRITE_METHODS` less `DELETE` — to a local
  development host still passes when `allow_local_side_effects` is true
  (the default): one global switch used to make `localhost:8000` and a production host the
  same decision, so proving a form saves required the permission to write anywhere
  preflight approved. A verb outside that list (`PURGE`, `PROPFIND`, anything a stack
  invents) is refused here however local the host: the permission was granted for ordinary
  form writes, and being local is not a reason to send a method nobody named.
  `allow_side_effects`, the wider opt-in, is unchanged — it was never a list of verbs.
  Every other host is aborted, on any origin (an API on another
  port is still the app's data).
  `DELETE` is outside all of that. It passes only when its endpoint is named in
  `allowed_destructive_requests`, whatever the other switches say: the runtime cannot tell
  a record the scenario created from one that was already there, and a local database still
  holds work that was not this run's to remove. So does any request CARRYING a `_method`
  override field, whatever the field says (`spec.carries_method_override`, refusal
  `override_unapproved`): a request holding that field is not the method it is spelled as,
  and which value a given framework honours, on which verbs, after how many layers of
  decoding, is not knowable from the browser side. The value is therefore not read. An
  earlier design did read it and ranked what it meant; six verification rounds each closed
  a real hole in that ranking and each left a deeper one — a demoted value, an escaped key,
  a late multipart part, a duplicated field, a doubly encoded name, a UTF-16 body — because
  the premise, not the code, was wrong. The trade is explicit: a POST whose form happens to
  carry the field, or a body that merely spells it, is refused with the endpoint named. The
  question is asked before the safe-method exit, over the query, body and headers
  (`X-HTTP-Method-Override`, `X-Method-Override`), against every decoding a backend might
  apply — percent (including doubled), JSON `\u` escapes, multipart envelopes and UTF-16.
  A multipart body is read through `post_data_buffer` when `post_data` refuses it, which
  keeps ordinary uploads working; a body neither accessor can produce is refused under
  every permission, including `allow_side_effects`, and reported as a `write_uninspected`
  observation naming the endpoint. It used to be sent under that switch and reported
  afterwards, which put the report on the wrong side of the request: an envelope carrying
  `_method=DELETE` had already landed by the time anyone read the observation, and one
  endpoint at a time is what a delete is approved by everywhere else in this guard. There is
  nothing to turn on: `allowed_destructive_requests` approves DELETEs, and a POST whose
  verb cannot be confirmed never reaches that rule, so a refusal pointing there would name
  a setting that cannot help. A scenario that must upload runs through the project's own
  `existing_test_command` instead.
  Approvals and refusals both live in `.workflow/e2e/permissions.json`, beside
  `secrets.json` and for the same reason — both answer what a run may do here, and both
  are the project's standing answer rather than one run's. Its
  `allowed_destructive_requests` are merged into whatever the request also approves, so an
  endpoint agreed to once is never asked about again. Its `blocked_requests`
  (`<METHOD|*> <endpoint>`, route templates allowed) are the opposite: read from this file
  only, never a settings key, checked before the safe-method exit and before every
  permission below it, and winning over `allow_side_effects` and an approval alike
  (`blocked_by_policy`). It is checked again at every body-keeping redirect hop, because a
  307/308 is fetched by the guard rather than issued by the browser and so never returns
  through the route handler — a write to an endpoint nobody denied, answered
  `307 → /api/payments`, used to land on the one endpoint the project had named. A
  301/302/303 is re-issued by the browser as a fresh request, which meets the list at
  `guard` like any other. A deny list a run could extend is one a run could also shorten.

  The list governs NAVIGATION as well as writes, through `Session._navigation_refusal`,
  which asks the two policies that judge an address: `navigation_error` for the origin —
  whether this run may go there at all — and the deny list for the endpoint. Only the first
  was ever asked of a navigation, so a redirect from an allowed origin onto a denied path of
  that same origin satisfied both checks at once, the origin policy having nothing to object
  to and the list's only reader never seeing a GET. It is asked at `goto`, where the step is
  refused before anything is sent; at `guard`, where a top-level navigation is aborted; and
  at `page.on("framenavigated")`, which reads the address bar after every change — a
  `history.pushState`, a meta refresh or a redirect Chromium followed internally moves the
  page without producing a request to attribute, and the address bar is what the policy is
  about. A landing caught after the fact fails the step that caused it, naming the policy
  that refused it in `blocked_detail`; the same address reported twice within one step is
  one failure, while reaching it again under a later step is that step's own. GET and `*`
  entries only: `DELETE /api/users/:id` says not to delete that record, and opening the
  address is a read.

  A step fails on what its own window caught, by comparing a counter before and after the
  action, so a navigation that action merely scheduled — a debounced `pushState`, a redirect
  still being followed — arrives after the comparison and belongs to no step.
  `report_unattributed_navigation` emits those at the end of the run as
  `{"type": "harness", "reason": "navigation_blocked"}`, which is in `INCOMPLETE_REASONS`:
  the verdict is `incomplete`, never `pass`. Harness rather than an application failure —
  the application did nothing wrong, the run went where it may not go, and a run that went
  off policy has proven nothing whatever its assertions saw. Attribution is by position in
  `blocked`, not by address: the same address can be reached twice, and a URL key let a
  later step's claim cover an earlier landing nobody owned.

  A cleanup step claims nothing either. Its failures are reported as `cleanup` events, which
  the classifier reads as housekeeping and never lets decide a verdict — right for a delete
  that could not be undone, wrong for a policy refusal, since a cleanup that reached a denied
  endpoint reached it exactly as a test step would have. So a cleanup-phase violation is left
  unclaimed and surfaces at the run level like any other.

  A malformed `permissions.json` is not a run with a shorter deny list. `load_permissions`
  returns `(permissions, warnings, errors)`, and the two keys are held to opposite
  standards, because dropping them does opposite things. Dropping an approval leaves the run
  stricter than asked, so it warns and falls back, the same posture as a config.json knob.
  Dropping a deny entry leaves the run free to touch what the project named, so it is an
  error and `load_request` refuses the run (`request_invalid`): a file present but
  unreadable, a top level that is not an object, a `blocked_requests` that is not a list, or
  any entry in it that does not parse. Each bad entry is named individually — one of them
  used to take the whole list with it, so `{"blocked_requests": ["* /api/payments", "bad"]}`
  loaded as no deny list at all, one warning among the run's others, and the run proceeded.
  An absent file is still no permissions and no problem.
  A read is included deliberately: a GET can fire a mailer or bill per call, and this list
  is where a project names the endpoints no run should touch at all. A refused delete is
  reported as `meta.e2e.destructive_pending` — `{method, endpoint, entry}`, the endpoint in
  route form — which is a question for the user, not a verdict; the runtime never grants it.
  A POST that only reads (a search, a GraphQL query) may pass as a confirmed read:
  stage 1 proposes it under `read_only_requests` (`method | endpoint | source_refs | reason`,
  the handler's `path:line` required and grounded, `req:` refused, an ungrounded proposal
  makes the draft `invalid`), the draft lists it, the user confirms, and only an entry the
  request's `allowed_read_only_requests` names is admitted. A proposal never writes itself
  into settings. Even then the body is read: a GraphQL `mutation` or `subscription` (JSON,
  batch, form `query=`, or raw), a persisted query whose operation is only a hash, or a body
  that cannot be read as text is still refused, with the reason in the step's detail. String
  literals and comments are blanked before that check; a field literally named `mutation`
  taking arguments is refused too. Admitted reads become one `read_only_request_allowed`
  observation per method and origin, with a count — a warning-class record, never an app
  error. A refused write inside a step fails that step as `mutation_blocked` (origin
  `scenario`, so the run is `incomplete: scenario_error`), whatever the step saw after it; a refused beacon (`ping`)
  or a write fired outside any step becomes a `mutation_blocked` warning observation.
  Those records keep the method and origin only, never path, query or body. The guard is
  method-only: a `GET` that mutates, a WebSocket message, or a service worker's own
  request is not seen;
- every non-GET/HEAD/OPTIONS request the guard sees, sent or refused, becomes one `request`
  event: id, `phase` (`steps` | `cleanup`), `step_id` when it was sent inside that step's
  window (readiness wait plus action), otherwise `attribution: uncertain` with `after_step`
  — never pinned to the nearest step — method, `endpoint` sanitised (scheme, host, port,
  path; query, fragment and credentials dropped; `;` path parameters dropped; numeric, UUID, long-hex, long-token, JWT,
  mixed-case-with-digits token, 16+ alphanumeric run without separator, 16+ balanced
  mixed-case and `@` segments become `:id`), resource type, `read_only`,
  `blocked`, `planned` (the step's `request` matched; `false` for an extra write; `null` when
  unattributed or a confirmed read), `status` from the
  response event, `failure`, `duration_ms` from request to `requestfinished` /
  `requestfailed`. A write still waiting when the run ends is reported with
  `no response before the run ended`, including when the player crashes. Bodies, cookies and
  tokens are never recorded. An
  HTTP 2xx proves nothing on its own — the assertions do;
- every request the page sends, reads included, is also recorded as metadata for page
  optimization (`core/evidence/e2e/network.py`), apart from the ledger above: `seq`,
  `start_ms` from the start of the run, `method`, `url` (`sanitize_endpoint`: no query,
  fragment or credentials, id-shaped segments `:id`), `resource_type`, `navigation`,
  `redirected_from`, `step_id`, `status`, `from_service_worker`, `failure`, `duration_ms` and
  `ttfb_ms` (Playwright `request.timing`), and `sizes` (`request.sizes()`: request/response
  body and header bytes). No body, header, cookie, query value or HAR is read. Always on.
  Rows are a rolling window of the newest `MAX_ROWS` (500); older rows are dropped and
  counted (`rows_dropped`, `truncated`), while the summary — `requests`, `failed`,
  `response_bytes`, `by_type`, `by_status`, the ten slowest, the ten most repeated
  endpoints — is folded over every request of the run. All four lifecycle listeners sit on
  the browser context, so a popup's requests are recorded and closed too. A URL is capped at
  500 characters, and a URL inside a failure text is sanitized the same way. Delivered at
  the end of the run (and on a player crash) as `network` events of at most 50 rows and
  48 KB, and one `network_summary`, inside the supervisor's 64 KB line limit; `report.json` carries them as `network: {rows,
  summary}`. HTTP-cache hits and initiators are not observable through Playwright;
- a step uses one `selector` or `selector_candidates` (1–5, strongest first: role, label,
  e2e, text, css), each with a `selector_provenance` (`source`, `existing_test`,
  `runtime_probe`, `heuristic` or `proven`; optionally `ref`, a `path[:line]`), optionally
  scoped by `within` (a selector for the modal, form or table). Two kinds of candidate may
  lead the list ahead of that order (`spec.leads_rank`): an `e2e` with provenance
  `source` and a `path:line` ref whose cited line, in a template file inside the project and
  outside an HTML comment, has an opening tag with `data-e2e` set to exactly that value
  (read like the tagging pass reads a line; checked at validation; without a project root
  it may not lead), and a
  `proven` selector — one the browser knowledge store
  lists for this origin, route and `within` (`knowledge.proven_selectors` returns
  `{selector, route, within}`; elsewhere the selector is an ordinary candidate). The route is
  the URL path with identifier segments as `:id`, by `sanitize_endpoint`'s rule
  (`/users/123/edit` and `/users/456/edit` are `/users/:id/edit`; route words stay apart); an entry recorded under a raw id route matches nothing until a clean run
  re-proves it. `proven` is checked against the
  store at validation; one it does not back is `spec_invalid`. Once the usual order starts,
  every later candidate obeys it, so a role-first list stays valid;
  the player tries only those candidates, needs exactly one match, and reports the
  candidate used, each candidate's match count and whether a fallback was used. `e2e`
  matches the project's `data-e2e` attribute (`[data-e2e="<value>"]`, `spec.e2e_css`) — the
  same attribute tagging proposes, and the only test attribute: `testid`, `data-testid` and
  `data-e2e` as selector keys are refused with an error naming `e2e`
  (`spec.RETIRED_SELECTOR_KEYS`), and knowledge entries recorded with `testid` are no longer
  offered to a draft;
- `ready` (1–5 conditions, each one of `hidden` / `visible` / `enabled` with a selector,
  `text`, or `url`) is awaited before the action — after navigation for a `goto` — within
  `step_timeout_ms`; unmet conditions fail the step as `not_ready` (origin `unknown`) and
  are named. Page stability on failure is `load` plus the step's own conditions, never
  `networkidle`. An action runs once: a timeout after dispatch is a failed step, never a
  re-sent write. Test steps stop early (skipped, with the reason) to leave cleanup
  `2 × step_timeout × cleanup steps` of `total_timeout_s`, at most half;
- credentials only as `${ENV_NAME}` with a registered name, spelled exactly; any other
  `${...}` is `spec_invalid`.

Cleanup runs after the test steps, whether they passed or failed. A cleanup step is
`not_needed` when the step it cleans never ran, `skipped` after an earlier failure in its
group; a planned step with no event (the player was killed or ran out of time) is
`not_run`. The report carries `cleanup: {status, groups, steps, unplanned}`, `requests`, and
`trail` (per step: selection, readiness, request ids, result), and the evidence block shows
all three. Cleanup never changes the test's `browser_verdict`: a `failed` or `not_run`
cleanup turns an otherwise passing verification into `INCOMPLETE` (exit non-zero, never
the gap-only exit 0, which covers only `verification_gap`, gaps the agent declared; a
`runtime_gap`, written by the runtime with a `tests:` prefix, exits 2) with the group in `not_verified`; a `fail` stays `fail`; a declared
`no_cleanup_reason` is a note.

Verdict combination is fail-closed: browser `fail` → `fail` whatever the reviewer says
(a reviewer `DONE` is recorded as `reviewer_verdict_overridden`); browser `pass` +
reviewer blocking → `fail`; browser `pass` + reviewer incomplete or unavailable →
`incomplete`; browser `incomplete` → `incomplete`. The `origin` tag on a finding keeps its
temporal meaning; the player's `app | harness | scenario | unknown` classification travels as
`evidence_source: e2e_runtime` and in `not_verified` reasons. `unknown` is never promoted
to `harness`.

Classification: a heuristic selector that misses, a selector of any provenance that matched
several elements (`selector_ambiguous` — the element is there, the selector is not unique),
and a write or navigation the run's own policy refused, are the scenario's (`scenario`); a
driver error is the harness's; a grounded selector (provenance `source`, `existing_test`,
`runtime_probe` or `proven`) missing from a settled page is the app's, from an unsettled page
`unknown`;
timeouts are `unknown`. A run whose undecided failures are all `scenario` ends
`incomplete: scenario_error`: not retried, not counted by the repeat brake.

Diagnosis (`classify.diagnose`): every browser run that did not pass carries one structured
answer, `{version, cause, next_step, failed, reason, fix_hint, reusable}`, in
`meta.e2e.diagnosis`, `report.json`, the evidence block the reviewer reads, and the quality
row (`cause` and `next_step`). `cause` is an enum (`classify.CAUSES`: `scenario_selector`,
`scenario_selector_ambiguous`, `scenario_write_policy`, `scenario_navigation_policy`, `selector_not_rendered`,
`app_assertion`, `app_runtime_error`, `environment_slow`, `environment_setup`,
`runtime_harness`, `unknown`), `next_step` another (`fix_scenario`, `fix_app`,
`fix_environment`, `raise_limit`, `investigate`); `failed` names the step by id, action,
claim, error kind and origin — never expected or actual values; `fix_hint` is fixed text per
cause. The repeat record stores the newest `cause`, so a brake refusal carries the same
diagnosis (`reason: repeat_failure`), derived from the reason for a record without one.
`reusable` causes (`scenario_selector`, `scenario_selector_ambiguous`, `selector_not_rendered`) are written to the browser
knowledge store as `failure_hint` entries (the step's placeholder view, cause, hint),
offered to the next draft for the origin right after `repeat_failure`, and retired by a
passing run against it with no outstanding assertion gaps. A same-origin 5xx on the main request, or an uncaught page error thrown by a
same-origin script (attributed by the script URL in its stack, not the page URL), fails
the run even when every assertion passed. Same-origin console errors fail it only with
`fail_on_console_error`. Third-party noise stays a warning. A passing existing test proves
the claims it covers unless the browser already failed them; a failing one makes them
`unknown`.

Artifacts live under `sessions/<session>/logs/<run>/e2e/`: `spec.json` (placeholder
form), `events.jsonl` (typed values omitted), `report.json`, `evidence.md`,
`verification.md`, `existing_tests.log`, and for a failed step `stepNN.html` (bounded,
input values cleared before capture) and `stepNN.png`, plus `trace.zip` for a failed run.
A heuristic selector miss keeps a bounded DOM probe instead of a screenshot. When the
scenario resolved any `${ENV}` value, no screenshot and no trace is taken: binary captures
cannot be scrubbed afterwards. Resolved values are scrubbed from events and text artifacts
(`.html .htm .txt .log .json .jsonl .md`, in any subdirectory of the run's `e2e/`)
raw, URL-encoded, HTML- and JSON-escaped (values shorter than 4 characters excepted).
Scrubbing is fail-closed: a text artifact that cannot be read or rewritten is deleted, and
every such file (or a run directory that could not be listed) is named in
`meta.e2e.artifacts_unscrubbed` (`{path, removed, error}`) and marked pruned with
`pruned_reason: unscrubbed` ("withheld: could not be scrubbed; do not open" in the evidence),
so the report and the reviewer never point at it. When anything was left behind (`removed:
false` — a file that could be neither scrubbed nor deleted, or a directory that could not be
listed), every artifact of that attempt is withheld, the attempt directory is named in
`meta.e2e.artifacts_unsafe`, and the reviewer's evidence block says `artifacts: withheld ...`
instead of the directory path. A run over `settings.artifact_max_mb` loses traces, then screenshots, then HTML. The
directory is pruned with its run and never entered into `evidence.jsonl`.

Browser knowledge (`core/evidence/e2e/knowledge.py`, `.workflow/e2e-knowledge.jsonl`) sits
at the fact store's level: written automatically, anchored, aged out on its own, never in
Git. Per base_url origin a run records `auth.login` (the login page's goto through the first
assertion after `${E2E_PASS}`), `auth.logout` (an action followed by an `expect_url` back to
that page), `navigation`, `page_ready` and `selector` (matched exactly one element), plus the
`repeat_failure` and `failure_hint` entries above —
built from the placeholder scenario, with a non-placeholder `fill` value dropped. Only proof
counts: a passed, non-writing step in a run that passed on its FIRST attempt (exactly one
attempt, `browser_verdict: pass`). A failed step weakens the matching entry, at most once per
run, and not when its selector matched before the action failed; `STALE_AFTER_FAILS` (2) in a row retire it. A selector entry
also records `matched`, the candidate that matched; it is `proven` while the entry is live
and has not missed since it last passed, and, when anchored, while its source line still
exists (checked when proven selectors are read, not only by `clean`). A `proven` candidate
that was tried and did not match — nothing matched, or a later candidate won; a step that
fails after it matched is not a miss, and neither is a step that failed before its selectors
were tried (not ready, an exception: no `selection.match_counts`); only candidates the browser
counted can miss — weakens every entry with the same origin, route, `within` and matched selector, whatever the
step's key, at most once per run, so one missing run demotes it to the usual order and two
retire it. A clean pass stores `proven_scope: {route, within}` beside `matched`; rows written
before that are hints, not proven, until re-proven on their route. The application
fingerprint is not consulted for this: it changes on every commit. A selector with a
`source_ref` is anchored like a fact; `--command clean` relocates a moved anchor and drops
retired entries and vanished anchors. A draft gets the live entries for its origin (bounded
per kind) and the `proven` selectors in the sidecar `sessions/<session>/runtime/e2e_knowledge.json`, named in the prompt
only when it holds something, as hints that still have to be grounded in code;
`meta.e2e.knowledge` reports `offered` on a draft and `added | confirmed | weakened |
retired` on a run. `promotable_claims()` turns anchored entries proven in
`PROMOTE_AFTER_PASSES` (3) runs into `/.promote` claims.

Metrics: every run (not a draft) appends one `kind: e2e_run` row to
`.workflow/data/quality.jsonl` — raw counts, the stage prompt ids, a scenario hash, `run_kind`
(`fake`, `smoke`, `project`), an optional `WORKFLOW_E2E_LABEL`, the base_url `origin`, and
the network summary as `network`. `meta.e2e.page_requests` carries the same summary plus
`since_last_run`: the change in requests, failures, response bytes and per-type counts and
bytes against the last run of the same kind on the same origin (None for the first). `exoma --command
report` derives `e2e` from those rows, split by run kind: verdict, incomplete-by-reason
and origin rates, browser runs per claim, probes, screenshots kept against screenshots
sent to a model, tokens per run (joined through `usage.jsonl`), reproducibility across
repeated scenarios, and a delegated-verify baseline from the same workspace. No
visual-browser-loop baseline is recorded, and none is estimated.

Every draft appends its own `kind: e2e_draft` row, never an `e2e_run`: `status`, `reason`,
`first_error` (the category of the first reply's first error), `categories` (every error
still standing after the repair), `initial_categories`, `repair_attempted`,
`repair_recovered`, `provider_calls`, and the names in `secret_literals`. Categories come
from `spec.error_category`, an ordered match over the validator's own messages
(`spec.DRAFT_ERROR_CATEGORY_NAMES`: `section_missing`, `fence_missing`, `json_invalid`,
`credential_literal`, `source_refs`, `provenance`, `selector_shape`, `readiness`,
`cleanup`, `side_effect`, `enum`, `policy`, `claims`, `secrets`, `structure`, `other`);
messages are never stored. A draft that is not `ready` also carries `meta.e2e.diagnosis`:
`cause` `draft_invalid` (next step `fix_scenario`), `draft_secrets` or `draft_blocked`
(`fix_environment`), with the same category counts and the repair outcome. `--command
report` adds `e2e.drafts`, per run kind: drafts, ready/invalid/blocked, ready rate, repairs
attempted and recovered, first-error and remaining-category distributions, and drafts that
carried a literal credential.

Dependency policy: Playwright is an optional extra (`exoma[e2e]`), pinned in the bundled
`requirements-e2e.txt` and installed by `exoma install --with-e2e` (through the manager of
Exoma's environment — `uv pip install --python`, `pipx inject`, or pip — then
`python -m playwright install chromium`; a failed step exits the install 1, see
[installer details](reference.md#installer-details)). The runtime stays stdlib-only;
`core/evidence/e2e/preflight.py` and `browser.py` import it inside the call, under an
`ImportError` guard, and `tests/checks/deps.py` permits exactly that shape in exactly that
package. `/.doctor` reports `e2e_readiness` from package metadata only (installed and
pinned versions, never blocking); the browser and the URL are each run's preflight.
`WORKFLOW_E2E_FAKE=<mode>` makes the player emit a deterministic run (`pass`, `app_fail`,
`harness_fail`, `unknown`, `launch_fail`, `malformed`, `crash`, `stall`,
`heartbeat_forever`, `artifacts`) so the lifecycle is testable without a browser;
`WORKFLOW_E2E_SMOKE=1 python tests/run.py --only e2e-smoke` drives real Chromium against
`tests/fixtures/e2e_app/`.

## Second agent: provider config, model, and prompt transport

A project runs on its own `.workflow/second_agent.json` and nothing else
(`config.settings.resolve_provider_config_for`). There is no machine-wide fallback: a missing
file resolves `source: missing` and an unparseable one `source: invalid`, and the executor
refuses both before any provider call (`provider_config_missing`, `provider_config_invalid`,
each with a next_action). The per-user `second_agent.seed.json` (in the data directory) is a
template `init` copies into a new workspace and every writing `exoma install` rebuilds from
`second_agent.example.json` on every run, carrying only the previous selection (provider,
default model, per-route models). An old `second_agent.json` beside it, written once and never
refreshed, is renamed `.retired` and its selection is not carried over.

Selectable routes are `explore plan analyze verify e2e_spec`. An opencode call whose route
resolves no model is refused as `model_unset`: without `-m`, opencode answers with the model
it used last on the machine. `/.doctor` names `-free` models as a recommended fix.

Secret files (`core/policy/secret_patterns.py`) are denied per provider. opencode:
`<project_root>/opencode.json`, whose root `permission` carries `external_directory: deny` next
to the secret `read`/`grep` denials; partial, since its `grep` rules see the search text. codex:
a permission profile on argv in place of `--sandbox read-only`, used when `codex sandbox` proves
it on a scratch file (`CodexAdapter._read_deny_gap`). claude and agy: `permissions.deny` in a
settings file that exists for one call. codex, claude and agy report `meta.secret_reads`
(`denied` | `not_enforced`), with `secret_reads_reason` and, when the project has secret files,
`provider_read_warning` in the second case. A missing boundary never fails the call.

opencode's child process gets an allowlisted environment plus the `.env` keys it signs in with, not the
parent's (`adapters/shared/child_env.py`; counts, never values, land in the call meta as
`env_policy`/`project_dotenv`/`project_dotenv_withheld`/`parent_env_dropped`); that environment also carries
`WORKFLOW_AGENT_ROLE=second_agent`, so Exoma's OpenCode host plugin registers no hooks in a
delegated call. `codex`, `agy` and `claude`
install as `not_enforceable` (no installed file bounds them), and their adapters pass the process
environment without its secret variables (`env_policy: secrets_withheld`, `parent_env_withheld`),
`WORKFLOW_AGENT_ROLE=second_agent` included. A process carrying that marker is refused
`recursion_refused` by the CLI when it asks to delegate, queue or run a job, or change execution
state (`cli._recursion_refusal`, checked in `cli.main`, `run()` and `job_lifecycle.submit()`; the
stalled-job probe in `check_stalled_job` is skipped for a marked caller, which keeps waiting;
see [reference](reference.md#error_type)); this stops a
same-CLI child from recursing, it bounds nothing a child that can unset the variable. All three are treated as trusted providers: every file with an ordinary name stays readable to
them. The variables a CLI signs in with are kept, and `EXOMA_AGENT_ENV_PASSTHROUGH` adds names.
What the runtime guarantees beyond that is visibility:
`/.doctor` reports `checks.second_agent_read_boundary` (`not_enforceable` + `trusted: true`,
or `partial` for opencode) and one `WARNING: second_agent provider ...` entry in
`recommended_fixes` — never an issue, so readiness is unaffected.

Writes are a separate axis, declared per bundle as `boundary.writes` in `config/providers.py`
and read through `provider_boundary()`: opencode `denied` (permission map), codex `sandboxed`,
agy `unbounded`, claude `denied` (the call's tool list is `--tools Read,Grep,Glob`, so no write,
edit or shell tool exists; `--setting-sources ''` and `--strict-mcp-config` keep the user's
hooks, permission rules and MCP servers out, on fresh and resumed calls alike). codex's `sandboxed` takes TWO settings on every call, resumed ones included: a sandbox without
write access, which is the read-deny profile where it holds and otherwise
`--sandbox read-only` (an `exec` option, so `exec --sandbox read-only resume <id>` on a resumed
call; `-c sandbox_mode=` there made codex 0.155+ refuse every resume on Windows)
confines shell commands, and
`-c approval_policy="never"` makes codex reject an `apply_patch` outside the writable roots —
without it, codex-cli 0.154.0 on Windows wrote a file through that tool under a read-only
sandbox. `tests/checks/codex_write_probe.py` (opt-in, `WORKFLOW_CODEX_PROBE=1`) re-proves both
write paths on both branches. `/.doctor` adds `checks.second_agent_write_boundary` and, for
`unbounded` only, a second `WARNING: second_agent provider '<p>' can WRITE ...` entry. Every
delegated result of a call that reached the provider step — `ok` or not — carries
`meta.provider_boundary` (a call refused earlier, e.g. `session_capture_failed` at the
preflight, started no provider and carries none) (`{reads, writes}`; also in the archived call
meta, not in the usage row), plus `meta.provider_write_warning` when writes are unbounded.

The provider thread id is persisted or its loss is named. Session records are written through
`atomic_write_json` (unique temp name; `os.replace` retried on `PermissionError`, which Windows
raises while any reader holds the target open). Before a provider is spawned the executor
writes the session record once (`SessionManager.ensure_writable`); failure returns
`session_capture_failed` with the task not started. codex, agy and claude report their id mid-stream;
a write that fails there is retried after the run, and if that fails too the result stays
`ok` with `meta.session_persisted: false` and `meta.session_persist_error` — no resume and no
continuation for that thread.

opencode's prompt travels as a FILE: it is written to
`sessions/<session>/runtime/opencode-prompt.md` and attached with `-f`, and argv carries one
static sentence (transport `file` in `config/providers.py`, so the task cap is the policy
cap, not a command-line remainder). On Windows `opencode` is the npm shim `opencode.cmd`,
parsed by cmd.exe, which does not understand `subprocess`'s `\"` escaping: with the prompt on
argv, a quoted JSON example became an input redirect (every verify-browser draft failed with
"The system cannot find the file specified") and an odd quote in a task was command
injection. Any remaining argument that cmd.exe would interpret (`" & | < > ^ %` or a newline
in the command path, prompt-file path, model, agent or effort) is refused before spawning
as `unsafe_command_line`.

## exoma install and leftovers

An install that writes (the default; `--dry-run` only previews) refuses a bundle (`exoma/_bundle/config/`) that does not match `exoma/_bundle/manifest.json` (dry run warns). After
installing, it removes files an earlier release installed and this one no longer ships —
only a file an install recorded writing (the ledger `~/.claude/.workflow-installed.json`, or
any install receipt), in a family installed file by file (skills, commands, hooks, provider
agents), and still byte-for-byte what was written. A file edited since is kept and named.
Each removal is backed up under `backups/install_*/stale/` and receipted as `remove`, which
`--rollback` restores. settings.json loses the hook commands that run a retired script and
has a `statusLine` that runs a workflow script refreshed; a statusLine or hook running the
user's own script is theirs. `--check` reports leftovers. `init`/`upgrade` point a workspace
at the build running the command; `$AGENT_PATH` and the agent-workflow paths a workspace
recorded are reported (`doctor` `runtime_resolver.legacy`) and never followed.

An instruction file with markers (`CLAUDE.md`, each provider `AGENTS.md`) that does not
exist yet is written as the managed block alone, as a later install would splice it; text
outside the markers in the bundle is never installed. Hook entries are merged per event by the
script they run; a shipped script's command on an event whose template entries no longer
name it is removed from that event (`_drop_relocated_hooks`), so a hook that moved does not
keep running in its old place.

`--uninstall` is the inverse, through the same backup and receipt: the managed block is cut
from each instruction file (a file left empty is removed, `action: remove`); a managed file is
removed only when its hash is one an install recorded; settings.json loses every command that
runs a shipped or retired workflow script, and a workflow `statusLine`, keeping all other
keys; the mode file and ledger are deleted unreceipted. `--rollback` undoes it like an install.

The receipt (`backups/install_<timestamp>/install_receipt.json`, `schema_version: 2`) is
written incrementally: once, empty, before any destination changes — so a receipt that cannot
be written fails the apply before anything was touched — and again after every recorded step,
with `complete: false` until the final write. Each entry (`action`, `key`, `dest`, `backup`,
`pre_sha256`, `post_sha256`) is recorded after its file is written, so every entry is a step
that finished. An apply that changed nothing leaves no receipt. `--rollback` accepts a
`complete: false` receipt, prints `NOTE: that install was interrupted; undoing the steps it
recorded.` and `Any step it did not record still has its backup under <dir>.`, and undoes the
recorded entries with the same conflict checks as a complete one. A step that died mid-write
has no entry; its backup is copied back by hand. A backup directory with no receipt, an
unreadable receipt, or another schema is refused, never rolled back blind.

## Store locks

The fact store, the knowledge store and the browser-knowledge store serialise their
read-modify-write through `utils/owned_lock.OwnedFileLock`. The lock file is created with
`O_EXCL` and holds `{pid, token, at, identity, pid_space}`. A lock is taken over only when its owner is provably
gone: the recorded pid is not running, it now runs a process with another start `identity`
(a reused pid), or the file has no readable owner and is older than
the TTL (default 30 s — a writer that crashed between create and write). A pid the OS will not
let this process open (another Windows account) or cannot judge is not a proven death
(`osutil.process_state`). Neither is a pid issued in another `pid_space` (another container's PID
namespace, or Windows seen from WSL) during the same boot. A live or unjudgeable owner is
waited for up to the deadline (default: the TTL) and then reported as
a `TimeoutError` that names the lock's path and the recorded pid; an old lock of a live
process is never stolen. One case needs a hand: on Windows, a dead owner whose pid now belongs
to a process that cannot be opened looks alive, so the file has to be deleted. The same holds for
a lock left by a container that was removed while it held it. Reclaim is serialised through an OS advisory lock on
`<lock>.reclaim`, and the owner is judged again inside it, so two writers that both saw the
same dead pid cannot delete each other's fresh lock. Release removes the file only while it
still carries the holder's token. `identity` is null on macOS and BSD, where only `ps` could
tell it, and absent in locks written before it existed; there a reused pid keeps a dead owner's
lock looking alive, which ends in a timeout, not a concurrent write. The evidence index and the
fact usage counts are never rewritten from a read that failed: the read is retried briefly, then
the write is given up with an error. Usage counts that were read but do not parse are moved to
`facts-usage.json.corrupt` before counting starts over, under the fact store's lock and after a
second read. The evidence store still uses its own lock
(`core/evidence/evidence_store._EvidenceLock`); migration takes all four store locks before
moving anything.

Every OS byte-range lock below goes through one primitive in `utils/osutil.py`:
`open_lock_file` (opens the file and gives an empty one its byte), `lock_file` (exclusive
lock on byte 0; non-blocking raises `OSError` while held, blocking on Windows is msvcrt's
retry of about ten seconds) and `unlock_file`. No other module imports `msvcrt` or `fcntl`.

## Process identity and worker kill

A PID recorded for a worker, a job reservation, a job lock or the runtime lock carries a
create time (`pid_create_time`, Windows only) and an identity (`osutil.process_identity`:
the native creation time on Windows, boot id and start ticks from `/proc` on Linux, the
`ps -o lstart=` start time elsewhere). `osutil.process_generation` compares the recorded
values with the live PID and answers one of:

| Outcome | Meaning |
| --- | --- |
| `matched` | The PID still hosts the recorded process |
| `reused` | The PID is live and provably hosts a different process |
| `dead` | No process has the PID |
| `unverifiable` | The PID is live, but nothing was recorded or nothing can be read to compare; on Linux also equal start ticks where one side could not read the boot id |

A worker is killed only on `matched` (`JobManager._kill_worker`). `reused`, `dead` and
`unverifiable` return `{"method": "skipped", "reason": "pid_reuse_detected" | "worker_dead"
| "identity_unverifiable"}` and the job is still failed and reaped. The runtime's own PID is
never killed (`self_pid`). A reap whose job record cannot be locked or read uses the
caller's earlier read of the same, still-active job for this check and writes nothing; with
no such record the kill is skipped (`no_trusted_worker_record`) and the session lock is kept. The policy is fail-closed because the two errors are not
symmetric: a missed kill leaves a stray worker whose job is already failed; a wrongful kill
ends a process that is not ours. Admission and recovery keep their rules: an `unverifiable`
worker still counts against capacity while younger than the claim staleness window, and a
running lock owner with an unreadable identity keeps a create-time lock but not an identity
lock.

Lock files come in two patterns: a lock file owned by its holder, removed on release, and a
one-byte file carrying an OS byte-range lock, kept between uses:

| File | Kind | Content | Lifetime |
| --- | --- | --- | --- |
| `facts.jsonl.lock`, `e2e-knowledge.jsonl.lock`, `promote.lock` | `OwnedFileLock` | `{pid, token, at, identity}` | Removed on release; a leftover empty one is a writer that crashed between create and write, reclaimed after the TTL |
| `<data dir>/storage/jobs/locks/<session>.lock` (per user, not the project) | job session lock | job id and token | Removed on release |
| `graphify-out/.refresh.lock` | graph-refresh Stop hook or the runtime's lifecycle refresh, then the detached worker | `{pid, token, started, beat, graphify_pid}` | Removed by the worker holding the token. Held while `beat` is younger than 120 s, whatever the lock's age: the worker rewrites it every 15 s and graphify has no time limit. A lock without `beat` keeps the old rule (live pid, younger than 15 minutes). A stale one is removed by the next hook, the next runtime refresh, or `clean`; nothing kills a process |
| `evidence.jsonl.lock` | OS lock on byte 0 | one NUL byte | Kept: the lock is the open handle, released by closing it |
| `<lock>.reclaim` | OS lock on byte 0 | one NUL byte | Kept, one per `OwnedFileLock` that was ever reclaimed |
| `<data dir>/storage/jobs/.capacity.guard`, `<session>.lock.guard`, `<claim>.guard` | OS lock on byte 0 (`JobManager._exclusive_file_guard`) | one NUL byte | Kept, one per session or claim path; they accumulate |
| `<data dir>/storage/jobs/.terminal-index` | cache, not a lock | `{version, records: {name: [size, mtime_ns]}}` | Rewritten when a record is settled, changed or pruned; safe to delete |
| `sessions/<id>/runtime/lock.guard` | OS lock on byte 0 (`_RuntimeTransitionGuard`) | one NUL byte | Kept between uses; `clean` removes it when the session has no live runtime lock and the guard can be locked without waiting. A holder keeps it. On POSIX it is unlinked while locked and a process that was waiting on it reopens the path; Windows refuses the delete while another process has it open, and that refusal keeps it |

A one-byte file shows as empty in most editors; its content is `\0`, which the Windows
byte-range lock (`msvcrt.locking`) needs to lock. Deleting a kept file while no process runs is
harmless: it is recreated on the next use. Deleting it while a process holds it is what the
design rules out: Windows refuses the delete, and on POSIX the next writer creates a new,
unlocked file, so two writers run at once. The `evidence-lock-file` test suite checks both,
and that a second process waits for the holder. The runtime guard is the one exception made
safe on purpose: `_RuntimeTransitionGuard` re-checks on POSIX that the path still
names the file it locked and reopens it if not, which is what lets `clean` remove it.

## Call telemetry

Telemetry written by `Executor` is best-effort; the provider's result, or the provider's own
exception, is what the call returns, and a telemetry failure never replaces it. Two parts
fail differently:

- **Call meta** runs in the call's `finally`. Any exception inside it — a malformed handoff
  meta, a redaction failure, a write error — is caught and recorded as
  `"<ExceptionType>: <message>"`: on the result as `meta.call_meta_error` when the provider
  returned one, and in the executor's last call meta either way, so the previous call's meta
  is never left standing in for this one. For exploration and reasoning calls it also holds
  `served_facts`, the facts `fact_store.load_relevant` served (`key`, `file`, `line`; `[]`
  when none), recorded before the prompt is built so the archived call names exactly what the
  second agent was shown.
- **Usage and audit rows** (`_record_usage`: `write_usage_record`, then `write_audit_record`)
  are written separately, on the return path. A failure there is swallowed silently — no
  `call_meta_error`, no field on the result. A missing usage or audit row is therefore not
  evidence that the call failed.

### Usage rows

Usage rows carry contract version 6. Version 6 adds two fields and
changes one meaning:

- `tool_version` — the Exoma release that wrote the row.
- `incomplete_reasons` — on the final row of a verify that ended `incomplete`, and in the result
  as `meta.incomplete_reasons`, on the pointer, in `execution.json` and counted by `report`
  (`verify_outcomes`). One or more of: `contract` (the reply broke the `[VERIFICATION]`
  contract), `no_done_verdict` (the reviewer did not declare `DONE`), `runtime_gap` (tests
  missing, refused or unfinished, or a browser run that did not settle), `declared_gap` (the
  reviewer listed something it could not check). It explains the verdict and changes nothing:
  `pass` still needs an empty `not_verified`, and exit codes follow the warning kinds.
- **Codex counts are per run.** `turn.completed` reports the thread's running total, so on a
  resumed thread the row holds the difference to the total recorded after the previous run
  (`usage_total` in the session record's `provider_thread_meta`). When that difference is unknown
  (no total recorded yet, a total that went down, or a previous run that reported none, was
  killed or raised) the row stays `token_source: estimated`. Rows before v6 of a resumed Codex call hold the thread total;
  the report, the budget and the statusline read them as estimated, the stored rows are not
  rewritten.
- **An interrupted command keeps the rows of its finished runs.** When a command is cancelled or
  raises after a provider run ended, each finished run gets one row with `ok: false` and
  `error_type: cancelled` (Ctrl+C, a cancelled job) or `worker_crashed`. The run that was cut off
  itself reported nothing and gets no row, and neither does a killed process.
- **A truncated OpenCode stream is not measured.** OpenCode reports tokens per step and the row holds
  their sum. When the front of stdout was dropped, or stdout was not read to its end, the sum would
  be a part of the bill, so the row stays `token_source: estimated`. Codex and Claude report a total
  in their last event and are not affected.

Version 3 added six fields, all `None` on older rows:

- `reuse_outcome` — why the reuse lookup did or did not serve the command: `hit`,
  `no_prior`, `context_changed` (same command and task asked before under a different
  context, branch, or watched-scope repo change), `stale`, `low_quality` (anchors fresh
  but the artifact has no complete `[DIGEST]`, reports in-scope ground it could not reach,
  or carries `low` confidence), `unreadable`, `error`, `not_offered`, `disabled`. Alongside
  these legacy codes, `lookup_with_details` and `knowledge_attribution.jsonl` expose the
  canonical `reuse_classification`: `exact_context_reuse`, `stale_context`,
  `context_changed`, `no_prior_evidence`, and `cache_miss`.
- `graph_status` — `used`, `empty`, `absent`, `refreshing`, `disabled`; for `verify-browser`, `available`, `absent` or `refreshing` from `graph_state_for_call`, taken once per command before the browser pipeline: its prompts carry no leads, so only whether a refresh ran beside it is recorded, and `graph_ms` is the cost of that check.
- `graph_ms` — how long the graph lookup took.
- `provider_resumed` — whether the provider resumed an existing thread, as the adapter
  reports it on `last_call_meta` (codex, agy, claude). `None` where the adapter does not say:
  opencode always runs on a session it opened or resumed and cannot tell the two apart.
- `provider_thread_changed` — a resumed call answered on a different thread id, so the
  session lost its state without an error (codex, agy, claude).
- `effort` — the reasoning effort the adapter passed; `None` means no flag was sent and the
  provider's own default applied.

`refreshing` means the call ran while `graphify-out/.refresh.lock` was held and went without
leads. The lookup never waits on that lock.

Contract version 4 adds two fields and drops one kind of row:

- `e2e_stage` — `verify-browser` only: `draft` (the `e2e_spec` call, `command:
  verify-browser`) or `run` (the review, `command: verify`). `None` on every other row.
- `browser_seconds` — on the final row of a `run`: the summed `duration_seconds` of stage 2
  (the player) and `existing_tests`. `duration_seconds` stays the provider's own time.
- `provider_version` — the provider CLI's version line (`<cli> --version`, first semver line
  of stdout then stderr, cached per user by executable path, mtime and size for 24 h); on
  every row that reached a provider, single call or continuation; `None` when it did not
  answer.
- `provider_version_status` — `stable` when that release is the bundle's `stable_version`,
  `untested` for any other release, `unreadable` when no version was read
  (`core/provider/versions.py`; reference "Provider releases").
- `tests_requested`, `tests_run`, `tests_reused`, `tests_failed`, `tests_seconds` — `/.verify`
  only, on the command's final row: whether main_agent wrote `verify/tests.json`, how many
  requested commands the runtime ran (refused ones excluded), how many of those were taken from
  an earlier pass instead of run, how many did not pass, and their summed wall time. A command
  reused from an earlier `run.sh test` pass under an unchanged reuse identity
  (`verify_tests.reuse_identity`; reference, `verify_mode`) counts in `tests_run` as run and
  passed, with 0 s, and in `tests_reused`, so `tests_run - tests_reused` is what actually ran. Not
  part of `duration_seconds`. `None` on every other row, and `tests_reused` also on verify rows
  written before it existed (an additive field: the contract version stays 4).
- A browser run that ended before its review (incomplete, preflight, refused spec or env, no
  request) reached no provider and writes **no** usage or audit row; the `e2e_run` quality row
  and the `verify` task event still record it. Before v4 such a run wrote a `verify` row with
  no `prompt_id`, `provider` or tokens, which the statusline counted as a call and the report
  as a judged verify and a zero-token baseline verification. `telemetry.report` drops rows of
  that shape (`provider_less_browser_run`); the statusline, being session-scoped, does not.
- `reuse_outcome` is `not_offered` on both browser stages, and `evidence_reuse` leaves
  `verify-browser` drafts out of the reuse-eligible commands, current and past rows alike.

## Task events

`tasks.jsonl` (`core/audit/task_telemetry.py`) is append-only and has two writers.
The executor appends one `source: runtime` event per delegated command from `_record_usage`,
after the usage and audit rows and inside the same fail-open block: `skill` (the command),
`verdict` (verify only: the reply's declared verdict, `NEEDS FIX` when the contract finds a
blocking finding), `derived` (verify only: the runtime's derived verdict, `pass`,
`incomplete` or `fail`), `next_action`, `prompt_id`. A finalised browser run is `verify`, its draft
`verify-browser`, including a run that reached no provider and so wrote no usage row. The
`task-events` hook appends `source: hook` events (`v: 2`) for what never reaches the runtime. It
writes to the workspace the session is bound to, the root the gates use, and only when that
workspace already has `.workflow/data`; a `cd` during the session does not change it. The events:

- `UserPromptSubmit`: `skill` for a prompt that opens with `/.<name>` naming a local workflow
  skill (delegated skills are skipped, the runtime has them);
- `PostToolUse` (matcher `Skill|Edit|Write|MultiEdit|NotebookEdit`): `skill` for the `Skill`
  tool naming a local skill, and `edit` with a project-relative `path` (`.workflow/` and
  `.git/` excluded);
- `commit` rows, from a HEAD snapshot per Claude session at
  `.workflow/data/task-hook/<session_id>.head`. The session's first event seeds it atomically
  independently of any local skill append. Each `Stop`, and each later `UserPromptSubmit`,
  acquires an OS-backed lock across snapshot read, commit append, and atomic cursor replacement,
  and runs Git observation (`rev-parse` + `git log`) within one shared 2-second monotonic wait
  budget (re-sampled immediately before each `wait()`, with bounded post-timeout process-tree
  cleanup). On lock contention, independent `skill`/`edit` events still append while Git
  observation is deferred (without modifying `<session_id>.head.retry` outside the lock). When HEAD
  moved, the hook appends one row per commit in
  `git log --reverse --first-parent -m --format=commit:%H%x09%cI --name-only --relative <snapshot>..HEAD`
  (`commit`, optional `committed_at`, `paths`, plus `delayed: true` strictly for commits up to and
  including the proven failed `HEAD` OID recorded under the snapshot lock in
  `<session_id>.head.retry`) to `tasks.jsonl` before atomically advancing the snapshot and clearing
  the retry marker. Commits strictly after that bound (such as a newly fast-forwarded commit in the
  same recovery batch) — or batches where no failed `HEAD` OID was known — stay untagged so
  observation-order attribution is preserved. If `.head` holds invalid UTF-8, a
  malformed OID, or an object that `git log` rejects as an invalid revision/bad object and
  `git cat-file -t <oid>` confirms missing — AND `git cat-file -t <HEAD>` confirms the target
  `HEAD` commit object is readable in the object store (so a temporarily unavailable object store
  cannot trigger a false rebaseline) — the hook records `snapshot`/`invalid_snapshot` in diagnostics
  and atomically rebaselines `.head` to the verified `HEAD` without dropping independent
  `skill`/`edit` events.
  If `rev-parse` or `git log` fails transiently or times out (while ordinary non-repositories and
  unborn repositories stay quiet before a baseline exists), independent `skill`/`edit` events still
  append, the previous snapshot stays unchanged for retry (recording the known failed `HEAD` OID in
  `<session_id>.head.retry` under the snapshot lock when `rev-parse` succeeded), and
  the hook makes a best-effort attempt under a bounded 100 ms OS lock (dropping the diagnostic row
  on contention rather than racing with compaction) to append a privacy-safe failure record (`stage`,
  `reason`, no prompt/path/command/stderr text) to `.workflow/data/task-hook/diagnostics.jsonl`
  (surfaced by `task_telemetry.report()` and `/.doctor`, with `last_at` chosen by timezone-aware
  timestamp order). Both task-stream writers run a best-effort read probe decoupled from write-only
  append to guard against a prior torn line missing a trailing newline; `tasks.jsonl` readers
  (`load_events`, `export_session`) ignore blank lines produced by concurrent probes while still
  counting torn JSON and invalid rows. A commit is therefore recorded at the end of the turn that
  made it, after any verify in that turn; one made between turns is recorded on the next prompt.

Version 1 events (before agent-workflow 3.8.0) came from every `Read` and `Bash` call: a skill was a `Read`
of `~/.claude/skills/<name>.md`, and a commit was a `git commit` that moved HEAD between
`PreToolUse` and `PostToolUse`. The reader treats both versions alike. The hook resolves
MAIN_SESSION_ID through `~/.claude/session_registry.json`, writes only when
`.workflow/data/` exists, and exits 0 on every path.

Nothing is derived at write time. `derive_tasks` walks the events in order per session: the
first event opens a task; an `edit` clears a verdict seen before it; a verify whose
`derived` is `pass`, on a task that edited something, closes it as `completed`.
A commit closes nothing: on normal observations (without `delayed: true`, including clean
fast-forward merges), one whose `paths` include a file the open task edited joins that task's
sequence, otherwise one that includes a file of the task the session last completed joins that one.
When a commit carries `delayed: true` (retried after a prior failure/deferral) and `committed_at`,
`derive_tasks` skips tasks whose `started_at` (whole-second floor, matching Git's 1-second
committer timestamp resolution) is after `committed_at` and searches earlier completed tasks in
reverse completion order so delayed commits still join the task that made them. A commit hash is
taken once it is claimed (a copy another session logged first does not hide it from its own
session); a distinct commit no copy claims is `unclaimed_commits`. A task still open at the end is
`open`, or `read_only` (no edits); events without a session are `unknown`. Older events carry no
`derived`, so their tasks stay `open`.

## Workspace layout

Workspace mutation admission is fail-closed. Before migration or script regeneration,
upgrade checks update reservations, retained cleanup claims and live jobs. Invalid JSON,
non-object job/lock records or unreadable records refuse admission rather than becoming
an empty job list. Structurally readable objects with invalid status/scope fields are
still filtered by live-job discovery; that filtering does not waive retained cleanup.
Refusal leaves the workspace layout and user data in place. A retained cleanup lock
continues to block mutation even if its job record disappears or becomes unreadable.

Admission scans run under the per-user `.capacity.guard`, which every project shares, so they
do not open finished history. `storage/jobs/.terminal-index` lists records that cannot affect
admission: status `completed` or `failed`, no verify checkpoint, cancellation and ownership
absent or confirmed, and not a retired startup reservation. An entry holds the record's name,
size and mtime. A record without a matching entry is opened and judged as before, and a
record is indexed only once it is 5 seconds old, because two quick writes of the same size can
share an mtime. Submit, upgrade and update reservation refresh the index before they take the
guard. The index is a cache: deleting it, or a damaged or older-format one, costs one slower
refresh and never skips a check. `jobs clean-stale` judges
every record without it; only the `update_blockers` count in its summary uses the index.

`.workflow/` holds what a person edits: `config.json`, `second_agent.json`,
`e2e/secrets.json`, the `run`/`check`/`inspect` scripts, and `current/`. Everything else —
`sessions/`, `provider-sessions/`, `reports/`, the usage/audit/quality/redactions streams,
the evidence, fact and browser-knowledge stores, caches, backups — lives in
`.workflow/data/`. `workspace_paths.workflow_paths` is the only place any of those paths is
spelled.

`data_dir()` decides the layout from the disk: `data/` once it exists; the `.workflow` root
while a workspace using the agent-workflow 3.5.x layout still keeps its data there (any of `_LEGACY_MARKERS` present); `data/`
otherwise. The hooks (`intent-gate-set`, `intent-gate-check`, `workflow-statusline`) and the
generated run scripts apply the same rule when they run, so every reader agrees at any
moment. `upgrade` (and init's auto-upgrade) runs `core/runtime/migrations.py`: backup to
`data/backups/<stamp>/`, store locks held, internal items staged in `data.migrating/` and
renamed to `data/` in one step, evidence artifact paths rewritten, pre-session leftovers and
old locks removed, config stripped to overrides, a pre-list `secrets.json` converted.
A leftover `data.migrating/` from an interrupted attempt is put back first; if it holds a
name that also exists at the `.workflow` root, `MigrationConflict` is raised and nothing is
moved — keep one copy of each (compare first), remove the other, rerun upgrade. Past that
check, a failure has three distinct outcomes, and upgrade reports each differently:

- **Before the rename, clean rollback** — every moved entry goes back to `.workflow/`, the
  backup is kept as `migration-backup-<stamp>/`, and upgrade says `workspace migration failed
  and was rolled back`.
- **Before the rename, rollback incomplete** — every move-back is attempted and every failure
  collected (a move-back, a backup move, or removing the emptied staging tree). Any failure
  raises `MigrationRollbackIncomplete` (`.failures`, `.staging`); `data.migrating/` is kept,
  because it holds the only copy of what could not move back. Upgrade says `workspace
  migration failed and the rollback is INCOMPLETE: ...` and names the staging path: move its
  entries to `.workflow/` by hand, or rerun upgrade, which recovers a leftover staging
  directory first.
- **After the rename** — `MigrationIncomplete`. Nothing is moved back: the workspace is on
  `data/` and working. Upgrade says `workspace migration incomplete: ...`; rerunning resumes
  from the unfinished step recorded in the pending file.

A live job refuses the upgrade before anything moves. `doctor`
reports `workspace_layout` (layout version, data dir, unrecognised root files).

`current/` is a mirror of the latest delegated dispatch, written by `Executor.execute` and the
browser runner, and never read back as a source (retention only spares the session it names): `session.json` (session, command, status, phase,
`other_active` sessions holding a runtime lock), `progress.jsonl` (reset per dispatch), and
for a browser run `e2e/events.jsonl` (scrubbed like the stored events), `e2e/last.png`, and
the run's `report.json`, `verification.md`, `evidence.md`. A newer dispatch takes it over and
an older session stops writing into it.

## Host diagnostic observations

`checks.claude_hook_timeouts` samples up to eight recent Claude bindings for the workspace, including launches in a
subdirectory of the same repository. A nested repository or worktree has its own boundary. It reads up to 256 KiB of complete JSONL lines from the tail of each transcript
under the installed Claude projects directory. The seven-day count deduplicates session/event
IDs. Claude Code 2.1.330 supplies a timestamped attachment with type `hook_cancelled` and
boolean `timedOut`. Cancellations without the timeout flag do not count. A complete zero requires recognizable records from the calibrated
version. Malformed attachments alone leave the count unknown. Other versions, unavailable bindings, unreadable files,
malformed lines and clipped tails are identified as unknown, unavailable or partial observations.
This check exports counts and timestamps. Transcript contents remain local to the reader.

`checks.graphify_instruction_conflict` reports file and line for affirmative post-edit
instructions. It checks registration, launcher presence, the project graph, and availability of the graphify executable on PATH. Runtime hook
execution and host trust remain unconfirmed. Partial results can still contain confirmed hits.
