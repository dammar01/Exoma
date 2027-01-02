"""The environment a second-agent process gets: the machine's, not the user's secrets.

The rule for every provider: a variable may be named, its raw value must not reach the
agent. OpenCode starts from an allowlist (`project_scoped_env`); Codex, Claude Code and Agy
start from the parent environment without the variables that hold a secret
(`without_secrets`), because their own login can depend on names no list here knows.

OpenCode used to inherit `os.environ` whole, so every credential in the shell that started
the runtime — cloud keys, database URLs, tokens for unrelated projects — was readable by
the second agent's process, whose own read boundary (opencode.project.json) guards files,
not its environment. The child now starts from an allowlist of variables the OS, the
network stack and OpenCode itself need, plus the keys of the active project's `.env` that
OpenCode signs in with: a name its config refers to as `{env:NAME}`, a model provider's own
key name, or one the user passes on. The rest of that file stays out.

What stays reachable without the parent environment:
- keys added with `opencode auth login` / `/connect`: they live in
  `~/.local/share/opencode/auth.json`, found through HOME / USERPROFILE / XDG_*;
- OpenCode's own config: `~/.config/opencode`, found the same way, and `OPENCODE_*`;
- a provider key referenced from config as `{env:NAME}`: put it in the project's `.env`.

Accepted exceptions, passed through by name or prefix because OpenCode cannot work without
them: `OPENCODE_*` (its own config switches — a secret put there is put there for
OpenCode), and the proxy/CA variables (a proxy URL can carry `user:pass@`, but without it
the provider is unreachable on a proxied network). Everything else from the parent is
dropped; `parent_env_dropped` in the call meta counts it.

Every withheld value, and every secret-named value in the project's `.env` files, is also
registered with `utils.redact`, so a provider that reads one anyway does not get it into
Exoma's results, logs or archives.

`EXOMA_AGENT_ENV_PASSTHROUGH` (names, comma-separated) is the way out for a login that needs
a variable withheld here. It carries names, never values.
"""

import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from exoma.utils import redact as _redact

# Upper-cased: Windows environment names are case-insensitive and os.environ reports them
# upper-cased there; POSIX names are compared as given after the same folding.
_BASE_KEYS = frozenset(
    {
        # process launch and executable lookup
        "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
        "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
        "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
        "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "SHELL",
        # where OpenCode finds its config and auth.json
        "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
        "USER", "USERNAME", "LOGNAME", "COMPUTERNAME",
        # scratch space
        "TEMP", "TMP", "TMPDIR",
        # text and time
        "LANG", "LANGUAGE", "TZ", "TERM", "COLORTERM", "NO_COLOR",
        "PYTHONUTF8", "PYTHONIOENCODING",
        # reaching the provider through a corporate proxy / private CA
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
    }
)
_BASE_PREFIXES = ("LC_", "XDG_", "OPENCODE_")

DOTENV_FILENAME = ".env"
PASSTHROUGH_ENV = "EXOMA_AGENT_ENV_PASSTHROUGH"

# A name that says it holds a secret: a whole `_`-separated word, or one of the long words at
# the end of a joined one (`PGPASSWORD`, `CLIENTSECRET`). `TOKENIZER`, `KEYBOARD` and `COMPASS`
# are not secrets.
_SECRET_NAME = re.compile(
    r"(?:^|_)(?:API_?KEYS?|ACCESS_?KEY(?:_ID)?|SECRETS?|TOKENS?|PASSWORDS?|PASSWD|PASSPHRASE|PASS|PWD"
    r"|PRIVATE_?KEY|ENCRYPTION_KEY|SIGNING_KEY|MASTER_KEY|APP_KEY|CREDENTIALS?|PAT|AUTH|COOKIE|DSN)\d*(?:_|$)"
    r"|_KEY\d*$|^SSHPASS$"
    r"|(?:PASSWORD|PASSWD|PASSPHRASE|SECRET|TOKEN|APIKEY|ACCESSKEY|SECRETKEY|PRIVATEKEY)S?\d*(?:_|$)",
)
# `PWD` and `OLDPWD` are the shell's directories; SSH_AUTH_SOCK is a socket path.
_NOT_SECRET = frozenset({"PWD", "OLDPWD", "SSH_AUTH_SOCK"})

