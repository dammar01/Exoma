"""Shaping a delegated result for its consumer: slimming, previewing, exit codes.

Pure transforms over the result dict — no process state and no singletons, with one
exception: the two slimming thresholds are read from the entry point when one is bound
(`bind_entry_point`), because the harness lowers them there at runtime to exercise the
ref_only path against a short fixture.
"""

from pathlib import Path
import secrets

from exoma.config import settings
from exoma.config.settings import SLIM_CONTENT_ENV, getenv
from exoma.core.evidence.contract import validate_verification_contract, verify_exit_status
from exoma.core.workspace.workspace_paths import WORKFLOW_DIRNAME, atomic_write_json, workflow_paths
from exoma.utils.redact import redact_value


_entry_point = None


def bind_entry_point(module) -> None:
    """Named by the CLI module on import, so core never imports it back."""
    global _entry_point
    _entry_point = module


def _threshold(name: str) -> int:
    """A slimming threshold: the entry point's current value, else the configured default."""
    return getattr(_entry_point, name, getattr(settings, name))


def _finalize_verify_result(command: str, result: dict) -> dict:
    if command.strip().lower() != "verify" or not isinstance(result, dict):
        return result
    if not result.get("ok"):
        return result

    meta = result.setdefault("meta", {})
    if meta.get("mode") == "quick" or "quick_verify" in meta:
        return result

    assessment = validate_verification_contract(result.get("content") or "")
    meta["verdict"] = assessment["verdict"]
    # Rewritten on every pass: a gap merged in between two passes changes the reasons.
    meta.pop("incomplete_reasons", None)
    if assessment["incomplete_reasons"]:
        meta["incomplete_reasons"] = assessment["incomplete_reasons"]
    meta["verify_contract"] = assessment
    _merge_contract_warnings(meta, assessment.get("warnings") or [])
    return result


def _warning_key(warning: dict) -> tuple:
    return (
        str(warning.get("kind") or ""),
        str(warning.get("detail") or ""),
        str(warning.get("sample") or ""),
    )


def _merge_contract_warnings(meta: dict, warnings: list) -> None:
    """Add warnings this assessment found, without re-adding ones already there.

    This function runs TWICE on the same payload by design: the worker finalises the
    result it produces (main.py), and `await` finalises the stored output again when it
    hands it back (job_lifecycle). Both are legitimate — `await` cannot assume the record
    it read was ever finalised — but the old `extend` meant every warning appeared once
    per pass. A verify with one real gap reported it twice, which reads as two problems.

    Merging on identity rather than replacing wholesale keeps warnings this function did
    not produce. `contract_warnings` also carries entries from the executor (evidence
    contract misses, task truncation), and a replace would silently drop them.

    Two genuinely distinct warnings never collide here: kind alone repeats, but the
    detail names the section and `sample` quotes the finding, so `empty_section` for two
    different sections and `finding_misrouted` for two different findings each keep their
    own row.
    """
    if not warnings:
        return
    existing = meta.setdefault("contract_warnings", [])
    seen = {_warning_key(item) for item in existing if isinstance(item, dict)}
    for warning in warnings:
        if not isinstance(warning, dict):
            continue
        key = _warning_key(warning)
        if key in seen:
            continue
        seen.add(key)
        existing.append(warning)



_HEAVY_META_KEYS = frozenset(
    {"args", "stderr", "stderr_tail", "stdout", "cwd", "raw", "bootstrap"}
)


def _without_raw_args(value):
    if isinstance(value, dict):
        raw_args = value.get("args")
        clean = {
            key: _without_raw_args(child)
            for key, child in value.items()
            if key != "args"
        }
        if isinstance(raw_args, (list, tuple)):
            clean.setdefault("argv_count", len(raw_args))
            clean.setdefault("argv_chars", sum(len(str(arg)) for arg in raw_args))
        return clean
    if isinstance(value, list):
        return [_without_raw_args(child) for child in value]
    if isinstance(value, tuple):
        return tuple(_without_raw_args(child) for child in value)
    return value


