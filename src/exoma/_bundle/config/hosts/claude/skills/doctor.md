# Skill: doctor
description: Local .workflow readiness and bundle-integrity check.

## Trigger
{{CMD:doctor}}

## STEP 1 — Bootstrap check
- .workflow/run.sh EXISTS → local runtime call:
    Every OS ({{SHELL_TOOL}}): bash '<work_dir>/.workflow/run.sh' doctor{{MAIN_HOST_OPTION}} --session '<MAIN_SESSION_ID>'
- No .workflow yet → STEP 2 (local check). Do NOT fail, do NOT conclude the package is missing.

## STEP 2 — Local check (fallback, checked directly)
.workflow/          : EXISTS | MISSING
.workflow/run.*     : EXISTS | MISSING
.gitignore          : CONTAINS .workflow/ | MISSING
exoma               : <version> (`exoma --version`) | NOT INSTALLED
.workflow/config.json : v1.4.5 (runtime.python set) | old | MISSING
graphify-out/       : EXISTS | MISSING
bundle ({{HOST_CONFIG}})  : READY | DRIFTED | not_checked — `exoma install --check` (skills/CLAUDE.md/AGENTS.md vs the shipped bundle; DRIFTED → `exoma install`)
second_agent MCP    : SAFE | RISK (<server>) | REVIEW (<server>) | NONE — scans the MCP config of the ACTIVE provider, not always opencode (context7=safe read-only; write/exec/fs/db/browser=risk)
read boundary       : PARTIAL (opencode) | NOT_ENFORCEABLE (codex|agy|claude) — no installed file bounds what codex, agy or claude read (runtime: `checks.second_agent_read_boundary` status `not_enforceable`, `trusted: true`, `secret_files` = the project files matching the secret patterns). Files named like secrets are denied on each call where this machine's CLI can, which the result of that call reports as `meta.secret_reads` (`denied` | `not_enforced`); every other file stays readable, and secret environment variables are withheld (agy can also write). opencode denies secret files to its read tool, but a text search can still print a matching line. This is a WARNING about the user's choice, not NOT_READY
legacy env          : NONE | <AI_PROXY_* names> — still read; recommend renaming to EXOMA_*
hosts               : <host>: OK | MISSING <files> per host the install chose (runtime `checks.hosts`; each selected host is listed). MISSING → `exoma install <host>`

## Output
[DOCTOR REPORT]
source: runtime (local) | claude (fallback)
checks: <every STEP 2 item + status>
mcp_second_agent: <verdict + server list + classification> — RISK/REVIEW = the second_agent goes beyond read-only, MUST be shown + reason
read_boundary: <PARTIAL|NOT_ENFORCEABLE + provider + secret files found> — NOT_ENFORCEABLE MUST be shown, never summarized away
status: READY | NEEDS_UPGRADE | NOT_READY
actions: <a fix per MISSING/NOT SET item + disable/confirm a risky MCP> (empty → "none — all OK")
`checks.workspace_layout.layout_version` 1 → the workspace still has the 3.6 layout; relay the `{{CMD:upgrade}}` recommendation (migrates to `.workflow/data/`, backs up first). `stray_at_root` → name the unknown files at the `.workflow` root, do not delete them yourself.
NOT_READY + workspace missing → "Run {{CMD:init}}". NEEDS_UPGRADE → run `{{CMD:upgrade}}`.
exoma NOT INSTALLED → install it first (see {{CMD:init}} STEP 1).


Report `checks.claude_hook_timeouts` with its sample status, window, count and latest time. A partial count covers only the observed rows. Unknown or unavailable observations cannot establish zero timeouts. For `checks.data_retention`, label partial byte totals as lower bounds. The optional `exoma session prune --work-dir <root>` preview groups sessions with their provider records and explains retention.