# What each CLI may sign in with. The CLI reads it; whether the AGENT can is the adapter's
# business (no shell for Claude Code, a filtered shell environment for Codex).
_PROVIDER_AUTH_PREFIXES = {
    "codex": ("OPENAI_", "CODEX_", "AZURE_OPENAI_"),
    "claude": ("ANTHROPIC_", "CLAUDE_"),
    "agy": ("GEMINI_", "ANTIGRAVITY_"),
}
_PROVIDER_AUTH_NAMES = {"agy": frozenset({"GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"})}
# Claude Code signs in to these clouds with the cloud's own variables, only when switched on.
_CLAUDE_CLOUDS = {
    "CLAUDE_CODE_USE_BEDROCK": ("AWS_",),
    "CLAUDE_CODE_USE_VERTEX": ("GOOGLE_", "GCLOUD_", "CLOUDSDK_", "VERTEX_"),
    "CLAUDE_CODE_USE_FOUNDRY": ("AZURE_",),
}
# `env_key = "NAME"` and the like in Codex's config name the variable a custom model provider
# or MCP server signs in with.
_CODEX_ENV_REF = re.compile(r'(?:env_key|bearer_token_env_var)\s*=\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']')
# Model providers OpenCode finds by their variable alone, with no `{env:NAME}` in its config.
_OPENCODE_AUTH_NAMES = frozenset(
    f"{name}_API_KEY" for name in (
        "ANTHROPIC", "OPENAI", "OPENROUTER", "GEMINI", "GOOGLE", "GOOGLE_GENERATIVE_AI", "DEEPSEEK", "GROQ",
        "MISTRAL", "XAI", "TOGETHER", "FIREWORKS", "CEREBRAS", "MOONSHOT", "ZHIPU", "DEEPINFRA", "PERPLEXITY",
        "COHERE", "NVIDIA", "AZURE", "VERCEL", "AI_GATEWAY", "HELICONE", "MINIMAX", "DASHSCOPE",
    )
) | {"HF_TOKEN", "GITHUB_COPILOT_TOKEN"}
_OPENCODE_ENV_REF = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_MAX_SCAN_BYTES = 256_000


def parse_dotenv(text: str) -> dict[str, str]:
    """KEY=VALUE lines. `export ` prefixes, comments, and matching quotes are handled.

    Deliberately small: no interpolation and no multi-line values. A value this parser
    cannot read is skipped rather than guessed at — a guessed credential is worse than a
    missing one, which at least fails as "auth unavailable".
    """
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key or not (key[0].isalpha() or key[0] == "_"):
            continue
        if not all(ch.isalnum() or ch == "_" for ch in key):
            continue
        value = value.strip()
        if value[:1] in ("\"", "'"):
            # Quoted: the value ends at the matching quote, so `KEY="abc" # note` is abc.
            # No matching quote means the line is not one this parser understands.
            closing = value.find(value[0], 1)
            if closing < 0:
                continue
            value = value[1:closing]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def _is_base(name: str) -> bool:
    upper = name.upper()
    return upper in _BASE_KEYS or upper.startswith(_BASE_PREFIXES)


def _read_small(path: Path) -> str:
    try:
        if path.stat().st_size > _MAX_SCAN_BYTES:
            return ""
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _passthrough(source) -> set[str]:
    return {name.strip().upper() for name in (source.get(PASSTHROUGH_ENV) or "").split(",") if name.strip()}


def is_secret_name(name: str) -> bool:
    upper = name.upper()
    return upper not in _NOT_SECRET and bool(_SECRET_NAME.search(upper))


def _register_project_values(project_root: Path | str | None) -> None:
    """Hand the secret values of the project's dotenv files to the redactor."""
    if not project_root:
        return
    from exoma.core.policy.secret_patterns import find_secret_files

    root = Path(project_root)
    for relative in find_secret_files(root, everywhere=True)["files"]:
        name = relative.rsplit("/", 1)[-1].lower()
        if name.endswith(".env") or ".env." in name:
            values = parse_dotenv(_read_small(root / relative))
            _redact.register_secret_values(value for key, value in values.items() if is_secret_name(key))


