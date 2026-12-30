from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ..frontmatter import load_markdown, write_markdown
from ..utils import listify, slugify, today_iso
from .log import get_logger, log_error
from .rebuild_index import index_single_record
from .record_factory import (
    STATE_TTLS,
    CreatedRecord,
    new_claim,
    new_decision,
    new_evidence,
    new_open_loop,
    normalize_state_category,
    upsert_state,
)
from .record_refs import ReferenceIndex, build_reference_index, canonicalize_references
from .record_refs import resolve_reference as resolve_graph_reference
from .reference_resolution import normalize_text, resolve_reference

# ── Reference resolution (claim IDs) ─────────────────────────────────────────

def normalize_reference(value: Any) -> str:
    return " ".join(str(value).strip().lower().split())


def claim_reference_keys(entry: dict[str, Any]) -> list[str]:
    keys: set[str] = set()
    for field in ("claim_text", "summary", "title"):
        raw = str(entry.get(field) or "").strip()
        if not raw:
            continue
        keys.add(raw)
        keys.add(normalize_reference(raw))
        keys.add(slugify(raw))
    return [key for key in keys if key]


def register_claim_reference(reference_map: dict[str, str], entry: dict[str, Any], claim_id: str) -> None:
    for key in claim_reference_keys(entry):
        reference_map.setdefault(key, claim_id)
    reference_map.setdefault(normalize_reference(claim_id), claim_id)
    reference_map.setdefault(slugify(claim_id), claim_id)


def resolve_claim_links(raw_links: list[Any] | None, reference_map: dict[str, str]) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_links or []:
        text = str(raw).strip()
        if not text:
            continue
        candidates = [text, normalize_reference(text), slugify(text)]
        if text.startswith("claim."):
            candidates.insert(0, text)
        match = None
        for candidate in candidates:
            if candidate in reference_map:
                match = reference_map[candidate]
                break
        if match is None and text.startswith("claim."):
            match = text
        if match and match not in seen:
            seen.add(match)
            resolved.append(match)
    return resolved


# ── Reference resolution (evidence IDs) ──────────────────────────────────────
#
# The writer often produces claim/evidence link strings that are natural-language
# titles ("Transcript note: staffing reflection") rather than resolvable IDs.
# We mirror the claim-id resolution pattern: build a map from every stringified
# form of an evidence entry's title to the generated evidence ID, then rewrite
# incoming link arrays through that map. Unresolvable strings are dropped
# silently so the vault validator stays clean.

def evidence_reference_keys(entry: dict[str, Any]) -> list[str]:
    keys: set[str] = set()
    for field in ("title", "summary", "verbatim_excerpt"):
        raw = str(entry.get(field) or "").strip()
        if not raw:
            continue
        keys.add(raw)
        keys.add(normalize_reference(raw))
        keys.add(slugify(raw))
    return [key for key in keys if key]


def register_evidence_reference(reference_map: dict[str, str], entry: dict[str, Any], evidence_id: str) -> None:
    for key in evidence_reference_keys(entry):
        reference_map.setdefault(key, evidence_id)
    reference_map.setdefault(normalize_reference(evidence_id), evidence_id)
    reference_map.setdefault(slugify(evidence_id), evidence_id)


def resolve_evidence_links(raw_links: list[Any] | None, reference_map: dict[str, str]) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_links or []:
        text = str(raw).strip()
        if not text:
            continue
        candidates = [text, normalize_reference(text), slugify(text)]
        if text.startswith("evidence."):
            candidates.insert(0, text)
        match = None
        for candidate in candidates:
            if candidate in reference_map:
                match = reference_map[candidate]
                break
        if match is None and text.startswith("evidence."):
            match = text
        if match and match not in seen:
            seen.add(match)
            resolved.append(match)
    return resolved


# ── Shared utilities ──────────────────────────────────────────────────────────

def merge_links(*sources: Any) -> list[str]:
    """Flatten and deduplicate link sources for a record's `links` frontmatter field."""
    out: list[str] = []
    seen: set[str] = set()
    for src in sources:
        for item in listify(src):
            value = str(item).strip()
            if value and value not in seen:
                seen.add(value)
                out.append(value)
    return out


_DECISION_SUBJECT_STOPWORDS = {
    "a", "an", "and", "are", "be", "been", "being", "but", "by", "for", "from",
    "have", "has", "had", "i", "if", "in", "into", "is", "it", "its", "my",
    "of", "on", "or", "our", "so", "the", "their", "this", "that", "to", "was",
    "we", "will", "with", "you", "your", "changed", "change", "mind", "again",
    "instead", "back", "still", "now", "want", "wants", "wanting", "keep",
    "kept", "use", "used", "using", "directly",
}


def _decision_subject_tokens(text: str) -> set[str]:
    import re

    tokens: set[str] = set()
    for raw in re.findall(r"[a-z0-9][a-z0-9_-]+", normalize_text(text)):
        token = raw
        for suffix in ("ing", "ed", "es", "s"):
            if len(token) > len(suffix) + 2 and token.endswith(suffix):
                stem = token[: -len(suffix)]
                if len(stem) >= 3:
                    token = stem
                break
        if len(token) <= 2 or token in _DECISION_SUBJECT_STOPWORDS:
            continue
        tokens.add(token)
    return tokens


def _decision_subject_overlap(query: str, candidate: dict[str, Any]) -> bool:
    candidate_text = _record_text(candidate.get("title"), candidate.get("summary"))
    query_tokens = _decision_subject_tokens(query)
    candidate_tokens = _decision_subject_tokens(candidate_text)
    if not query_tokens or not candidate_tokens:
        return False
    return len(query_tokens & candidate_tokens) >= 2


def basis_or_default(entry: Any, default: str) -> str:
    """Pull per-record confidence_basis from the writer; fall back only when missing."""
    if isinstance(entry, dict):
        explicit = str(entry.get("confidence_basis") or "").strip()
        if explicit:
            return explicit
    return default


