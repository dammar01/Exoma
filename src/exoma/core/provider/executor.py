import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from exoma.adapters.contract.base import SecondAgentAdapter
from exoma.adapters.contract.registry import hint_conflict, resolve_adapter, selected_provider
from exoma.config.providers import provider_boundary, transport_budget
from exoma.config.settings import DEFAULT_TASK_TRUNCATION_HARD_RATIO
from exoma.core.evidence.contract import (
    ERROR_TYPES,
    FANOUT_DECLINED,
    anchor_cap,
    FANOUT_DENIED,
    FANOUT_INCAPABLE,
    FANOUT_MISMATCH,
    FANOUT_UNREPORTED,
    STRUCTURAL_KINDS,
    cap_confidence,
    contract_warnings,
    detect_subagent_usage,
    extract_digest,
    make_error,
    readable_claims,
    validate_verification_contract,
)
from exoma.core.evidence.contracts import (
    KnowledgeAttributionEvent,
    KnowledgeAttributionItem,
    TaskSpec,
    correlation_id_for,
    usage_from_result,
)
from exoma.adapters.shared.usage import token_source_for
from exoma.core.policy.governance import budget_limit, budget_state, tools_for
from exoma.core.audit import task_telemetry, telemetry
from exoma.core.evidence import fact_store, verify_followup, verify_tests
from exoma.core.runtime import execution
from exoma.core.evidence import evidence_pool, evidence_store, file_snapshot
from exoma.core.graph import graph_index, graph_refresh
from exoma.core.prompt.prompt_builder import build_prompt
from exoma.core.prompt.router import Router
from exoma.utils import git
from exoma.utils.redact import redact_value
from exoma.core.evidence import quick_verify
from exoma.core.audit.diagnostics import run_sweep
from exoma.core.evidence.runtime_io import (
    write_attribution_error,
    write_audit_record,
    write_call_meta,
    write_evidence_sidecars,
    write_knowledge_attribution,
    write_prompt_handoff,
    write_redaction_audit,
    write_first_reply,
    write_response_snapshot,
    write_usage_record,
)
from exoma.core.workspace.session_manager import (
    bind_provider,
    hold_usage_total,
    provider_thread_meta,
    record_provider_session,
    record_provider_thread_state,
    record_thread_failure,
    reset_provider_session,
    restore_usage_total,
    take_run_usage,
)
from exoma.core.workspace.runtime_lock import (
    acquire_runtime_lock,
    release_runtime_lock,
    runtime_lock_owned,
)
from exoma.core.runtime.agent_output import parse_questions
from exoma.core.knowledge import retrieve as knowledge_retrieve
from exoma.core.runtime.config_defaults import auto_verify_after_execute, graph_leads_enabled, knowledge_max_chars, knowledge_relevant_limit, production_branch, subagent_fanout_enabled, verify_mode
from exoma.core.runtime.state import (
    active_chain_correlation,
    active_chain_links,
    bind_session,
    clear_task_chain,
    consume_investigation_correlations,
    fanout_capability,
    peek_investigation_correlations,
    record_investigation_correlation,
    set_fanout_capability,
    stamp_task_chain,
    update_command_cache,
    update_plan_scope,
    update_state_from_agent_output,
)
from exoma.core.provider.continuation import (
    _EVIDENCE_MARKERS,
    _contract_gap,
    _continuation_prompt,
    _merge_continuation,
)
from exoma.core.provider.result_prep import (
    _attach_redactions,
    _evidence_context,
    _sanitize_result,
    _scope_incomplete,
    _without_raw_args,
    find_unreadable_attachments,
    scope_warnings,
    unreachable_readable_paths,
)
from exoma.core.workspace.workspace_paths import (
    CONFIG_VERSION,
    detect_project_root,
    now_iso,
    workflow_paths,
)


# Failures the resumed thread itself may have caused. A provider names none of them as such:
# a thread it cannot reopen ends as an unexplained exit or an answer with nothing in it.
_THREAD_FAULTS = frozenset({"unknown", "empty_output", "invalid_evidence"})

# An `unknown` failure the provider explained (`meta.provider_error`): the request was refused
# for its model or its account, which a fresh thread would not change. A message about the
# thread or its context still counts, and so does one that matches neither.
_THREAD_CAUSE_RE = re.compile(r"\b(?:thread|session|conversation|rollout|context|tokens?)\b", re.IGNORECASE)
_REQUEST_CAUSE_RE = re.compile(
    r"\b(?:model|account|api[ _-]?key|log ?in|unauthori[sz]ed|authentication|billing|subscription)\b",
    re.IGNORECASE,
)


def _refused_for_the_request(meta: dict) -> bool:
    message = str(meta.get("provider_error") or "")
    return bool(_REQUEST_CAUSE_RE.search(message)) and not _THREAD_CAUSE_RE.search(message)

# One line per way fan-out can fail to happen. Each says what to DO about it, because
# "no fan-out" alone left the reader unable to tell a repairable config wall from a
# permanent limitation.
_FANOUT_WARNINGS = {
    FANOUT_MISMATCH: (
        "second_agent declared sub-agents but tagged no claims with [cN], so the "
        "dispatch cannot be corroborated — see meta.declared_clusters for what it "
        "claimed. The sub-agents may well have run; the missing tags are what make it "
        "unprovable. Treat the fan-out as unconfirmed, and read the merged claims as "
        "the primary agent's own work"
    ),
    FANOUT_DENIED: (
        "sub-agent spawn was refused by a permission rule, not missing. Check the "
        "opencode agent's `permission.task` — the runtime calls `--agent plan`, which "
        "may not spawn write-capable subagents like `general`; `explore` is allowed"
    ),
    FANOUT_INCAPABLE: (
        "second_agent reports no spawn tool; fan-out is off for this project and will be "
        "retried automatically after EXOMA_FANOUT_RECHECK_HOURS (default 24h). To "
        "retry now, delete .workflow/capabilities.json"
    ),
    FANOUT_DECLINED: (
        "second_agent chose not to fan out; the answer is a sequential read"
    ),
    FANOUT_UNREPORTED: (
        "second_agent omitted the required `subagents:` line, so whether it fanned out "
        "is unknown; treat the result as a sequential read"
    ),
}


def _anchor_counts(entry: dict) -> tuple[int, int, bool]:
    """(certified, cited, scanned_all) for one evidence row.

    Rows indexed before `anchor_scan` existed only know their stored prefix; for them the
    prefix is the whole answer unless it is exactly as long as the old cap, which is the one
    length that cannot tell "every citation" from "stopped here".
    """
    scan = entry.get("anchor_scan")
    if isinstance(scan, dict) and isinstance(scan.get("cited"), int):
        return int(scan.get("certified") or 0), scan["cited"], bool(scan.get("scanned_all"))
    stored = entry.get("anchors") or []
    certified = sum(1 for a in stored if a.get("certified") is not False)
    complete = entry.get("anchors_complete") is True
    return (
        certified,
        len(stored),
        complete or len(stored) < evidence_store.MAX_ANCHORS_PER_ARTIFACT,
    )


def _reuse_quality_miss(command: str, content: str, digest) -> bool:
    """True when a stored artifact is too weak to serve in place of a fresh delegation.

    Anchor freshness proves the cited lines are unchanged; it says nothing about whether
    the answer was ever whole. Judged from the artifact itself rather than the stored
    digest: a row's digest is written once at record time and does not follow the file
    it describes. Each test is one the fresh path already applies to the same output.
    """
    issues = contract_warnings(command, content)
    if any(issue["kind"] in STRUCTURAL_KINDS for issue in issues):
        return True
    if extract_digest(content) is None:
        return True
    if _scope_incomplete(content):
        return True
    # The stored digest carries the caps applied before recording (structural damage,
    # unbacked grounded claims, false unreachable scope); `low` is the level they set
    # when the answer cannot be trusted as given. `medium` stays reusable: a stale graph
    # alone caps there, and refusing it would end reuse on most workspaces.
    confidence = digest.get("confidence") if isinstance(digest, dict) else None
    return str(confidence or "").strip().lower() == "low"



def _build_lead_trace(graph_leads: dict | None, graph_status: str | None) -> list[dict]:
    """Build attribution trace items for graph leads considered before a delegated call."""
    if graph_leads and isinstance(graph_leads.get("files"), list) and graph_leads["files"]:
        freshness = "stale" if graph_leads.get("stale") else "fresh"
        graph_ver = graph_leads.get("graph_version")
        items: list[dict] = []
        for entry in graph_leads["files"]:
            path = entry.get("file") or entry.get("path") if isinstance(entry, dict) else str(entry)
            if not path:
                continue
            items.append(
                {
                    "knowledge_id": f"graph_lead:{path}",
                    "source_origin": "graph_lead",
                    "decision": "injected",
                    "retrieval_reason": "graph_lead_matched",
                    "freshness": freshness,
                    "source_version": graph_ver,
                    "injected": True,
                    "token_cost": len(json.dumps(entry, ensure_ascii=False)) // 4,
                    "file": path,
                }
            )
        if items:
            return items
    status = graph_status or "absent"
    return [
        {
            "knowledge_id": "graph_lead:none",
            "source_origin": "graph_lead",
            "decision": status,
            "retrieval_reason": f"graph_status:{status}",
            "injected": False,
        }
    ]


def _grounded_block_text(content: str) -> str:
    """Return text inside `[EVIDENCE]`'s `grounded:` section if present, else full content."""
    lines = (content or "").splitlines()
    captured: list[str] = []
    in_grounded = False
    for line in lines:
        stripped = line.strip().lower()
        if stripped == "grounded:":
            in_grounded = True
            continue
        if in_grounded:
            if stripped.endswith(":") and not line.startswith((" ", "\t", "-")):
                break
            captured.append(line)
    return "\n".join(captured) if captured else (content or "")


# Words too common to show that an answer drew on a knowledge claim. Without them two
# filler words ("that", "with") were enough to mark a claim referenced.
_ECHO_STOPWORDS = frozenset(
    {
        "about", "after", "also", "been", "before", "being", "both", "does", "each",
        "every", "from", "have", "here", "into", "just", "more", "most", "must", "only",
        "other", "same", "should", "some", "such", "than", "that", "their", "them",
        "then", "there", "these", "they", "this", "those", "through", "used", "uses",
        "using", "very", "were", "what", "when", "where", "which", "while", "will",
        "with", "within", "without", "would", "your",
        "agar", "akan", "atau", "bisa", "dalam", "dari", "dengan", "harus", "jika",
        "juga", "karena", "oleh", "pada", "saat", "sudah", "tidak", "untuk", "yang",
    }
)


def _statement_terms(statement: str) -> list[str]:
    """Distinct content words (length >= 4 after punctuation trim) of a knowledge claim."""
    terms: list[str] = []
    for tok in (statement or "").split():
        term = tok.strip(".,:;()[]{}`'\"").lower()
        if len(term) >= 4 and term not in _ECHO_STOPWORDS and term not in terms:
            terms.append(term)
    return terms


def _statement_echo(statement: str, content_lower: str, grounded_lower: str) -> tuple[bool, bool]:
    """(referenced, used) by whole-word overlap between a claim and the answer.

    A substring test let "test" match "latest"; whole words only. Two distinct terms
    are needed, or the single one a one-word claim has.
    """
    terms = _statement_terms(statement)
    if not terms:
        return False, False
    needed = min(2, len(terms))
    patterns = [re.compile(r"(?<![\w])" + re.escape(term) + r"(?![\w])") for term in terms]
    referenced = sum(1 for pat in patterns if pat.search(content_lower)) >= needed
    used = sum(1 for pat in patterns if pat.search(grounded_lower)) >= needed
    return referenced, used


def _path_cited(path: str, cited_paths: set[str]) -> bool:
    norm = fact_store._norm_citation_path(path)
    if not norm:
        return False
    return any(p == norm or p.endswith("/" + norm) or norm.endswith("/" + p) for p in cited_paths)


def _finalize_attribution(
    items: list[dict],
    content: str,
    *,
    ok: bool,
    reused: bool,
    branch: str | None,
    head: str | None,
) -> tuple[list[dict], dict]:
    """Resolve `referenced`, `used`, `outcome`, and aggregate counts for one call."""
    cited = fact_store.extract_citations(content)
    grounded_cited = fact_store.extract_citations(_grounded_block_text(content))
    cited_paths = {path for path, _, _ in cited}
    grounded_paths = {path for path, _, _ in grounded_cited}
    content_lower = (content or "").lower()
    grounded_lower = _grounded_block_text(content).lower()
    default_outcome = "unattributable" if ok else "call_failed"

    finalized: list[dict] = []
    considered = injected = rejected = referenced = used = tokens = 0
    for raw in items:
        item = dict(raw)
        sources = item.pop("sources", None) or []
        statement = item.pop("statement", None) or ""
        if reused and item.get("source_origin") != "evidence_artifact":
            if item.get("injected"):
                item["decision"] = "skipped_on_reuse"
                item["retrieval_reason"] = "evidence_reused"
                item["injected"] = False
                item["token_cost"] = 0
        if not item.get("branch") and branch:
            item["branch"] = branch
        if not item.get("commit") and head:
            item["commit"] = head

        origin = item.get("source_origin") or ""
        is_injected = bool(item.get("injected"))
        is_ref = False
        is_used = False
        if origin == "evidence_artifact" and item.get("decision") == "reused":
            is_ref = True
            is_used = True
        elif is_injected:
            if origin == "fact":
                is_ref = fact_store.is_anchor_cited(item.get("file"), item.get("line"), cited)
                is_used = fact_store.is_anchor_cited(item.get("file"), item.get("line"), grounded_cited)
            elif origin == "promoted_knowledge":
                source_path_cited = False
                for src in sources:
                    spath, _, sline = str(src).rpartition(":")
                    if not (spath and sline.isdigit()):
                        # `path:None` is how retrieval writes a code source with no line;
                        # the part before the colon is still the path to match.
                        spath = spath if spath and sline in ("None", "") else str(src)
                    if _path_cited(spath, cited_paths):
                        source_path_cited = True
                    if sline.isdigit() and spath != str(src):
                        if fact_store.is_anchor_cited(spath, int(sline), cited):
                            is_ref = True
                        if fact_store.is_anchor_cited(spath, int(sline), grounded_cited):
                            is_used = True
                echo_ref, echo_used = _statement_echo(statement, content_lower, grounded_lower)
                if sources:
                    # Knowledge points at its sources; the evidence must come from them.
                    # A claim echoed in the grounded block while none of its sources is
                    # cited anywhere was relied on without being checked: used, and a
                    # shortcut. Items without sources carry no flag (nothing to check).
                    item["source_cited"] = bool(is_ref or source_path_cited)
                    if not item["source_cited"]:
                        is_ref = is_ref or echo_ref
                        is_used = is_used or echo_used
                else:
                    is_ref = echo_ref
                    is_used = echo_used
            elif origin == evidence_pool.SOURCE_ORIGIN:
                anchors = [str(src).rpartition(":") for src in sources]
                is_ref = any(fact_store.is_anchor_cited(p, int(n), cited) for p, _, n in anchors)
                is_used = any(fact_store.is_anchor_cited(p, int(n), grounded_cited) for p, _, n in anchors)
            elif origin == "graph_lead":
                norm = fact_store._norm_citation_path(item.get("file"))
                if norm:
                    is_ref = any(
                        p == norm or p.endswith("/" + norm) or norm.endswith("/" + p)
                        for p in cited_paths
                    )
                    is_used = any(
                        p == norm or p.endswith("/" + norm) or norm.endswith("/" + p)
                        for p in grounded_paths
                    )
        item["referenced"] = is_ref
        item["used"] = is_used
        item["outcome"] = default_outcome
        normalized = KnowledgeAttributionItem.from_dict(item).to_dict()
        finalized.append(normalized)

        is_placeholder = normalized["knowledge_id"] == "graph_lead:none" or (
            origin == "evidence_artifact" and normalized["decision"] == "no_prior"
        )
        if not is_placeholder:
            considered += 1
            if normalized["injected"]:
                injected += 1
                tokens += int(normalized.get("token_cost") or 0)
            else:
                rejected += 1
            if normalized["referenced"]:
                referenced += 1
            if normalized["used"]:
                used += 1

    summary = {
        "considered": considered,
        "injected": injected,
        "rejected": rejected,
        "referenced": referenced,
        "used": used,
        "tokens": tokens,
    }
    return finalized, summary


