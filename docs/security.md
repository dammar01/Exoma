# Security

The second agent reads your source code. How strictly it is confined depends on the
provider you select. This page states what Exoma protects, what it deliberately accepts,
and what remains open, so a reader can tell a decision from a limitation.

## Threat model

### What is protected

| Asset | Threat | Why it matters |
| --- | --- | --- |
| Secret files in the project (`.env`, private keys, cloud credentials) | The second agent reads them and sends their contents to its provider | The provider is a third party; a secret it has seen cannot be taken back |
| Credentials in the process environment | A provider CLI or its shell prints one into the conversation | Same exposure as a secret file, without a file to notice |
| The working tree | The second agent edits, creates or reverts files during a read-only call | A delegated call is meant to gather evidence, not change code; an unattributed change ends up in a later commit |
| The primary agent's decisions | Evidence that cites files or lines that do not exist | A plan built on a fabricated anchor looks grounded and is not |

The primary agent (Claude Code, Agy, Codex, or OpenCode) is in scope only as a consumer of evidence. Its own file
access is governed by its host's permissions, not by Exoma; Exoma's hooks add the workflow's
own rules (execution scope, project root, commit approval) on top, as far as each host lets them
([reference, Hosts](reference.md#hosts)).

### Trust boundaries

- **Your machine and your primary agent's session** (Claude Code, Agy, Codex, or OpenCode) are trusted.
- **The provider CLI and its vendor** (`opencode`, `codex`, `agy`, `claude`) are outside the boundary.
  What each one can reach depends on what that CLI lets Exoma restrict (table below).
- **Delegated output** is untrusted until checked: the runtime verifies every cited
  `file:line` against the project and caps the reported confidence when citations fail
  ([reference, "Evidence reuse and boundary"](reference.md#evidence-reuse-and-boundary)).

### What each provider enforces

| | `opencode` | `codex` | `agy` | `claude` |
| --- | --- | --- | --- | --- |
| Secret-file reads denied | **Partial**: its read tool refuses them; a text search can print a matching line | **Yes** where its sandbox can hold read rules, else no, with a warning | **Yes** from 1.5.24, in the file tool and the sandboxed shell | **Yes**, in `Read`, `Grep` and `Glob` (best effort by Claude Code) |
| Environment passed to the CLI | Allowlist, plus the `.env` keys it signs in with | Without secret variables | Without secret variables | Without secret variables |
| Writes and edits denied | **Yes** | **Yes** (a sandbox without write access: `--sandbox read-only`, or the read-deny profile in its place, + `approval_policy="never"`) | No | **Yes** (only `Read`, `Grep`, `Glob` exist in the session) |
| Shell commands restricted | **Yes**, a few exact git commands that print no file content | No (the sandbox blocks writes only) | No | **Yes** (no shell tool) |
| Working-tree changes | Prevented | Prevented | Detected after the call | Prevented |
| User hooks, settings and MCP servers loaded | — | — | — | No (`--setting-sources ''`, `--strict-mcp-config`) |
| Selection confirmed in `/.provider` | No | **Yes** | **Yes** | **Yes** |

1. **The opencode write boundary lives in the global configuration** installed by
   `exoma install` ([installation](installation.md)). The project-local `opencode.json`
   covers secret-file *reads* by the read tool. Its `grep` rules are matched against the
   search text, never the file: OpenCode refuses the second agent and its subagents a search
   for `API_KEY` or `_TOKEN`, and still prints a line of `.env` that matches an unrelated word when the search reaches that file.
   Searches skip ignored hidden files unless the model names them; a tracked secret file is
   always in reach.
2. **`codex` depends on the machine.** Before its first call, Exoma asks the installed sandbox
   to refuse a test `.env`. Where it does, secret files are denied to every shell command.
   Where it cannot (the unelevated Windows sandbox, an older release, a `CODEX_SANDBOX`
   override), the call runs with reads open and its result carries `provider_read_warning`.
   Proven on 0.173.0 with the elevated Windows sandbox; other systems are decided by that test.
3. **`agy` runs with permissions skipped.** A guard compares `git status` and fingerprints
   non-secret dirty/untracked file contents before and after each call, including another
   edit whose status entry stays the same. Secret-pattern files, including an ignored
   `.env`, are checked only by size and modification time; their contents are never opened
   or hashed. Incomplete snapshots report `checked: false`. This detects changes during an
   interval; it neither prevents writes nor identifies the writer when other tools run.
   Secret files are denied by path, from a scan of the whole project made just before the call
   (build and dependency folders included; past 300,000 files the result says
   `secret_reads: not_enforced`), and `--sandbox`
   extends that to shell commands. Probed on 1.6.6 under Windows only. If Agy signs in with a
   variable (`GEMINI_API_KEY`), its own shell can print it; `agy login` avoids that.
4. **Recursion is refused, not prevented.** Every adapter marks its child
   `WORKFLOW_AGENT_ROLE=second_agent`, and the runtime refuses a marked process that asks to
   delegate again (`recursion_refused`). That covers a child that inherits the marker, which is
   every OpenCode, Codex and Claude call. An `agy` child can run shell commands and so can
   unset the variable before calling the runtime; for agy the refusal is a guard against
   accidents, not a boundary.

### Accepted risks (decisions)

These are choices, not gaps waiting for a fix:

- **`codex`, `agy` and `claude` are trusted providers.** Selecting one means accepting that the
  second agent can read every file with an ordinary name, in the project and outside it (agy
  can also write).
  The acknowledgement happens where the choice is made: the `/.provider` picker shows the
  provider's boundary and asks for confirmation before it writes the selection. No variable or
  config key stands behind it, so it is not enforced by the runtime: `/.provider <provider> ...`
  with arguments and `exoma install --provider` select without asking, and their result
  carries the same warning instead.
- **Variables may be named, never shown.** A provider CLI gets no variable whose name or value
  says it is a secret, except the ones it signs in with itself. A login that needs another one
  names it in `EXOMA_AGENT_ENV_PASSTHROUGH` ([reference](reference.md#provider-environment)).
- **A refusal is not a failure.** A denied read, search or command is one tool call's error; the
  second agent goes on with other evidence.
- **Warnings, not refusals, after selection.** `doctor` reports the read boundary on every
  run and lists the files that match the secret patterns. It never turns this into an
  issue, because the provider choice is the user's.

### Residual risks (limitations)

These remain open, and nothing on this page should be read as covering them:

- **Host edits are not fully attributable on any host.** Claude Code, Agy, and Codex host
  hooks check supported write tools before they run. Changed-file and scope reports compare
  working-tree content snapshots at execution begin/end, so further edits to an already-dirty
  file are included. Git-ignored files and `.workflow/` are outside those snapshots, Git
  conversions can erase a byte-level difference, and a failed snapshot reports unknown.
  Concurrent writers cannot be distinguished. Shell and script writes bypass the hooks'
  file-path checks even though snapshot comparison can detect their resulting changes.
- **Only secret files are denied; every other read is open for `codex`, `agy` and `claude`.** The
  confirmation records that the risk was accepted; it does not reduce it. Running the second agent on a filtered copy of the
  project or inside an operating-system sandbox would, and is not implemented: a filtered
  copy alone does not stop reads by absolute path, and an OS sandbox needs per-platform
  mechanisms outside the standard library.
- **Secret detection is by file name.** A secret in a file whose name matches no pattern
  (a credential in `config.py`) is not found, and a harmless file with a matching name is
  denied: Codex and Claude Code refuse `.env.example` too. Git history is not covered where a
  shell exists (`git show` on Codex and Agy).
- **Redaction works on what comes back.** Exoma removes known credential shapes, and the
  values of secret-named keys in the project's `.env` files, from results, logs and archives. It cannot undo what a
  provider's model already read.
- **The agy second-agent guard has gaps:** ignored files that match no secret pattern,
  changes to a symlink's target without changing the link itself, and writes fully restored
  within one call can be missed. Tracked submodules use exact stage-0 gitlink metadata from
  the parent index and parent status; their contents are not recursively fingerprinted.
  Further edits inside an already-dirty submodule can be missed when its parent status and
  index entry stay unchanged. Ordinary file edits remain observable beside a dirty submodule.
  It never follows symlinks to read contents. Secret checks use size/mtime only, and file-name
  patterns can miss a secret. Outside Git, on an unreadable or unsupported dirty file,
  ambiguous/failed gitlink lookup, or when its content snapshot is incomplete, it reports
  `checked: false`. Detection runs after the fact; it does not prevent writes.
- **Anchor certification proves that a cited line exists, not that the claim about it is
  true.** Reading the anchor a decision rests on is still the primary agent's job. A short
  citation (`cli.py:54`) certifies against the one project file whose path ends with it; a
  name two files share stays uncertified.
- **The pre-flight gate keeps a cooperating agent from drifting; it is not a boundary
  against an agent that works around it.** While a delegation is armed in a bound session,
  the hooks refuse gathering tools, and in any bound session they refuse a Write of the
  runner scripts or of an escape file (`local_mode.flag`, `delegated.marker`,
  `delegated.reads`, `delegation.json`, `delegation-host.v1`). On Agy, Codex and OpenCode,
  `policies.enforcement` set to `warn` turns these refusals into warnings and `off` disables
  them. They do not parse shell commands for writes, so a shell command run
  while the gate is not armed can still create `local_mode.flag`; that, and every escape
  used while armed, is only recorded in `gate-skips.jsonl` and reported by `doctor`. A
  session the hooks cannot resolve gets no gate at all (fail-open). See
  [runtime-contracts.md](runtime-contracts.md) for the exact rules.

The Claude execution gate reports unavailable checks through a warning and
`gate-skips.jsonl`, with a minimal fallback when its helper or session binding is missing.
New shared fallback rows identify the project by digest, not its path. `doctor` separates
configured mode from recorded failures: no recorded failure is not proof that a hook ran.
An intentionally disabled gate is distinguished from a failure. If no interpreter can run
the launcher, the Python fallback cannot report that failure. Projects with no owning
workspace have no execution checks to perform and receive no unavailable warning.

For Codex as the primary host, runner approval is controlled by the host's current policy.
Normal permitted execution needs no escalation arguments. Escalation requires both a need
for broader permissions and a host policy that permits the request. An auto-review denial
before process creation produces no runner JSON; disclose its reason and do not route around
it. Provider selection and any required authorization for sending repository context are
separate from the runner's command prefix. See [reference, Hosts](reference.md#hosts).

Choosing Codex as the primary host automatically adds task-scoped authorization context
to `auto_review.policy`; no extra flag or opt-in prompt is required. An explicit
`--no-codex-auto-review-context` opt-out persists across updates; the positive flag clears
it. Boolean-only legacy states adopt the automatic default because the former format
did not distinguish default off from an explicit opt-out. Legacy Exoma-owned
`auto_review.extra_policy` blocks from earlier Codex baselines migrate automatically to
`auto_review.policy`. The context keeps all existing deny
rules, reviewer/sandbox settings and managed requirements. A
project predicate is an instruction to the reviewer, not an enforced read boundary or a
guarantee that an action will be approved. It does not authorize retrying a previously
denied action through a workaround. Owned metadata is kept in a TOML comment; it is not
part of the reviewer prompt. User text outside the owned block is retained, and edited
blocks are reported rather than overwritten. See [installer details](reference.md#codex-auto-review-context).

Execution approval tokens bind the recorded plan revision and execution scope to their
runtime session. Re-recording a plan revokes earlier approval, including an identical
document. Legacy/unbound tokens cannot open an execution; the user must approve the
current plan. Token claiming is single-use. These checks protect the runtime protocol;
they do not make the prompt-based workflow an OS security boundary.

For a project holding secrets the second agent must not read, use `claude`, or `codex` or `agy`
once a result shows `secret_reads: denied`. `opencode` is not enough there while its search gap
stands. No provider finds a secret kept under an ordinary file name.

## Provider CLI updates

The installer changes a provider CLI only when asked (`--update-providers`), and then only an
npm-global install, only to the release the workflow was tested on, and never with `sudo`
([provider releases](reference.md#provider-releases)).

What each provider enforces, in detail, and how to switch:
[reference, "Choosing a provider"](reference.md#choosing-a-provider--and-its-security-consequences).