def _record_text(*values: Any) -> str:
    parts: list[str] = []
    for value in values:
        if isinstance(value, list):
            parts.extend(str(item) for item in value if str(item).strip())
        elif value not in (None, ""):
            parts.append(str(value))
    return " ".join(parts).strip()


def _load_records_by_type(vault: Path, folder: str, record_type: str) -> list[tuple[Path, dict[str, Any]]]:
    root = vault / folder
    if not root.exists():
        return []
    docs: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(root.glob("*.md")):
        try:
            doc = load_markdown(path)
        except Exception:
            continue
        if str(doc.frontmatter.get("type") or "") != record_type:
            continue
        docs.append((path, dict(doc.frontmatter)))
    return docs


def _update_frontmatter(path: Path, updates: dict[str, Any]) -> None:
    doc = load_markdown(path)
    fm = dict(doc.frontmatter)
    fm.update(updates)
    fm["updated"] = today_iso()
    write_markdown(path, fm, doc.body)


def disclosure_or_default(entry: Any, writer: dict[str, Any] | None = None) -> str:
    if isinstance(entry, dict):
        explicit = str(entry.get("disclosure") or "").strip()
        if explicit:
            return explicit
    if writer:
        frontmatter = writer.get("frontmatter")
        if isinstance(frontmatter, dict):
            explicit = str(frontmatter.get("disclosure") or "").strip()
            if explicit:
                return explicit
    return "private"


def index_created_record(vault: Path, record: CreatedRecord | None, conn: sqlite3.Connection | None) -> None:
    if conn is None or record is None or not record.created:
        return
    index_single_record(record.path, vault, conn)
    # Commit now, never at the end of the pipeline. `conn` is the capture's
    # long-lived index connection, and the first write on it opens a write
    # transaction that holds SQLite's single writer lock. The next record this
    # capture creates reserves its id (write_boundary._reserve_id) on a SECOND
    # connection and runs BEGIN IMMEDIATE, which then waits on this process's
    # own uncommitted transaction until the 30s busy timeout: "database is
    # locked", three retries, and every other writer stalled behind it.
    # Markdown is already on disk, so a per-record commit loses nothing; a
    # failure later in the capture leaves the index matching the vault.
    conn.commit()


# ── Domain inference ──────────────────────────────────────────────────────────

_RELATIONAL_TERMS = (
    "mom", "dad", "mother", "father", "wife", "husband", "spouse",
    "partner", "sister", "brother", "daughter", "son", "kid", "kids",
    "child", "children", "family", "parent", "co-parent", "ex",
)
_WORK_TERMS = (
    "manager", "boss", "team", "co-worker", "coworker", "colleague",
    "employee", "employer", "client", "customer", "vendor", "project",
    "meeting", "deadline", "salary", "promotion", "office", "work",
    "job", "career", "performance", "review", "contract", "hire",
    "fired", "layoff", "startup", "company", "business",
)


def _infer_domain(
    explicit: str | None,
    fallback: str,
    *,
    text: str | None = None,
    entity_names: list[str] | None = None,
) -> str:
    valid = set(STATE_TTLS.keys()) | {"cross_arena"}
    explicit_clean = (explicit or "").strip().lower()
    if explicit_clean in valid and explicit_clean != "cross_arena":
        return explicit_clean
    haystack_parts: list[str] = []
    if text:
        haystack_parts.append(text)
    if entity_names:
        haystack_parts.append(" ".join(entity_names))
    haystack = " ".join(haystack_parts).lower()
    if haystack:
        if any(term in haystack for term in _RELATIONAL_TERMS):
            return "relational"
        if any(term in haystack for term in _WORK_TERMS):
            return "work"
    if explicit_clean in valid:
        return explicit_clean
    return fallback


