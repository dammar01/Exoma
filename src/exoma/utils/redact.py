"""Detection and redaction of credential-shaped runtime data."""
import re

SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    # Anchored on the left: `task-events-at-turn-boundaries` contains "sk-" plus 16 key-class
    # characters, so research file names and kebab-case identifiers were scrubbed as keys and
    # the evidence anchors pointing at them were lost (DEC-047).
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{16,}"), "openai-style key"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}"), "github token"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "github token"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "slack token"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "aws access key"),
    # The whole block, not its first line: the body is the key. Without an END line (a
    # truncated quote) the base64 lines that follow the header go with it. Line numbers, `|`
    # and literal `\\n` between lines are what a file-read tool or a JSON string puts there.
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
            r"(?:(?:(?!-----BEGIN )[\s\S]){0,20000}?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
            r"|(?:(?:\s|\\[nr]|\d+[\t:|]|[|>])*[A-Za-z0-9+/=]{40,})*)"
        ),
        "private key",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{20,}"), "bearer token"),
    # A value named by its key. The 12-character floor let a short real password through
    # (`password: "hunter2x"`); quoting is intent enough to lower it to 6. An unquoted
    # value keeps the 12 floor, or 8 when it carries a digit — `password: required` is
    # prose, `password: s3cretpw` is not.
    (
        re.compile(
            r"(?i)\"?(api[_-]?key|secret|password|passwd|access[_-]?token)\"?\s*[:=]\s*"
            r"(?:\"[^\"]{6,}\"|'[^']{6,}'"
            r"|(?!\[REDACTED:)(?:[^\s,;]{12,}|(?=[^\s,;]*\d)[^\s,;]{8,}))"
        ),
        "inline credential",
    ),
    # An environment-style name that says what it holds: `AWS_SECRET_ACCESS_KEY=...`,
    # `GITHUB_TOKEN: ...`. The rule above needs the keyword right before the `=`. Upper case
    # only, and the value must mix letters and digits over 16 characters, so code that USES
    # the variable (`API_TOKEN = os.getenv("API_TOKEN")`) stays readable.
    (
        re.compile(
            r"(?<![A-Za-z0-9])[A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|ACCESS_KEY|PRIVATE_KEY"
            r"|ENCRYPTION_KEY)[A-Z0-9_]*[\"']?\s*[:=]\s*[\"']?"
            r"(?=[^\s\"']*\d)(?=[^\s\"']*[A-Za-z])[A-Za-z0-9+/_\-.=]{16,}"
        ),
        "inline credential",
    ),
    (
        re.compile(
            r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^@\s]+@"
        ),
        "credential-bearing URL",
    ),
    # Any other scheme carrying `user:password@` — https, amqp, ftp, smtp. Only the form
    # with a password: a bare `user@host` is an address, not a credential.
    (
        re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^/\s:@\[\]]+:[^/\s@]+@"),
        "credential-bearing URL",
    ),
]


# Values known to be secret in this process: what the project's `.env` files and the withheld
# environment variables hold (adapters/shared/child_env.py registers them per call). A shape
# rule cannot know that `correct-horse-7` is a password; the file that names it does. Kept in
# memory only, never written or reported.
_KNOWN_VALUES: set[str] = set()
KNOWN_VALUE_KIND = "known secret value"


def register_secret_values(values) -> int:
    """Remember literal values `redact` must remove. Returns how many were accepted.

    A short or plain-word value is refused: `DB_PASSWORD=password` would otherwise scrub the
    word out of every answer.
    """
    accepted = 0
    for value in values:
        text = str(value or "").strip()
        mixed = any(ch.isdigit() for ch in text) and any(ch.isalpha() for ch in text)
        if len(text) >= 8 and (mixed or len(text) >= 20):
            _KNOWN_VALUES.add(text)
            accepted += 1
    return accepted


def forget_secret_values() -> None:
    _KNOWN_VALUES.clear()


def scan(text: str, label: str = "") -> list[str]:
    """Names of the credential shapes present. Empty when the text is clean."""
    prefix = f"{label}: " if label else ""
    return [f"{prefix}{why}" for pattern, why in SECRET_PATTERNS if pattern.search(text or "")]


def redact(text: str) -> tuple[str, list[dict]]:
    """Replace credential-shaped runs with a labelled marker.

    Returns (clean_text, hits) where each hit is {'kind', 'count'} — the KIND of thing
    found and how often, never the value. The whole point is that the value stops here;
    recording it in the audit trail would move the leak rather than close it.

    The marker keeps the surrounding evidence readable: a claim about where a token is
    configured is still useful once the token itself is gone.
    """
    if not text:
        return text or "", []
    hits: list[dict] = []
    out = text
    known = 0
    # Longest first: a value that contains another must go as a whole.
    for value in sorted(_KNOWN_VALUES, key=len, reverse=True):
        found = out.count(value)
        if found:
            out = out.replace(value, f"[REDACTED:{KNOWN_VALUE_KIND}]")
            known += found
    if known:
        hits.append({"kind": KNOWN_VALUE_KIND, "count": known})
    for pattern, why in SECRET_PATTERNS:
        out, count = pattern.subn(f"[REDACTED:{why}]", out)
        if count:
            hits.append({"kind": why, "count": count})
    return out, hits


def redact_value(value):
    """Recursively redact JSON-like data without retaining matched values."""
    counts: dict[str, int] = {}

    def visit(item):
        if isinstance(item, str):
            clean, hits = redact(item)
            for hit in hits:
                kind = str(hit["kind"])
                counts[kind] = counts.get(kind, 0) + int(hit["count"])
            return clean
        if isinstance(item, dict):
            return {
                visit(key) if isinstance(key, str) else key: visit(child)
                for key, child in item.items()
            }
        if isinstance(item, list):
            return [visit(child) for child in item]
        if isinstance(item, tuple):
            return tuple(visit(child) for child in item)
        return item

    clean = visit(value)
    hits = [{"kind": kind, "count": count} for kind, count in counts.items()]
    return clean, hits