def graph_leads_for_call(project_root, task: str) -> tuple[dict | None, str, int]:
    """Graph leads for one delegated call, with what happened and what it cost.

    Returns (leads, status, ms). Status is `used`, `empty` (a graph, nothing matched),
    `absent`, or `refreshing`. Recorded for RQ-13: DEC-012 makes a call during a refresh
    go without leads, and without this it is indistinguishable from having no graph. A
    lock taken between the check and the read lands as `empty`; rare, and still a call
    without leads.
    """
    started = time.monotonic()
    leads = None
    if graph_index.refresh_in_progress(project_root):
        status = "refreshing"
    else:
        leads = graph_index.leads(project_root, task)
        if leads:
            status = "used"
        elif graph_index.graph_path(project_root).is_file():
            status = "empty"
        else:
            status = "absent"
    return leads, status, round((time.monotonic() - started) * 1000)


def graph_state_for_call(project_root) -> tuple[str, int]:
    """Whether a graph refresh was running when a call that takes no leads started.

    For `verify-browser`, whose prompts carry no graph leads: the latency question (RQ-13,
    EXP-004) is about a refresh competing with the call, not about leads, so the lookup is
    not run. Status is `refreshing`, `available` (a graph, not consulted) or `absent`.
    """
    started = time.monotonic()
    if graph_index.refresh_in_progress(project_root):
        status = "refreshing"
    elif graph_index.graph_path(project_root).is_file():
        status = "available"
    else:
        status = "absent"
    return status, round((time.monotonic() - started) * 1000)


def _scope_width(project_root, session_id: str | None) -> dict | None:
    """How far the working tree has spread against the scope the plan declared.

    Fail-open and silent, like every other read of the tree in this pipeline: no git, no
    repo, or an unreadable scope file means the signal is absent, never wrong. A clean
    tree returns zeros rather than None, because "nothing has changed yet" is itself an
    answer main_agent can use.
    """
    try:
        from exoma.core.evidence.quick_verify import scope_width
        from exoma.core.runtime.state import load_workspace_state

        scope = load_workspace_state(Path(project_root), session_id)["scope"]
        return scope_width(Path(project_root), scope.get("editable_scope"))
    except Exception:
        return None


def _apply_runtime_tests(project_root, session_id: str, result: dict, on_progress=None) -> dict:
    """`verify_tests.apply`, which must not throw away the review it runs after.

    It runs once the paid provider call has returned. An exception escaping it lost that
    review, and since the request is consumed only on success, every retry crashed the same
    way. Anything unexpected now returns the review with a runtime gap instead — never a
    pass: the `tests:` prefix makes it a `runtime_gap`, which exits nonzero.
    """
    from exoma.core.evidence import verify_tests
    from exoma.core.evidence.contract import RUNTIME_GAP_PREFIX

    original = dict(result)
    original_meta = dict(result.get("meta") or {})
    try:
        return verify_tests.apply(project_root, session_id, result, on_progress=on_progress)
    except Exception as exc:  # noqa: BLE001 — reported in the result, fail-closed
        kind = type(exc).__name__
        gap = f"{RUNTIME_GAP_PREFIX} runtime tests crashed: {kind}; no test result was recorded"
        try:
            content = verify_tests.merge_gap(original.get("content") or "", gap)
        except Exception:
            content = (original.get("content") or "") + f"\n\nnot_verified:\n- {gap}\n"
        # Consumed like a request that ran: a later verify must not rerun it silently.
        try:
            verify_tests._consume(project_root, session_id)
        except Exception:
            pass
        original["content"] = content
        original["meta"] = {
            **original_meta,
            "runtime_tests": {"requested": None, "error": kind, "outcomes": [], "seconds": 0},
        }
        return original


def _redacted_text(value) -> str | None:
    """`value` through redaction when it is a string, else None. Never raises."""
    if not isinstance(value, str):
        return None
    try:
        cleaned = redact_value(value)[0]
    except Exception:
        return None
    return cleaned if isinstance(cleaned, str) else None


def _apply_provider_usage(meta: dict, usage) -> None:
    """Stamp provider-reported counts onto a call meta, or leave it estimated.

    Copies four numbers and computes nothing from them. Reasoning already sits inside the
    output count and cached input inside the input count, so the only arithmetic that
    could happen here is the arithmetic that would be wrong.

    A provider that reported nothing leaves every field untouched, which keeps the row's
    chars//4 estimate and its `token_source: estimated`. That is a measurement this
    runtime does not have, and saying so is more useful than a zero that reads as one.
    """
    if not isinstance(usage, dict):
        return
    meta["actual_input_tokens"] = usage.get("input_tokens")
    meta["actual_output_tokens"] = usage.get("output_tokens")
    meta["actual_reasoning_tokens"] = usage.get("reasoning_tokens")
    meta["actual_cached_input_tokens"] = usage.get("cached_input_tokens")
    meta["token_source"] = token_source_for(usage)


@dataclass
class _ProviderCall:
    """One provider call in flight, readable even when it raised half way."""

    result: dict | None = None
    # The reply that failed the contract, kept so it can be archived after a merge.
    first_reply: str = ""
    # `continuation_*` meta; empty when no continuation was needed.
    continuation: dict = field(default_factory=dict)


@dataclass
class _CallContext:
    """What a public command hands its delegated call, gathered before the prompt is built."""

    task: str
    fanout: bool
    graph_leads: dict | None
    known_facts: list[str] | None
    known_knowledge: list[dict] | None
    # Fact lifecycle counts, read and ingest side: the usage row says how many facts were
    # offered, served, refused and learned.
    fact_stats: dict
    evidence_context: dict
    state_before: dict | None
    prior_evidence: list[dict]
    # Filled in by `_execute` once no earlier answer could be reused.
    files_before: dict | None = None