def _entity_canonical_names(writer: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for entry in writer.get("entities_to_create") or []:
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            if name:
                names.append(name)
    return names


_PRONOUN_RE = re.compile(r"\b(she|he|they|her|him|them)\b", re.IGNORECASE)


def _resolve_pronouns(summary: str, entity_names: list[str]) -> str:
    if not summary or not entity_names:
        return summary
    if len(entity_names) != 1:
        return summary
    name = entity_names[0]

    def repl(match: re.Match[str]) -> str:
        pronoun = match.group(0)
        start = match.start()
        prefix = summary[:start].rstrip()
        if prefix and not prefix.endswith((".", "!", "?")):
            return pronoun
        return name if pronoun[0].isupper() else name.lower()

    return _PRONOUN_RE.sub(repl, summary)


# ── Negation guard for decisions ──────────────────────────────────────────────

_NEGATION_PREFIXES = (
    "i have not", "i haven't", "i hadn't", "i did not", "i didn't",
    "i am not", "i'm not", "i was not", "i wasn't",
    "not sure", "not decided", "haven't decided", "haven't done",
    "did not", "didn't", "has not", "hasn't",
    "no decision", "not yet", "i've not",
    # Pronoun-stripped forms (writer often drops "I" from decision titles)
    "have not", "had not", "not done", "not completed",
)


def _is_negated_decision(title: str, summary: str) -> bool:
    combined = f"{title} {summary}".lower()
    return any(phrase in combined for phrase in _NEGATION_PREFIXES)


# ── Shared fanout: open loops ─────────────────────────────────────────────────

def sanitized_task_fields(entry: dict[str, Any], vault: Path | None = None) -> dict[str, Any]:
    """WO-ADJUTANT writer v2: extract the optional `task` object from a
    writer-emitted loop. The asymmetry rules the calibration (ratified
    2026-07-24): a false tasking costs a wrong verdict, a missed tasking
    costs the owner one command — so ANY malformed field drops the whole
    task and the loop is created plain. The drop is logged, never silent."""
    from .adjutant_common import TASK_KINDS

    task = entry.get("task")
    if not isinstance(task, dict) or not task:
        return {}
    # A writer-proposed `scope` is dropped on the floor, deliberately and
    # without apology. The delegation axis is owner-assigned only: a model
    # inferring areas of responsibility is precisely how intent.md came to
    # declare eight scopes that matched zero records. The task fields below
    # decide *what* the work is; only the owner decides what authority it
    # runs under (lisan/tools/scope.py rule 2). Note the drop so a prompt
    # that starts emitting scopes is visible rather than silently ignored.
    if task.get("scope") or entry.get("scope"):
        if vault is not None:
            log_error(
                vault,
                "fanout.open_loop.scope_ignored",
                ValueError("writer proposed a delegation scope; dropped (owner-assigned only)"),
            )
    kind = str(task.get("task_kind") or "").strip()
    payload = task.get("task_payload")
    due = str(task.get("due") or "").strip()
    problems = []
    if kind not in TASK_KINDS:
        problems.append(f"task_kind {kind!r} not in {sorted(TASK_KINDS)}")
    if payload is not None and not isinstance(payload, dict):
        problems.append("task_payload is not an object")
    if due:
        try:
            date.fromisoformat(due)
        except ValueError:
            problems.append(f"due {due!r} is not an ISO date")
    if problems:
        if vault is not None:
            log_error(vault, "fanout.open_loop.task_dropped", ValueError("; ".join(problems)))
        return {}
    fields: dict[str, Any] = {
        "task_kind": kind,
        "task_payload": payload if isinstance(payload, dict) else {},
        "execute_asap": bool(task.get("execute_asap", False)),
    }
    if due:
        fields["due"] = due
    return fields


def sanitized_execution_steps(entry: dict[str, Any], vault: Path | None = None) -> list[dict[str, Any]]:
    """Same asymmetry for decision steps: each malformed step is dropped
    (logged); a decision whose steps all drop is created plain."""
    from .adjutant_common import TASK_KINDS

    steps = entry.get("execution_steps")
    if not isinstance(steps, list):
        return []
    kept: list[dict[str, Any]] = []
    dropped = []
    for index, step in enumerate(steps):
        if (
            isinstance(step, dict)
            and str(step.get("step") or "").strip()
            and str(step.get("task_kind") or "") in TASK_KINDS
            and (step.get("task_payload") is None or isinstance(step.get("task_payload"), dict))
        ):
            kept.append(
                {
                    "step": str(step["step"]).strip(),
                    "task_kind": str(step["task_kind"]),
                    "task_payload": step.get("task_payload") or {},
                    "status": "pending",
                }
            )
        else:
            dropped.append(index)
    if dropped and vault is not None:
        log_error(vault, "fanout.decision.steps_dropped", ValueError(f"malformed execution_steps at {dropped}"))
    return kept


def fanout_open_loops(
    vault: Path,
    writer: dict[str, Any],
    draft_rel: str,
    source_text: str = "",
    index_conn: sqlite3.Connection | None = None,
) -> None:
    """Materialize open loops immediately — open loops are always capture_now per spec.

    Skips any loop whose `owner` is not the user. The writer prompt asks for
    explicit ownership; this filter is a backstop so other people's pending
    questions never become user-owned todos.
    """
    loops = list(writer.get("open_loops_to_create") or [])
    if not loops:
        loops = _open_loop_from_top_level(writer)
    entity_names = _entity_canonical_names(writer)
    for loop in loops:
        if not isinstance(loop, dict):
            continue
        title = str(loop.get("title") or "").strip()
        next_action = str(loop.get("next_action") or "").strip()
        summary = str(loop.get("summary") or "").strip()
        priority = str(loop.get("priority") or "medium").strip()
        owner = str(loop.get("owner") or "user").strip().lower()
        explicit_domain = str(loop.get("domain", loop.get("arena")) or "").strip()
        domain = _infer_domain(
            explicit_domain,
            fallback="cross_arena",
            text=f"{title} {summary} {next_action}",
            entity_names=entity_names,
        )
        if not title or not next_action:
            continue
        # The principal-name pass rewrites the owner's name to the token, so a
        # loop the writer attributed to the owner by name arrives as
        # "{{principal}}" — that is the user, not someone else.
        if owner not in {"user", "self", "me", "", "{{principal}}"}:
            continue
        if priority not in ("low", "medium", "high"):
            priority = "medium"
        try:
            created = new_open_loop(
                vault=vault,
                title=title,
                domain_primary=domain,
                summary=summary or title,
                next_action=next_action,
                priority=priority,
                confidence="low",
                confidence_basis=basis_or_default(loop, "Auto-extracted from conversation"),
                disclosure=disclosure_or_default(loop, writer),
                links=merge_links(loop.get("linked_claims"), loop.get("linked_episodes"), [draft_rel]),
                **sanitized_task_fields(loop, vault),
            )
            index_created_record(vault, created, index_conn)
        except FileExistsError:
            pass
        except Exception as exc:
            log_error(vault, "fanout.open_loop", exc)


def _open_loop_from_top_level(writer: dict[str, Any]) -> list[dict[str, Any]]:
    """writer_open_loop_v1 describes the loop at top level (record_type,
    summary, frontmatter.next_action, sections.next_action) and never emits
    open_loops_to_create, so a turn routed to the open-loop writer produced
    no loop at all. Synthesize the one loop it describes — the same fallback
    fanout_decisions has always had."""
    if str(writer.get("record_type") or "").strip().lower() != "open_loop":
        return []
    summary = str(writer.get("summary") or "").strip()
    raw_fm = writer.get("frontmatter")
    fm: dict[str, Any] = raw_fm if isinstance(raw_fm, dict) else {}
    raw_sections = writer.get("sections")
    sections: dict[str, Any] = raw_sections if isinstance(raw_sections, dict) else {}
    next_action = str(fm.get("next_action") or sections.get("next_action") or "").strip()
    if not summary or not next_action:
        return []
    return [{
        "title": summary,
        "summary": str(sections.get("open_loop") or summary).strip(),
        "next_action": next_action,
        "priority": fm.get("priority") or "medium",
        "owner": fm.get("owner") or "user",
        "domain": fm.get("domain_primary") or fm.get("domain") or "",
        "confidence_basis": fm.get("confidence_basis"),
        "blocked_by": fm.get("blocked_by"),
    }]


# ── Shared fanout: knowledge ──────────────────────────────────────────────────

def fanout_knowledge(
    vault: Path,
    writer: dict[str, Any],
    draft_rel: str | None = None,
    index_conn: sqlite3.Connection | None = None,
) -> Path | None:
    """A turn routed to writer_knowledge_v1 used to produce a draft and an
    episode but never a knowledge record — there was no knowledge fanout.

    Knowledge is mutable reference material: a second capture on the same
    subject appends a dated update to the existing record instead of being
    dropped (never lose data in the name of tidiness)."""
    from .record_factory import KNOWLEDGE_DIRS, new_knowledge

    if str(writer.get("record_type") or "").strip().lower() != "knowledge":
        return None
    summary = str(writer.get("summary") or "").strip()
    raw_sections = writer.get("sections")
    sections: dict[str, Any] = raw_sections if isinstance(raw_sections, dict) else {}
    content = str(sections.get("knowledge") or "").strip()
    if not summary or not content:
        return None
    raw_fm = writer.get("frontmatter")
    fm: dict[str, Any] = raw_fm if isinstance(raw_fm, dict) else {}
    category = str(fm.get("category") or writer.get("category") or "frameworks").strip().lower()
    if category not in KNOWLEDGE_DIRS:
        category = "frameworks"
    significance = str(writer.get("significance") or fm.get("significance") or "low")
    if significance not in {"low", "medium", "high"}:
        significance = "low"
    confidence = str(fm.get("confidence") or "medium")
    if confidence not in {"low", "medium", "high"}:
        confidence = "medium"
    try:
        created = new_knowledge(
            vault,
            summary,
            category=category,
            significance=significance,
            summary=summary,
            confidence=confidence,
            confidence_basis=str(fm.get("confidence_basis") or "Stated by the owner in conversation"),
            links=merge_links(fm.get("links"), [draft_rel] if draft_rel else []),
            source_ref=draft_rel,
            body=content,
        )
        index_created_record(vault, created, index_conn)
        return created.path
    except FileExistsError as exc:
        path = Path(str(exc.args[0])) if exc.args else None
        if path is None or not path.exists():
            return None
        try:
            doc = load_markdown(path)
            today = today_iso()
            if content in doc.body:
                return path
            fm_existing = dict(doc.frontmatter)
            fm_existing["updated"] = today
            fm_existing["links"] = merge_links(fm_existing.get("links"), [draft_rel] if draft_rel else [])
            body = doc.body.rstrip() + f"\n\n## Update {today}\n\n{content}\n"
            write_markdown(path, fm_existing, body)
            if index_conn is not None:
                index_single_record(path, vault, index_conn)
                index_conn.commit()
            return path
        except Exception as inner:
            log_error(vault, "fanout.knowledge.update", inner)
            return None
    except Exception as exc:
        log_error(vault, "fanout.knowledge", exc)
        return None


_OPEN_LOOP_COMPLETION_MARKERS = (
    "done",
    "finished",
    "completed",
    "closed",
    "resolved",
    "taken care of",
    "took care of",
    "sent",
    "emailed",
    "told",
    "informed",
    "called",
    "updated",
    "handled",
    "separated",
    "reconciled",
    "fixed",
)
# Whole words only: substring matching closed loops on "present" (sent),
# "abandoned" (done), "recalled" (called).
_COMPLETION_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(m) for m in _OPEN_LOOP_COMPLETION_MARKERS) + r")\b"
)
# Owner-calibrated reference threshold (pinned by the synonym-closure test).
LOOP_CLOSE_MIN_CONFIDENCE = 0.35


