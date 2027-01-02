# Known limitations

Moved from `docs/reference.md` ("Known limitations"), where the old anchor still
points here.

Provider-specific security boundaries (write prevention, secret-file reads, shell
restriction) are summarized in the [security page](security.md) and
detailed in [`reference.md`](reference.md). For the design principles behind these
boundaries, see [Philosophy](philosophy.md).

Stated openly because staying silent about them would make the runtime look like it
guarantees more than it does.

## Epistemic and semantic boundaries

- **Evidence provenance does not prove every semantic claim.** Verified `file:line` anchors
  confirm that cited source lines exist at a recorded hash; they do not prove that an agent's
  interpretation, causal explanation, or proposed design is semantically correct.
- **The session evidence pool carries earlier mistakes too.** An unchanged code state proves the
  cited lines are the same, not that the earlier reading was right. Entries are labelled as
  unverified leads with their confidence, but nothing proves the second agent rechecked them.
  The pool adds input; whether it saves time or tokens has not been measured.
- **An edit made while an answer is written can go unnoticed.** The check before and after a call
  misses a same-size write on Windows that restores the modification time, a changed file the
  answer relied on but did not cite (outside Git's view), and what a resumed provider thread read
  in an earlier call. In a Git project of more than 50000 files it also misses edits to ignored
  files and uncommitted edits inside a submodule, because only Git is asked there. Such
  an answer can be reused although it describes the old code.
- **A repeated question may get the earlier answer.** While the code is unchanged, facts learned
  since do not cause a new one, and an ignored file or submodule edit the answer used but did not
  cite goes unnoticed. Use `--fresh-session` to ask again.
- **A summary can outlive its claims.** Claims citing files in skipped directories (`.venv`,
  `node_modules`) are left out of the session evidence pool; the answer's summary is served whole
  and may still mention them.
- **Runtime correctness and semantic correctness are distinct.** The runtime validates
  structure, routing, scope, and test-command outcomes, but the semantic correctness of claims
  and of the contract output owned by `main_agent` (`[OPTIONS]`, confidence, attribution) still
  cannot be proven from markers alone.
- **Agent output remains subject to model limitations.** Neither primary nor secondary agents
  are immune to hallucination, omitted context, or flawed reasoning. Secondary-agent digests
  remain evidence candidates, not ground truth.
- **Persistent information can become stale or inapplicable.** Project facts, promoted project
  knowledge, and browser experience entries are bounded aids that still require freshness and
  branch-applicability checks; persistence is not learning.
- **Current telemetry does not represent a complete problem-solving trajectory.** Usage rows,
  task events, verification verdicts, and diagnostics capture operational signals — not a full
  semantic history of how an agent reasoned through a problem.

## Execution governance and host enforcement

- **Host and provider enforcement capabilities differ.** Hook registration, write-scope
  blocking, secret-file guards, and sandbox behavior vary across Claude Code, Agy, Codex, and
  OpenCode ([Hosts](reference.md#hosts), [Security](security.md)).
- **`main_agent` mutations are only partly attributable, on every host.** `/.execute` compares
  working-tree content snapshots at execution begin/end, including further edits to
  already-dirty files. Those snapshots omit Git-ignored files and `.workflow/`, normalize
  content as Git stores it, and report unknown when unavailable. They cannot identify a writer
  when other editors/processes act in the same interval. Host hooks hold supported file-write
  tools to scope and root, but cannot inspect every shell/script write. The main agent's
  output contract (`[OPTIONS]`, confidence, attribution) is not validated.
- **Edits through Bash are not held back or recorded.** Since agent-workflow 3.9.0 the `execution-gate` hook
  blocks Edit/Write outside the session's project root (except the temp dir, `~/.claude` and
  `policies.write_allowed_outside_root`) and outside an active execution's scope. Edits made
  through Bash or a patch script do not go through that hook or the Edit/Write `task-events`
  hook (it deliberately records no Bash edits), so a script can still write into another
  project. The prohibition on that remains a prompt contract (`CLAUDE.md`). Observed in real
  use.
- **The direct-test gate is a heuristic.** While an execution is active the host hooks refuse
  project test commands run by shell, including through common wrappers, launchers and nested
  shells. A test started another way is not recognised: `make test`, a script file that runs
  tests, `git bisect run`, `find -exec`, a `case` arm, a PowerShell block after an ordinary
  command (`foreach { pytest }` in a pipeline, `Measure-Command { npm test }`), `iex 'pytest'`,
  a command kept in a bash array, an unlisted runner, or a launcher option the gate does not
  know. In the other direction, some commands that run no test are refused: `cargo test --no-run`,
  `pytest --fixtures`, `gradle tasks --group test`, and text with escaped quotes such as
  `"run \"a; pytest -q\""`. The rule against full suites remains
  a prompt contract where the gate does not reach.
- **Gate availability cannot be inferred from silence.** Claude execution-gate failures report
  warnings and skip observations when Python can run, including a helper/session fallback.
  Doctor distinguishes configuration from recent failures; an empty log does not prove hooks
  are loaded or trusted. No Python means this fallback itself cannot run.
- **Codex may reject the runner before Exoma starts.** A host auto-review denial is not a
  shell or job failure and returns no Exoma JSON. Follow the current approval/network policy,
  report the rejection reason, and do not retry through another shell or weaker settings. Exoma
  cannot guarantee approval. See [Hosts](reference.md#hosts).
- **A host sandbox limited to the workspace must be granted the storage directory.** Every
  delegated call writes the global job store under the per-user data directory's `storage/`
  from the host's own process. Codex on a `workspace-write` sandbox refuses it, so each call
  ends in `job_submit_error` (`meta.reason: job_store_not_writable`) until `writable_roots` in
  `~/.codex/config.toml` covers that `storage/` directory (not the data directory above it,
  which holds `.env`) or the host starts with `EXOMA_HOME` pointing somewhere it can write. An
  install whose hosts include `codex` writes that grant as a managed block, and
  `exoma install --check` reports it missing or drifted. It stays a manual step when the file
  already holds a `[sandbox_workspace_write]` table of the user's: the install leaves the file
  alone and prints the snippet. The error, doctor's `checks.job_store_writable` and the
  [reference](reference.md#hosts) give the snippet too (CASE-034).

## Secondary providers and isolation

- **Agy can write as `second_agent`, and its separate workspace guard remains detection only.**
  Its boundary is `writes: unbounded`. The guard compares status entries plus content
  fingerprints for non-secret dirty/untracked files, detecting edits that keep the same status.
  Tracked submodules use parent-index gitlink metadata and parent status without recursive
  content hashing, so further internal edits with unchanged parent status/index can be missed;
  they do not disable observation of ordinary files. Secret-pattern files, including ignored
  `.env`, are checked only by size/mtime. Ignored non-secret files, symlink-target changes,
  and fully restored writes can be missed. Unsupported/unreadable files, ambiguous/failed
  gitlink lookup, an exhausted content-snapshot budget, or missing Git produce
  `checked: false`. Other processes can cause the observed changes. Per-provider details are
  in the [security page](security.md).
- **OpenCode's search can print a secret line.** Its `grep` permission sees the search text, not
  the file. Searches that name a credential are refused; one for an unrelated word is not. The
  [security page](security.md) says which provider to use when that matters.
- **OpenCode sees no diff.** Its shell takes a few exact git commands that print no file content,
  so a comparison with the old version is reported as a supporting gap, as on Claude Code.
- **Codex's secret-file denial depends on its sandbox**, and a call without it says so in
  `provider_read_warning` instead of failing.
- **The recursion guard trusts an environment variable.** A `second_agent` process is refused
  `recursion_refused` when it asks the runtime to delegate, queue a job or change execution
  state, recognised by `WORKFLOW_AGENT_ROLE=second_agent`. A child that can run commands (agy)
  can unset that variable first; the guard stops inherited recursion, not a deliberate one.
  Host hooks and plugins installed by someone else also still load in an OpenCode child:
  Exoma's plugin stays off there, third-party plugins do not.
- **Real OpenCode is only tested opt-in.** The default suite simulates the provider; the
  `Popen` path, persistence, installer, and process lifecycle are still run locally. Use
  `tools/e2e/e2e.py --full --model <id> [--provider ...]` for a quota-consuming smoke test.

- **A Codex second agent on Windows can miss its sidecars without an error.** Its sandbox can
  refuse the first commands of a session, usually the read of the facts and knowledge sidecars.
  A turn that exits normally is reported as `sandbox_unavailable` only when no command succeeded,
  nothing was cited, and the output carries a known shell-launch error; one that exits with an
  error is reported when its stderr carries a sandbox sign. A turn in which any later command succeeds
  passes this check, and nothing in the result says the sidecars were not read
  ([CASE-037](https://github.com/dammar01/agent-workflow/blob/main/docs/research/real-cases/CASE-037-codex-windows-sandbox-confounds-real-project-runs.yaml)).

## Operational, telemetry, and workspace limits

- **A `pass` verdict is rare, and `incomplete` does not mean the change is wrong.** Any item the
  reviewer lists in `not_verified` keeps the verdict from `pass`. In recorded use most
  `incomplete` runs had a reviewer verdict of `DONE`. Read `not_verified` before acting on the
  verdict; the counts are in
  [Evaluation & metrics](evaluation/metrics.md#companion-evidence-in-agent-workflow).
- **Telemetry is still partial.** Duration, exit code, kill result, prompt/output size, and
  estimated tokens are recorded per call in `call.meta.json`; the number of tool calls and the
  provider's actual tokens are not always available.
- **Availability diagnostics do not prove event completeness.** Reports isolate malformed
  events and exports name missing/unreadable streams, but an event absent from every source
  cannot be reconstructed. Partial scope observations are not authoritative clean-tree
  measurements. Permission-mode preservation by atomic writers does not imply ACL/ownership
  preservation.
- **The PING probe uses quota.** A job that stays stalled can be probed repeatedly according
  to the cadence; the default `await` is 120 seconds.
- **Liveness tuning is not yet uniform on the attach path.** `exoma check --wait` uses the
  tool defaults for the stalled threshold and re-probe, not project-local values.
- **Upgrade detection can be masked by a partial stamp.** A delegated load updates the
  `config.json` version marker without regenerating scripts or `second_agent.json`, so the
  next warning can treat the workspace as current. Old layouts are still detected from their
  contents, not from the stamp.
- **Graph staleness detection follows a fixed source list.** The runtime fingerprint and the
  Graphify Stop hook scan the same twelve extensions and skip directories; a language outside
  that list does not mark the graph stale. The Stop hook is registered only on Claude Code. On
  the other hosts the graph is refreshed by the runtime alone, after a passing
  verify, or after an `execute-end` that changed files with auto-verify off ([Runtime graph refresh](reference.md#runtime-graph-refresh)), so an edit made outside
  that flow waits for the next such point.
- **Cross-OS graph paths are not fully normalized yet.** A snapshot built on Windows and then
  read from POSIX/WSL can still produce backslashed candidate paths; refresh the graph
  manually from the active environment if this happens.
- **A custom `CLAUDE_CONFIG_DIR` is detected, not supported.** Exoma's hooks and skills go to
  `~/.claude`, so a Claude Code session that uses another folder runs without them. `install`,
  `install --check` and doctor warn only when the variable is set in their own environment: one set
  in a `claude` alias or an IDE launcher is not seen.
- **Runner scripts are not portable across OSes.** Absolute paths are baked in at init/upgrade;
  moving the repo, path, or OS means running upgrade from the new environment.
