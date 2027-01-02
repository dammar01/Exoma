# Security Policy

## Supported Versions

Security fixes apply to the latest released minor version of `exoma` on PyPI and the `main` branch. See [CHANGELOG.md](CHANGELOG.md) for current release history.

## Threat Model & Boundaries

Exoma is a local runtime around third-party coding agent CLIs. Before filing a report, please review [docs/security.md](docs/security.md) and [docs/limitations.md](docs/limitations.md) to distinguish accepted provider boundaries from unintended vulnerabilities:

- **Trusted vs. confined secondary providers:** `claude`, `agy` and, where its sandbox allows, `codex` are denied files named like secrets; `opencode` denies them to its read tool only, and a text search can still print a matching line. Every other project file is readable, and secret environment variables are withheld (`agy` also allows writes and relies on post-call detection). Each result reports `secret_reads`.
- **Host hook boundaries:** Supported file-write tools are gated per host (`claude`, `agy`, `codex`, `opencode`); shell/script writes are detected via Git tree snapshots rather than intercepted pre-execution.
- **Redaction & credential handling:** Prompt/log redaction (`utils/redact.py`) and browser credential placeholder scrubbing (`core/evidence/e2e/redact.py`) are enforced boundaries; bypasses or credential leaks in logs, exports, or bundles are treated as security issues.

## Reporting a Vulnerability

**Do not open a public GitHub issue for security vulnerabilities.**

Please report suspected vulnerabilities privately via GitHub Security Advisories:

- <https://github.com/dammar01/Exoma/security/advisories/new>

Include in your report:

- Exoma version (`exoma --version`), OS, primary host, and secondary provider
- Affected component or boundary (redaction, hook gate, runner/installer, browser verification, export allowlist)
- Minimal reproduction steps or proof-of-concept
- Potential impact and any suggested mitigation

**Important:** Never attach unredacted `.env` files, API tokens, or private repository transcripts. Redact any sensitive payloads before sharing diagnostics.

We aim to acknowledge new reports promptly, assess severity and blast radius, and coordinate a fix and advisory before public disclosure.