def _looks_like_completion(text: str) -> bool:
    return bool(_COMPLETION_RE.search(normalize_text(text)))


def close_completed_open_loops(
    vault: Path,
    source_text: str,
    *,
    draft_rel: str,
    index_conn: sqlite3.Connection | None = None,
) -> Path | None:
    """Resolve the one active open loop this turn says is finished.

    Called only behind the skeptic gate. Never raises: a failure to close a
    loop must not abort the rest of a capture (it used to sit outside every
    try, so a lock timeout here escaped the whole pipeline). The closed loop
    is reindexed at once instead of showing "active" until the nightly
    rebuild."""
    try:
        return _close_matching_open_loops(vault, source_text, draft_rel=draft_rel, index_conn=index_conn)
    except Exception as exc:
        log_error(vault, "fanout.close_open_loops", exc)
        return None


def _close_matching_open_loops(
    vault: Path, source_text: str, *, draft_rel: str, index_conn: sqlite3.Connection | None = None,
) -> Path | None:
    if not source_text or not _looks_like_completion(source_text):
        return None
    candidates = []
    for path, fm in _load_records_by_type(vault, "open_loops", "open_loop"):
        if str(fm.get("status") or "") != "active":
            continue
        text = _record_text(fm.get("summary"), fm.get("next_action"), fm.get("title"), fm.get("owner"), fm.get("blocked_by"))
        candidates.append({"path": path, "id": fm.get("id"), "summary": text, "title": fm.get("title"), "next_action": fm.get("next_action"), "owner": fm.get("owner")})
    if not candidates:
        return None
    result = resolve_reference(source_text, candidates)
    if result.candidate is None or result.confidence < LOOP_CLOSE_MIN_CONFIDENCE:
        return None
    path = Path(str(result.candidate["path"]))
    resolved_note = f"Resolved by {draft_rel}"
    _update_frontmatter(
        path,
        {
            "status": "resolved",
            "resolved_by": draft_rel,
            "resolved_note": resolved_note,
            "resolved_at": today_iso(),
            "links": merge_links(load_markdown(path).frontmatter.get("links"), [draft_rel]),
        },
    )
    if index_conn is not None:
        index_single_record(path, vault, index_conn)
        index_conn.commit()
    return path


# ── Shared fanout: decisions ──────────────────────────────────────────────────