def _as_ref_only(result: dict) -> dict:
    """Swap the evidence text for a preview plus the path it is already archived at.

    Refuses in the two cases where the trade stops paying:
      - no artifact on disk — the payload is then the ONLY copy, and trimming it destroys
        the evidence instead of relocating it;
      - content short enough that the preview reclaims nothing worth the loss.
    """
    content = result.get("content")
    if not isinstance(content, str) or len(content) <= _threshold("DEFAULT_SLIM_CONTENT_MIN_CHARS"):
        return result
    ref = result.get("evidence_ref")
    artifact = str((ref or {}).get("artifact_path") or "") if isinstance(ref, dict) else ""
    if not artifact:
        return result
    meta = result.get("meta")
    return {
        **result,
        "content": (
            f"{content[:_threshold('DEFAULT_CONTENT_PREVIEW_CHARS')].rstrip()}\n\n"
            f"[content truncated — full evidence at {artifact}]"
        ),
        "meta": {
            **(meta if isinstance(meta, dict) else {}),
            "content_mode": "ref_only",
            "content_full_chars": len(content),
        },
    }


def _slim_result(result: dict, slim_content: bool | None = None) -> dict:
    """Redact every payload and trim bulky success-only diagnostics.

    `slim_content` additionally drops the evidence text in favour of the artifact pointer
    (see _as_ref_only). Left to the EXOMA_SLIM_CONTENT environment variable when not
    passed; tests pass it directly so they need no environment of their own.
    """
    if slim_content is None:
        slim_content = getenv(SLIM_CONTENT_ENV, "") not in ("", "0", "false", "False")
    clean, redactions = redact_value(_without_raw_args(result))
    if not isinstance(clean, dict):
        return clean
    meta = clean.get("meta")
    if not isinstance(meta, dict):
        return clean
    if redactions:
        meta["boundary_redactions"] = redactions
        meta["boundary_redaction_count"] = sum(
            int(hit.get("count") or 0) for hit in redactions
        )
    if not clean.get("ok"):
        # An error message is never archived to an artifact, so there is no pointer that
        # could stand in for it. Failures keep their text whatever the flag says.
        return clean
    slim_meta = {k: v for k, v in meta.items() if k not in _HEAVY_META_KEYS}
    clean = {**clean, "meta": slim_meta}
    return _as_ref_only(clean) if slim_content else clean


def archive_and_pointer_result(
    result: dict,
    *,
    project_root: Path,
    session_id: str,
    command: str,
    slim_content: bool | None = None,
) -> tuple[dict, dict]:
    """Write full redacted `result.json` into session logs and return (full_result, pointer).

    The CLI prints `pointer` (<500B) for delegated commands so stdout never exceeds host
    bash output limits while preserving `ok`, `output_path`, `artifact_path`, `receipt`,
    and `meta.delegation`. Falls back to `_slim_result` if the workspace has no `.workflow`
    dir or the file write fails.
    """
    full = _slim_result(result, slim_content=False)
    if getenv("EXOMA_FULL_STDOUT", "") not in ("", "0", "false", "False"):
        return full, _slim_result(result, slim_content=slim_content)
    if not isinstance(full, dict):
        return full, full
    root = Path(project_root).resolve()
    if not (root / WORKFLOW_DIRNAME).is_dir():
        return full, _slim_result(result, slim_content=slim_content)

    meta = full.get("meta") if isinstance(full.get("meta"), dict) else {}
    ref = full.get("evidence_ref") if isinstance(full.get("evidence_ref"), dict) else {}
    artifact = str(ref.get("artifact_path") or "") if ref else ""
    logs_dir = workflow_paths(root, session_id)["logs_dir"]

    output_path: Path | None = None
    if artifact:
        try:
            art_path = Path(artifact).resolve()
            logs_resolved = logs_dir.resolve()
            if logs_resolved in art_path.parents:
                output_path = art_path.parent / "result.json"
        except (OSError, ValueError):
            output_path = None
    if output_path is None:
        run_key = str(
            meta.get("prompt_id")
            or meta.get("job_id")
            or f"{command}_{secrets.token_hex(4)}"
        )
        safe_key = "".join(c if c.isalnum() or c in "._-" else "_" for c in run_key)
        output_path = logs_dir / safe_key / "result.json"

    try:
        atomic_write_json(output_path, full)
    except OSError:
        return full, _slim_result(result, slim_content=slim_content)

    delegation = meta.get("delegation") if isinstance(meta.get("delegation"), dict) else None
    pointer_meta: dict = {
        "content_mode": "path_only",
        "output_path": str(output_path),
    }
    pointer: dict = {
        "ok": bool(full.get("ok")),
        "output_path": str(output_path),
    }
    if artifact:
        pointer["artifact_path"] = artifact
        pointer_meta["artifact_path"] = artifact
    if meta.get("job_id"):
        pointer_meta["job_id"] = meta["job_id"]
    if delegation:
        pointer_meta["delegation"] = delegation
        if delegation.get("receipt"):
            pointer["receipt"] = delegation["receipt"]
        if delegation.get("generation"):
            pointer["generation"] = delegation["generation"]
    # A verify pointer says `ok: true` for a run that completed, whatever it found; its exit
    # status is 2 when the verdict is not a pass. The verdict rides on the pointer so a
    # caller reading only the pointer sees why, instead of taking `ok` for a pass.
    if isinstance(meta.get("verdict"), str):
        pointer_meta["verdict"] = meta["verdict"]
        if meta["verdict"] == "incomplete" and meta.get("incomplete_reasons"):
            pointer_meta["incomplete_reasons"] = meta["incomplete_reasons"]
    if not pointer["ok"]:
        err_type = meta.get("error_type")
        next_action = meta.get("next_action")
        if err_type:
            pointer["error_type"] = err_type
            pointer_meta["error_type"] = err_type
        if next_action:
            pointer["next_action"] = next_action
            pointer_meta["next_action"] = next_action
    pointer["meta"] = pointer_meta
    return full, pointer