def without_secrets(
    provider: str, project_root: Path | str | None = None, parent: dict | None = None
) -> tuple[dict[str, str], dict]:
    """(env, meta) for a Codex, Claude Code or Agy child: the parent's, secrets withheld.

    Withheld: a variable whose name says it is a secret, or whose value has the shape of one
    (a database URL with its password). Kept: what the provider itself signs in with, and the
    names in `EXOMA_AGENT_ENV_PASSTHROUGH`. meta counts, and never holds a value.
    """
    source = os.environ if parent is None else parent
    prefixes = list(_PROVIDER_AUTH_PREFIXES.get(provider, ()))
    names = set(_PROVIDER_AUTH_NAMES.get(provider, ())) | _passthrough(source)
    if provider == "claude":
        for switch, cloud in _CLAUDE_CLOUDS.items():
            if str(source.get(switch) or "").strip().lower() not in ("", "0", "false"):
                prefixes.extend(cloud)
    if provider == "codex":
        home = source.get("CODEX_HOME") or ""
        config = (Path(home) if home else Path.home() / ".codex") / "config.toml"
        names.update(name.upper() for name in _CODEX_ENV_REF.findall(_read_small(config)))

    env: dict[str, str] = {}
    withheld: list[str] = []
    for name, value in source.items():
        upper = name.upper()
        # The proxy and CA names pass whatever they hold: without them nothing is reachable.
        kept = upper in names or upper in _BASE_KEYS or upper.startswith(tuple(prefixes))
        if not kept and (is_secret_name(name) or _redact.scan(value)):
            withheld.append(value)
        else:
            env[name] = value
    _redact.register_secret_values(withheld)
    _register_project_values(project_root)
    return env, {"env_policy": "secrets_withheld", "parent_env_withheld": len(withheld)}


@contextmanager
def settings_file(settings: dict):
    """A private file holding one call's CLI settings, gone when the call ends.

    A file, not inline JSON: a CLI started through a `.cmd` shim has its arguments re-read by
    cmd.exe, where the quotes of a JSON string do not survive.
    """
    handle, path = tempfile.mkstemp(prefix="exoma-agent-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(settings, stream)
        yield path
    finally:
        Path(path).unlink(missing_ok=True)


def secret_read_meta(provider: str, project_root, gap: str | None) -> dict:
    """What a call's meta says about secret files: refused, or why not and how many are open."""
    if gap is None:
        return {"secret_reads": "denied"}
    from exoma.core.policy.secret_patterns import find_secret_files

    meta = {"secret_reads": "not_enforced", "secret_reads_reason": gap}
    count = len(find_secret_files(project_root, everywhere=True)["files"])
    if count:
        meta["provider_read_warning"] = (
            f"{provider} could read the {count} secret file(s) in this project during this call: {gap}"
        )
    return meta


def _opencode_env_refs(project_root: Path | None, source) -> set[str]:
    """Variable names OpenCode's own config files refer to."""
    home = Path(source.get("USERPROFILE") or source.get("HOME") or Path.home())
    config_home = Path(source["XDG_CONFIG_HOME"]) if source.get("XDG_CONFIG_HOME") else home / ".config"
    files = [folder / name for folder in (config_home / "opencode", project_root)
             if folder for name in ("opencode.json", "opencode.jsonc", "config.json")]
    if source.get("OPENCODE_CONFIG"):
        files.append(Path(source["OPENCODE_CONFIG"]))
    return {name for path in files for name in _OPENCODE_ENV_REF.findall(_read_small(path))}


def project_scoped_env(
    project_root: Path | str | None, parent: dict | None = None
) -> tuple[dict[str, str], dict]:
    """(env, meta) for an OpenCode child. meta names counts and the .env state, never values."""
    source = os.environ if parent is None else parent
    env = {name: value for name, value in source.items() if _is_base(name)}
    meta: dict = {"env_policy": "project_scoped"}

    dotenv = Path(project_root) / DOTENV_FILENAME if project_root else None
    if dotenv is None or not dotenv.is_file():
        meta["project_dotenv"] = "absent"
        project_values: dict[str, str] = {}
    else:
        try:
            project_values = parse_dotenv(dotenv.read_text(encoding="utf-8-sig"))
            meta["project_dotenv"] = "loaded"
        except (OSError, UnicodeDecodeError) as exc:
            project_values = {}
            meta["project_dotenv"] = f"unreadable: {type(exc).__name__}"
    wanted = _OPENCODE_AUTH_NAMES | _passthrough(source)
    if project_values:
        wanted |= {name.upper() for name in _opencode_env_refs(Path(project_root), source)}
    passed = {name: value for name, value in project_values.items() if name.upper() in wanted}
    env.update(passed)
    for name, value in source.items():
        if name.upper() in _passthrough(source):
            env.setdefault(name, value)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    meta["project_dotenv_keys"] = len(passed)
    meta["project_dotenv_withheld"] = len(project_values) - len(passed)
    meta["parent_env_dropped"] = sum(1 for name in source if name not in env)
    _redact.register_secret_values(
        value for name, value in source.items() if name not in env and is_secret_name(name)
    )
    _register_project_values(project_root)
    return env, meta