def fanout_decisions(
    vault: Path,
    writer: dict[str, Any],
    draft_rel: str | None = None,
    source_text: str = "",
    index_conn: sqlite3.Connection | None = None,
) -> None:
    decisions = list(writer.get("decisions_to_create") or [])
    entity_names = _entity_canonical_names(writer)
    # Extraction fallback: when the writer emits record_type=decision at top level
    # with no decisions_to_create list, synthesize from the summary.
    if not decisions and str(writer.get("record_type") or "").strip().lower() == "decision":
        summary = str(writer.get("summary") or "").strip()
        if summary:
            _raw_fm = writer.get("frontmatter")
            frontmatter: dict[str, Any] = _raw_fm if isinstance(_raw_fm, dict) else {}
            decisions = [{
                "title": summary,
                "summary": summary,
                "domain": frontmatter.get("domain_primary") or frontmatter.get("domain") or "cross_arena",
                "significance": writer.get("significance") or "medium",
                "alternatives_considered": listify(frontmatter.get("alternatives_considered")),
                "revisit_conditions": listify(frontmatter.get("revisit_conditions")),
                "confidence_basis": frontmatter.get("confidence_basis"),
                "linked_episodes": listify(frontmatter.get("linked_episodes")),
                "linked_claims": listify(frontmatter.get("linked_claims")),
            }]
    for entry in decisions:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        summary = str(entry.get("summary") or "").strip()
        if not title or not summary:
            continue
        if _is_negated_decision(title, summary):
            continue
        domain = _infer_domain(
            str(entry.get("domain", entry.get("arena")) or ""),
            fallback="cross_arena",
            text=f"{title} {summary}",
            entity_names=entity_names,
        )
        significance = str(entry.get("significance") or "low").strip()
        alternatives = listify(entry.get("alternatives_considered"))
        revisit = listify(entry.get("revisit_conditions"))
        if significance not in ("low", "medium", "high"):
            significance = "low"
        reconciliation = _supersede_matching_decisions(
            vault=vault,
            title=title,
            summary=summary,
            source_text=source_text or str(writer.get("summary") or ""),
            draft_rel=draft_rel,
        )
        if reconciliation.get("skip_create"):
            continue
        supersedes = list(reconciliation.get("supersedes") or [])
        try:
            created = new_decision(
                vault=vault,
                title=title,
                domain_primary=domain,
                summary=summary,
                significance=significance,
                confidence="low",
                confidence_basis=basis_or_default(entry, "Auto-extracted from conversation"),
                alternatives_considered=alternatives,
                revisit_conditions=revisit,
                supersedes=supersedes,
                execution_steps=sanitized_execution_steps(entry, vault) or None,
                disclosure=disclosure_or_default(entry, writer),
                links=merge_links(
                    entry.get("linked_claims"),
                    entry.get("linked_episodes"),
                    [draft_rel] if draft_rel else [],
                    supersedes,
                ),
            )
            index_created_record(vault, created, index_conn)
        except FileExistsError:
            pass
        except Exception as exc:
            log_error(vault, "fanout.decision", exc)


_DECISION_REVERSAL_MARKERS = (
    "changed my mind",
    "change my mind",
    "instead",
    "switch to",
    "switched to",
    "no longer",
    "won't",
    "will not",
    "not anymore",
    "replace",
    "replacing",
    "reverse",
    "revise",
    "update the decision",
)


def _looks_like_decision_reversal(text: str) -> bool:
    lowered = normalize_text(text)
    return any(marker in lowered for marker in _DECISION_REVERSAL_MARKERS)


_DECISION_REINSTATEMENT_MARKERS = (
    "going back to",
    "reverting to",
    "back to",
    "like i originally",
    "as i first",
    "as i originally",
    "originally said",
)


def _looks_like_reinstatement(text: str) -> bool:
    lowered = normalize_text(text)
    return any(marker in lowered for marker in _DECISION_REINSTATEMENT_MARKERS)


def _supersede_matching_decisions(
    *,
    vault: Path,
    title: str,
    summary: str,
    source_text: str,
    draft_rel: str | None = None,
) -> dict[str, Any]:
    query = f"{title} {summary}".strip()
    stance_text = f"{title} {summary} {source_text}".strip()
    if not (_looks_like_decision_reversal(stance_text) or _looks_like_reinstatement(stance_text)):
        return {"supersedes": [], "skip_create": False}
    candidates = []
    for path, fm in _load_records_by_type(vault, "decisions", "decision"):
        if str(fm.get("status") or "") != "active":
            continue
        candidate_summary = _record_text(fm.get("title"), fm.get("summary"))
        candidates.append(
            {
                "path": path,
                "id": fm.get("id"),
                "title": fm.get("title"),
                "summary": candidate_summary,
                "links": fm.get("links"),
            }
        )
    if not candidates:
        return {"supersedes": [], "skip_create": False}
    logger = get_logger(vault)
    active_matches: list[tuple[float, dict[str, Any]]] = []
    for candidate in candidates:
        result = resolve_reference(query, [candidate])
        if result.candidate is None or result.confidence < 0.35:
            continue
        if result.semantic < 0.55 or result.lexical < 0.30:
            continue
        if not _decision_subject_overlap(query, candidate):
            continue
        active_matches.append((result.confidence, candidate))
    active_matches.sort(key=lambda item: (-item[0], str(item[1].get("id") or ""), str(item[1].get("path") or "")))
    active_matches = active_matches[:3]

    reinstated_candidate: dict[str, Any] | None = None
    if _looks_like_reinstatement(stance_text):
        superseded_candidates = []
        for path, fm in _load_records_by_type(vault, "decisions", "decision"):
            if str(fm.get("status") or "") != "superseded":
                continue
            candidate_summary = _record_text(fm.get("title"), fm.get("summary"), fm.get("links"), fm.get("alternatives_considered"))
            superseded_candidates.append(
                {
                    "path": path,
                    "id": fm.get("id"),
                    "title": fm.get("summary") or fm.get("title"),
                    "summary": candidate_summary,
                    "links": fm.get("links"),
                }
            )
        reinstated_matches: list[tuple[float, dict[str, Any]]] = []
        for candidate in superseded_candidates:
            result = resolve_reference(query, [candidate])
            if result.candidate is None or result.confidence < 0.35:
                continue
            if result.semantic < 0.55 or result.lexical < 0.30:
                continue
            if not _decision_subject_overlap(query, candidate):
                continue
            reinstated_matches.append((result.confidence, candidate))
        reinstated_matches.sort(key=lambda item: (-item[0], str(item[1].get("id") or ""), str(item[1].get("path") or "")))
        if reinstated_matches:
            reinstated_candidate = reinstated_matches[0][1]

    superseded_ids: list[str] = []
    if reinstated_candidate is not None:
        reinstated_path = Path(str(reinstated_candidate["path"]))
        reinstated_id = str(reinstated_candidate.get("id") or reinstated_path.stem)
        _update_frontmatter(
            reinstated_path,
            {
                "status": "active",
                "superseded_by": "",
                "links": merge_links(
                    load_markdown(reinstated_path).frontmatter.get("links"),
                    [item for item in (draft_rel, f"decision.{slugify(title)}") if item],
                ),
            },
        )
        logger.info(f"fanout.decision.reinstate | restored={reinstated_id}")
        for _, candidate in active_matches:
            path = Path(str(candidate["path"]))
            candidate_id = str(candidate.get("id") or path.stem)
            if candidate_id == reinstated_id:
                continue
            _update_frontmatter(
                path,
                {
                    "status": "superseded",
                    "superseded_by": reinstated_id,
                    "links": merge_links(load_markdown(path).frontmatter.get("links"), [reinstated_id]),
                },
            )
            superseded_ids.append(candidate_id)
            logger.info(f"fanout.decision.supersede | {candidate_id} -> {reinstated_id}")
        return {"supersedes": superseded_ids, "reinstated": reinstated_id, "skip_create": True}

    if not active_matches:
        return {"supersedes": [], "skip_create": False}
    superseder_id = f"decision.{slugify(title)}"
    for _, candidate in active_matches:
        path = Path(str(candidate["path"]))
        candidate_id = str(candidate.get("id") or path.stem)
        _update_frontmatter(
            path,
            {
                "status": "superseded",
                "superseded_by": superseder_id,
                "links": merge_links(load_markdown(path).frontmatter.get("links"), [superseder_id]),
            },
        )
        superseded_ids.append(candidate_id)
        logger.info(f"fanout.decision.supersede | {candidate_id} -> {superseder_id}")
    return {"supersedes": superseded_ids, "skip_create": False}