def _browser_exit_commands(command: str, result: dict, job_command: str | None) -> tuple[str, str | None]:
    """Executed browser scenarios exit like verify; drafts keep ordinary completion semantics."""
    via_job = command in {"await", "result"}
    if (job_command if via_job else command) != "verify-browser":
        return command, job_command
    payload = result
    if command == "result" and isinstance(result, dict) and isinstance(result.get("output"), dict):
        payload = result["output"]
    meta = (payload.get("meta") or {}) if isinstance(payload, dict) else {}
    mapped = "verify" if meta.get("command") == "verify" else "verify-browser"
    return (command, mapped) if via_job else (mapped, job_command)


def _verify_exit_code(
    command: str, result: dict, job_command: str | None = None
) -> int:
    """Return nonzero when a completed verification is not a clean pass."""
    effective_command = job_command if command in {"await", "result"} else command
    if isinstance(result, dict) and (result.get("meta") or {}).get("error_type") == "cancelled":
        return 130
    # `provider` refuses by writing nothing, and a caller that only checks the exit
    # status would read that refusal as a successful apply. Its own branch rather than a
    # general "ok:false -> 2" rule: every other command here has a settled exit contract
    # that a blanket change would rewrite.
    if effective_command == "provider":
        return 0 if isinstance(result, dict) and result.get("ok") else 2
    if effective_command != "verify":
        # A failed run must not exit 0. Everything scripting this runtime — the runner,
        # hooks, CI, a benchmark harness — reads the exit status first, and a clean status
        # on a failed explore reads as "ran, found nothing" rather than "never ran". 1
        # rather than 2: it matches check.py's failed=1, and keeps 2 meaning what it
        # already meant for verify, a completed run whose verdict was not a pass.
        if isinstance(result, dict) and result.get("ok") is False:
            return 1
        return 0
    verification = result
    if command == "result" and isinstance(result, dict):
        stored_output = result.get("output")
        if isinstance(stored_output, dict):
            verification = stored_output
    if not isinstance(verification, dict) or not verification.get("ok"):
        return 2
    if command == "verify" and verification.get("status") in {"pending", "running"}:
        return 0
    meta = verification.get("meta") or {}
    verdict = meta.get("verdict")
    assessment = meta.get("verify_contract")
    if verdict is None:
        assessment = validate_verification_contract(verification.get("content") or "")
        verdict = assessment["verdict"]
    return verify_exit_status(verdict, assessment)
