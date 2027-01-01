from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from ..config import load_config
from ..frontmatter import FrontmatterError, load_markdown
from ..paths import sqlite_path, vault_root
from ..providers.embeddings import EmbeddingProvider
from ..utils import listify
from .common import iter_markdown_files
from .db import connect as _db_connect
from .domain_fields import normalize_domain_fields
from .epistemic import (
    normalize_claim_frontmatter,
    normalize_evidence_frontmatter,
    normalize_skeptical_review_frontmatter,
)
from .ingest import ensure_ingestion_manifest_table
from .ingest_batches import ensure_ingestion_batches_table
from .jobs import ensure_jobs_table
from .scope import record_scope
from .vector_store import clear_index_cache, load_index, write_embeddings

# How many records rebuild_index() indexes per commit during the full-vault
# walk. Small enough that other writers (scheduler, capture jobs) never wait
# out more than a fraction of a second of a rebuild; large enough that
# committing isn't the bottleneck itself.
REINDEX_CHUNK = 200

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    path TEXT NOT NULL,
    created DATE NOT NULL,
    created_at DATE,
    updated DATE NOT NULL,
    status TEXT NOT NULL,
    significance TEXT,
    domain_primary TEXT,
    domain_secondary TEXT,
    -- `arena` is the life-dimension axis under its older name: it mirrors
    -- domain_primary and is kept for readers that predate the rename.
    -- `scope` is the delegation axis and is a different thing entirely
    -- (lisan/tools/scope.py). Do not conflate them again.
    arena TEXT,
    scope TEXT,
    privacy TEXT,
    disclosure TEXT,
    compartments TEXT,
    allowed_contexts TEXT,
    blocked_contexts TEXT,
    confidence TEXT,
    confidence_score REAL,
    confidence_basis TEXT,
    last_confirmed DATE,
    review_after DATE,
    summary TEXT,
    source_document TEXT,
    source_section TEXT,
    source_ref TEXT,
    source_url TEXT,
    source_origin TEXT,
    retrieved_at TEXT,
    source_tier TEXT,
    content_trust TEXT,
    memory_lane TEXT,
    archived_at TEXT,
    source_type TEXT,
    source_uri TEXT,
    artifact_ref TEXT,
    artifact_hash TEXT,
    timestamp_of_artifact TEXT,
    batch_id TEXT,
    source_path TEXT,
    file_name TEXT,
    file_ext TEXT,
    mime_type TEXT,
    size_bytes INTEGER,
    modified_at TEXT,
    imported_at TEXT,
    ingestion_status TEXT,
    extracted_text_ref TEXT,
    linked_evidence TEXT,
    parse_errors TEXT,
    actors TEXT,
    sensitivity TEXT,
    reliability TEXT,
    claim_class TEXT,
    owner TEXT,
    pattern_type TEXT,
    hypothesis TEXT,
    supporting_records TEXT,
    counterexamples TEXT,
    alternative_explanations TEXT,
    supporting_evidence TEXT,
    contradicting_evidence TEXT,
    linked_patterns TEXT,
    first_seen TEXT,
    last_reviewed TEXT,
    review_notes TEXT,
    predictions TEXT,
    evidence_needed TEXT,
    observed_facts TEXT,
    verbatim_excerpt TEXT,
    linked_claims TEXT,
    linked_episodes TEXT,
    reviewed_record_id TEXT,
    reviewed_record_type TEXT,
    approved BOOLEAN,
    risk TEXT,
    recommended_action TEXT,
    issues TEXT,
    priority_questions TEXT,
    alternative_hypotheses TEXT,
    claim_updates TEXT,
    confidence_adjustments TEXT,
    reasoning_errors TEXT,
    corrects TEXT,
    field_corrected TEXT,
    original_value TEXT,
    corrected_value TEXT,
    basis TEXT,
    approved_by TEXT,
    content_hash TEXT,
    word_count INTEGER,
    token_count_approx INTEGER,
    embedding_status TEXT,
    execute_asap INTEGER,
    task_kind TEXT,
    task_status TEXT,
    next_run TEXT,
    expires TEXT,
    due TEXT
);

CREATE TABLE IF NOT EXISTS links (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relationship_type TEXT
);

CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY,
    episode_id TEXT NOT NULL,
    claim_text TEXT NOT NULL,
    claim_type TEXT NOT NULL,
    confidence TEXT NOT NULL,
    sensitivity TEXT,
    source_basis TEXT,
    evidence_id TEXT,
    status TEXT NOT NULL,
    created DATE NOT NULL,
    last_reviewed DATE,
    review_after DATE
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    entity_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    context TEXT,
    UNIQUE(alias, context)
);

CREATE TABLE IF NOT EXISTS entity_epochs (
    entity_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    started DATE NOT NULL,
    ended DATE,
    archived_path TEXT,
    summary TEXT
);

CREATE TABLE IF NOT EXISTS retrieval_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    conversation_id TEXT,
    user_query TEXT,
    domain_context TEXT,
    classification_confidence REAL,
    files_loaded TEXT,
    direct_files_loaded TEXT,
    graph_files_loaded TEXT,
    files_rejected TEXT,
    rejection_reasons TEXT,
    graph_blocked_count INTEGER,
    graph_blocked_reasons TEXT,
    token_count INTEGER,
    retrieved_token_estimate INTEGER,
    privacy_level TEXT,
    cross_compartment BOOLEAN,
    model_used TEXT,
    retrieval_mode TEXT,
    fusion_enabled BOOLEAN,
    sql_candidate_count INTEGER,
    fts_candidate_count INTEGER,
    vector_candidate_count INTEGER,
    fused_candidate_count INTEGER,
    overlap_count INTEGER,
    rrf_k INTEGER,
    per_layer_limit INTEGER,
    fused_limit INTEGER,
    fts_mode TEXT,
    embedding_mode TEXT
);

CREATE TABLE IF NOT EXISTS llm_call_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    agent TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    input_hash TEXT,
    output_hash TEXT,
    schema_version TEXT,
    cost_usd REAL,
    latency_ms INTEGER,
    success BOOLEAN
);

CREATE TABLE IF NOT EXISTS ingestion_manifest (
    source_path TEXT PRIMARY KEY,
    artifact_hash TEXT,
    last_seen TEXT,
    last_ingested TEXT,
    status TEXT NOT NULL,
    artifact_id TEXT,
    batch_id TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS ingestion_batches (
    id TEXT PRIMARY KEY,
    source_root TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    requested_by TEXT,
    options_json TEXT,
    summary_json TEXT,
    error TEXT,
    notes TEXT
);

-- adjutant_log: task_id='cycle' is reserved for cycle-level events
-- (halt, cycle summary, intent_oob_edit; the verdict column carries the
-- event name). Survives rebuild: runtime history, not derived state.
-- `arena` holds the axis pre-2026-07-29 verdicts were computed from; it is
-- accurate history and is left alone. New verdicts write `scope`. Readers
-- should COALESCE(scope, arena) so a six-day audit trail stays legible
-- across the change.
CREATE TABLE IF NOT EXISTS adjutant_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    task_id TEXT NOT NULL,
    arena TEXT,
    scope TEXT,
    capabilities TEXT,
    verdict TEXT NOT NULL,
    matched_rule TEXT,
    intent_version INTEGER,
    note TEXT
);

CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    started TEXT NOT NULL,
    finished TEXT,
    exit_status TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS confirmations (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    record_path TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires TEXT NOT NULL,
    resolution TEXT,
    resolved_at TEXT,
    resolved_by TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    coalesce_key TEXT,
    unique_group TEXT,
    replaces_job_id TEXT,
    coalesced_count INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    result_json TEXT,
    result_ref TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    created_at TEXT NOT NULL,
    scheduled_for TEXT,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    worker_id TEXT,
    batch_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_priority
    ON jobs(status, priority, scheduled_for, created_at);

CREATE INDEX IF NOT EXISTS idx_jobs_type_status
    ON jobs(job_type, status, finished_at);

CREATE INDEX IF NOT EXISTS idx_jobs_coalesce
    ON jobs(job_type, coalesce_key, status);
"""


def rebuild_index(
    vault: Path | None = None,
    db_path: Path | None = None,
    embeddings_file: Path | None = None,
    *,
    reuse_embeddings: bool = True,
) -> dict[str, int]:
    """Rebuild the SQLite index and embeddings.bin from the vault's markdown.

    Unchanged passages keep their existing vectors (see ``_embed_and_write``);
    pass ``reuse_embeddings=False`` to force a full re-embed."""
    vault = vault or vault_root()
    db_path = db_path or sqlite_path()
    # The embedding store belongs NEXT TO the SQLite index it mirrors — the two
    # are one index in two files, and resolving them independently let a caller
    # that passed an explicit db_path still write embeddings into the live
    # install (that is how tests with temp vaults reached production on
    # 2026-07-27). Identical to embeddings_path() in the default case.
    embeddings_file = embeddings_file or (Path(db_path).parent / "embeddings.bin")

    # Deliberately NOT unlinked here. write_embeddings() replaces the file
    # atomically (tmp + rename), so deleting up front bought nothing and cost
    # two things: a window where the index simply does not exist (a rebuild
    # that dies partway leaves no index at all), and — because the old file
    # was already gone by write time — it disarmed the guard that refuses to
    # replace a populated index with an empty one. That is how a test run
    # destroyed 971 production vectors on 2026-07-27: unlink first, then write
    # nothing, and no layer in between could tell it had happened.
    conn = _db_connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ensure_index_schema(conn)
        # confirmations is in this list by ruling (2026-07-23): it MIRRORS
        # markdown records, so it is derived state — definition is memory,
        # runtime is index. A mirror that survived rebuild could let a
        # hand-edited or restored confirmation drift from its row, and this
        # table gates real-world actions. adjutant_log and task_runs are
        # pure runtime history (peers of retrieval_log) and survive.
        for table in ("files", "links", "claims", "entity_aliases", "entity_epochs", "confirmations"):
            conn.execute(f"DELETE FROM {table}")
        try:
            conn.execute("DELETE FROM files_fts")
        except sqlite3.Error:
            pass
        conn.commit()
        # Committed every REINDEX_CHUNK files rather than once at the end: a
        # full rebuild walks every record in the vault and can run for
        # minutes, and one open transaction for the whole walk held the
        # writer that long — the scheduler, live conversation capture, and
        # tracing all queue behind it and time out (logged as sporadic
        # "database is locked" bursts). WAL already lets readers run
        # regardless; committing in chunks lets other writers get a turn
        # between chunks instead of waiting out the entire rebuild.
        for count, path in enumerate(iter_markdown_files(vault), start=1):
            index_single_record(path, vault, conn)
            if count % REINDEX_CHUNK == 0:
                conn.commit()
        conn.commit()
        embed_targets = _embed_targets_from_index(vault, conn)
        _embed_and_write(conn, embed_targets, embeddings_file, reuse_existing=reuse_embeddings)
        conn.commit()
        # Post-commit (the lock is released): re-materialize every active
        # schedule's alarm job from the freshly indexed records.
        for row in conn.execute(
            "SELECT id, status, next_run FROM files WHERE type = 'schedule'"
        ).fetchall():
            materialize_schedule_job(
                {"status": row["status"], "next_run": row["next_run"]}, str(row["id"]), db_path
            )
        counts = _index_counts(conn)
        clear_index_cache()
        return counts
    finally:
        conn.close()


def open_index_connection(db_path: Path | None = None) -> sqlite3.Connection:
    """Open a SQLite index connection with the files schema ready for writes."""
    conn = _db_connect(db_path)
    conn.row_factory = sqlite3.Row
    ensure_index_schema(conn)
    return conn


def reindex_record(
    path: Path,
    vault: Path,
    db_path: Path | None = None,
    *,
    remove: Path | None = None,
    quiet: bool = False,
) -> None:
    """Reindex one record (optionally dropping another, for merges) in a
    single connection and commit. The one home for the connect-index-commit
    dance — entity_story, entity_merge, and deviations each grew a private
    near-copy of it. ``quiet`` swallows failures for callers where indexing
    is best-effort; leave it False where a failed index must retry."""
    try:
        conn = open_index_connection(db_path)
        try:
            index_single_record(path, vault, conn)
            if remove is not None:
                conn.execute("DELETE FROM files WHERE path = ?", (str(remove.relative_to(vault)),))
            conn.commit()
        finally:
            conn.close()
        try:
            doc = load_markdown(path)
            if str(doc.frontmatter.get("type")) == "schedule":
                materialize_schedule_job(doc.frontmatter, str(doc.frontmatter.get("id", "")), db_path)
        except FrontmatterError:
            pass
    except Exception:
        if not quiet:
            raise


def ensure_index_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    _ensure_files_columns(conn)
    ensure_jobs_table(conn)
    from .run_ledger import ensure_table as ensure_task_runs_origin

    ensure_task_runs_origin(conn)
    ensure_ingestion_manifest_table(conn)
    ensure_ingestion_batches_table(conn)
    from .record_quarantine import ensure_record_quarantine_table

    ensure_record_quarantine_table(conn)
    from .fswatch import ensure_fswatch_table

    ensure_fswatch_table(conn)
    _maybe_create_fts(conn)


def index_record_best_effort(vault: Path, path: Path, db_path: Path | None = None) -> bool:
    """Index one record into the default (or given) database, opening and
    closing the connection, never raising — for writers that create records
    outside the capture pipeline (Layer B, backfills). A record retrieval
    cannot see does not exist to the agent."""
    from ..paths import sqlite_path

    db = Path(db_path) if db_path else sqlite_path()
    if not db.exists():
        return False
    try:
        conn = _db_connect(db)
        try:
            indexed = index_single_record(Path(path), vault, conn)
            conn.commit()
            return indexed
        finally:
            conn.close()
    except Exception as exc:
        try:
            from .log import log_error

            log_error(vault, f"index_record_best_effort failed for {path}", exc)
        except Exception:
            pass
        return False


def index_single_record(path: Path, vault: Path, conn: sqlite3.Connection) -> bool:
    """Index one markdown record into files + files_fts (+ side tables).

    Returns True if indexed, False if skipped. This mirrors full rebuild's
    per-file logic and leaves embedding_status='pending' for the async embed
    sweep.
    """
    try:
        rel = path.relative_to(vault)
    except ValueError:
        rel = path
    parent = rel.parts[-2] if len(rel.parts) >= 2 else ""
    if rel.parts[:2] == ("quarantine", "identity-candidates"):
        return False
    if parent in {"manifests", "transcripts"}:
        return False
    if parent == "drafts" and "needs_revision" not in path.name:
        return False
    try:
        doc = load_markdown(path)
    except FrontmatterError:
        return False

    fm = normalize_domain_fields(doc.frontmatter)
    file_type = str(fm.get("type", ""))
    if file_type == "evidence":
        fm = normalize_evidence_frontmatter(fm)
    elif file_type == "claim":
        fm = normalize_claim_frontmatter(fm)
    elif file_type == "skeptical_review":
        fm = normalize_skeptical_review_frontmatter(fm)
    file_id = str(fm.get("id", ""))
    if not file_id or not file_type:
        return False

    raw = path.read_text(encoding="utf-8")
    content_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    word_count = len(raw.split())
    token_count = max(1, round(word_count * 1.33))
    # Keep lexical and semantic indexes on the same bounded, attributed
    # representation. An entity's durable source_log remains searchable even
    # after compaction or archival.
    from .entity_story import shared_index_text, source_log_archive_path
    content = shared_index_text(
        fm,
        f"{str(fm.get('summary', ''))}\n\n{doc.body.strip()}",
        archive_path=source_log_archive_path(vault, path),
    )
    links = fm.get("links", []) or []
    if not isinstance(links, list):
        links = listify(links)
    confidence_score = None
    if file_type == "claim":
        try:
            confidence_score = float(fm.get("confidence"))
        except (TypeError, ValueError):
            confidence_score = None
    row = {
        "id": file_id,
        "type": file_type,
        "path": str(rel),
        "created": str(fm.get("created", "")),
        "created_at": str(fm.get("created_at", fm.get("created", ""))),
        "updated": str(fm.get("updated", "")),
        "status": str(fm.get("status", "")),
        "significance": str(fm.get("significance", "")),
        "domain_primary": str(fm.get("domain_primary") or fm.get("arena_primary") or ""),
        "domain_secondary": json.dumps(fm.get("domain_secondary") or fm.get("arena_secondary") or []),
        "arena": str(fm.get("arena") or fm.get("domain_primary") or fm.get("arena_primary") or ""),
        # No COALESCE here, and that is the point. `arena` above falls back to
        # domain_primary, which is correct for it (same axis, older name) and
        # was catastrophic when the Adjutant gate read it as a delegation
        # scope: an absent authority declaration silently became a life
        # dimension, so intent.md's rules matched nothing and the gate never
        # reported a gap. `scope` is NULL when the owner has not declared one.
        "scope": record_scope(fm) or None,
        "privacy": str(fm.get("privacy", "")),
        "disclosure": str(fm.get("disclosure", "private")),
        "compartments": json.dumps(fm.get("compartments") or []),
        "allowed_contexts": json.dumps(fm.get("allowed_contexts") or []),
        "blocked_contexts": json.dumps(fm.get("blocked_contexts") or []),
        "confidence": str(fm.get("confidence", "")),
        "confidence_score": confidence_score,
        "confidence_basis": str(fm.get("confidence_basis", "")),
        "last_confirmed": str(fm.get("last_confirmed", "")),
        "review_after": str(fm.get("review_after", "")),
        "summary": str(fm.get("summary", "")),
        "source_document": str(fm.get("source_document", "")) if fm.get("source_document") is not None else None,
        "source_section": str(fm.get("source_section", "")) if fm.get("source_section") is not None else None,
        "source_ref": str(fm.get("source_ref", "")) if fm.get("source_ref") is not None else None,
        "source_url": str(fm.get("source_url", "")) if fm.get("source_url") is not None else None,
        "source_origin": str(fm.get("source_origin", "")) if fm.get("source_origin") is not None else None,
        "retrieved_at": str(fm.get("retrieved_at", "")) if fm.get("retrieved_at") is not None else None,
        "source_tier": str(fm.get("source_tier", "unverified")),
        "content_trust": str(fm.get("content_trust", "unknown")),
        "memory_lane": str(fm.get("memory_lane") or ("operational" if file_type == "report" else "semantic")),
        "archived_at": str(fm.get("archived_at")) if fm.get("archived_at") is not None else None,
        "source_type": str(fm.get("source_type") or ""),
        "source_uri": str(fm.get("source_uri", "")) if fm.get("source_uri") is not None else None,
        "artifact_ref": str(fm.get("artifact_ref", "")) if fm.get("artifact_ref") is not None else None,
        "artifact_hash": str(fm.get("artifact_hash", "")) if fm.get("artifact_hash") is not None else None,
        "timestamp_of_artifact": str(fm.get("timestamp_of_artifact", "")) if fm.get("timestamp_of_artifact") is not None else None,
        "batch_id": str(fm.get("batch_id", "")) if fm.get("batch_id") is not None else None,
        "source_path": str(fm.get("source_path", "")) if fm.get("source_path") is not None else None,
        "file_name": str(fm.get("file_name", "")) if fm.get("file_name") is not None else None,
        "file_ext": str(fm.get("file_ext", "")) if fm.get("file_ext") is not None else None,
        "mime_type": str(fm.get("mime_type", "")) if fm.get("mime_type") is not None else None,
        "size_bytes": int(fm.get("size_bytes")) if fm.get("size_bytes") is not None else None,
        "modified_at": str(fm.get("modified_at", "")) if fm.get("modified_at") is not None else None,
        "imported_at": str(fm.get("imported_at", "")) if fm.get("imported_at") is not None else None,
        "ingestion_status": str(fm.get("ingestion_status", "")) if fm.get("ingestion_status") is not None else None,
        "extracted_text_ref": str(fm.get("extracted_text_ref", "")) if fm.get("extracted_text_ref") is not None else None,
        "linked_evidence": json.dumps(listify(fm.get("linked_evidence"))),
        "parse_errors": json.dumps(listify(fm.get("parse_errors"))),
        "actors": json.dumps(listify(fm.get("actors"))),
        "sensitivity": str(fm.get("sensitivity") or ""),
        "reliability": str(fm.get("reliability") or ""),
        "claim_class": str(fm.get("claim_class") or ""),
        "owner": str(fm.get("owner") or ""),
        "pattern_type": str(fm.get("pattern_type") or ""),
        "hypothesis": str(fm.get("hypothesis") or ""),
        "supporting_records": json.dumps(listify(fm.get("supporting_records"))),
        "counterexamples": json.dumps(listify(fm.get("counterexamples"))),
        "alternative_explanations": json.dumps(listify(fm.get("alternative_explanations"))),
        "supporting_evidence": json.dumps(listify(fm.get("supporting_evidence"))),
        "contradicting_evidence": json.dumps(listify(fm.get("contradicting_evidence"))),
        "linked_patterns": json.dumps(listify(fm.get("linked_patterns"))),
        "first_seen": str(fm.get("first_seen", "")) if fm.get("first_seen") is not None else None,
        "last_reviewed": str(fm.get("last_reviewed", "")) if fm.get("last_reviewed") is not None else None,
        "review_notes": str(fm.get("review_notes", "")),
        "predictions": json.dumps(listify(fm.get("predictions"))),
        "evidence_needed": json.dumps(listify(fm.get("evidence_needed"))),
        "observed_facts": json.dumps(listify(fm.get("observed_facts"))),
        "verbatim_excerpt": str(fm.get("verbatim_excerpt", "")),
        "linked_claims": json.dumps(listify(fm.get("linked_claims"))),
        "linked_episodes": json.dumps(listify(fm.get("linked_episodes"))),
        "reviewed_record_id": str(fm.get("reviewed_record_id") or ""),
        "reviewed_record_type": str(fm.get("reviewed_record_type") or ""),
        "approved": int(bool(fm.get("approved"))) if fm.get("approved") is not None else None,
        "risk": str(fm.get("risk") or ""),
        "recommended_action": str(fm.get("recommended_action") or ""),
        "issues": json.dumps(fm.get("issues") or []),
        "priority_questions": json.dumps(listify(fm.get("priority_questions"))),
        "alternative_hypotheses": json.dumps(listify(fm.get("alternative_hypotheses"))),
        "claim_updates": json.dumps(fm.get("claim_updates") or []),
        "confidence_adjustments": json.dumps(fm.get("confidence_adjustments") or []),
        "reasoning_errors": json.dumps(listify(fm.get("reasoning_errors"))),
        "corrects": str(fm.get("corrects") or ""),
        "field_corrected": str(fm.get("field_corrected") or ""),
        "original_value": str(fm.get("original_value") or ""),
        "corrected_value": str(fm.get("corrected_value") or ""),
        "basis": str(fm.get("basis") or ""),
        "approved_by": str(fm.get("approved_by") or ""),
        "content_hash": content_hash,
        "word_count": word_count,
        "token_count_approx": token_count,
        "embedding_status": "pending",
        "execute_asap": int(bool(fm.get("execute_asap"))) if fm.get("execute_asap") is not None else None,
        "task_kind": str(fm.get("task_kind")) if fm.get("task_kind") is not None else None,
        "task_status": str(fm.get("task_status")) if fm.get("task_status") is not None else None,
        "next_run": str(fm.get("next_run")) if fm.get("next_run") is not None else None,
        "expires": str(fm.get("expires")) if fm.get("expires") is not None else None,
        "due": str(fm.get("due")) if fm.get("due") is not None else None,
    }
    # A decision whose execution_steps still hold a pending step is pollable;
    # surface that in task_status so the poller stays pure SQL.
    if file_type == "decision" and row["task_status"] is None:
        steps = fm.get("execution_steps") or []
        if isinstance(steps, list) and any(
            isinstance(step, dict) and step.get("status") == "pending" for step in steps
        ):
            row["task_status"] = "pending"

    conn.execute("DELETE FROM links WHERE source_id = ?", (file_id,))
    conn.execute("DELETE FROM links WHERE target_id = ? AND relationship_type = ?", (file_id, "artifact_provenance"))
    conn.execute("DELETE FROM entity_aliases WHERE entity_id = ?", (file_id,))
    conn.execute("DELETE FROM entity_epochs WHERE entity_id = ?", (file_id,))
    conn.execute("DELETE FROM claims WHERE id = ?", (file_id,))
    try:
        conn.execute("DELETE FROM files_fts WHERE id = ?", (file_id,))
    except sqlite3.Error:
        pass
    conn.execute(
        """
        INSERT OR REPLACE INTO files (
            id, type, path, created, created_at, updated, status, significance, domain_primary,
            domain_secondary, arena, privacy, disclosure, compartments, allowed_contexts, blocked_contexts,
            confidence, confidence_score, confidence_basis, last_confirmed, review_after, summary,
            source_document, source_section, source_ref, source_url, source_origin, retrieved_at, source_tier, content_trust, memory_lane, archived_at,
            source_type, source_uri, artifact_ref, artifact_hash, timestamp_of_artifact,
            batch_id, source_path, file_name, file_ext, mime_type, size_bytes, modified_at, imported_at,
            ingestion_status, extracted_text_ref, linked_evidence, parse_errors,
            actors, sensitivity, reliability, claim_class, owner, pattern_type, hypothesis,
            supporting_records, counterexamples, alternative_explanations, supporting_evidence,
            contradicting_evidence, linked_patterns, first_seen, last_reviewed, review_notes,
            predictions, evidence_needed, observed_facts, verbatim_excerpt, linked_claims, linked_episodes, reviewed_record_id,
            reviewed_record_type, approved, risk, recommended_action, issues, priority_questions,
            alternative_hypotheses, claim_updates, confidence_adjustments,
            reasoning_errors, corrects, field_corrected, original_value, corrected_value, basis,
            approved_by, content_hash, word_count, token_count_approx, embedding_status,
            execute_asap, task_kind, task_status, next_run, expires, due, scope
        ) VALUES (
            :id, :type, :path, :created, :created_at, :updated, :status, :significance, :domain_primary,
            :domain_secondary, :arena, :privacy, :disclosure, :compartments, :allowed_contexts, :blocked_contexts,
            :confidence, :confidence_score, :confidence_basis, :last_confirmed, :review_after, :summary,
            :source_document, :source_section, :source_ref, :source_url, :source_origin, :retrieved_at, :source_tier, :content_trust, :memory_lane, :archived_at,
            :source_type, :source_uri, :artifact_ref, :artifact_hash, :timestamp_of_artifact,
            :batch_id, :source_path, :file_name, :file_ext, :mime_type, :size_bytes, :modified_at, :imported_at,
            :ingestion_status, :extracted_text_ref, :linked_evidence, :parse_errors,
            :actors, :sensitivity, :reliability, :claim_class, :owner, :pattern_type, :hypothesis,
            :supporting_records, :counterexamples, :alternative_explanations, :supporting_evidence,
            :contradicting_evidence, :linked_patterns, :first_seen, :last_reviewed, :review_notes,
            :predictions, :evidence_needed, :observed_facts, :verbatim_excerpt, :linked_claims, :linked_episodes, :reviewed_record_id,
            :reviewed_record_type, :approved, :risk, :recommended_action, :issues, :priority_questions,
            :alternative_hypotheses, :claim_updates, :confidence_adjustments,
            :reasoning_errors, :corrects, :field_corrected, :original_value, :corrected_value, :basis,
            :approved_by, :content_hash, :word_count, :token_count_approx, :embedding_status,
            :execute_asap, :task_kind, :task_status, :next_run, :expires, :due, :scope
        )
        """,
        row,
    )
    try:
        conn.execute(
            "INSERT INTO files_fts (id, summary, content) VALUES (?, ?, ?)",
            (file_id, str(fm.get("summary", "")), content),
        )
    except sqlite3.Error:
        pass

    if file_type == "confirmation":
        # Mirror row for fast polling — derived from the record, by ruling
        # (see rebuild_index). The record is the truth; the row is a cache.
        conn.execute("DELETE FROM confirmations WHERE id = ?", (file_id,))
        conn.execute(
            """
            INSERT INTO confirmations (id, task_id, record_path, status, created_at, expires,
                resolution, resolved_at, resolved_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                str(fm.get("task_id", "")),
                str(rel),
                str(fm.get("status", "")),
                str(fm.get("created", "")),
                str(fm.get("expires", "")),
                fm.get("resolution"),
                fm.get("resolved_at"),
                fm.get("resolved_by"),
            ),
        )

    # Archived entity snapshots (vault/archive/) stay searchable in files/FTS,
    # but must not feed alias resolution or epochs — a merged-away duplicate
    # would otherwise re-trigger the §7.8 alias-ambiguity audit forever.
    if file_type == "entity" and "archive" not in rel.parts:
        canonical = str(fm.get("canonical_name") or fm.get("id") or "").strip()
        if canonical:
            conn.execute(
                "INSERT OR IGNORE INTO entity_aliases (entity_id, alias, context) VALUES (?, ?, ?)",
                (file_id, canonical, None),
            )
        nickname = str(fm.get("nickname") or "").strip()
        if nickname:
            conn.execute(
                "INSERT OR IGNORE INTO entity_aliases (entity_id, alias, context) VALUES (?, ?, ?)",
                (file_id, nickname, "nickname"),
            )
        for alias in fm.get("aliases", []) or []:
            conn.execute(
                "INSERT OR IGNORE INTO entity_aliases (entity_id, alias, context) VALUES (?, ?, ?)",
                (file_id, str(alias), None),
            )
        previous_epochs = fm.get("previous_epochs", []) or []
        if isinstance(previous_epochs, list):
            for previous in previous_epochs:
                if not isinstance(previous, dict):
                    continue
                conn.execute(
                    "INSERT INTO entity_epochs (entity_id, epoch, started, ended, archived_path, summary) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        file_id,
                        int(previous.get("epoch", 0)),
                        str(previous.get("period", "").split(" to ")[0].replace("YYYY-MM", "") or fm.get("epoch_started", "")),
                        None,
                        str(previous.get("archived", "")),
                        str(previous.get("summary", "")),
                    ),
                )
        conn.execute(
            "INSERT INTO entity_epochs (entity_id, epoch, started, ended, archived_path, summary) VALUES (?, ?, ?, ?, ?, ?)",
            (file_id, int(fm.get("epoch", 0) or 0), str(fm.get("epoch_started", "")), None, None, str(fm.get("summary", ""))),
        )

    if file_type == "episode":
        for claim in _extract_claims_from_episode(doc.body, file_id):
            conn.execute(
                """
                INSERT OR REPLACE INTO claims (
                    id, episode_id, claim_text, claim_type, confidence, sensitivity,
                    source_basis, evidence_id, status, created, last_reviewed, review_after
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                claim,
            )

    if file_type == "claim":
        episode_id = ""
        for link_target in listify(fm.get("linked_episodes")) or links:
            text = str(link_target).strip()
            if text:
                episode_id = text
                break
        claim_row = (
            file_id,
            episode_id,
            str(fm.get("claim_text") or fm.get("summary") or ""),
            str(fm.get("claim_class") or "interpretation"),
            str(fm.get("confidence") or "0.5"),
            str(fm.get("sensitivity") or "low"),
            str(fm.get("confidence_basis") or fm.get("review_notes") or ""),
            ", ".join(listify(fm.get("supporting_evidence"))),
            str(fm.get("status") or "active"),
            str(fm.get("created") or fm.get("first_seen") or ""),
            str(fm.get("last_reviewed") or ""),
            str(fm.get("review_after") or ""),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO claims (
                id, episode_id, claim_text, claim_type, confidence, sensitivity,
                source_basis, evidence_id, status, created, last_reviewed, review_after
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            claim_row,
        )

    for link in links:
        if isinstance(link, str):
            conn.execute(
                "INSERT INTO links (source_id, target_id, relationship_type) VALUES (?, ?, ?)",
                (file_id, link, "related"),
            )
    if file_type == "artifact":
        for target in listify(fm.get("linked_evidence")):
            if target:
                conn.execute(
                    "INSERT INTO links (source_id, target_id, relationship_type) VALUES (?, ?, ?)",
                    (file_id, target, "linked_evidence"),
                )
        for target in listify(fm.get("linked_claims")):
            if target:
                conn.execute(
                    "INSERT INTO links (source_id, target_id, relationship_type) VALUES (?, ?, ?)",
                    (file_id, target, "linked_claims"),
                )
    if file_type in {"evidence", "claim"}:
        artifact_ref = str(fm.get("artifact_ref") or "").strip()
        if artifact_ref:
            conn.execute(
                "INSERT INTO links (source_id, target_id, relationship_type) VALUES (?, ?, ?)",
                (artifact_ref, file_id, "artifact_provenance"),
            )
    for source_key, relationship in [
        ("supporting_evidence", "supports"),
        ("contradicting_evidence", "contradicts"),
        ("linked_claims", "links_claim"),
        ("linked_episodes", "links_episode"),
    ]:
        for target in listify(fm.get(source_key)):
            if target:
                conn.execute(
                    "INSERT INTO links (source_id, target_id, relationship_type) VALUES (?, ?, ?)",
                    (file_id, target, relationship),
                )
    # Entity-to-entity relationships live in the entity's frontmatter so a
    # reindex or full rebuild re-derives them instead of erasing them.
    for relationship in fm.get("relationships") or []:
        if isinstance(relationship, dict):
            target = str(relationship.get("target") or "").strip()
            if target:
                conn.execute(
                    "INSERT INTO links (source_id, target_id, relationship_type) VALUES (?, ?, ?)",
                    (file_id, target, str(relationship.get("type") or "related_to")),
                )
    for target_key, relationship in [("reviewed_record_id", "reviews"), ("corrects", "corrects")]:
        target = str(fm.get(target_key, "")).strip()
        if target:
            conn.execute(
                "INSERT INTO links (source_id, target_id, relationship_type) VALUES (?, ?, ?)",
                (file_id, target, relationship),
            )
    return True


def _embed_targets_from_index(vault: Path, conn: sqlite3.Connection) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    rows = conn.execute("SELECT id, path, summary FROM files ORDER BY path").fetchall()
    for row in rows:
        try:
            doc = load_markdown(vault / str(row["path"]))
        except (FrontmatterError, OSError):
            continue
        from .entity_story import shared_index_text, source_log_archive_path
        content = shared_index_text(
            doc.frontmatter,
            f"{str(row['summary'] or '')}\n\n{doc.body.strip()}",
            archive_path=source_log_archive_path(vault, vault / str(row["path"])),
        )
        targets.extend(_passage_targets(str(row["id"]), content))
    return targets


def _passage_targets(record_id: str, content: str, *, max_chars: int = 2400) -> list[tuple[str, str]]:
    """Split a record into stable bounded semantic passages.

    The record id remains the retrieval identity; passage ids are an additive
    embedding-store detail. A content hash makes ids stable across rebuilds
    when an unchanged passage moves, while the ordinal disambiguates repeated
    identical passages.
    """
    paragraphs = [part.strip() for part in content.split("\n\n") if part.strip()]
    pieces: list[str] = []
    current = ""
    for paragraph in paragraphs or [content.strip()]:
        if current and len(current) + 2 + len(paragraph) > max_chars:
            pieces.append(current)
            current = ""
        if len(paragraph) <= max_chars:
            current = f"{current}\n\n{paragraph}".strip()
            continue
        for start in range(0, len(paragraph), max_chars):
            chunk = paragraph[start : start + max_chars].strip()
            if chunk:
                if current:
                    pieces.append(current)
                    current = ""
                pieces.append(chunk)
    if current:
        pieces.append(current)
    if not pieces:
        pieces = [""]
    targets: list[tuple[str, str]] = []
    for ordinal, passage in enumerate(pieces):
        digest = hashlib.sha256(passage.encode("utf-8")).hexdigest()[:12]
        targets.append((f"{record_id}::passage:{ordinal}:{digest}", passage))
    return targets


def _parent_record_id(embedding_id: str) -> str:
    return embedding_id.split("::passage:", 1)[0]


def _index_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        "files": int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]),
        "links": int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]),
        "claims": int(conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0]),
        "aliases": int(conn.execute("SELECT COUNT(*) FROM entity_aliases").fetchone()[0]),
        "epochs": int(conn.execute("SELECT COUNT(*) FROM entity_epochs").fetchone()[0]),
    }


def materialize_schedule_job(fm: dict[str, Any], file_id: str, db_path: Path | None) -> None:
    """Hybrid schedule model (ruling 2026-07-23): the record is the
    definition, the jobs table is runtime. Indexing a due-dated, active
    schedule (re)materializes its alarm-clock job; the coalesce group
    keeps it to one queued alarm per schedule. The job merely triggers a
    cycle — the record's next_run and the gate decide what actually
    happens. Called only AFTER the indexing connection commits (it opens
    its own connection; an uncommitted writer would stall it — the
    held-lock pattern). Failure is logged, never silent: a schedule
    whose alarm quietly failed to materialize is a dead schedule."""
    next_run = str(fm.get("next_run") or "")
    if str(fm.get("status")) != "active" or not next_run:
        return
    try:
        from .jobs import enqueue_job

        enqueue_job(
            "adjutant.cycle",
            {"schedule_id": file_id},
            scheduled_for=next_run,
            coalesce_key=f"adjutant_schedule:{file_id}",
            unique_group=f"adjutant_schedule:{file_id}",
            db_path=db_path,
        )
    except Exception as exc:
        try:
            from ..paths import vault_root
            from .log import log_error

            log_error(vault_root(), "materialize_schedule_job", exc)
        except Exception:
            pass


def _ensure_adjutant_log_columns(conn: sqlite3.Connection) -> None:
    """adjutant_log survives rebuilds (runtime history, not derived state), so
    CREATE TABLE IF NOT EXISTS never widens an existing one. The delegation
    axis moved to `scope` on 2026-07-29; old rows keep their `arena` values,
    which is what those verdicts were actually computed from."""
    try:
        existing = {str(row[1]) for row in conn.execute("PRAGMA table_info(adjutant_log)").fetchall()}
    except sqlite3.Error:
        return
    if existing and "scope" not in existing:
        try:
            conn.execute("ALTER TABLE adjutant_log ADD COLUMN scope TEXT")
        except sqlite3.Error:
            pass


def _ensure_files_columns(conn: sqlite3.Connection) -> None:
    """Backfill columns added after a database was first created."""
    _ensure_adjutant_log_columns(conn)
    try:
        existing = {str(row[1]) for row in conn.execute("PRAGMA table_info(files)").fetchall()}
    except sqlite3.Error:
        return
    if "disclosure" not in existing:
        try:
            conn.execute("ALTER TABLE files ADD COLUMN disclosure TEXT")
        except sqlite3.Error:
            pass
    if "embedding_status" not in existing:
        try:
            conn.execute("ALTER TABLE files ADD COLUMN embedding_status TEXT")
        except sqlite3.Error:
            pass
    # WO-ADJUTANT task columns: the poller is pure SQL, so task fields must
    # be queryable without opening files. Additive; NULL for everything that
    # is not a task, which is the zero-migration guarantee.
    for column, decl in [
        ("source_document", "TEXT"), ("source_section", "TEXT"), ("source_ref", "TEXT"),
        ("source_url", "TEXT"), ("source_origin", "TEXT"), ("retrieved_at", "TEXT"), ("source_tier", "TEXT"), ("content_trust", "TEXT"),
        ("memory_lane", "TEXT"), ("archived_at", "TEXT"),
        ("execute_asap", "INTEGER"),
        ("task_kind", "TEXT"),
        ("task_status", "TEXT"),
        ("next_run", "TEXT"),
        ("expires", "TEXT"),
        ("due", "TEXT"),
        # The delegation axis (lisan/tools/scope.py). Separate from `arena`,
        # which is the life-dimension `domain_primary` under an older name.
        # Deliberately NULL wherever the owner has not declared a scope —
        # never coalesced from domain, because an invisible absence is what
        # let intent.md's rules match nothing for a month.
        ("scope", "TEXT"),
    ]:
        if column not in existing:
            try:
                conn.execute(f"ALTER TABLE files ADD COLUMN {column} {decl}")
            except sqlite3.Error:
                pass


def _embed_and_write(
    conn: sqlite3.Connection,
    embed_targets: list[tuple[str, str]],
    embeddings_file: Path,
    *,
    reuse_existing: bool = True,
) -> None:
    """Embed record contents in batched passes and write embeddings.bin with
    a model+dimension header. Records whose vector could not be produced (the
    embedder was unreachable under unreachable_policy:skip) are written with no
    vector and left as embedding_status='pending' for a later sweep.

    Passage ids are content-addressed (``_passage_targets`` puts a hash of the
    passage text in the id), so a passage whose id is already in the existing
    index under the same model and dimension has, by construction, the same
    vector. Those are carried over and only new or changed passages go to the
    embedder — a rebuild after one edited note costs one passage, not the whole
    vault. Reuse is abandoned (full re-embed, the old behaviour) whenever it
    could mix vector spaces: a changed model, a dimension mismatch, hash mode,
    or the embedder falling back to hash vectors mid-run."""
    provider = EmbeddingProvider(load_config())
    batch_size = max(1, int(provider.settings.get("batch_size", 64) or 64))

    reusable: dict[str, list[float]] = {}
    reuse_model, reuse_dimension = "none", 0
    if reuse_existing and getattr(provider, "mode", "auto") != "hash":
        from .vector_store import read_raw_vectors

        existing_model, existing_dimension, existing = read_raw_vectors(embeddings_file)
        if (
            existing
            and existing_dimension > 0
            and "hash" not in existing_model.lower()
            and existing_model == str(provider.settings.get("model", ""))
        ):
            wanted = {target_id for target_id, _ in embed_targets}
            reusable = {
                record_id: vector
                for record_id, vector in existing.items()
                if record_id in wanted and len(vector) == existing_dimension
            }
            reuse_model, reuse_dimension = existing_model, existing_dimension

    to_embed = [(target_id, content) for target_id, content in embed_targets if target_id not in reusable]

    # Fresh results by id, merged back in the original target order below so the
    # written index and the per-record status updates are ordered exactly as a
    # full re-embed would have produced them.
    fresh: dict[str, tuple[list[float] | None, str]] = {}
    index_model = "none"
    index_dimension = 0
    saw_semantic = False

    for start in range(0, len(to_embed), batch_size):
        chunk = to_embed[start : start + batch_size]
        outcome = provider.embed_records([content for _, content in chunk])
        if reusable and (
            outcome.mode_used == "hash"
            or (
                outcome.mode_used == "semantic"
                and (outcome.model != reuse_model or outcome.dimension != reuse_dimension)
            )
        ):
            # Fresh vectors would not live in the same space as the carried-over
            # ones. Throw the partial work away and re-embed everything.
            return _embed_and_write(conn, embed_targets, embeddings_file, reuse_existing=False)
        for (file_id, _content), vector in zip(chunk, outcome.vectors):
            if vector is None:
                status = "pending"
            elif outcome.mode_used == "hash":
                status = "hash"
            else:
                status = "embedded"
            fresh[file_id] = (vector, status)
        if outcome.mode_used == "semantic":
            saw_semantic = True
            index_model = outcome.model
            index_dimension = outcome.dimension
        elif outcome.mode_used == "hash" and not saw_semantic:
            index_model = outcome.model
            index_dimension = outcome.dimension

    if not saw_semantic and reusable:
        index_model, index_dimension = reuse_model, reuse_dimension

    records: list[tuple[str, list[float] | None]] = []
    # Status updates are collected and applied in ONE short transaction after
    # the last batch. Embedding is slow (minutes for a full vault, longer under
    # Rosetta); issuing each UPDATE as its batch finished opened a write
    # transaction at the first batch and held SQLite's single writer lock for
    # the whole phase, so the scheduler, tracing and capture all timed out at
    # 30s ("database is locked" bursts, 2026-10-03).
    status_updates: list[tuple[str, str]] = []
    for file_id, _content in embed_targets:
        if file_id in reusable:
            vector, status = reusable[file_id], "embedded"
        else:
            vector, status = fresh[file_id]
        records.append((file_id, vector))
        status_updates.append((status, _parent_record_id(file_id)))

    conn.executemany("UPDATE files SET embedding_status = ? WHERE id = ?", status_updates)
    conn.commit()
    from .vector_store import embeddings_lock

    with embeddings_lock(embeddings_file):
        write_embeddings(embeddings_file, records, model=index_model, dimension=index_dimension)


def embed_pending_records(
    vault: Path | None = None,
    db_path: Path | None = None,
    embeddings_file: Path | None = None,
) -> dict[str, Any]:
    """Drain records left at embedding_status='pending' (e.g. captured while the
    embedder was down) by embedding them and merging the vectors into the
    existing index — without requiring a full rebuild. Reuses the same
    EmbeddingProvider transport as the full rebuild.

    Exposed as the ``index.embed_pending`` job type so the existing job queue /
    sync sweep can recover semantic coverage incrementally."""
    vault = vault or vault_root()
    db_path = db_path or sqlite_path()
    # The embedding store belongs NEXT TO the SQLite index it mirrors — the two
    # are one index in two files, and resolving them independently let a caller
    # that passed an explicit db_path still write embeddings into the live
    # install (that is how tests with temp vaults reached production on
    # 2026-07-27). Identical to embeddings_path() in the default case.
    embeddings_file = embeddings_file or (Path(db_path).parent / "embeddings.bin")

    from .vector_store import embeddings_lock

    with embeddings_lock(embeddings_file):
        conn = _db_connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            _ensure_files_columns(conn)
            pending = conn.execute(
                "SELECT id, path FROM files WHERE COALESCE(embedding_status, 'pending') = 'pending'"
            ).fetchall()
            if not pending:
                return {"pending": 0, "embedded": 0, "still_pending": 0, "mode_used": "none"}

            targets: list[tuple[str, str]] = []
            for row in pending:
                doc_path = vault / str(row["path"])
                try:
                    doc = load_markdown(doc_path)
                except (FrontmatterError, OSError):
                    continue
                from .entity_story import shared_index_text, source_log_archive_path
                content = shared_index_text(
                    doc.frontmatter,
                    f"{str(doc.frontmatter.get('summary', ''))}\n\n{doc.body.strip()}",
                    archive_path=source_log_archive_path(vault, doc_path),
                )
                targets.extend(_passage_targets(str(row["id"]), content))

            provider = EmbeddingProvider(load_config())
            existing = load_index(embeddings_file)
            # Consistency guard: an (almost) empty index while the files table
            # claims many embedded records means we are racing a rebuild or the
            # index was clobbered — a merge-and-rewrite from this state would
            # persist the loss (observed live 2026-07-05: a 62-byte index under
            # 622 'embedded' rows). Refuse; the next full rebuild reconciles.
            embedded_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM files WHERE embedding_status = 'embedded'"
                ).fetchone()[0]
            )
            if embedded_count > 10 and len(existing.vectors) < embedded_count // 2:
                from .log import log_error

                log_error(
                    vault,
                    "embed_pending refused: index/status mismatch",
                    RuntimeError(
                        f"index holds {len(existing.vectors)} vectors but {embedded_count} rows "
                        "claim 'embedded' — run `lisan rebuild-index` to reconcile"
                    ),
                )
                return {"pending": len(pending), "embedded": 0,
                        "still_pending": len(pending), "mode_used": "refused"}
            # Passage ids are content-addressed, so a pending record's passage
            # that already has a vector under the same model and dimension needs
            # no new one. Records are routinely pending only because a rebuild
            # was interrupted after resetting every status; re-embedding the
            # whole vault from here was the slow path of that failure.
            reusable_ids: set[str] = set()
            if (
                getattr(provider, "mode", "auto") != "hash"
                and existing.vectors
                and existing.dimension > 0
                and "hash" not in existing.model.lower()
                and existing.model == str(provider.settings.get("model", ""))
            ):
                reusable_ids = {
                    target_id
                    for target_id, _content in targets
                    if len(existing.vectors.get(target_id, ())) == existing.dimension
                }
            merged: dict[str, list[float]] = dict(existing.vectors)
            for row in pending:
                prefix = f"{str(row['id'])}::passage:"
                # A pending record may have been indexed by an older writer under
                # its parent id.  Remove that stale representation as well as all
                # passage vectors before replacing it with the canonical set.
                merged.pop(str(row["id"]), None)
                for embedding_id in list(merged):
                    if embedding_id.startswith(prefix) and embedding_id not in reusable_ids:
                        del merged[embedding_id]
            index_model = existing.model
            index_dimension = existing.dimension

            embedded = 0
            mode_used = "skip"
            # Collected, then applied in one short transaction below — see
            # _embed_and_write: UPDATEs issued between slow embedding batches hold
            # the writer lock for the whole run.
            status_updates: list[tuple[str, str]] = []
            for target_id in sorted(reusable_ids):
                status_updates.append(("embedded", _parent_record_id(target_id)))
                embedded += 1
            if reusable_ids:
                mode_used = "reused"
            to_embed = [target for target in targets if target[0] not in reusable_ids]
            batch_size = max(1, int(provider.settings.get("batch_size", 64) or 64))
            for start in range(0, len(to_embed), batch_size):
                chunk = to_embed[start : start + batch_size]
                outcome = provider.embed_records([content for _, content in chunk])
                mode_used = outcome.mode_used
                if outcome.mode_used == "skip":
                    break  # still unreachable; leave the rest pending
                if outcome.mode_used == "semantic":
                    if index_dimension and existing.vectors and outcome.dimension != index_dimension:
                        raise ValueError(
                            f"pending re-embed dimension {outcome.dimension} != index dimension "
                            f"{index_dimension}; the embedding model changed — run `lisan rebuild-index`"
                        )
                    index_model = outcome.model
                    index_dimension = outcome.dimension
                for (file_id, _content), vector in zip(chunk, outcome.vectors):
                    if vector is None:
                        continue
                    merged[file_id] = vector
                    status = "hash" if outcome.mode_used == "hash" else "embedded"
                    status_updates.append((status, _parent_record_id(file_id)))
                    embedded += 1

            # Vectors first, statuses second: a row may say "embedded" only
            # once its vector is on disk. The reverse order left rows marked
            # embedded with no vector whenever the write failed.
            if status_updates:
                write_embeddings(
                    embeddings_file,
                    list(merged.items()),
                    model=index_model,
                    dimension=index_dimension,
                )
            conn.executemany("UPDATE files SET embedding_status = ? WHERE id = ?", status_updates)
            conn.commit()
            clear_index_cache()
            still_pending = conn.execute(
                "SELECT COUNT(*) FROM files WHERE COALESCE(embedding_status, 'pending') = 'pending'"
            ).fetchone()[0]
            return {
                "pending": len(targets),
                "embedded": embedded,
                "still_pending": int(still_pending),
                "mode_used": mode_used,
            }
        finally:
            conn.close()



def _extract_claims_from_episode(body: str, episode_id: str) -> list[tuple[Any, ...]]:
    lines = body.splitlines()
    claims: list[tuple[Any, ...]] = []
    in_claims = False
    table_lines: list[str] = []
    for line in lines:
        if line.strip() == "## Claims":
            in_claims = True
            continue
        if in_claims and line.startswith("## "):
            break
        if in_claims:
            if "|" in line:
                table_lines.append(line)
    rows = [line for line in table_lines if line.strip().startswith("|")]
    if len(rows) < 3:
        return []
    headers = [cell.strip() for cell in rows[0].strip("|").split("|")]
    for row in rows[2:]:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if len(cells) != len(headers):
            continue
        data = dict(zip(headers, cells))
        claim_id = data.get("ID") or data.get("Id") or data.get("id")
        if not claim_id:
            continue
        claim_text = str(data.get("Claim") or data.get("claim") or "")
        sensitivity = _detect_claim_sensitivity(claim_text)
        claims.append(
            (
                claim_id,
                episode_id,
                claim_text,
                data.get("Type") or data.get("type") or "reported",
                data.get("Confidence") or data.get("confidence") or "low",
                sensitivity,
                data.get("Source") or data.get("source") or None,
                data.get("Evidence") or data.get("evidence") or None,
                data.get("Status") or data.get("status") or "unresolved",
                data.get("Created") or data.get("created") or "",
                data.get("Last reviewed") or data.get("last_reviewed") or None,
                data.get("Review after") or data.get("review_after") or None,
            )
        )
    return claims


_PROFESSIONAL_REVIEW_TERMS = frozenset({
    "criminal", "custody", "elder abuse", "abuse", "medical", "diagnosis",
    "symptoms", "tax", "insurance fraud", "fraud", "legal obligation",
    "custody implication", "medication", "prescription",
})


def _detect_claim_sensitivity(claim_text: str) -> str | None:
    lowered = claim_text.lower()
    if any(term in lowered for term in _PROFESSIONAL_REVIEW_TERMS):
        return "requires_professional_review"
    return None


def _maybe_create_fts(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(id, summary, content, tokenize='porter')")
    except sqlite3.OperationalError:
        conn.execute("CREATE TABLE IF NOT EXISTS files_fts (id TEXT, summary TEXT, content TEXT)")


def main(argv: list[str] | None = None) -> int:
    counts = rebuild_index()
    print(f"Index rebuilt: {counts}")
    return 0