# ── Shared fanout: evidence ───────────────────────────────────────────────────

@dataclass(frozen=True)
class _PendingEvidenceLinks:
    path: Path
    evidence_id: str
    entry_index: int
    claims: tuple[str, ...]
    episodes: tuple[str, ...]


def _capture_record_date(draft_rel: str) -> str | None:
    # Both capture entry points create dated draft filenames. Replaying a
    # batch after midnight uses its original date, not the retry date.
    try:
        return date.fromisoformat(Path(draft_rel).name[:10]).isoformat()
    except ValueError:
        return None


def _graph_references_by_type(
    values: Any, vault: Path, refs: ReferenceIndex, target_type: str,
) -> tuple[list[str], list[str]]:
    resolved: list[str] = []
    pending: list[str] = []
    for raw in listify(values):
        target = resolve_graph_reference(raw, vault, refs).target
        if target.startswith(f"{target_type}.") and target in refs.ids:
            if target not in resolved:
                resolved.append(target)
        elif raw not in pending:
            pending.append(raw)
    return resolved, pending


def fanout_evidence(
    vault: Path,
    writer: dict[str, Any],
    transcript_path: Path,
    draft_rel: str,
    index_conn: sqlite3.Connection | None = None,
    *,
    pending: list[_PendingEvidenceLinks] | None = None,
) -> dict[str, str]:
    """Create evidence records and return a title→evidence_id map.

    Evidence is materialized BEFORE claims so the claim-creation step can
    resolve `supporting_evidence` strings expressed as evidence titles.
    """
    evidence_items = writer.get("evidence_to_create") or []
    if not evidence_items:
        return {}
    refs = build_reference_index(vault)
    transcript_rel = str(transcript_path.relative_to(vault))
    entity_names = _entity_canonical_names(writer)
    evidence_id_map: dict[str, str] = {}
    for entry_index, entry in enumerate(evidence_items):
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or entry.get("summary") or "").strip()
        if not title:
            continue
        arena = _infer_domain(
            str(entry.get("arena") or ""),
            fallback="cross_arena",
            text=f"{title} {entry.get('summary') or ''}",
            entity_names=entity_names,
        )
        claim_ids, pending_claims = _graph_references_by_type(entry.get("linked_claims"), vault, refs, "claim")
        episode_ids, pending_episodes = _graph_references_by_type(entry.get("linked_episodes"), vault, refs, "episode")
        artifact_ref = str(entry.get("artifact_ref") or transcript_rel)
        artifact_ids, _ = canonicalize_references([artifact_ref], vault, refs)
        try:
            created = new_evidence(
                vault=vault,
                title=title,
                source_type=str(entry.get("source_type") or "manual_note").strip(),
                source_uri=str(entry.get("source_uri") or transcript_rel),
                artifact_ref=artifact_ref,
                record_date=_capture_record_date(draft_rel),
                graph_artifact_ids=artifact_ids,
                source_draft=draft_rel or None,
                source_draft_entry=entry_index,
                artifact_hash=str(entry.get("artifact_hash") or "").strip() or None,
                timestamp_of_artifact=str(entry.get("timestamp_of_artifact") or "").strip() or None,
                actors=listify(entry.get("actors")),
                arena=arena,
                sensitivity=str(entry.get("sensitivity") or "low").strip(),
                reliability=str(entry.get("reliability") or "medium").strip(),
                summary=str(entry.get("summary") or title),
                observed_facts=listify(entry.get("observed_facts")),
                verbatim_excerpt=str(entry.get("verbatim_excerpt") or "").strip() or None,
                linked_claims=claim_ids,
                linked_episodes=episode_ids,
                confidence_basis=basis_or_default(entry, "Auto-extracted from conversation"),
                disclosure=disclosure_or_default(entry, writer),
            )
        except FileExistsError as exc:
            # Same-path collision on another draft isn't a retry. Never
            # attach that record to this capture's claims.
            if not draft_rel or not exc.args or not isinstance(exc.args[0], Path):
                continue
            created = CreatedRecord(path=exc.args[0], created=False)
        except Exception as exc:
            log_error(vault, "fanout.evidence", exc)
            continue
        try:
            evidence_doc = load_markdown(created.path)
            fm = evidence_doc.frontmatter
            if not created.created and (
                fm.get("type") != "evidence"
                or fm.get("source_draft") != draft_rel
                or fm.get("source_draft_entry") != entry_index
            ):
                continue
            evidence_id = str(fm.get("id") or "")
            if evidence_id:
                register_evidence_reference(evidence_id_map, entry, evidence_id)
                if pending is not None:
                    # On a same-draft retry also include newly resolvable
                    # references; the original record may predate the target.
                    retry_claims = [*claim_ids, *pending_claims] if not created.created else pending_claims
                    retry_episodes = [*episode_ids, *pending_episodes] if not created.created else pending_episodes
                    if retry_claims or retry_episodes:
                        pending.append(_PendingEvidenceLinks(
                            created.path, evidence_id, entry_index, tuple(retry_claims), tuple(retry_episodes),
                        ))
            index_created_record(vault, created, index_conn)
        except Exception as exc:
            log_error(vault, "fanout.evidence.index", exc)
    return evidence_id_map