class Executor:
    def __init__(
        self,
        router: Router | None = None,
        adapter: SecondAgentAdapter | None = None,
        session_manager=None,
        provider: str | None = None,
    ) -> None:
        self.router = router or Router()
        self._router_override = router is not None
        # An injected adapter wins outright (tests, callers that already built one), and so
        # does an explicitly named provider.
        self._adapter_override = adapter is not None or provider is not None
        # Built here so `self.adapter` exists before any call, but NOT final: this happens
        # at import time with no project in hand, so it can only ever see the built-in
        # default. `_adapter_for()` re-resolves once execute() knows the project root —
        # without it, `.workflow/config.json` and second_agent.json selected a provider
        # that the thing actually running the call never read.
        self.adapter = adapter or resolve_adapter(provider)
        self.session_manager = session_manager
        # The call meta of the run in flight, so the usage record can be assembled on the
        # return path without threading it back through every early return. Reset at the
        # top of execute(): a reuse hit builds no call meta, and inheriting the previous
        # call's numbers would attribute a real provider spend to a free answer.
        self._last_call_meta: dict | None = None
        # One entry per provider invocation of the run in flight, in order. A continuation
        # runs the adapter twice, and a single call meta cannot describe two calls: the
        # attribute the adapter writes is rebound wholesale on the second run, so whatever
        # the first one measured is gone unless it was copied out before then.
        self._call_metas: list[dict] = []

    # Per-call usage instrumentation, reset in `_execute`. Class-level defaults, not
    # `__init__` assignments: `_record_usage` swallows every error, so an executor built
    # without `__init__` would otherwise lose its usage row to an AttributeError silently.
    _reuse_outcome: str | None = None
    _graph_status: str | None = None
    # Facts served to the call in flight, as `fact_store.served_fact_refs`; None for roles
    # that get no facts. Archived in call.meta.json so EXP-013 knows exactly what was served.
    _served_facts: list[dict] | None = None
    _graph_ms: int | None = None
    _attribution_items: list[dict] | None = None
    _attribution_summary: dict | None = None
    _current_branch: str | None = None
    _current_head: str | None = None
    _watched_seed_paths: list[str] | None = None

    def _adapter_for(self, project_root):
        """The adapter THIS project selects, resolved late enough to know the project.

        Selection order matches `adapters/contract/registry.py`: an injected adapter or a pinned
        provider, then second_agent.json's `provider`, then the built-in default. A
        `provider` that was merely defaulted into the config does not count as a choice —
        `provider_explicit` is what separates "the file said codex" from "the file said
        nothing".

        `.workflow/config.json`'s `runtime.second_agent` is NOT consulted. It named the
        adapter while `provider_command` kept coming from second_agent.json, so a project
        that selected codex there built the codex adapter and handed it opencode's binary —
        a combination `_command_guard` refuses on every call. The hint is reported by
        `_config_provenance` instead.
        """
        if self._adapter_override:
            return self.adapter
        name = selected_provider(project_root)
        if name == getattr(self.adapter, "adapter", None):
            return self.adapter
        self.adapter = resolve_adapter(name, project_root=project_root)
        return self.adapter

    def _router_for(self, project_root) -> Router:
        """Use an injected router as-is; otherwise route via project-local opencode config."""
        if self._router_override:
            return self.router
        from exoma.config.settings import load_provider_config_for

        return Router(load_provider_config_for(project_root))

    def _provider_config_refusal(self, project_root, command: str) -> dict | None:
        """A structured error when the project has no usable second_agent.json, else None.

        An injected router carries its own config, so there is nothing on disk to refuse.
        """
        if self._router_override:
            return None
        try:
            from exoma.config.settings import resolve_provider_config_for

            resolved = resolve_provider_config_for(project_root)
        except Exception:
            return None
        source = resolved.get("source")
        if source == "missing":
            return make_error(
                "provider_config_missing",
                f"no second agent config for this project: {resolved.get('path')} does not exist",
                next_action=(
                    "Run /.init to create it from the tool seed, then /.provider to choose "
                    "the provider and model. The runtime no longer falls back to a "
                    "machine-wide config."
                ),
                meta={"command": command, "config_path": resolved.get("path")},
            )
        if source == "invalid":
            return make_error(
                "provider_config_invalid",
                f"{resolved.get('path')} cannot be read: {resolved.get('error')}",
                next_action=(
                    "Fix the file so it is one JSON object, or delete it and run /.init. "
                    "Nothing is substituted for an unreadable config."
                ),
                meta={
                    "command": command,
                    "config_path": resolved.get("path"),
                    "config_error": resolved.get("error"),
                },
            )
        return None

    def _config_provenance(self, project_root) -> dict:
        """Which provider config the route's values actually came from.

        Recorded on every call because the failure it exposes is invisible otherwise: a
        project that ships `.workflow/second_agent.json` and still shows
        `config_source: tool_default` is running on settings it never chose, and the
        model in this same metadata block is the proof.
        """
        if self._router_override:
            return {"config_source": "injected_router"}
        try:
            from exoma.config.settings import resolve_provider_config_for

            resolved = resolve_provider_config_for(project_root)
        except Exception as exc:
            return {"config_source": "unresolved", "config_error": str(exc)}
        meta = {
            "config_source": resolved.get("source"),
            "config_path": resolved.get("path"),
        }
        if resolved.get("error"):
            meta["config_error"] = resolved["error"]
        # A config.json still naming a provider is a config the runtime is knowingly not
        # honouring. Saying so is the whole difference between a deprecated key and a key
        # that quietly does nothing.
        conflict = hint_conflict(
            project_root,
            resolved.get("config"),
            selected=getattr(self.adapter, "adapter", None),
        )
        if conflict:
            meta.update(conflict)
        return meta

    @staticmethod
    def _audit_redactions(
        project_root: Path, session_id: str, command: str, redactions: list[dict]
    ) -> None:
        if not redactions:
            return
        try:
            write_redaction_audit(project_root, session_id, command, redactions)
        except OSError:
            # The redaction itself already happened; this only records that it did, so a
            # full disk or a locked file must not fail the call. Narrowed from a bare
            # Exception on purpose: anything that is NOT an I/O failure here is a bug in
            # the audit writer, and swallowing it hid that the trail had stopped being
            # written at all.
            pass

    def _finalize_runtime_result(
        self,
        result: dict,
        project_root: Path,
        command: str,
        task: str,
        session_id: str,
        bound: dict,
        fanout: bool,
        *,
        audit_existing_redactions: bool = False,
    ) -> dict:
        result, new_redactions = _sanitize_result(result)
        existing_redactions = (result.get("meta") or {}).get("redactions") or []
        self._audit_redactions(
            project_root,
            session_id,
            command,
            existing_redactions if audit_existing_redactions else new_redactions,
        )

        content = result.get("content") or ""
        if self._attribution_items is not None:
            finalized_items, attr_summary = _finalize_attribution(
                self._attribution_items,
                content,
                ok=bool(result.get("ok")),
                reused=bool((result.get("meta") or {}).get("reused_evidence")),
                branch=self._current_branch,
                head=self._current_head,
            )
            self._attribution_items = finalized_items
            self._attribution_summary = attr_summary
            result.setdefault("meta", {})["attribution"] = attr_summary

        cache_names = {
            "explore": "last_explore_result",
            "analyze": "last_analyze_result",
            "plan": "last_plan_result",
        }
        cache_name = cache_names.get(command)
        if cache_name:
            update_command_cache(project_root, cache_name, content, session_id)
            update_state_from_agent_output(
                project_root, command, task, content, session_id
            )
        if command == "plan":
            update_plan_scope(project_root, content, session_id)

        meta = result.setdefault("meta", {})
        meta["project_root"] = str(project_root)
        meta["session_reset"] = bool(bound.get("session_reset"))
        meta["policy"] = {
            "auto_verify_after_execute": auto_verify_after_execute(project_root),
            "verify_mode": verify_mode(project_root),
            "subagent_fanout_enabled": fanout,
        }
        result, metadata_redactions = _sanitize_result(result)
        self._audit_redactions(
            project_root, session_id, command, metadata_redactions
        )
        self._record_usage(result, project_root, command, task, session_id)
        return result

    def _budget_state(self, project_root: Path, session_id: str) -> dict:
        """This session's spend against its ceiling, read from recorded history.

        Fail-open: an unreadable usage stream must not become a refusal. The ceiling
        exists to stop runaway spend, and a governance control whose broken state is
        "nothing runs" gets removed rather than fixed.

        Bounded by what has been RECORDED. Calls in flight are not in the stream yet, so
        concurrent work can cross the line by up to the amount running at the time. Stated
        rather than papered over: a hard per-call reservation would need a lock across
        every worker, which is a real cost for a bound nobody has needed yet.
        """
        try:
            from exoma.config.settings import load_provider_config_for

            limit = budget_limit(load_provider_config_for(project_root))
            if limit is None:
                return {"limit": None, "exceeded": False}
            return budget_state(telemetry.load_usage(project_root), session_id, limit)
        except Exception:
            return {"limit": None, "exceeded": False}

    def _adapter_run(
        self,
        prompt: str,
        session: dict,
        model: str | None,
        work_dir: str | None,
    ) -> dict:
        """Invoke the adapter with its metadata cleared first, every single time.

        A wrapper rather than a line repeated at each call site: `last_call_meta` is
        rebound per subprocess and never reset by the adapter, and one Executor serves
        many calls (`main.EXECUTOR` is a singleton), so metadata left standing from an
        earlier invocation reads as this one's. A continuation refused before it spawned
        anything would then be measured with the FIRST call's numbers and bill them
        twice. Clearing at the seam makes forgetting a call site impossible rather than
        merely unlikely.
        """
        try:
            self.adapter.last_call_meta = None
        except Exception:
            pass
        return self.adapter.run(prompt, session, model, work_dir)

    @staticmethod
    def _hold_total(session: dict, provider: str | None, session_manager) -> dict | None:
        """The thread total the coming run is charged against, off the record until it ends."""
        hold = getattr(session_manager, "hold_usage_total", None)
        return hold(session, provider) if hold is not None else hold_usage_total(session, provider)

    def _charge_run(
        self, session: dict, provider: str | None, session_manager, held: dict | None
    ) -> None:
        """Replace a thread's running total on the adapter's meta with this run's own spend.

        Only for an adapter that marks its usage with `usage_thread_id` (codex). Called
        after every run and before its snapshot, so a continuation is charged against the
        total its first call left. `held` is what `_hold_total` took before the run; it goes
        back on record only when no provider was started. Not for a run that raised: that one
        may have spent tokens, and never gets here. Instrumentation: a session file that
        cannot be written must not cost the answer.
        """
        meta = getattr(self.adapter, "last_call_meta", None)
        if not isinstance(meta, dict) or "usage_thread_id" not in meta:
            if held is not None and not self._reached_a_provider(meta or {}):
                try:
                    restore = getattr(session_manager, "restore_usage_total", restore_usage_total)
                    restore(session, provider, held)
                except OSError:
                    pass
            return
        restore_usage_total(session, provider, held)
        taken = {
            "thread_id": meta["usage_thread_id"],
            "fresh": meta.get("resumed") is False or meta.get("thread_changed") is True,
            "usage": meta.get("provider_usage"),
        }
        # Computed on the dict first: a failed save must not turn a total into a spend.
        meta["provider_usage"] = None
        try:
            take = getattr(session_manager, "take_run_usage", None)
            if take is not None:
                meta["provider_usage"] = take(session, provider, **taken)
            else:
                meta["provider_usage"] = take_run_usage(session, provider, **taken)
        except OSError:
            pass

    @staticmethod
    def _reached_a_provider(adapter_meta: dict) -> bool:
        """Whether this invocation actually spawned a provider subprocess.

        `returncode` is the structural evidence: both adapters write it from the one
        place they call Popen, and the refusals that happen first — an oversized command
        line, a `provider_command` that is not the configured provider's binary — return
        before reaching it. Presence, not truthiness: a timeout records `returncode: None`
        and is very much a call that spent tokens.
        """
        return "returncode" in adapter_meta or bool(adapter_meta.get("timed_out"))

    def _stamp_provider_version(self, adapter_meta: dict) -> None:
        """Name the provider CLI release this invocation ran on, and whether it was tested.

        Every provider, not only codex: a release that changes behavior breaks the workflow
        from the provider's side (CASE-015), and the usage row is the trail a report reads.
        The version is read once per binary and cached on disk across runs
        (core/provider/versions.py). Both usage paths carry the stamp: the snapshot of each
        invocation, and the single-invocation call meta built from the adapter's attribute.
        """
        from exoma.core.provider import versions

        name = getattr(self.adapter, "adapter", None)
        command = getattr(self.adapter, "command", None)
        if not isinstance(name, str) or not isinstance(command, str):
            return
        if not isinstance(adapter_meta.get("provider_version"), str):
            adapter_meta["provider_version"] = versions.read_version(command)
        adapter_meta["provider_version_status"] = versions.status(name, adapter_meta.get("provider_version"))

    def _snapshot_invocation(self, prompt: str, result: dict) -> None:
        """Copy out what THIS provider invocation measured, before the next one lands.

        `adapter.last_call_meta` is a single attribute reassigned wholesale on every run,
        so a continuation's second call destroys the first call's numbers. The adapters
        carry the same warning about their own metadata for the same reason; this is that
        hazard one level up, where two runs of one command meet.

        An attempt that never reached a provider is not an invocation and gets no
        snapshot. `_per_invocation_metas` turns each snapshot into its own usage row, so
        recording one here for a call that spawned nothing would add a row for spend that
        did not happen — and, before the clearing in `_adapter_run`, would have carried
        the previous call's numbers into it.

        Instrumentation: it never raises into the call it is measuring.
        """
        try:
            adapter_meta = dict(getattr(self.adapter, "last_call_meta", None) or {})
            if not self._reached_a_provider(adapter_meta):
                return
            self._stamp_provider_version(adapter_meta)
            content = result.get("content") if isinstance(result, dict) else None
            self._call_metas.append(
                {
                    "adapter_meta": adapter_meta,
                    "prompt_chars": len(prompt),
                    "response_chars": len(content) if isinstance(content, str) else None,
                }
            )
        except Exception:
            pass

    def _per_invocation_metas(self, call_meta: dict, *, interrupted: bool = False) -> list[dict]:
        """The archived call meta, split into one row per provider invocation.

        Returns an empty list when the command made at most one provider call: a single
        invocation is fully described by the call meta that already exists, and emitting a
        near-duplicate of it would double every figure in the report.

        Built from the ALREADY-REDACTED call meta, overriding only counts and durations.
        Merging each invocation's raw adapter meta in here would route metadata into the
        usage stream around the redaction boundary the aggregate row goes through.

        For an `interrupted` command one snapshot gets its row too: the call meta may
        describe the run that raised instead, with a count nobody charged to a run.
        """
        snapshots = list(self._call_metas)
        if len(snapshots) < (1 if interrupted else 2):
            return []
        rows: list[dict] = []
        for index, snap in enumerate(snapshots):
            adapter_meta = snap.get("adapter_meta") or {}
            prompt_chars = snap.get("prompt_chars")
            resp_chars = snap.get("response_chars")
            row = {
                **call_meta,
                "prompt_chars": prompt_chars,
                "response_chars": resp_chars,
                "estimated_input_tokens": (
                    prompt_chars // 4 if isinstance(prompt_chars, int) else None
                ),
                "estimated_output_tokens": (
                    resp_chars // 4 if isinstance(resp_chars, int) else None
                ),
                "token_source": "estimated",
                "duration_seconds": adapter_meta.get("duration_seconds"),
                "provider_call_index": index,
                # Reset for this row: the aggregate may carry provider counts from the
                # last invocation, and inheriting them would credit one call's tokens to
                # both. Re-stamped below from this invocation's own usage, if it has any.
                "actual_input_tokens": None,
                "actual_output_tokens": None,
                "actual_reasoning_tokens": None,
                "actual_cached_input_tokens": None,
                # This invocation's own thread state: a continuation's first call can be
                # fresh while its retry resumes, and the aggregate carries only the last.
                # A bool, so taking it from the raw snapshot routes nothing around redaction.
                "resumed": (
                    adapter_meta.get("resumed")
                    if isinstance(adapter_meta.get("resumed"), bool)
                    else None
                ),
                "thread_changed": (
                    adapter_meta.get("thread_changed")
                    if isinstance(adapter_meta.get("thread_changed"), bool)
                    else None
                ),
                # The release this invocation ran on, from its own stamped snapshot. A
                # string read from a CLI's output, so it goes through redaction like the
                # aggregate did; the status is one of three fixed words.
                "provider_version": _redacted_text(adapter_meta.get("provider_version")),
                "provider_version_status": (
                    adapter_meta.get("provider_version_status")
                    if adapter_meta.get("provider_version_status") in ("stable", "untested", "unreadable")
                    else None
                ),
            }
            _apply_provider_usage(row, adapter_meta.get("provider_usage"))
            rows.append(row)
        # The saved-context figure is measured against the merged answer, and lands on the
        # final row alongside the digest that earned it. Without this the last row would be
        # compared against its own fragment of the reply.
        rows[-1]["final_response_chars"] = call_meta.get("response_chars")
        return rows

    def _record_usage(
        self,
        result: dict,
        project_root: Path,
        command: str,
        task: str,
        session_id: str,
        *,
        interrupted: bool = False,
    ) -> None:
        """Append this call to the usage stream, from the one place every call passes.

        Deliberately here rather than beside write_call_meta: the reuse path returns
        without ever building a call meta, and a reuse hit is the single most interesting
        row in the stream — it is a delegated call that cost nothing. Recording only the
        calls that reached a provider would systematically overstate cost per task by
        omitting exactly the cheap ones.

        Reads the sanitised result, so nothing redacted out of the response can reappear
        in telemetry.
        """
        try:
            measured = result
            if command == "verify" and result.get("ok"):
                meta = result.get("meta") or {}
                if meta.get("verdict") is None and meta.get("mode") != "quick":
                    # The verdict is derived one layer up, in job_lifecycle, so at this
                    # point every verify would record accepted=None — the metric would be
                    # structurally empty rather than conservative. Derived here from the
                    # same validator on the same content, read-only. Deliberately NOT via
                    # `_finalize_verify_result`: that one owns `meta.verdict`, and job_lifecycle
                    # is where it is supposed to be set. Measuring here must not pre-empt that
                    # decision, so the shallow copy keeps this reading out of the result the
                    # caller receives.
                    assessment = validate_verification_contract(result.get("content") or "")
                    measured = dict(result)
                    measured["meta"] = {
                        **meta,
                        "verdict": assessment["verdict"],
                        "incomplete_reasons": assessment["incomplete_reasons"],
                    }
                elif meta.get("verdict") == "incomplete" and meta.get("mode") != "quick":
                    # A browser run arrives with its verdict already combined; only the
                    # reasons are still missing, and that verdict is not second-guessed.
                    assessment = validate_verification_contract(result.get("content") or "")
                    measured = dict(result)
                    measured["meta"] = {**meta, "incomplete_reasons": assessment["incomplete_reasons"]}
            # The chain hop that makes plan/execute/verify one measurable task: a plan
            # records its derived id as the session's active chain, and the commands
            # that act on that plan adopt it instead of deriving their own. Everything
            # else (explore, analyze) stays per-task derived. Inside this try on
            # purpose — chain state is instrumentation, never a reason a call fails.
            correlation = None
            linked_correlations: list[str] = []
            session_fallback_links = False
            # An interrupted plan opened no chain: the investigation it would have linked
            # stays pending for the plan that replaces it.
            if command == "plan" and not interrupted:
                correlation = correlation_id_for(project_root, session_id, task)
                linked_correlations = consume_investigation_correlations(project_root, session_id)
                stamp_task_chain(
                    project_root,
                    session_id,
                    correlation,
                    linked_correlation_ids=linked_correlations,
                )
            elif command in ("execute", "verify"):
                correlation = active_chain_correlation(project_root, session_id)
                linked_correlations = active_chain_links(project_root, session_id)
                if command == "verify" and correlation is None:
                    # No plan opened a chain. Judge what this session investigated since
                    # its last verify instead of nothing: the pending explore/analyze ids
                    # are exactly the calls whose facts the work just verified rested on.
                    # Read without clearing; they are consumed only once a verdict links.
                    linked_correlations = peek_investigation_correlations(project_root, session_id)
                    session_fallback_links = bool(linked_correlations)
            spec = TaskSpec.build(
                command,
                task,
                session_id,
                project_root,
                model=None,
                correlation_id=correlation,
            )
            if command in ("explore", "analyze") and result.get("ok"):
                record_investigation_correlation(project_root, session_id, spec.correlation_id)
            recorded_at = now_iso()
            # One row per provider invocation, still written from this single place. The
            # alternative — recording inside the provider flow — would lose the reuse hit,
            # which reaches here having made no provider call at all and is the one row in
            # the stream proving a delegated call can cost nothing.
            metas = self._per_invocation_metas(self._last_call_meta or {}, interrupted=interrupted) or [
                self._last_call_meta
            ]
            # One row per snapshot, in the same order, or a single row for at most one.
            snapshots = list(self._call_metas)
            result_meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
            # A browser run that ended before its review (incomplete, preflight, spec or
            # env refused, no request) reached no provider. A row for it carried no prompt
            # id and no tokens, so every reader counted it as a call of its own — the
            # statusline as one more second-agent call, the report as a judged verify with
            # zero tokens in the baseline. The browser run itself is the `e2e_run` quality
            # row; the task event below still records the verify.
            provider_less_run = (
                self._last_call_meta is None
                and not result_meta.get("reused_evidence")
                and result_meta.get("invocation") == "verify-browser"
            )
            if provider_less_run:
                metas = []
            if self._attribution_items is not None and self._attribution_summary is None:
                finalized_items, attr_summary = _finalize_attribution(
                    self._attribution_items,
                    measured.get("content") or "",
                    ok=bool(measured.get("ok")),
                    reused=bool(result_meta.get("reused_evidence")),
                    branch=self._current_branch,
                    head=self._current_head,
                )
                self._attribution_items = finalized_items
                self._attribution_summary = attr_summary
                measured = dict(measured)
                measured["meta"] = {**result_meta, "attribution": attr_summary}
            last = len(metas) - 1
            payload = None
            for index, call_meta in enumerate(metas):
                # Everything derived from the FINAL answer belongs to the final row only.
                # The digest, the saved-context figure it implies, and the verdict are
                # properties of the result the command returned, not of each attempt that
                # went into it; repeating them per row would count one saving twice.
                measured_row = measured
                if index != last:
                    row_meta = dict(measured.get("meta") or {})
                    row_meta.pop("verdict", None)
                    row_meta.pop("incomplete_reasons", None)
                    row_meta.pop("redactions", None)
                    # The browser's own time and the runtime's tests belong to the command, once.
                    row_meta.pop("e2e", None)
                    row_meta.pop("runtime_tests", None)
                    row_meta.pop("facts", None)
                    row_meta.pop("attribution", None)
                    measured_row = {**measured, "digest": None, "meta": row_meta}
                record = usage_from_result(
                    measured_row,
                    spec=spec,
                    call_meta=call_meta,
                    recorded_at=recorded_at,
                    reuse_outcome=self._reuse_outcome,
                    graph_status=self._graph_status,
                    graph_ms=self._graph_ms,
                )
                payload = record.to_dict()
                write_usage_record(project_root, payload)
                if index < len(snapshots):
                    snapshots[index]["recorded"] = True
            # The audit row is a strict subset, written separately rather than derived
            # from the usage stream at read time: telemetry may legitimately be pruned or
            # resampled, and an audit trail that disappears with it is not a trail.
            if payload is not None:
                write_audit_record(
                    project_root,
                    {
                        "at": payload["recorded_at"],
                        "session_id": payload["session_id"],
                        "correlation_id": payload["correlation_id"],
                        "prompt_id": payload["prompt_id"],
                        "command": payload["command"],
                        "provider": payload["provider"],
                        "model": payload["model"],
                        "ok": payload["ok"],
                        "error_type": payload["error_type"],
                        "verdict": payload["verdict"],
                        "redactions": payload["redactions"],
                        "project_root": str(project_root),
                    },
                )
            # One task event per command (DEC-015), carrying the verdict the reply declared
            # and the one the runtime derived from it. Only a derived `pass` closes a task
            # (DEC-020): a DONE the runtime marks `incomplete`, for not_verified gaps too,
            # leaves it open. A declared DONE with blocking findings counts as NEEDS FIX.
            task_verdict = derived_verdict = None
            if command == "verify" and result.get("ok"):
                assessment = validate_verification_contract(result.get("content") or "")
                derived_verdict = assessment["verdict"]
                task_verdict = "NEEDS FIX" if derived_verdict == "fail" else assessment["declared_verdict"]
            task_telemetry.record_skill(
                project_root,
                session_id,
                command,
                verdict=task_verdict,
                derived=derived_verdict,
                next_action=(result.get("digest") or {}).get("recommended_next_action")
                if isinstance(result.get("digest"), dict) else None,
                prompt_id=payload["prompt_id"] if payload else None,
            )
            if payload is not None and self._attribution_items is not None:
                attr_event = KnowledgeAttributionEvent(
                    recorded_at=recorded_at,
                    correlation_id=payload["correlation_id"],
                    linked_correlation_ids=linked_correlations if command == "plan" else [],
                    session_id=session_id,
                    prompt_id=payload["prompt_id"],
                    command=command,
                    role=payload.get("role"),
                    ok=bool(payload.get("ok")),
                    reused_evidence=bool(payload.get("reused_evidence")),
                    items=self._attribution_items,
                    summary=self._attribution_summary or {},
                )
                write_knowledge_attribution(project_root, attr_event.to_dict())
                if attr_event.ok and not attr_event.reused_evidence:
                    # Feed the ranking-only uncited decay. A failed call or a reuse hit
                    # wrote no answer of its own, so it says nothing about citation.
                    try:
                        fact_store.record_citations(project_root, self._attribution_items)
                    except Exception as exc:
                        write_attribution_error(project_root, "uncited_decay", exc)
            if payload is not None and command == "verify" and payload.get("verdict") is not None:
                outcome_event = KnowledgeAttributionEvent(
                    event_type="outcome_link",
                    recorded_at=recorded_at,
                    correlation_id=payload["correlation_id"],
                    linked_correlation_ids=linked_correlations,
                    session_id=session_id,
                    prompt_id=payload["prompt_id"],
                    command="verify",
                    role=payload.get("role"),
                    ok=bool(payload.get("ok")),
                    verdict=payload.get("verdict"),
                    accepted=payload.get("accepted"),
                )
                linked_written = write_knowledge_attribution(project_root, outcome_event.to_dict())
                if session_fallback_links and linked_written:
                    consume_investigation_correlations(project_root, session_id)
                try:
                    from exoma.core.audit import telemetry as audit_telemetry

                    outcomes_by_key = audit_telemetry.fact_outcome_summary(project_root)
                    if outcomes_by_key:
                        fact_store.apply_outcome_feedback(project_root, outcomes_by_key)
                except Exception as exc:
                    write_attribution_error(project_root, "outcome_feedback", exc)
                if payload.get("accepted") is True:
                    clear_task_chain(project_root, session_id)
                    graph_refresh.maybe_spawn_refresh(project_root, trigger="verify_pass")
        except Exception as exc:
            # Instrumentation, not the call. Broad on purpose: this runs on the return
            # path of every delegated command, and there is no failure here worth
            # converting a delivered answer into an error. Recorded, not raised.
            write_attribution_error(project_root, "record_call", exc)

    def _record_failed_call(
        self,
        result: dict,
        project_root: Path,
        command: str,
        task: str,
        session_id: str,
    ) -> dict:
        """Usage for a call that burned tokens and then failed anyway.

        Deliberately NOT `_finalize_runtime_result`. That one also writes the command
        cache, workflow state and plan scope, and a menu or a refusal stored as
        `last_analyze_result` is a worse failure than the missing row this fixes: the
        next command would build on it as though it were evidence. Only the spending is
        recorded here.

        The rows this adds are the expensive ones. A call that times out has burned a
        full run of reasoning before being cut off, and it was previously the one shape
        of call that recorded nothing — so the budget ceiling stopped watching precisely
        where spend was highest. Returns its argument so a failing site stays a `return`.

        Not every `ok:false` reached a provider, though. Both adapters refuse some calls
        before spawning anything — an oversized command line, a `provider_command` that
        is not the configured provider's binary — and those cost nothing at all. Writing
        a row for them would invent spend, which is the same error as the missing row
        this method exists to fix, pointing the other way.

        A `returncode` key is the structural evidence that a subprocess ran: both adapters
        write it from the one place they call Popen, and the pre-spawn refusals return
        before reaching it. Presence, not truthiness — a timeout records `returncode:
        None` and is very much a call that spent tokens.
        """
        if not self._reached_a_provider(self._last_call_meta or {}):
            return result
        self._record_usage(result, project_root, command, task, session_id)
        return result

    def _record_interrupted_call(
        self, exc: BaseException, project_root: Path, command: str, task: str, session_id: str
    ) -> None:
        """Usage for provider runs that finished before the command raised or was cancelled.

        Every run up to there was paid for, but the exception leaves past the place that
        records them. Only finished, unrecorded runs get a row: the run that raised reported
        nothing, and a browser draft is recorded before its review starts. Never raises an
        ordinary error, so the caller re-raises the original one.
        """
        try:
            pending = [snap for snap in self._call_metas if not snap.get("recorded")]
            if not pending:
                return
            self._call_metas = pending
            from exoma.core.jobs.job_manager import JobCancellation

            stopped = isinstance(exc, (KeyboardInterrupt, JobCancellation))
            meta = {}
            if command == "verify-browser":
                meta = {"invocation": command}
                if (self._last_call_meta or {}).get("command") == "verify":
                    command = "verify"  # the review stage, recorded as a completed one is
            result = make_error(
                "cancelled" if stopped else "worker_crashed",
                f"interrupted after {len(pending)} provider run(s): {type(exc).__name__}",
                next_action="Rerun the command; the finished provider run(s) are already billed.",
                meta=meta,
            )
            self._record_usage(result, project_root, command, task, session_id, interrupted=True)
        except Exception:  # noqa: BLE001 — instrumentation; the original exception matters
            pass

    def _maybe_reuse(
        self,
        project_root: Path,
        command: str,
        task: str,
        session_id: str,
        context: dict,
        state: dict | None = None,
    ) -> dict | None:
        """Serve a fresh, identical prior evidence artifact instead of re-delegating.

        Returns a complete result dict on a hit, or None to fall through to delegation.
        Fail-open: the reuse path must never be why a call breaks — on ANY error we return
        None and normal delegation proceeds. The freshness guarantee lives in
        evidence_store.lookup_with_details (exact query + all anchors unchanged, or the same
        question about exactly the same code `state`).
        """
        try:
            self._reuse_outcome = "error"
            details = evidence_store.lookup_with_details(
                project_root, command, task, context, state
            )
            hit, self._reuse_outcome = details["entry"], details["reason"]
            if not hit:
                if self._attribution_items is not None:
                    self._attribution_items.append(
                        {
                            "knowledge_id": f"evidence:{details.get('evidence_id') or details.get('query_hash')}",
                            "evidence_id": details.get("evidence_id"),
                            "source_origin": "evidence_artifact",
                            "decision": self._reuse_outcome,
                            "reuse_classification": details.get("reuse_classification")
                            or evidence_store.classify_reuse_outcome(self._reuse_outcome),
                            "retrieval_reason": f"reuse_lookup:{self._reuse_outcome}",
                            "freshness": "stale" if self._reuse_outcome == "stale" else None,
                            "source_version": details.get("prior_context_hash") or details.get("context_hash"),
                            "branch": details.get("branch"),
                            "commit": details.get("commit"),
                            "injected": False,
                        }
                    )
                return None
            ap = hit.get("artifact_path")
            eid = evidence_store.evidence_id_for(hit)
            content, reuse_redactions = evidence_store.read_artifact_with_redactions(
                project_root, hit
            )
            if not content or not content.strip():
                self._reuse_outcome = "unreadable"
                if self._attribution_items is not None:
                    self._attribution_items.append(
                        {
                            "knowledge_id": f"evidence:{eid or details.get('query_hash')}",
                            "evidence_id": eid,
                            "source_origin": "evidence_artifact",
                            "decision": "unreadable",
                            "reuse_classification": evidence_store.classify_reuse_outcome("unreadable"),
                            "retrieval_reason": "reuse_lookup:unreadable",
                            "source_version": details.get("context_hash"),
                            "branch": details.get("branch"),
                            "commit": details.get("commit"),
                            "injected": False,
                        }
                    )
                return None
            if _reuse_quality_miss(command, content, hit.get("digest")):
                # Fall through to delegation; the fresh answer is recorded as a newer row,
                # so a weak artifact never holds this query on a zero-token wrong answer.
                self._reuse_outcome = "low_quality"
                if self._attribution_items is not None:
                    self._attribution_items.append(
                        {
                            "knowledge_id": f"evidence:{eid or details.get('query_hash')}",
                            "evidence_id": eid,
                            "source_origin": "evidence_artifact",
                            "decision": "low_quality",
                            "reuse_classification": evidence_store.classify_reuse_outcome("low_quality"),
                            "retrieval_reason": "reuse_lookup:low_quality",
                            "source_version": details.get("context_hash"),
                            "branch": details.get("branch"),
                            "commit": details.get("commit"),
                            "injected": False,
                        }
                    )
                return None
            if self._attribution_items is not None:
                self._attribution_items.append(
                    {
                        "knowledge_id": f"evidence:{eid or details.get('query_hash')}",
                        "evidence_id": eid,
                        "source_origin": "evidence_artifact",
                        "decision": "reused",
                        "reuse_classification": evidence_store.classify_reuse_outcome("hit"),
                        "retrieval_reason": (
                            "same_code_state" if details.get("match") else "exact_context_match"
                        ),
                        "freshness": "fresh",
                        "source_version": details.get("context_hash"),
                        "branch": details.get("branch"),
                        "commit": details.get("commit"),
                        "injected": True,
                        "token_cost": len(content) // 4,
                    }
                )
            certified_count, cited_count, scanned_all = _anchor_counts(hit)
            result = {
                "ok": True,
                "content": content,
                "evidence_ref": {
                    "artifact_path": ap,
                    "evidence_id": eid,
                    "anchors": cited_count,
                    # Always equal to `anchors` on this path — either match requires every anchor
                    # to have been certified — but reported anyway so a consumer can read
                    # one field shape whether the evidence is fresh or recalled.
                    "certified_anchors": certified_count,
                    "scanned_all": scanned_all,
                    "reused": True,
                },
                "meta": {
                    "reused_evidence": True,
                    "evidence_id": eid,
                    "reused_from_session": hit.get("session"),
                    "captured_at": hit.get("captured_at"),
                    "command": command,
                },
            }
            if details.get("match"):
                result["meta"]["reuse_match"] = details["match"]
            _attach_redactions(result["meta"], reuse_redactions)
            if hit.get("digest") is not None:
                # Copied before the ratio is written into it: the stored digest belongs to
                # the artifact and is read again by the next reuse, and annotating it in
                # place would leave this run's numbers in the record.
                result["digest"] = dict(hit["digest"]) if isinstance(hit["digest"], dict) else hit["digest"]
                if isinstance(result["digest"], dict) and cited_count:
                    # The same shape as a fresh result's, so one reader handles both. On
                    # this path the two numbers are always equal — reuse requires it.
                    result["digest"]["anchors"] = {
                        "certified": certified_count,
                        "total": cited_count,
                        "scanned_all": scanned_all,
                    }
            return result
        except Exception:
            self._reuse_outcome = "error"
            return None

    def _run_delegated(
        self,
        route: dict,
        command: str,
        task: str,
        session: dict,
        session_id: str,
        project_root: Path,
        work_dir: str | None,
        on_progress,
        session_manager,
        *,
        prompt: str,
        prompt_meta: dict,
        lock_claim: dict | None,
        record_failure: bool = True,
    ) -> dict:
        """One delegated call, from prompt handoff to a judged reply.

        Everything between "the prompt is built" and "the reply is usable" lives
        here: the handoff file, adapter binding, the provider run, the single bounded
        continuation, call-meta archiving, session persistence, redaction audit, and
        the guards that turn a menu or a refusal into `invalid_evidence`. What it does
        NOT do is the role-shaped bookkeeping around a public command — fact ingest,
        evidence indexing, fan-out capability, command cache — which stays in
        `execute()` so an internal caller (a verify stage that needs a second
        delegated reply) can run a call without teaching the fact store about it.

        Returns the result dict. Any `ok: false` here is already recorded for usage
        where a provider was reached, so a caller may return it as-is. The prompt id
        of the archived call is on `self._last_call_meta["prompt_id"]`.

        `record_failure=False` is for a caller that keeps going after a failed call and
        finalises one result for the whole command (the e2e stages). Usage rows are
        written per snapshot in `_call_metas`, so recording here AND at that caller's
        finalisation would bill every invocation so far twice. Such a caller owns the
        recording: it either finalises, or calls `_record_failed_call` itself before
        returning a failure.
        """
        record_failed = (
            self._record_failed_call if record_failure else (lambda result, *_: result)
        )
        handoff = write_prompt_handoff(
            project_root,
            command,
            session_id,
            prompt,
            lock_claim=lock_claim,
        )
        if not handoff.get("ok"):
            return handoff

        # Storage that cannot take the provider thread id must fail the call HERE, before
        # anything is spent. codex and agy report their id mid-stream, after the work has
        # started; a write that failed there used to vanish inside the adapter, leaving a
        # paid-for call with no thread to resume or continue.
        unwritable = self._session_write_refusal(session, session_manager)
        if unwritable is not None:
            return unwritable

        self._bind_adapter(route, project_root, on_progress, handoff)

        unbound = self._bind_thread(session, route, session_manager)
        if unbound is not None:
            return unbound

        provider_name = route.get("provider")
        thread_reset_reason = self._drop_degraded_thread(session, provider_name, session_manager)

        adapter_session = dict(session)
        adapter_session["session_id"] = session_id
        resumed_thread = adapter_session.get("provider_session_id")

        # The id the provider handed over but storage has not confirmed. Tracked apart from
        # `session`, because `update_provider_session_id` sets the id on the dict BEFORE it
        # writes: a failed write left the dict looking persisted, and the post-run save
        # below skipped exactly the id that needed it.
        unsaved_session: dict = {}

        def persist_new_session(provider_session_id: str) -> None:
            adapter_session["provider_session_id"] = provider_session_id
            if session_manager is None:
                record_provider_session(session, provider_session_id)
                return
            try:
                session_manager.update_provider_session_id(
                    session, provider_session_id
                )
                unsaved_session.clear()
            except Exception as exc:  # noqa: BLE001 — retried after the run
                unsaved_session["id"] = provider_session_id
                unsaved_session["error"] = f"{type(exc).__name__}: {exc}"

        session_callback_bound = False
        try:
            if hasattr(self.adapter, "on_session_created"):
                session_callback_bound = True
                self.adapter.on_session_created = persist_new_session
        except Exception:
            session_callback_bound = False
        try:
            self.adapter.last_call_meta = {}
        except Exception:
            pass
        call = _ProviderCall()
        try:
            self._call_provider(
                call, route, command, prompt, session, adapter_session, session_manager,
                project_root, work_dir,
            )
        finally:
            self.adapter.on_progress = None
            if session_callback_bound:
                try:
                    self.adapter.on_session_created = None
                except Exception:
                    pass
            # The whole telemetry block is guarded. It runs in `finally`, so anything it
            # raised — a non-dict handoff meta, a redaction failure, a write error outside
            # write_call_meta's own I/O guard — REPLACED the provider's result or its real
            # exception. Telemetry may be lost; the answer and the original error may not.
            call_meta_error = self._archive_call_meta(
                call, route, command, prompt, prompt_meta, session_id, project_root, handoff
            )

        result = call.result
        continuation_meta = call.continuation
        if call_meta_error:
            result.setdefault("meta", {})["call_meta_error"] = call_meta_error
        if continuation_meta:
            # Rides out on the result too, not just the archived call meta: whether an
            # answer arrived first-try or needed a nudge changes how much to trust it.
            result.setdefault("meta", {}).update(continuation_meta)
        if thread_reset_reason:
            result.setdefault("meta", {})["thread_reset_reason"] = thread_reset_reason

        write_response_snapshot(
            project_root,
            result.get("content") or "",
            prompt_id=handoff.get("meta", {}).get("prompt_id"),
            session_id=session_id,
        )
        # Written whenever a continuation was needed, not only when it discarded the first
        # reply: a merged result no longer shows where the seam was, and the failing half is
        # what a later diagnosis has to read.
        write_first_reply(
            project_root,
            call.first_reply,
            prompt_id=handoff.get("meta", {}).get("prompt_id"),
            session_id=session_id,
        )

        self._save_thread_id(result, session, adapter_session, unsaved_session, session_manager)
        # On the result, not only in the archive: the reader deciding how far to trust this
        # evidence — or whether to look at `git status` — is the main agent, not doctor.
        boundary = provider_boundary(route.get("provider")) if route.get("provider") else None
        if boundary is not None:
            result.setdefault("meta", {})["provider_boundary"] = boundary
        if boundary is not None and boundary["writes"] == "unbounded":
            result["meta"]["provider_write_warning"] = (
                f"{route.get('provider')} can write to the project; nothing stopped it, "
                "the working-tree guard only detects a write after the fact"
            )

        redactions = (result.get("meta") or {}).get("redactions")
        self._audit_redactions(
            project_root, session_id, command, redactions or []
        )

        if not result.get("ok"):
            self._track_thread_failures(session, provider_name, session_manager, resumed_thread, result)
            return record_failed(
                result, project_root, command, task, session_id
            )

        refused = self._non_evidence_error(command, route, result, continuation_meta)
        self._track_thread_failures(
            session, provider_name, session_manager, resumed_thread, refused or result
        )
        if refused is not None:
            # Recorded despite the adapter having succeeded: the provider ran, the tokens
            # are spent, and it is this guard rather than the provider that judged the
            # reply unusable. A row omitted here bills nothing for the most wasteful
            # outcome there is — a full call whose answer is thrown away.
            return record_failed(refused, project_root, command, task, session_id)
        return result

    @staticmethod
    def _session_write_refusal(session: dict, session_manager) -> dict | None:
        """The named error for a session record that cannot take the thread id, else None."""
        ensure_writable = getattr(session_manager, "ensure_writable", None)
        if ensure_writable is not None:
            try:
                ensure_writable(session)
            except Exception as exc:  # noqa: BLE001 — becomes a named error, not a crash
                return make_error(
                    "session_capture_failed",
                    "session record is not writable; the provider thread id could not be kept",
                    next_action=(
                        "Check write access to .workflow/data/sessions and that no other "
                        "process holds the session file, then retry; the delegated task "
                        "was not started."
                    ),
                    meta={"error": f"{type(exc).__name__}: {exc}"},
                )
        return None

    def _bind_adapter(self, route: dict, project_root: Path, on_progress, handoff: dict) -> None:
        """Point the adapter at the selected provider, with this call's knobs."""
        # Late binding: until here the adapter could only be the import-time default.
        self.adapter = self._adapter_for(project_root)
        # `or` rather than a dict default: the route always carries both keys, and a null
        # value means "this provider has none" — not "fall back to another provider's".
        self.adapter.command = route.get("provider_command") or getattr(
            self.adapter, "command", None
        )
        self.adapter.agent = route.get("provider_agent") or getattr(
            self.adapter, "agent", None
        )
        # Plain assignment, no `or` chain: None here means "send no effort flag", and
        # inheriting the adapter's import-time value would make a config that cleared
        # `effort` keep sending the one it just removed.
        self.adapter.effort = route.get("effort")
        self.adapter.timeout_seconds = route.get(
            "timeout_seconds", getattr(self.adapter, "timeout_seconds", 0)
        )
        self.adapter.no_timeout = (
            self.adapter.timeout_seconds is None or self.adapter.timeout_seconds <= 0
        )
        if route.get("bootstrap_timeout_seconds") is not None:
            self.adapter.bootstrap_timeout_seconds = route["bootstrap_timeout_seconds"]
        if route.get("poll_interval_seconds") is not None:
            self.adapter.poll_interval = route["poll_interval_seconds"]
        # Only the adapter's poll loop can emit liveness while opencode blocks.
        self.adapter.on_progress = on_progress
        self.adapter.diagnostic_dir = handoff["paths"]["logs_dir"] / handoff["meta"]["prompt_id"]

    def _bind_thread(self, session: dict, route: dict, session_manager) -> dict | None:
        """Select the provider's own thread on the session; the named error if that fails."""
        # Resume only a thread the selected provider issued. Bound here, after late adapter
        # binding and before the session is copied for the adapter, because this is the
        # first point that knows which provider the call goes to.
        if session_manager is not None:
            # The preflight above proved the record writable a moment ago; a write that
            # fails here anyway is the same named failure, with the task still not started,
            # never a raw exception out of the executor.
            try:
                session_manager.bind_provider(session, route.get("provider"))
            except OSError as exc:
                self.adapter.on_progress = None
                return make_error(
                    "session_capture_failed",
                    "session record could not be bound to the selected provider",
                    next_action=(
                        "Check write access to .workflow/data/sessions and that no other "
                        "process holds the session file, then retry; the delegated task "
                        "was not started."
                    ),
                    meta={"error": f"{type(exc).__name__}: {exc}"},
                )
        else:
            bind_provider(session, route.get("provider"))
        return None

    @staticmethod
    def _drop_degraded_thread(session: dict, provider_name: str | None, session_manager) -> str | None:
        """Forget a thread whose last answer was damaged; the reason when it was dropped."""
        thread_reset_reason: str | None = None
        if session.get("provider_session_id"):
            tmeta = provider_thread_meta(session, provider_name)
            if tmeta.get("degraded"):
                thread_reset_reason = f"prior_degraded:{tmeta.get('degraded_reason') or 'low_confidence'}"
                if session_manager is not None:
                    try:
                        session_manager.reset_provider_session(
                            session, provider_name, thread_reset_reason
                        )
                    except OSError:
                        reset_provider_session(session, provider_name, thread_reset_reason)
                else:
                    reset_provider_session(session, provider_name, thread_reset_reason)
        return thread_reset_reason

    def _track_thread_failures(
        self, session: dict, provider_name: str | None, session_manager, resumed_thread: str | None, result: dict
    ) -> None:
        """Count failures in a row on one resumed thread; the second one retires the thread.

        No provider says "this thread is broken", so a thread that cannot be resumed would be
        offered again on every call. Only failures the thread itself may cause are counted:
        quota, network, permission, a timeout, a lost stream or a refused model would fail a
        fresh one as well, and dropping the thread would only lose its context. The next call
        opens a new one.
        """
        meta = result.get("meta") or {}
        error_type = None if result.get("ok") else meta.get("error_type")
        if error_type is not None:
            if not resumed_thread or session.get("provider_session_id") != resumed_thread:
                return
            if not self._reached_a_provider(self._last_call_meta or {}):
                return
            if error_type not in _THREAD_FAULTS and meta.get("reason") != "resume_sandbox_failed":
                return
            if error_type == "unknown" and _refused_for_the_request(meta):
                return
        try:
            record = getattr(session_manager, "record_thread_failure", record_thread_failure)
            record(session, provider_name, resumed_thread, error_type)
        except OSError:
            pass

    def _call_provider(
        self,
        call: "_ProviderCall",
        route: dict,
        command: str,
        prompt: str,
        session: dict,
        adapter_session: dict,
        session_manager,
        project_root: Path,
        work_dir: str | None,
    ) -> None:
        """Run the provider, and once more in the same thread when the contract is missing.

        Fills `call` as it goes instead of returning: a continuation that raises must leave
        the first reply where the caller's telemetry can still read it.
        """
        provider = route.get("provider")
        held = self._hold_total(session, provider, session_manager)
        result = self._adapter_run(
            prompt,
            adapter_session,
            route.get("model"),
            work_dir,
        )
        result, _ = _sanitize_result(result)
        call.result = result
        self._charge_run(session, provider, session_manager, held)
        self._snapshot_invocation(prompt, result)

        # One bounded continuation. A reply that never reached its contract is not the
        # same failure as a refusal or a dead call: the session is alive and holding the
        # work, so asking for the missing block costs one call and saves the whole read.
        # Strictly once — a second agent that cannot produce the contract twice will not
        # produce it on the tenth try, and a loop here would spend quota discovering that.
        gap = _contract_gap(command, route.get("role"), result, project_root=project_root)
        if gap:
            call.first_reply = result.get("content") or ""
            call.continuation = continuation_meta = {
                "continuation_reason": gap["reason"],
                "continuation_missing": gap["missing"],
                "continuation_attempts": 0,
                "continuation_recovered": False,
            }
            # Without a captured provider session the follow-up would open a NEW thread,
            # which has none of the work and would simply answer from nothing.
            if adapter_session.get("provider_session_id"):
                continuation_meta["continuation_attempts"] = 1
                continuation_text = _continuation_prompt(command, gap)
                held = self._hold_total(session, provider, session_manager)
                retry = self._adapter_run(
                    continuation_text,
                    adapter_session,
                    route.get("model"),
                    work_dir,
                )
                retry, _ = _sanitize_result(retry)
                self._charge_run(session, provider, session_manager, held)
                # Snapshotted whether or not the retry is kept. A follow-up that failed
                # the contract still spent its tokens, and a stream that only records
                # the attempts that worked reports the cheap half of the bill.
                self._snapshot_invocation(continuation_text, retry)
                if not retry.get("ok"):
                    # Kept apart from the first reply: "out of quota" and "would not answer"
                    # need opposite next steps.
                    retry_meta = retry.get("meta") or {}
                    continuation_meta["continuation_error_type"] = retry_meta.get("error_type") or "unknown"
                    continuation_meta["continuation_error"] = str(retry.get("content") or "")[:300]
                    continuation_meta["continuation_next_action"] = retry_meta.get("next_action")
                if retry.get("ok"):
                    merged = {
                        **retry,
                        "content": _merge_continuation(
                            result.get("content"),
                            retry.get("content"),
                            complete_task=bool(gap.get("complete_task")),
                        ),
                    }
                    # A merge that came back as the follow-up alone (a full re-send)
                    # holds nothing of the first reply, and must not be reported as
                    # carrying both halves.
                    # Compared by line, so the merge's own re-spacing does not count.
                    retry_lines = {
                        line.strip()
                        for line in (retry.get("content") or "").splitlines()
                        if line.strip()
                    }
                    holds_first = any(
                        line.strip() and line.strip() not in retry_lines
                        for line in (merged.get("content") or "").splitlines()
                    )
                    # Prefer the merge: it carries both halves. Fall back to the
                    # follow-up alone only if the join itself reads as damaged, so a
                    # malformed first reply can never block a recovery that worked.
                    for candidate, joined in ((merged, True), (retry, False)):
                        if _contract_gap(
                            command, route.get("role"), candidate, project_root=project_root
                        ):
                            continue
                        continuation_meta["continuation_recovered"] = True
                        continuation_meta["continuation_first_reply_chars"] = len(
                            result.get("content") or ""
                        )
                        continuation_meta["continuation_merged"] = joined and holds_first
                        call.result = candidate
                        break
            else:
                continuation_meta["continuation_skipped"] = (
                    "no provider_session_id captured — a follow-up would start an "
                    "empty thread instead of continuing this one"
                )

    def _archive_call_meta(
        self,
        call: "_ProviderCall",
        route: dict,
        command: str,
        prompt: str,
        prompt_meta: dict,
        session_id: str,
        project_root: Path,
        handoff: dict,
    ) -> str | None:
        """Write the call meta and keep it for the usage row. Returns the error, never raises."""
        call_meta_error = None
        try:
            # Archive exit, duration, kill, and stderr metadata for failure diagnosis,
            # plus minimal cost telemetry. Char counts are exact; token counts are
            # rough len/4 estimates and are labelled token_source=estimated so they are
            # never confused with provider-reported actuals (those would land in
            # actual_input_tokens/actual_output_tokens with token_source=provider).
            _result = call.result
            _content = _result.get("content") if isinstance(_result, dict) else None
            _prompt_chars = len(prompt)
            _resp_chars = len(_content) if isinstance(_content, str) else None
            _adapter_meta = getattr(self.adapter, "last_call_meta", None) or {}
            if not self._reached_a_provider(_adapter_meta) and self._call_metas:
                # The LAST invocation reached no provider — a continuation refused before
                # Popen is the case — but an earlier one did, and its numbers are the only
                # measurement this command has. Reading the cleared attribute here would
                # write `token_source: estimated` over a call that was actually counted,
                # which is a silent downgrade: the row still looks like a row.
                _adapter_meta = self._call_metas[-1].get("adapter_meta") or {}
            # The snapshot carries the version stamp; the live attribute does not, and a
            # single-invocation command is described by this row alone. Stamped on a copy,
            # never on the adapter's own dict, and never at the cost of the row.
            _adapter_meta = dict(_adapter_meta)
            if self._reached_a_provider(_adapter_meta):
                try:
                    self._stamp_provider_version(_adapter_meta)
                except Exception:
                    pass
            adapter_meta, meta_redactions = redact_value(
                _without_raw_args(_adapter_meta)
            )
            if not isinstance(adapter_meta, dict):
                adapter_meta = {}
            call_meta = {
                "command": command,
                "role": route.get("role"),
                "model": route.get("model"),
                "timeout_seconds": self.adapter.timeout_seconds,
                # The effort this adapter passed; None is the provider's own default,
                # whatever that is configured to outside this runtime.
                "effort": getattr(self.adapter, "effort", None),
                "prompt_chars": _prompt_chars,
                "response_chars": _resp_chars,
                "estimated_input_tokens": _prompt_chars // 4,
                "estimated_output_tokens": (
                    _resp_chars // 4 if _resp_chars is not None else None
                ),
                "token_source": "estimated",
                **self._config_provenance(project_root),
                **prompt_meta,
                **adapter_meta,
                **call.continuation,
            }
            call_meta, persisted_meta_redactions = redact_value(call_meta)
            _attach_redactions(
                call_meta, [*meta_redactions, *persisted_meta_redactions]
            )
            call_meta["prompt_id"] = handoff.get("meta", {}).get("prompt_id")
            # Applied after the literal above, not inside it: `**adapter_meta` merges the
            # adapter's own keys last, so a token_source written earlier would be decided
            # by merge order rather than by what was actually measured.
            _apply_provider_usage(call_meta, adapter_meta.get("provider_usage"))
            # Same reason, and the field usage rows were missing entirely: the route knows
            # which provider was picked, but nothing carried the name down, so every row
            # in the stream said `provider: null`. That is readable while one provider is
            # measured and the rest are not — a report can then show both `provider` and
            # `estimated` in `token_source` without being able to say which provider is
            # which half.
            call_meta["provider"] = route.get("provider")
            call_meta["provider_command"] = route.get("provider_command")
            call_meta["provider_boundary"] = provider_boundary(route.get("provider"))
            if self._served_facts is not None:
                call_meta["served_facts"] = self._served_facts
            self._last_call_meta = call_meta
            # `_call_metas` deliberately keeps the RAW snapshots here. Expansion happens
            # once, in `_record_usage`; expanding into the same attribute would feed the
            # expansion its own output on the second pass and blank every count in it.
            write_call_meta(
                project_root,
                handoff.get("meta", {}).get("prompt_id"),
                session_id,
                call_meta,
            )
        except Exception as telemetry_exc:  # noqa: BLE001 — recorded, never raised
            call_meta_error = f"{type(telemetry_exc).__name__}: {telemetry_exc}"
            # Never leave the previous call's meta standing in for this one.
            self._last_call_meta = {
                "command": command,
                "role": route.get("role"),
                "provider": route.get("provider"),
                "call_meta_error": call_meta_error,
            }
        return call_meta_error

    @staticmethod
    def _save_thread_id(
        result: dict, session: dict, adapter_session: dict, unsaved_session: dict, session_manager
    ) -> None:
        """Store a thread id the live callback did not; name the loss when that fails too."""
        provider_session_id = result.get("meta", {}).get(
            "provider_session_id"
        ) or adapter_session.get("provider_session_id") or session.get(
            "provider_session_id"
        )
        if unsaved_session or (
            result.get("ok")
            and provider_session_id
            and not session.get("provider_session_id")
        ):
            provider_session_id = unsaved_session.get("id") or provider_session_id
            if session_manager is not None:
                try:
                    session_manager.update_provider_session_id(
                        session, provider_session_id
                    )
                    unsaved_session.clear()
                except Exception as exc:  # noqa: BLE001 — surfaced on the result below
                    unsaved_session["id"] = provider_session_id
                    unsaved_session["error"] = f"{type(exc).__name__}: {exc}"
            else:
                record_provider_session(session, provider_session_id)
        if unsaved_session:
            # Both writes failed. The answer stands — throwing away paid evidence would not
            # bring the thread back — but the loss is named in its own field: no resume, no
            # continuation, and the next call starts a fresh thread.
            meta = result.setdefault("meta", {})
            meta["session_persisted"] = False
            meta["session_persist_error"] = unsaved_session.get("error")

    @staticmethod
    def _non_evidence_error(
        command: str, route: dict, result: dict, continuation_meta: dict
    ) -> dict | None:
        """The error for a menu, refusal or question; None for an answer.

        `invalid_evidence`, unless the continuation itself failed: then its error, because
        the second agent was cut off rather than unwilling.
        """
        failed_type = continuation_meta.get("continuation_error_type")

        def refusal(detail: str, meta: dict) -> dict:
            error_type = "invalid_evidence"
            next_action = "STOP. Warn user [PROXY FAILED]. Do NOT auto-fallback. Ask user: retry or /.local? (yes/no)."
            if failed_type in ERROR_TYPES:
                error_type = failed_type
                next_action = continuation_meta.get("continuation_next_action") or next_action
            return make_error(
                error_type, detail, next_action=next_action, meta=meta,
                raw_preview=(result.get("content") or "")[:240],
            )

        failed_note = (
            f"; the continuation failed with {failed_type}: {continuation_meta.get('continuation_error')}"
            if failed_type else ""
        )
        # Verify sits in the `verification` role alongside init/doctor/submit, which have no
        # second_agent reply to judge — hence the command check rather than a role check.
        # Without this, a menu or a refusal returned for /.verify skipped the guard entirely
        # and arrived as ok:true with an `incomplete` verdict, which reads as work done badly
        # rather than as a proxy that never answered.
        verify_meta = result.get("meta") or {}
        if (
            command == "verify"
            and verify_meta.get("mode") != "quick"
            and "quick_verify" not in verify_meta
            and "[verification]" not in (result.get("content") or "").lower()
        ):
            attempted = continuation_meta.get("continuation_attempts")
            detail = (
                "second_agent returned no [VERIFICATION] block (menu/refusal/question), "
                "not a verification"
            )
            if failed_type:
                detail += failed_note
            elif attempted:
                detail += "; a continuation in the same session was requested and still returned none"
            elif continuation_meta.get("continuation_skipped"):
                detail += (
                    f"; no continuation was possible ({continuation_meta['continuation_skipped']})"
                )
            return refusal(detail, verify_meta)

        if route["role"] in ("exploration", "reasoning"):
            body = (result.get("content") or "").lower()
            if not any(m in body for m in _EVIDENCE_MARKERS):
                # Only reachable once the continuation above has already been tried and
                # failed (or was impossible for want of a session to continue). The detail
                # matters to the user: "it would not answer" and "it was never asked twice"
                # call for different next steps.
                attempted = continuation_meta.get("continuation_attempts")
                detail = (
                    "second_agent returned non-evidence output (menu/refusal/question), "
                    "not analysis"
                )
                if failed_type:
                    detail += failed_note
                elif attempted:
                    detail += "; a continuation in the same session was requested and still returned none"
                elif continuation_meta.get("continuation_skipped"):
                    detail += (
                        f"; no continuation was possible ({continuation_meta['continuation_skipped']})"
                    )
                return refusal(detail, result.get("meta", {}))
        return None

    def _build_delegated_prompt(
        self,
        route: dict,
        command: str,
        task: str,
        session_id: str,
        project_root: Path,
        *,
        has_facts: bool = False,
        has_knowledge: bool = False,
        has_leads: bool = False,
        has_prior: bool = False,
        fanout: bool = False,
        e2e_evidence: str | None = None,
        has_e2e_knowledge: bool = False,
    ) -> tuple[str, dict]:
        """The prompt for one delegated call, sized to the provider's transport.

        Returns (prompt, prompt_meta). Split out of `execute()` so a verify stage can
        build a second prompt on the same route without re-deriving the transport cap.
        """
        runtime_dir = str(workflow_paths(project_root, session_id)["runtime_dir"])

        prompt_meta: dict = {}
        # The route names the configured provider, but an INJECTED adapter overrides that
        # choice without touching the route — so sizing off the route alone would measure
        # one provider's transport and send through another's. The adapter's own name wins
        # when it was handed in; in every other case the two agree by construction, since
        # `_adapter_for()` resolves from the same config the router read.
        _sizing_provider = route.get("provider")
        if self._adapter_override:
            _sizing_provider = getattr(self.adapter, "adapter", None) or _sizing_provider
        _transport = transport_budget(_sizing_provider)
        if _transport and _transport.get("kind") == "argv":
            # Measured, not assumed. A flat reserve is a guess about values the route is
            # holding right here: an absolute provider_command path, a model id, an agent
            # name, an effort flag, a session id. Config can make any of them long, and a
            # guess that is too small does not degrade — it produces a prompt the adapter
            # refuses. `len(v)+3` mirrors the adapters' own `_too_long_for_cmd` accounting;
            # the trailing slack covers the subcommand and flag names neither side varies.
            _transport["reserved"] = 160 + sum(
                len(str(value)) + 3
                for value in (
                    route.get("provider_command"),
                    route.get("provider_agent"),
                    route.get("model"),
                    route.get("effort"),
                    session_id,
                )
                if value
            )
        followup_file = None
        if command == "verify" and not e2e_evidence and verify_followup.active():
            followup_file = verify_followup.handoff(project_root, session_id,
                execution.current_execution(project_root, session_id), verify_tests.read_request(project_root, session_id))
        declared_tools = route.get("declared_tools")
        if fanout and not self._router_override:
            try:
                from exoma.config.settings import load_provider_config_for

                declared_tools = tools_for(command, load_provider_config_for(project_root), fanout=True)
            except Exception:
                pass
        prompt = build_prompt(
            followup_file=followup_file,
            role=route["role"],
            task=task,
            session_id=session_id,
            command=command,
            project_root=str(project_root),
            runtime_dir=runtime_dir,
            has_facts=has_facts,
            has_knowledge=has_knowledge,
            has_leads=has_leads,
            has_prior=has_prior,
            subagent_fanout=fanout,
            e2e_evidence=e2e_evidence,
            has_e2e_knowledge=has_e2e_knowledge,
            declared_tools=declared_tools,
            meta_sink=prompt_meta,
            # Sized from the transport, not from one constant shared by every provider.
            # The adapter is still bound late (below), but the provider NAME is settled
            # here by the route — which is all the sizing needs, and lets the prompt be
            # built once, correctly, rather than built and then re-measured.
            transport=_transport,
        )
        return prompt, prompt_meta

    def execute(
        self,
        command: str,
        task: str,
        session: dict,
        work_dir: str | None = None,
        model: str | None = None,
        on_progress=None,
        allow_reuse: bool = True,
        session_manager=None,
        workflow_session_id: str | None = None,
        *,
        _runtime_lock: dict | None = None,
        _resolved_route: dict | None = None,
    ) -> dict:
        """One delegated dispatch, mirrored into `.workflow/current/` while it runs.

        The mirror is written once per dispatch, whether the caller holds the runtime lock
        (the CLI does) or `_execute` takes it: that one re-enters itself, never this method.
        """
        from exoma.core.workspace import current

        project_root = detect_project_root(work_dir)
        session_id = str(workflow_session_id or session["session_id"])
        normalized = command.strip().lower()
        current.start(project_root, session_id, normalized, task)

        def mirrored(beat):
            if isinstance(beat, dict):
                current.progress(project_root, session_id, beat)
            if on_progress is not None:
                on_progress(beat)

        result: dict = {}
        # Cleared here too: a call that raises before `_execute` clears them must not record
        # the previous command's runs.
        self._begin_call()
        try:
            result = self._execute(
                command, task, session, work_dir, model, mirrored, allow_reuse,
                session_manager, workflow_session_id,
                _runtime_lock=_runtime_lock, _resolved_route=_resolved_route,
            )
            return result
        except BaseException as exc:
            self._record_interrupted_call(exc, project_root, normalized, task, session_id)
            raise
        finally:
            current.finish(project_root, session_id, result)

    def _begin_call(self) -> None:
        """Forget what the previous command measured; one Executor serves many."""
        self._last_call_meta = None
        self._call_metas = []
        self._served_facts = None
        self._attribution_items = None
        self._attribution_summary = None
        self._current_branch = None
        self._current_head = None
        self._watched_seed_paths = None
        # Per-call instrumentation for the usage row (v3.8.0 phase 1): why reuse missed,
        # and whether graph leads were there to use. None means the call never got as far
        # as asking — the runtime-only paths return before either question comes up.
        self._reuse_outcome = None
        self._graph_status = None
        self._graph_ms = None

    @staticmethod
    def _attachment_refusal(project_root: Path, normalized_command: str, task: str) -> dict | None:
        """The error for a task naming a file the second agent cannot or must not read."""
        bad_attachments = find_unreadable_attachments(project_root, task)
        binary = [item for item in bad_attachments if item["reason"] == "binary_attachment"]
        if binary:
            names = ", ".join(item["path"] for item in binary[:3])
            return make_error(
                "unreadable_attachment",
                f"task references binary/PDF file(s) that the read-only text second_agent cannot inspect: {names}",
                next_action=(
                    "Extract text from the PDF/binary or copy needed text excerpts inside the project workspace, then retry without the binary file."
                ),
                meta={"command": normalized_command, "attachments": bad_attachments},
            )
        if bad_attachments:
            # Refused before any provider call: the second agent never receives the path.
            # Not a proxy failure — the main agent reads these itself once the delegation
            # is acknowledged, then re-dispatches with only the facts it needs.
            names = ", ".join(item["path"] for item in bad_attachments[:3])
            return make_error(
                "main_agent_read_required",
                f"task names file(s) outside the project root that the second_agent must not see: {names}",
                next_action=(
                    "Acknowledge this result, read the listed file(s) yourself as the main agent, then re-dispatch "
                    "with the path removed and only the facts the second agent needs stated in the task."
                ),
                meta={"command": normalized_command, "attachments": bad_attachments},
            )
        return None

    def _execute_browser(
        self,
        route: dict,
        normalized_command: str,
        task: str,
        session: dict,
        session_id: str,
        project_root: Path,
        work_dir: str | None,
        model: str | None,
        on_progress,
        effective_session_manager,
        _runtime_lock: dict,
    ) -> dict:
        """The verify-browser pipeline and its one finalisation."""
        # The request-driven browser pipeline, under the one lock this call already
        # holds. Stage 1 and 3 go through `_run_delegated` directly — never back through
        # `execute()`, whose role bookkeeping (facts, evidence index, fan-out) belongs
        # to public commands. Stage 3 takes `verify`'s route so a per-command model
        # choice for verification applies to the review too.
        from exoma.core.evidence.e2e import runner as e2e_runner

        try:
            verify_route = self._router_for(project_root).route("verify", model_override=model)
        except ValueError:
            verify_route = route
        bound = bind_session(project_root, session_id)
        # Once per command: the run is finalised, and its usage row written, once.
        self._graph_status, self._graph_ms = graph_state_for_call(project_root)
        # The e2e_spec draft takes the exploration route but is never offered reuse;
        # left unset, every draft counted as an `unrecorded` reuse-eligible command.
        self._reuse_outcome = "not_offered"
        result = e2e_runner.run(
            self,
            project_root=project_root,
            session_id=session_id,
            session=session,
            task=task,
            work_dir=work_dir,
            on_progress=on_progress,
            session_manager=effective_session_manager,
            lock_claim=_runtime_lock,
            verify_route=verify_route,
        )
        if not result.get("ok"):
            return result
        # A run is finalised as `verify` (verdict, acceptance, usage baseline); a draft
        # as `verify-browser`, so it never counts as a verification.
        finalized_as = str((result.get("meta") or {}).get("command") or normalized_command)
        return self._finalize_runtime_result(
            result, project_root, finalized_as, task, session_id, bound, False
        )

    def _gather_context(
        self,
        route: dict,
        normalized_command: str,
        task: str,
        session_id: str,
        project_root: Path,
        allow_reuse: bool,
    ) -> "_CallContext":
        """What the call is given to start from, and the code state it is about to read."""
        known_facts = None
        known_knowledge = None
        # Fact lifecycle counts for this command, read and ingest side. One dict so the
        # usage row can say how many facts were offered, served, refused and learned.
        fact_stats: dict = {}
        graph_leads = None
        fanout = False
        fanout_requested = False
        stripped_task = (task or "").lstrip()
        if stripped_task[:8].upper() == "[FANOUT]":
            fanout_requested = True
            task = stripped_task[8:].lstrip()
        if graph_leads_enabled(project_root):
            graph_leads, self._graph_status, self._graph_ms = graph_leads_for_call(
                project_root, task
            )
        else:
            self._graph_status = "disabled"
        seed_paths: list[str] = []
        if graph_leads and isinstance(graph_leads.get("files"), list):
            for entry in graph_leads["files"]:
                p = entry.get("file") or entry.get("path") if isinstance(entry, dict) else entry
                if isinstance(p, str) and p:
                    seed_paths.append(p)
        fact_statuses: list[str] | None = None
        if route["role"] in ("exploration", "reasoning"):
            self._attribution_items = _build_lead_trace(graph_leads, self._graph_status)
            try:
                self._current_branch = git.current_branch(project_root)
                self._current_head = git.head_commit(project_root)
            except Exception:
                self._current_branch = None
                self._current_head = None
            fanout = (
                fanout_requested
                and subagent_fanout_enabled(project_root)
                and fanout_capability(project_root) is not False
            )
            # Load promoted knowledge first so runtime facts can check conflicts against it.
            # Wrapped broadly because it reaches out to git: a repository that cannot answer
            # must degrade this call to "no knowledge this time", never fail a delegated call
            # that would otherwise have succeeded without it.
            limit = knowledge_relevant_limit(project_root)
            if limit:
                try:
                    knowledge_trace: list[dict] = []
                    known_knowledge = knowledge_retrieve.load_relevant(
                        project_root,
                        task,
                        production_ref=production_branch(project_root),
                        limit=limit,
                        trace=knowledge_trace,
                        max_chars=knowledge_max_chars(project_root),
                    ) or None
                    self._attribution_items.extend(knowledge_trace)
                    for kdoc in known_knowledge or []:
                        for kclaim in kdoc.get("claims") or []:
                            for ksrc in kclaim.get("sources") or []:
                                if isinstance(ksrc, str) and ":" in ksrc:
                                    seed_paths.append(ksrc.rpartition(":")[0])
                except Exception:
                    known_knowledge = None
            fact_trace: list[dict] = []
            facts = fact_store.load_relevant(
                project_root,
                task,
                role=route["role"],
                stats=fact_stats,
                trace=fact_trace,
                branch=self._current_branch,
                promoted_knowledge=known_knowledge,
            )
            self._attribution_items.extend(fact_trace)
            self._served_facts = fact_store.served_fact_refs(facts)
            fact_statuses = [
                f"{fact_store.fact_key(f)}:{fact_store._fact_status(f)}"
                for f in facts
            ] or None
            for f in facts:
                if f.get("file"):
                    seed_paths.append(str(f["file"]))
            known_facts = [
                f"{f['claim']} [{f['file']}:{f['line']}]"
                for f in facts
                if f.get("file")
            ] or None
        self._watched_seed_paths = sorted(dict.fromkeys(seed_paths))
        evidence_context = _evidence_context(
            route,
            fanout,
            graph_leads,
            known_facts,
            known_knowledge,
            branch=self._current_branch or git.current_branch(project_root),
            fact_statuses=fact_statuses,
        )

        # The code this call is about to read. Taken again once the provider returns: only
        # an answer whose code held still may be served later. The pool stays out of
        # `evidence_context`: it grows with every command and would end every exact hit.
        state_before: dict | None = None
        prior_evidence: list[dict] = []
        if route["role"] in ("exploration", "reasoning"):
            state_before = evidence_pool.capture_state(project_root)
            if allow_reuse and normalized_command in evidence_pool.POOL_COMMANDS:
                prior_evidence = evidence_pool.select(project_root, session_id, state_before)
                self._attribution_items.extend(
                    evidence_pool.attribution_items(prior_evidence, state_before)
                )
        return _CallContext(
            task=task,
            fanout=fanout,
            graph_leads=graph_leads,
            known_facts=known_facts,
            known_knowledge=known_knowledge,
            fact_stats=fact_stats,
            evidence_context=evidence_context,
            state_before=state_before,
            prior_evidence=prior_evidence,
        )

    def _code_moved(
        self, route: dict, result: dict, project_root: Path, context: "_CallContext"
    ) -> tuple[bool, list[str]]:
        """Whether the code changed under the answer, and cited files nothing can vouch for."""
        state_after = (
            evidence_pool.capture_state(project_root)
            if route["role"] in ("exploration", "reasoning")
            else None
        )
        state_changed = context.state_before != state_after
        unvouched: list[str] = []
        if route["role"] in ("exploration", "reasoning") and not state_changed:
            # What Git cannot see: no repository, ignored files, edits inside a submodule.
            if context.files_before is None:
                state_changed = context.state_before is None  # nothing saw the code hold still
            else:
                state_changed, unvouched = file_snapshot.compare(
                    project_root,
                    context.files_before,
                    [file for file, _ in fact_store._extract_filelines(result.get("content") or "")],
                    self._watched_seed_paths or [],
                )
        return state_changed, unvouched

    def _grade_evidence(
        self,
        result: dict,
        digest: dict | None,
        route: dict,
        normalized_command: str,
        project_root: Path,
        session: dict,
        effective_session_manager,
        prompt_meta: dict,
        width: dict | None,
        context: "_CallContext",
    ) -> None:
        """Contract warnings, confidence caps, thread health, claims and questions, onto `result`."""
        # Reported, never enforced: a contract miss is worth surfacing, but it says
        # nothing about whether the evidence underneath is correct.
        issues = contract_warnings(normalized_command, result.get("content") or "")
        if prompt_meta.get("task_truncated"):
            issues.append(
                {
                    "kind": "task_truncated",
                    "detail": (
                        f"{prompt_meta['task_original_chars'] - prompt_meta['task_kept_chars']}"
                        f" chars cut from the instruction (cap {prompt_meta['task_kept_chars']})"
                    ),
                }
            )
        if width and (width.get("wide") or width.get("outside_scope")):
            outside = width.get("outside_scope") or []
            detail = f"{width['files']} file(s), {width['lines']} line(s) changed"
            if outside:
                detail += (
                    f"; {len(outside)} outside the plan's editable scope"
                    f" ({', '.join(outside[:3])}"
                    f"{', ...' if len(outside) > 3 else ''})"
                )
            issues.append({"kind": "scope_wide", "detail": detail})
        readable_unreachable = unreachable_readable_paths(
            project_root, result.get("content") or ""
        )
        if readable_unreachable:
            issues.append(
                {
                    "kind": "false_in_scope_unreachable",
                    "detail": (
                        f"{len(readable_unreachable)} path(s) marked in_scope_unreachable exist "
                        f"and are readable inside project_root: {', '.join(readable_unreachable[:5])}"
                    ),
                    "paths": readable_unreachable,
                }
            )
        failed_type = (result.get("meta") or {}).get("continuation_error_type")
        if failed_type:
            issues.append(
                {
                    "kind": "continuation_failed",
                    "detail": f"the reply is partial: the call that would have completed it failed with {failed_type}",
                }
            )
        if issues:
            result.setdefault("meta", {})["contract_warnings"] = issues

        # A damaged payload needs its own field, not a line inside a warnings list.
        # The confidence cap below cannot carry this one: capping edits the digest, and
        # the worst case here IS a missing digest — the run that returned content cut
        # mid-word had nothing left to cap, so the only surviving signal was ok:true.
        damaged = [issue["kind"] for issue in issues if issue["kind"] in STRUCTURAL_KINDS]
        if damaged:
            result.setdefault("meta", {})["content_incomplete"] = damaged

        # Conditions the second agent cannot grade itself, applied to the number
        # main_agent reads. Each signal is already computed above; this is the wiring.
        caps: list[tuple[str, str]] = []
        if prompt_meta.get("task_truncated"):
            caps.append(("medium", "task was truncated before the call"))
        if (context.graph_leads or {}).get("stale"):
            caps.append(("medium", "dependency graph is stale"))
        for issue in issues:
            if issue["kind"] == "grounded_without_evidence":
                caps.append(("low", "grounded claims carry no file:line"))
            elif issue["kind"] == "missing_fields":
                caps.append(("medium", f"contract: {issue['detail']}"))
            elif issue["kind"] in STRUCTURAL_KINDS:
                # Truncated output is not partially right — the reasoning that would
                # have qualified the conclusion is the part that went missing.
                caps.append(("low", f"output structurally incomplete: {issue['kind']}"))
            elif issue["kind"] == "false_in_scope_unreachable":
                caps.append(("low", "in_scope_unreachable lists readable project files"))
            elif issue["kind"] == "continuation_failed":
                caps.append(("low", issue["detail"]))
            elif issue["kind"] == "trailing_non_evidence":
                caps.append(
                    ("medium", "output closes by addressing the user, not on evidence")
                )
            elif issue["kind"] == "scope_wide":
                # Reasoning done over a tree that has already drifted past its plan is
                # reasoning about a codebase nobody has described yet.
                caps.append(("medium", "working tree is wider than the declared scope"))
        scope_inc = _scope_incomplete(result.get("content") or "")
        if scope_inc:
            caps.append(("medium", "scope_not_covered lists in-scope ground the run could not reach"))
        gaps = scope_warnings(result.get("content") or "")
        if gaps:
            result.setdefault("meta", {})["scope_warnings"] = gaps
        if caps and digest is not None:
            result["digest"] = cap_confidence(digest, caps)

        # Only an answer that came back damaged costs the thread. Ground the run honestly
        # could not reach is still out of reach on a fresh one, and what it did read
        # would be lost. A damaged answer with no digest has no confidence to cap, so its
        # missing value counts as low. A reply left partial because its continuation hit a
        # quota, a timeout or the network says nothing about the thread either.
        final_conf = (result.get("digest") or {}).get("confidence")
        cut_by_the_call = bool(failed_type) and failed_type not in _THREAD_FAULTS
        degraded = (bool(damaged) and not cut_by_the_call and final_conf in (None, "low")) or (
            bool(readable_unreachable) and final_conf == "low"
        )
        degraded_reason = (
            "false_in_scope_unreachable"
            if readable_unreachable
            else "content_incomplete"
            if damaged
            else None
        )
        if effective_session_manager is not None:
            try:
                effective_session_manager.record_provider_thread_state(
                    session,
                    route.get("provider"),
                    degraded=degraded,
                    degraded_reason=degraded_reason,
                )
            except OSError:
                pass
        else:
            record_provider_thread_state(
                session,
                route.get("provider"),
                degraded=degraded,
                degraded_reason=degraded_reason,
            )

        # Keep prose and anchors derived from the same claims so presentation cannot
        # become a second source of truth.
        claims = readable_claims(result.get("content") or "")
        if claims:
            try:
                claims = evidence_store.certify_claim_refs(project_root, claims)
            except Exception:
                pass  # status is an annotation; its absence must not cost the claims
            result.setdefault("meta", {})["claims"] = claims
            unverified = [
                claim["text"]
                for claim in claims
                if "unverified" in (claim.get("ref_status") or [])
            ]
            if unverified:
                # Warning, not a cap: the anchor ratio already prices these refs in.
                # This names the claims, so the reader knows which ones to distrust.
                result["meta"].setdefault("contract_warnings", []).append(
                    {
                        "kind": "claim_ref_unverified",
                        "detail": (
                            f"{len(unverified)} grounded claim(s) cite a file:line "
                            "this project cannot open"
                        ),
                        "samples": unverified[:3],
                    }
                )
        questions = parse_questions(result.get("content") or "")
        if questions["open_questions"] or questions["resolvable_uncertainties"]:
            result.setdefault("meta", {})["questions"] = questions

    @staticmethod
    def _report_fanout(result: dict, project_root: Path) -> None:
        """Whether the sub-agents asked for actually ran, and why not."""
        # Report what actually happened, not what was asked for. A run that was told
        # to fan out and did not is still a usable result — but calling it a fan-out
        # would make the next decision rest on work nobody did.
        content = result.get("content") or ""
        usage = detect_subagent_usage(content)
        meta = result.setdefault("meta", {})
        meta["subagent_used"] = usage["used"]
        meta["fanout_mode"] = usage["mode"]
        meta["subagent_fanout_clusters"] = usage["fanout_clusters"]
        meta["covered_clusters"] = usage["covered_clusters"]
        if usage["declared_clusters"] and not usage["used"]:
            meta["declared_clusters"] = usage["declared_clusters"]
        warning = _FANOUT_WARNINGS.get(usage["mode"])
        if usage.get("false_incapable_report"):
            # Say it plainly. The agent broke a rule its own prompt states, and the
            # reader needs to know the "declined" below is a downgrade, not a report.
            meta["false_incapable_report"] = True
            warning = (
                "second_agent claimed it has no spawn tool while listing one in its "
                "own tool inventory; counted as a decline, and fan-out was NOT "
                "disabled. Spawning a read-only subagent writes nothing — being in a "
                "read-only agent is not a reason to refuse `task`"
            )
        if warning:
            meta["subagent_warning"] = warning
        # Only a genuine tool absence latches capability off. A permission refusal is
        # repairable configuration and must not disable fan-out permanently.
        try:
            if usage["mode"] == FANOUT_INCAPABLE:
                set_fanout_capability(project_root, False)
            elif usage["used"]:
                set_fanout_capability(project_root, True)
        except Exception:
            pass

    def _learn_facts(
        self,
        result: dict,
        session_id: str,
        project_root: Path,
        context: "_CallContext",
        state_changed: bool,
        unvouched: list[str],
    ) -> None:
        # Fact ingestion is best-effort, but its failure remains visible.
        try:
            ingest_stats: dict = {}
            # Facts are anchored to the lines as they are now. When the code changed under
            # the answer, that would pin a claim about the old line to the new one.
            added = 0 if state_changed else fact_store.ingest(
                project_root,
                result.get("content") or "",
                session_id,
                stats=ingest_stats,
                branch=getattr(self, "_current_branch", None),
                commit=getattr(self, "_current_head", None),
                served_claims=evidence_pool.claims_of(context.prior_evidence),
                unvouched=unvouched,
            )
            result.setdefault("meta", {})["facts_ingested"] = added
            context.fact_stats.update(
                ingested=added,
                ingest_rejected_anchor=ingest_stats.get("rejected_anchor", 0),
                ingest_rejected_length=ingest_stats.get("rejected_length", 0),
                ingest_duplicates=ingest_stats.get("duplicates", 0),
                ingest_rejected_echo=ingest_stats.get("rejected_echo", 0),
                ingest_rejected_unvouched=ingest_stats.get("rejected_unvouched", 0),
            )
        except Exception as exc:
            result.setdefault("meta", {})["fact_ingest_error"] = {
                "error_type": "fact_ingest_failed",
                "error": f"{type(exc).__name__}: {exc}",
                "next_action": "Report this: the fact store rejected the run's output; facts are not being learned.",
            }
        if context.fact_stats:
            result.setdefault("meta", {})["facts"] = dict(context.fact_stats)

    def _index_evidence(
        self,
        result: dict,
        prompt_id: str | None,
        normalized_command: str,
        task: str,
        session_id: str,
        project_root: Path,
        context: "_CallContext",
        state_changed: bool,
        unvouched: list[str],
    ) -> None:
        # Index the immutable per-run copy; response.last.md is mutable and cannot
        # identify which delegated response an evidence row certifies.
        try:
            if not prompt_id:
                raise ValueError("prompt_id missing; immutable artifact unavailable")
            artifact_path = (
                workflow_paths(project_root, session_id)["logs_dir"]
                / str(prompt_id)
                / "output.raw.md"
            )
            extra_watched = sorted(
                graph_index.related_paths(project_root, self._watched_seed_paths or [])
            )
            entry = evidence_store.record(
                project_root,
                normalized_command,
                task,
                session_id,
                result.get("digest"),
                artifact_path,
                result.get("content") or "",
                context.evidence_context,
                extra_watched=extra_watched,
                state=context.state_before,
                state_changed_during_run=state_changed,
                unvouched=unvouched,
            )
            certified_count, cited_count, scanned_all = _anchor_counts(entry)
            eid = evidence_store.evidence_id_for(entry)
            result["evidence_ref"] = {
                "artifact_path": str(artifact_path),
                "evidence_id": eid,
                "anchors": cited_count,
                "certified_anchors": certified_count,
                "scanned_all": scanned_all,
                "reused": False,
            }
            # The same numbers, in the block the reader is told to read first.
            # `scanned_all` travels with them: without it `40/40` read as "every
            # citation checked" when it meant "the first forty checked".
            if result.get("digest") and cited_count:
                result["digest"]["anchors"] = {
                    "certified": certified_count,
                    "total": cited_count,
                    "scanned_all": scanned_all,
                }
            # The ladder lives in `contract.anchor_cap`, beside the cap it feeds.
            if result.get("digest") and cited_count:
                cap = anchor_cap(certified_count, cited_count, scanned_all)
                if cap:
                    result["digest"] = cap_confidence(result["digest"], [cap])
            uncertified = (entry.get("anchor_scan") or {}).get("uncertified") or []
            if uncertified:
                result.setdefault("meta", {})["uncertified_anchors"] = uncertified
        except Exception as exc:
            result.setdefault("meta", {})["evidence_store_error"] = (
                f"{type(exc).__name__}: {exc}"
            )

    def _execute(
        self,
        command: str,
        task: str,
        session: dict,
        work_dir: str | None = None,
        model: str | None = None,
        on_progress=None,
        allow_reuse: bool = True,
        session_manager=None,
        workflow_session_id: str | None = None,
        *,
        _runtime_lock: dict | None = None,
        _resolved_route: dict | None = None,
    ) -> dict:
        normalized_command = command.strip().lower()
        self._begin_call()
        provider_session_id = session["session_id"]
        session_id = str(workflow_session_id or provider_session_id)
        effective_session_manager = (
            session_manager if session_manager is not None else self.session_manager
        )
        project_root = detect_project_root(work_dir)

        # No secret-path preflight here any more. It scanned the TASK TEXT, so it blocked
        # talking about a file rather than reading one — an audit that named `.env` in its
        # instructions was rejected while nothing stopped a run that never mentioned it.
        # The boundary now sits where it can be enforced: opencode `permission.read`/`grep`
        # deny rules, shipped in the project's opencode.json, which act on the actual tool
        # call. See _bundle/config/providers/opencode/opencode.project.json.
        mode = verify_mode(project_root) if normalized_command == "verify" else None
        if mode == "syntax":
            result = quick_verify.run(project_root, session_id)
            result["meta"]["verify_mode"] = mode
            result["meta"]["command"] = normalized_command
            return _sanitize_result(result)[0]

        if normalized_command in ("explore", "plan", "analyze", "verify"):
            refusal = self._attachment_refusal(project_root, normalized_command, task)
            if refusal is not None:
                return refusal

        if _resolved_route is None:
            refusal = self._provider_config_refusal(project_root, normalized_command)
            if refusal is not None:
                return refusal
            try:
                route = self._router_for(project_root).route(
                    normalized_command, model_override=model
                )
            except ValueError as exc:
                # Two different refusals arrive as the same exception, and they need
                # opposite advice: an unsupported command is a typo, a disallowed provider
                # is a policy decision someone made on purpose. One next_action covering
                # both sent every allowlist denial off to check its spelling.
                denied = "allowlist" in str(exc)
                return make_error(
                    "routing_error",
                    str(exc),
                    next_action=(
                        "Select an allowed provider (/.provider), or widen "
                        "provider_allowlist in .workflow/second_agent.json."
                        if denied
                        else "Use a supported command (explore/plan/analyze/verify/sweep)."
                    ),
                    meta={"command": normalized_command},
                )
        else:
            route = dict(_resolved_route)

        budget = self._budget_state(project_root, session_id)
        if budget.get("exceeded"):
            return make_error(
                "budget_exceeded",
                (
                    f"session {session_id} has spent {budget['spent']} of its "
                    f"{budget['limit']} token budget (estimated, chars//4)"
                ),
                next_action=(
                    "Raise session_token_budget in .workflow/second_agent.json, or start a "
                    "fresh session. Retrying this one will be refused again."
                ),
                meta={"command": normalized_command, "budget": budget},
            )

        lock_path = workflow_paths(project_root, session_id)["lock"]
        if _runtime_lock is None:
            lock_claim = acquire_runtime_lock(
                lock_path, normalized_command, session_id
            )
            if not lock_claim.get("ok"):
                payload = lock_claim.get("payload") or {}
                holder = payload.get("session_id") or "unknown"
                result = make_error(
                    "runtime_lock",
                    f"runtime lock active for session {holder}",
                    next_action=(
                        "Wait for the in-flight delegated call on this session to finish, "
                        "then retry; if its owner is gone, inspect the runtime lock."
                    ),
                    meta={"lock": payload, "lock_path": str(lock_path)},
                )
                return _sanitize_result(result)[0]
            try:
                return self._execute(
                    command,
                    task,
                    session,
                    work_dir,
                    model,
                    on_progress,
                    allow_reuse,
                    effective_session_manager,
                    session_id,
                    _runtime_lock=lock_claim,
                    _resolved_route=route,
                )
            finally:
                release_runtime_lock(
                    lock_path, session_id, lock_claim.get("token")
                )

        lock_token = str(_runtime_lock.get("token") or "")
        if not lock_token or not runtime_lock_owned(
            lock_path, session_id, lock_token
        ):
            result = make_error(
                "runtime_lock",
                "runtime lock ownership was lost before delegation",
                next_action="Retry the command after the current session owner finishes.",
                meta={"lock_path": str(lock_path)},
            )
            return _sanitize_result(result)[0]

        if normalized_command == "verify-browser":
            return self._execute_browser(
                route, normalized_command, task, session, session_id, project_root, work_dir,
                model, on_progress, effective_session_manager, _runtime_lock,
            )

        context = self._gather_context(
            route, normalized_command, task, session_id, project_root, allow_reuse
        )
        task = context.task

        # Sidecars keep dynamic evidence off the Windows-limited command line; the
        # command prompt carries only the task and paths needed to read them.
        write_evidence_sidecars(
            project_root,
            session_id,
            context.graph_leads,
            context.known_facts,
            context.known_knowledge,
            context.prior_evidence,
        )

        prompt, prompt_meta = self._build_delegated_prompt(
            route,
            normalized_command,
            task,
            session_id,
            project_root,
            has_facts=bool(context.known_facts),
            has_knowledge=bool(context.known_knowledge),
            has_leads=bool(context.graph_leads and context.graph_leads.get("files")),
            has_prior=bool(context.prior_evidence),
            fanout=context.fanout,
        )

        # A cut instruction is answered in full confidence, so the only place it can be
        # caught is before the call. Past the hard ratio the second agent would be
        # answering a materially different question — cheaper to refuse than to deliver
        # a confident answer to it.
        if prompt_meta.get("task_truncated"):
            lost = prompt_meta["task_original_chars"] - prompt_meta["task_kept_chars"]
            if lost / prompt_meta["task_original_chars"] > DEFAULT_TASK_TRUNCATION_HARD_RATIO:
                return make_error(
                    "task_truncated",
                    f"task lost {lost} of {prompt_meta['task_original_chars']} chars "
                    f"(cap {prompt_meta['task_kept_chars']}); too much of the instruction is gone "
                    "to trust an answer to it",
                    next_action=(
                        "Shorten the task to instructions only — move evidence, dumps, and "
                        "file contents out of it; the second agent gathers those itself."
                    ),
                    meta=dict(prompt_meta),
                )

        bound = bind_session(project_root, session_id)
        if not allow_reuse:
            self._reuse_outcome = "disabled"
        elif route["role"] not in ("exploration", "reasoning"):
            self._reuse_outcome = "not_offered"
        if allow_reuse and route["role"] in ("exploration", "reasoning"):
            reused = self._maybe_reuse(
                project_root,
                normalized_command,
                task,
                session_id,
                context.evidence_context,
                context.state_before,
            )
            if reused is not None:
                return self._finalize_runtime_result(
                    reused,
                    project_root,
                    normalized_command,
                    task,
                    session_id,
                    bound,
                    context.fanout,
                    audit_existing_redactions=True,
                )

        if route["role"] in ("exploration", "reasoning"):
            # Walks the whole project, so only for a call that reaches the provider, and
            # before it starts: what the provider reads is what gets compared.
            context.files_before = file_snapshot.capture(project_root)

        result = self._run_delegated(
            route,
            normalized_command,
            task,
            session,
            session_id,
            project_root,
            work_dir,
            on_progress,
            effective_session_manager,
            prompt=prompt,
            prompt_meta=prompt_meta,
            lock_claim=_runtime_lock,
        )
        if not result.get("ok"):
            return result
        state_changed, unvouched = self._code_moved(route, result, project_root, context)
        if state_changed:
            result.setdefault("meta", {})["state_changed_during_run"] = True
        if unvouched:
            result.setdefault("meta", {})["unvouched_files"] = unvouched
        if context.prior_evidence:
            result.setdefault("meta", {})["prior_evidence"] = evidence_pool.summary(context.prior_evidence)
        if normalized_command == "verify":
            # The tests main_agent chose for this change, run here and written into the
            # review's [VERIFICATION] block, which the second agent never saw them in.
            if verify_followup.active():
                result.setdefault("meta", {})["review_observations"] = {
                    "blockers": verify_followup.discoveries(result.get("content", ""))}
            result = _apply_runtime_tests(project_root, session_id, result, on_progress)
        prompt_id = (self._last_call_meta or {}).get("prompt_id")

        digest = extract_digest(result.get("content") or "")
        if digest is not None:
            result["digest"] = digest

        # Above the role branch, and above the contract-warning branch inside it. The cap is
        # what lets main_agent judge how much room a task had, and the cases that need it
        # most are the ones both branches skip: a clean call, where nothing else implies the
        # number, and verify/sweep, whose role never enters the evidence branch at all. It
        # was reaching call.meta.json and no reader.
        result.setdefault("meta", {}).update(
            {k: v for k, v in prompt_meta.items() if k.startswith("task_")}
        )

        # What the working tree actually costs a reviewer right now. Instruction length
        # used to be the only thing bounded here, and it was the wrong parameter: a task
        # does not widen because its wording is long, it widens because it ends up
        # touching more files than anyone agreed to. This is that measurement, carried on
        # every delegated result so main_agent sees drift without asking for it.
        width = _scope_width(project_root, session_id)
        if width:
            result["meta"]["scope_width"] = width

        if route["role"] in ("exploration", "reasoning"):
            self._grade_evidence(
                result, digest, route, normalized_command, project_root, session,
                effective_session_manager, prompt_meta, width, context,
            )

        if context.fanout:
            self._report_fanout(result, project_root)

        if route["role"] in ("exploration", "reasoning"):
            self._learn_facts(result, session_id, project_root, context, state_changed, unvouched)
            self._index_evidence(
                result, prompt_id, normalized_command, task, session_id, project_root,
                context, state_changed, unvouched,
            )

        return self._finalize_runtime_result(
            result,
            project_root,
            normalized_command,
            task,
            session_id,
            bound,
            context.fanout,
        )