def _ambiguous_claim_reference_keys(writer: dict[str, Any]) -> set[str]:
    keys: dict[str, set[str]] = {}
    for entry in writer.get("claims_to_create") or []:
        if not isinstance(entry, dict):
            continue
        text = normalize_reference(entry.get("claim_text") or entry.get("summary") or "")
        if text:
            for key in claim_reference_keys(entry):
                keys.setdefault(key, set()).add(text)
    return {key for key, texts in keys.items() if len(texts) > 1}


def fanout_evidence_and_claims(
    vault: Path,
    writer: dict[str, Any],
    transcript_path: Path,
    draft_rel: str,
    *,
    db_path: Path | None = None,
    index_conn: sqlite3.Connection | None = None,
) -> dict[str, str]:
    """Create each side once, then reconcile forward references in this draft."""
    pending: list[_PendingEvidenceLinks] = []
    evidence_ids = fanout_evidence(vault, writer, transcript_path, draft_rel, index_conn, pending=pending)
    claim_ids = fanout_claims(vault, writer, draft_rel, db_path, evidence_ids, index_conn)
    if pending:
        _reconcile_evidence_links(vault, writer, draft_rel, pending, claim_ids, index_conn)
    return claim_ids


def _reconcile_evidence_links(
    vault: Path,
    writer: dict[str, Any],
    draft_rel: str,
    pending: list[_PendingEvidenceLinks],
    claim_ids: dict[str, str],
    index_conn: sqlite3.Connection | None,
) -> None:
    refs = build_reference_index(vault)
    ambiguous_keys = _ambiguous_claim_reference_keys(writer)
    unresolved = []
    for item in pending:
        claim_targets: list[str] = []
        outstanding = 0
        for raw in item.claims:
            text = " ".join(raw.split())
            filename = raw.rsplit("/", 1)[-1]
            ambiguous = (
                bool({raw, normalize_reference(raw), slugify(raw)} & ambiguous_keys)
                or len(refs.by_claim_text.get(text, ())) > 1
                or (filename.endswith(".md") and len(refs.by_basename.get(filename, ())) > 1)
            )
            targets, _ = _graph_references_by_type([raw], vault, refs, "claim")
            if not targets and ambiguous:
                targets = []
            elif not targets:
                targets = [
                    target for target in resolve_claim_links([raw], claim_ids)
                    if target.startswith("claim.") and target in refs.ids
                ]
            if targets:
                claim_targets.extend(targets)
            else:
                outstanding += 1
        episode_targets, unresolved_episodes = _graph_references_by_type(item.episodes, vault, refs, "episode")
        if outstanding or unresolved_episodes:
            unresolved.append({
                "evidence_id": item.evidence_id,
                "writer_entry": item.entry_index,
                "claims": outstanding,
                "episodes": len(unresolved_episodes),
            })
        if not (claim_targets or episode_targets):
            continue
        try:
            doc = load_markdown(item.path)
            fm = dict(doc.frontmatter)
            if (
                fm.get("id") != item.evidence_id
                or fm.get("source_draft") != draft_rel
                or fm.get("source_draft_entry") != item.entry_index
            ):
                continue
            resolved_claims = merge_links(fm.get("linked_claims"), claim_targets)
            resolved_episodes = merge_links(fm.get("linked_episodes"), episode_targets)
            links = merge_links(fm.get("links"), resolved_claims, resolved_episodes)
            if (resolved_claims, resolved_episodes, links) != (
                fm.get("linked_claims"), fm.get("linked_episodes"), fm.get("links"),
            ):
                fm.update(linked_claims=resolved_claims, linked_episodes=resolved_episodes, links=links)
                write_markdown(item.path, fm, doc.body)
            # Re-index also on a no-op retry, to recover a prior index failure.
            index_created_record(vault, CreatedRecord(path=item.path, created=True), index_conn)
        except Exception as exc:
            get_logger(vault).warning("fanout.evidence reconciliation failed (%s)", type(exc).__name__)
            unresolved.append({"evidence_id": item.evidence_id, "writer_entry": item.entry_index, "write_failed": True})
    # Keep raw proposals only in the draft's existing Writer JSON; the
    # review marker identifies the evidence and corresponding entry in it.
    draft_path = vault / draft_rel
    if draft_rel and draft_path.is_file():
        doc = load_markdown(draft_path)
        fm = dict(doc.frontmatter)
        if not fm or fm.get("type") != "draft":
            return
        if unresolved != (fm.get("pending_evidence_graph_references") or []):
            if unresolved:
                fm["pending_evidence_graph_references"] = unresolved
            else:
                fm.pop("pending_evidence_graph_references", None)
            write_markdown(draft_path, fm, doc.body)


# ── Shared fanout: claims ─────────────────────────────────────────────────────

def fanout_claims(
    vault: Path,
    writer: dict[str, Any],
    draft_rel: str,
    db_path: Path | None = None,
    evidence_id_map: dict[str, str] | None = None,
    index_conn: sqlite3.Connection | None = None,
) -> dict[str, str]:
    claims = writer.get("claims_to_create") or []
    claim_id_map: dict[str, str] = {}
    entity_names = _entity_canonical_names(writer)
    for entry in claims:
        if not isinstance(entry, dict):
            continue
        claim_text = str(entry.get("claim_text") or entry.get("summary") or "").strip()
        if not claim_text:
            continue
        try:
            confidence = float(entry.get("confidence", 0.5))
        except (TypeError, ValueError):
            confidence = 0.5
        arena = _infer_domain(
            str(entry.get("arena") or ""),
            fallback="cross_arena",
            text=claim_text,
            entity_names=entity_names,
        )
        # Rewrite writer-supplied evidence titles into evidence IDs so claim
        # links resolve under validation. Keep ONLY entries that
        # resolve to a real evidence ID (or are already an `evidence.` id);
        # unresolvable natural-language prose is dropped rather than stored as a
        # dangling link target ("Mara's statement", "user_reported_context",
        # "Bram's recent actions"). The previous `or listify(...)` fallback
        # re-introduced that prose whenever nothing resolved — the bug this fixes.
        supporting = resolve_evidence_links(
            listify(entry.get("supporting_evidence")), evidence_id_map or {},
        )
        contradicting = resolve_evidence_links(
            listify(entry.get("contradicting_evidence")), evidence_id_map or {},
        )
        try:
            created = new_claim(
                vault=vault,
                claim_text=claim_text,
                record_date=_capture_record_date(draft_rel),
                claim_class=str(entry.get("claim_class") or "interpretation").strip(),
                owner=str(entry.get("owner") or "user").strip(),
                status=str(entry.get("status") or "active").strip(),
                confidence=confidence,
                supporting_evidence=supporting,
                contradicting_evidence=contradicting,
                linked_patterns=listify(entry.get("linked_patterns")),
                first_seen=str(entry.get("first_seen") or "").strip() or None,
                last_reviewed=str(entry.get("last_reviewed") or "").strip() or None,
                review_notes=str(entry.get("review_notes") or "").strip(),
                arena=arena,
                privacy=str(entry.get("privacy") or "personal").strip(),
                disclosure=disclosure_or_default(entry, writer),
                significance=str(entry.get("significance") or "low").strip(),
                summary=str(entry.get("summary") or claim_text[:120]),
                confidence_basis=basis_or_default(
                    entry, "Claim confidence assessed from supporting and contradicting evidence",
                ),
            )
            claim_doc = load_markdown(created.path)
            claim_id = str(claim_doc.frontmatter.get("id") or "")
            if claim_id:
                register_claim_reference(claim_id_map, entry, claim_id)
                _link_claim_to_draft(vault=vault, claim_id=claim_id, draft_rel=draft_rel)
                index_created_record(vault, created, index_conn)
        except FileExistsError as exc:
            # Register exact same-day claims on retry, but never overwrite a
            # slug collision or assume it represented this claim text.
            if exc.args and isinstance(exc.args[0], Path):
                try:
                    fm = load_markdown(exc.args[0]).frontmatter
                    existing_id = str(fm.get("id") or "")
                    if fm.get("type") == "claim" and fm.get("claim_text") == claim_text and existing_id:
                        register_claim_reference(claim_id_map, entry, existing_id)
                except Exception as read_error:
                    log_error(vault, "fanout.claim.retry", read_error)
        except Exception as exc:
            log_error(vault, "fanout.claim", exc)
    return claim_id_map


def _link_claim_to_draft(*, vault: Path, claim_id: str, draft_rel: str) -> None:
    """Ensure the claim's `links` frontmatter records the draft origin."""
    if not draft_rel:
        return
    try:
        for path in (vault / "claims").glob("*.md"):
            try:
                doc = load_markdown(path)
            except Exception:
                continue
            if str(doc.frontmatter.get("id") or "") != claim_id:
                continue
            fm = dict(doc.frontmatter)
            fm["links"] = merge_links(fm.get("links"), [draft_rel])
            write_markdown(path, fm, doc.body)
            return
    except Exception as exc:
        log_error(vault, "fanout.claim.link", exc)


# ── Shared fanout: state updates ──────────────────────────────────────────────

def fanout_state_updates(
    vault: Path,
    writer: dict[str, Any],
    draft_rel: str | None = None,
    index_conn: sqlite3.Connection | None = None,
) -> None:
    updates = writer.get("state_updates") or []
    entity_names = _entity_canonical_names(writer)
    for update in updates:
        if not isinstance(update, dict):
            continue
        raw_category = update.get("category", update.get("arena"))
        summary = str(update.get("summary") or "").strip()
        confidence = str(update.get("confidence") or "low").strip()
        inferred = _infer_domain(
            str(raw_category or ""),
            fallback="",
            text=summary,
            entity_names=entity_names,
        )
        state_category = normalize_state_category(inferred or raw_category, summary=summary)
        if not state_category or not summary or state_category not in STATE_TTLS:
            continue
        if confidence not in ("low", "medium", "high"):
            confidence = "low"
        summary = _resolve_pronouns(summary, entity_names)
        sources: list[Any] = [draft_rel] if draft_rel else []
        try:
            created = upsert_state(
                vault=vault,
                state_category=state_category,
                summary=summary,
                confidence=confidence,
                confidence_basis=basis_or_default(update, "Auto-extracted from conversation"),
                sources=merge_links(update.get("sources"), sources),
                disclosure=disclosure_or_default(update, writer),
            )
            index_created_record(vault, created, index_conn)
        except Exception as exc:
            log_error(vault, "fanout.state_update", exc)
