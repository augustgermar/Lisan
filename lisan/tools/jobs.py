from __future__ import annotations

import sqlite3
import uuid
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from ..paths import sqlite_path, vault_root
from ..utils import json_dumps_stable as _json_dumps
from ..utils import json_loads_forgiving as _json_loads
from ..utils import parse_utc_timestamp as _parse_timestamp
from ..utils import today_iso
from .db import connect as _connect
from .ingest_batches import ensure_ingestion_batches_table
from .job_policy import (
    DEFAULT_STUCK_TIMEOUT_MINUTES,
    LONG_JOB_MIN_STUCK_MINUTES,
    LONG_JOB_TYPES,
    NON_IDEMPOTENT_JOB_TYPES,
    coalesce_key_for_job,
    priority_for_job_type,
    unique_group_for_job,
)
from .job_recurrence import record_successor
from .task_outcomes import OccurrenceFailure

JOB_STATUSES = {
    "held",
    "pending_recurrence",
    "queued",
    "running",
    "succeeded",
    "failed",
    "canceled",
    "retry_wait",
}

JOB_TYPES = {
    "ingest.scan_path",
    "ingest.parse_file",
    "ingest.extract_evidence",
    "ingest.reindex_artifact",
    "index.rebuild_record",
    "index.rebuild_all",
    "index.embed_pending",
    "analyst.scan",
    "analyst.self_scan",
    "dreamer.maintenance",
    "dreamer.reconcile_beliefs",
    "manifest.regenerate",
    "pattern.audit",
    "skeptic.review_pattern",
    "writer.extract_turn",
    "entity.rewrite_story",
    "task.reminder",
    "task.prompt",
    "task.run_codex",
    "plan.run",
    "agent.delegate",
    "agent.delegate_report",
    "skill.review",
    "capture.observe",
    "deviation.scan",
    "enrichment.seek",
    "enrichment.retry_pending",
    "self_repair.propose",
    "self_repair.apply",
    "self_repair.restart",
    "self_repair.bake_check",
    "self.evaluate",
    "prediction.reconcile",
    "corpus.audit_priors",
    "adjutant.cycle",
    "self_update.check",
}

# Indexing/embedding jobs are deterministic and cheap (no LLM call). These are
# the only jobs the end-of-capture drain runs, so semantic retrieval
# works without a manual `lisan jobs run`. The LLM-heavy maintenance jobs
# (analyst.scan, dreamer.maintenance, pattern.audit) stay queued for
# batch/cron — draining them every turn would put an LLM pass on the
# critical path of every capture. manifest.regenerate is deterministic
# file generation (no LLM call) and is queued daily by job_policy.
INDEX_JOB_TYPES = {
    "index.rebuild_record",
    "index.rebuild_all",
    "index.embed_pending",
}

_LONG_RUNNING_MINUTES = 15


class JobOutputEmpty(RuntimeError):
    """dispatch_job returned but produced no meaningful output."""


def _to_dict(result: Any) -> dict[str, Any] | None:
    if isinstance(result, dict):
        return result
    if is_dataclass(result):
        return asdict(result)
    return None


def _has_summary(result: Any) -> tuple[bool, str]:
    d = _to_dict(result)
    if d is None:
        return False, "expected dict or dataclass result"
    if not d.get("summary") and not d.get("response"):
        return False, "result has no 'summary' or 'response' field"
    return True, ""


def _has_report_path(result: Any) -> tuple[bool, str]:
    d = _to_dict(result)
    if d is None:
        return False, "expected dict or dataclass result"
    if not d.get("report_path") and not d.get("report"):
        return False, "result has no 'report_path' or 'report' field"
    return True, ""


def _self_eval_valid(result: Any) -> tuple[bool, str]:
    d = _to_dict(result)
    if d is None:
        return False, "expected dict or dataclass result"
    if d.get("enabled") is False:
        return True, ""
    if d.get("exchanges", 0) > 0 and d.get("judged", 0) == 0:
        return False, "exchanges existed but none were judged"
    return True, ""


def _is_nonempty(result: Any) -> tuple[bool, str]:
    if isinstance(result, Path):
        return True, ""
    if isinstance(result, dict) and result:
        return True, ""
    return False, "result is empty or not a dict/Path"


JOB_OUTPUT_VALIDATORS: dict[str, Any] = {
    "dreamer.maintenance": _is_nonempty,
    "dreamer.reconcile_beliefs": _is_nonempty,
    "analyst.scan": _has_summary,
    "analyst.self_scan": _has_summary,
    "self.evaluate": _self_eval_valid,
    "pattern.audit": _has_report_path,
    "deviation.scan": _is_nonempty,
    "prediction.reconcile": _is_nonempty,
}


# Job types exempt from the default validator. Empty: no type has earned an
# exemption. To add one, map the type to the reason its output may legitimately
# be empty — an undocumented opt-out is not allowed (a test enforces it).
JOB_OUTPUT_VALIDATOR_OPT_OUTS: dict[str, str] = {}


def _default_output_valid(result: Any) -> tuple[bool, str]:
    """Baseline for every job type without a specific validator.

    Rejects None, empty containers/strings, and ``status == "blocked"``. Before
    this existed, 28 of 36 types accepted anything, so a handler that did
    nothing — or was denied by policy — was recorded as succeeded.
    """
    if result is None:
        return False, "returned None"
    if isinstance(result, Path):
        return True, ""
    if isinstance(result, (dict, list, tuple, set, str, bytes)) and len(result) == 0:
        return False, "result is empty"
    d = _to_dict(result)
    if d is not None and str(d.get("status") or "").lower() == "blocked":
        return False, f"result is blocked: {d.get('reason') or 'no reason given'}"
    return True, ""


def validate_job_output(job_type: str, result: Any) -> None:
    """Check that a job produced meaningful output. Raises JobOutputEmpty
    if the type's validator rejects the result.

    Every type is validated: a registered validator if there is one, else the
    default (non-empty, not blocked), unless the type is listed in
    JOB_OUTPUT_VALIDATOR_OPT_OUTS with a reason. A specific validator also
    rejects a blocked result — it is checked first."""
    if job_type in JOB_OUTPUT_VALIDATOR_OPT_OUTS and job_type not in JOB_OUTPUT_VALIDATORS:
        return
    valid, reason = _default_output_valid(result)
    if not valid:
        raise JobOutputEmpty(f"{job_type} output rejected: {reason}")
    validator = JOB_OUTPUT_VALIDATORS.get(job_type)
    if validator is None:
        return
    valid, reason = validator(result)
    if not valid:
        raise JobOutputEmpty(f"{job_type} output rejected: {reason}")


JOBS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    batch_id TEXT,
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
    recurrence TEXT,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    worker_id TEXT,
    attempt_id TEXT,
    series_id TEXT,
    predecessor_id TEXT,
    resolution TEXT,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_priority
    ON jobs(status, priority, scheduled_for, created_at);

CREATE INDEX IF NOT EXISTS idx_jobs_type_status
    ON jobs(job_type, status, finished_at);

CREATE INDEX IF NOT EXISTS idx_jobs_coalesce
    ON jobs(job_type, coalesce_key, status);

CREATE INDEX IF NOT EXISTS idx_jobs_batch
    ON jobs(batch_id, status);

CREATE TABLE IF NOT EXISTS job_recurrences (
    attempt_id TEXT NOT NULL PRIMARY KEY,
    job_json TEXT NOT NULL
);
"""




def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso(dt: datetime | None = None) -> str:
    dt = dt or _now()
    return dt.isoformat().replace("+00:00", "Z")


def _normalize_timestamp(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return _iso(dt.astimezone(UTC))
    if isinstance(value, date):
        dt = datetime.combine(value, time.min, tzinfo=UTC)
        return _iso(dt)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        if "T" in text or " " in text:
            dt = datetime.fromisoformat(text)
            dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
            return _iso(dt.astimezone(UTC))
        parsed_date = date.fromisoformat(text)
        return _iso(datetime.combine(parsed_date, time.min, tzinfo=UTC))
    except ValueError:
        return text






def _row_to_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    job = dict(row)
    job["payload"] = _json_loads(job.get("payload_json"))
    job["result"] = _json_loads(job.get("result_json"))
    return job


def ensure_jobs_table(conn: sqlite3.Connection) -> None:
    conn.executescript(JOBS_SCHEMA_SQL)
    ensure_ingestion_batches_table(conn)
    _ensure_jobs_columns(conn)


def _ensure_jobs_columns(conn: sqlite3.Connection) -> None:
    existing = {str(row[1]) for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    additions = {
        "series_id": "ALTER TABLE jobs ADD COLUMN series_id TEXT",
        "predecessor_id": "ALTER TABLE jobs ADD COLUMN predecessor_id TEXT",
        "resolution": "ALTER TABLE jobs ADD COLUMN resolution TEXT",
        "resolved_at": "ALTER TABLE jobs ADD COLUMN resolved_at TEXT",

        "batch_id": "ALTER TABLE jobs ADD COLUMN batch_id TEXT",
        "coalesce_key": "ALTER TABLE jobs ADD COLUMN coalesce_key TEXT",
        "unique_group": "ALTER TABLE jobs ADD COLUMN unique_group TEXT",
        "replaces_job_id": "ALTER TABLE jobs ADD COLUMN replaces_job_id TEXT",
        "coalesced_count": "ALTER TABLE jobs ADD COLUMN coalesced_count INTEGER NOT NULL DEFAULT 0",
        "recurrence": "ALTER TABLE jobs ADD COLUMN recurrence TEXT",
        # pid of the child process a running job spawned (agent.delegate), so
        # cancel can signal it. NULL whenever nothing is running.
        "child_pid": "ALTER TABLE jobs ADD COLUMN child_pid INTEGER",
        "attempt_id": "ALTER TABLE jobs ADD COLUMN attempt_id TEXT",
    }
    from .db import add_column_if_missing

    for column, sql in additions.items():
        if column not in existing:
            add_column_if_missing(conn, "jobs", column, sql)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_series ON jobs(series_id) WHERE series_id IS NOT NULL")


def _payload_with_policy(
    payload: dict[str, Any],
    *,
    coalesce_key: str | None,
    unique_group: str | None,
    batch_id: str | None,
) -> dict[str, Any]:
    data = dict(payload)
    if coalesce_key is not None:
        data.setdefault("coalesce_key", coalesce_key)
    if unique_group is not None:
        data.setdefault("unique_group", unique_group)
    if batch_id is not None:
        data.setdefault("batch_id", batch_id)
    return data


def _coalesce_or_insert(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    job_type: str,
    priority: int,
    payload: dict[str, Any] | list[Any] | str,
    max_attempts: int,
    created_at: str,
    scheduled_for: str | None,
    batch_id: str | None,
    coalesce_key: str | None,
    unique_group: str | None,
    replaces_job_id: str | None,
    coalesced_count: int | None,
    recurrence: str | None = None,
) -> str | None:
    if not coalesce_key:
        conn.execute(
            """
            INSERT INTO jobs (
                id, job_type, status, priority, batch_id, coalesce_key, unique_group, replaces_job_id,
                coalesced_count, payload_json, result_json, result_ref, attempts, max_attempts,
                created_at, scheduled_for, recurrence, started_at, finished_at, error, worker_id
            ) VALUES (?, ?, 'queued', ?, ?, NULL, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?, ?, NULL, NULL, NULL, NULL)
            """,
            (
                job_id,
                job_type,
                priority,
                batch_id,
                unique_group,
                replaces_job_id,
                int(coalesced_count or 0),
                _json_dumps(payload if payload is not None else {}),
                max_attempts,
                created_at,
                scheduled_for,
                recurrence,
            ),
        )
        return None

    same_key_rows = conn.execute(
        """
        SELECT *
        FROM jobs
        WHERE job_type = ? AND coalesce_key = ? AND status IN ('queued', 'running')
        ORDER BY
            CASE status WHEN 'queued' THEN 0 ELSE 1 END,
            priority ASC,
            created_at ASC,
            id ASC
        """,
        (job_type, coalesce_key),
    ).fetchall()

    queued_row = next((row for row in same_key_rows if str(row["status"]) == "queued"), None)
    running_row = next((row for row in same_key_rows if str(row["status"]) == "running"), None)

    if queued_row is not None:
        merged_payload = _merge_payloads(_json_loads(queued_row["payload_json"]), payload)
        merged_priority = min(int(queued_row["priority"] or priority), int(priority))
        merged_max_attempts = max(int(queued_row["max_attempts"] or max_attempts), int(max_attempts))
        merged_scheduled_for = _min_timestamp(str(queued_row["scheduled_for"] or "") or None, scheduled_for)
        conn.execute(
            """
            UPDATE jobs
            SET payload_json = ?,
                priority = ?,
                max_attempts = ?,
                scheduled_for = ?,
                batch_id = COALESCE(?, batch_id),
                unique_group = COALESCE(?, unique_group),
                replaces_job_id = COALESCE(?, replaces_job_id),
                recurrence = COALESCE(?, recurrence),
                coalesced_count = coalesced_count + 1
            WHERE id = ?
            """,
            (
                _json_dumps(merged_payload),
                merged_priority,
                merged_max_attempts,
                merged_scheduled_for,
                batch_id,
                unique_group,
                replaces_job_id,
                recurrence,
                queued_row["id"],
            ),
        )
        return str(queued_row["id"])

    if running_row is not None:
        follow_up = conn.execute(
            """
            SELECT *
            FROM jobs
            WHERE job_type = ? AND coalesce_key = ? AND status = 'queued' AND replaces_job_id = ?
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            """,
            (job_type, coalesce_key, running_row["id"]),
        ).fetchone()
        if follow_up is not None:
            merged_payload = _merge_payloads(_json_loads(follow_up["payload_json"]), payload)
            merged_priority = min(int(follow_up["priority"] or priority), int(priority))
            merged_max_attempts = max(int(follow_up["max_attempts"] or max_attempts), int(max_attempts))
            merged_scheduled_for = _min_timestamp(str(follow_up["scheduled_for"] or "") or None, scheduled_for)
            conn.execute(
                """
                UPDATE jobs
                SET payload_json = ?,
                    priority = ?,
                    max_attempts = ?,
                    scheduled_for = ?,
                    batch_id = COALESCE(?, batch_id),
                    unique_group = COALESCE(?, unique_group),
                    coalesced_count = coalesced_count + 1
                WHERE id = ?
                """,
                (
                    _json_dumps(merged_payload),
                    merged_priority,
                    merged_max_attempts,
                    merged_scheduled_for,
                    batch_id,
                    unique_group,
                    follow_up["id"],
                ),
            )
            return str(follow_up["id"])

        conn.execute(
            """
            INSERT INTO jobs (
                id, job_type, status, priority, batch_id, coalesce_key, unique_group, replaces_job_id,
                coalesced_count, payload_json, result_json, result_ref, attempts, max_attempts,
                created_at, scheduled_for, recurrence, started_at, finished_at, error, worker_id
            ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?, ?, NULL, NULL, NULL, NULL)
            """,
            (
                job_id,
                job_type,
                priority,
                batch_id,
                coalesce_key,
                unique_group,
                running_row["id"],
                int(coalesced_count or 0),
                _json_dumps(payload if payload is not None else {}),
                max_attempts,
                created_at,
                scheduled_for,
                recurrence,
            ),
        )
        return None

    conn.execute(
        """
        INSERT INTO jobs (
            id, job_type, status, priority, batch_id, coalesce_key, unique_group, replaces_job_id,
            coalesced_count, payload_json, result_json, result_ref, attempts, max_attempts,
            created_at, scheduled_for, recurrence, started_at, finished_at, error, worker_id
        ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?, ?, NULL, NULL, NULL, NULL)
        """,
        (
            job_id,
            job_type,
            priority,
            batch_id,
            coalesce_key,
            unique_group,
            replaces_job_id,
            int(coalesced_count or 0),
            _json_dumps(payload if payload is not None else {}),
            max_attempts,
            created_at,
            scheduled_for,
            recurrence,
        ),
    )
    return None


def _merge_payloads(existing: Any, incoming: Any) -> Any:
    if isinstance(existing, dict) and isinstance(incoming, dict):
        merged = dict(existing)
        existing_batch_ids = _payload_batch_ids(existing)
        incoming_batch_ids = _payload_batch_ids(incoming)
        for key, value in incoming.items():
            if key in {"batch_id", "batch_ids"}:
                continue
            merged[key] = value
        merged_batch_ids = list(dict.fromkeys(existing_batch_ids + incoming_batch_ids))
        if merged_batch_ids:
            merged["batch_ids"] = merged_batch_ids
            merged["batch_id"] = merged_batch_ids[-1]
        return merged
    return incoming


def _payload_batch_ids(payload: dict[str, Any]) -> list[str]:
    batch_ids: list[str] = []
    batch_id = payload.get("batch_id")
    if batch_id:
        batch_ids.append(str(batch_id))
    extra = payload.get("batch_ids")
    if isinstance(extra, list):
        for item in extra:
            if item:
                batch_ids.append(str(item))
    return list(dict.fromkeys(batch_ids))


def _min_timestamp(a: str | None, b: str | None) -> str | None:
    values = [value for value in [a, b] if value]
    if not values:
        return None
    parsed = [value for value in (_parse_timestamp(value) for value in values) if value is not None]
    if not parsed:
        return values[0]
    return _iso(min(parsed))


def enqueue_job(
    job_type: str,
    payload: dict[str, Any] | list[Any] | str | None,
    priority: int | None = None,
    scheduled_for: datetime | date | str | None = None,
    max_attempts: int = 3,
    batch_id: str | None = None,
    coalesce_key: str | None = None,
    unique_group: str | None = None,
    replaces_job_id: str | None = None,
    coalesced_count: int | None = None,
    recurrence: str | None = None,
    db_path: Path | None = None,
    job_id: str | None = None,
) -> str:
    """Queue a job and return its id.

    ``job_id`` makes the call idempotent: when a job with that id already
    exists (in any state) it is left untouched and its id returned. Callers
    that must not double-enqueue across a crash and retry (a join
    continuation, a fan-out child) derive the id from what they are doing."""
    if job_type not in JOB_TYPES:
        raise ValueError(f"Unsupported job_type: {job_type}")
    payload_obj = payload if payload is not None else {}
    if job_type in {"task.reminder", "task.prompt", "task.run_codex"} and isinstance(payload_obj, dict):
        # Canonicalize the body key and refuse bodyless tasks here, at
        # creation, where the caller can see the error — not at fire time,
        # where a recurring series would fail invisibly every day.
        from .scheduler import normalize_task_payload

        payload_obj = normalize_task_payload(job_type, payload_obj)
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        if priority is None:
            priority = priority_for_job_type(job_type)
        if coalesce_key is None and isinstance(payload_obj, dict):
            coalesce_key = coalesce_key_for_job(job_type, payload_obj)
        if unique_group is None and isinstance(payload_obj, dict):
            unique_group = unique_group_for_job(job_type, payload_obj)
        if isinstance(payload_obj, dict):
            payload_obj = _payload_with_policy(payload_obj, coalesce_key=coalesce_key, unique_group=unique_group, batch_id=batch_id)
            if batch_id is None:
                batch_id = str(payload_obj.get("batch_id") or "") or None
        if job_id is not None:
            if conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone():
                return job_id
        else:
            job_id = f"job.{_iso().replace(':', '').replace('-', '').replace('Z', '')}.{uuid.uuid4().hex[:12]}"
        created_at = _iso()
        normalized_payload = payload_obj if isinstance(payload_obj, (dict, list, str)) else {}
        coalesced = _coalesce_or_insert(
            conn,
            job_id=job_id,
            job_type=job_type,
            priority=int(priority),
            payload=normalized_payload,
            max_attempts=int(max_attempts),
            created_at=created_at,
            scheduled_for=_normalize_timestamp(scheduled_for),
            batch_id=batch_id,
            coalesce_key=coalesce_key,
            unique_group=unique_group,
            replaces_job_id=replaces_job_id,
            coalesced_count=coalesced_count,
            recurrence=recurrence,
        )
        if coalesced is not None:
            conn.commit()
            return coalesced
        conn.commit()
        return job_id
    finally:
        conn.close()


def _claimable_clause(now_iso: str) -> str:
    return "(status = 'queued' AND (scheduled_for IS NULL OR scheduled_for <= ?))"


def claim_next_job(
    worker_id: str,
    db_path: Path | None = None,
    job_types: set[str] | None = None,
    exclude_job_types: set[str] | None = None,
    type_limits: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """Claim the next queued job. When ``job_types`` is given, only jobs of
    those types are eligible (used by the end-of-capture index drain);
    ``exclude_job_types`` removes types from consideration (the main lane
    leaves long-running work to its own lanes). ``type_limits`` caps how many
    jobs of a type may be ``running`` at once, counted inside the claiming
    transaction so the cap holds across every worker and process."""
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        now_iso = _iso()
        conn.execute("BEGIN IMMEDIATE")
        type_clause = ""
        params: list[Any] = [now_iso]
        if job_types:
            placeholders = ", ".join("?" for _ in job_types)
            type_clause = f" AND jobs.job_type IN ({placeholders})"
            params.extend(sorted(job_types))
        blocked_types = set(exclude_job_types or ())
        for limited_type, limit in (type_limits or {}).items():
            running = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'running' AND job_type = ?", (limited_type,)
            ).fetchone()[0]
            if int(running) >= int(limit):
                blocked_types.add(limited_type)
        if blocked_types:
            placeholders = ", ".join("?" for _ in blocked_types)
            type_clause += f" AND jobs.job_type NOT IN ({placeholders})"
            params.extend(sorted(blocked_types))
        row = conn.execute(
            f"""
            SELECT jobs.*
            FROM jobs
            LEFT JOIN ingestion_batches ON ingestion_batches.id = jobs.batch_id
            WHERE jobs.status = 'queued' AND (jobs.scheduled_for IS NULL OR jobs.scheduled_for <= ?)
              AND COALESCE(ingestion_batches.status, '') != 'quarantined'{type_clause}
            ORDER BY jobs.priority ASC, jobs.scheduled_for ASC, jobs.created_at ASC, jobs.id ASC
            LIMIT 1
            """,
            tuple(params),
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        claimed = conn.execute(
            """
            UPDATE jobs
            SET status = 'running',
                attempts = attempts + 1,
                started_at = ?,
                worker_id = ?,
                attempt_id = ?,
                error = NULL
            WHERE id = ?
            RETURNING *
            """,
            (now_iso, worker_id, uuid.uuid4().hex, row["id"]),
        ).fetchone()
        conn.commit()
        return _row_to_job(claimed)
    finally:
        conn.close()


def _promote_due_retry_wait_jobs(conn: sqlite3.Connection) -> int:
    now_iso = _iso()
    cursor = conn.execute(
        """
        UPDATE jobs
        SET status = 'queued'
        WHERE status = 'retry_wait'
          AND scheduled_for IS NOT NULL
          AND scheduled_for <= ?
        """,
        (now_iso,),
    )
    return int(cursor.rowcount or 0)


DEFAULT_DEFER_SECONDS = 300
MAX_DEFERRALS = 12
DEFERRAL_COUNT_KEY = "deferred_count"


class JobDeferred(RuntimeError):
    """Not now — but not a failure either.

    A handler raises this when the world is temporarily in the wrong state
    for the job to run and waiting is the correct response. The distinction
    is not cosmetic: ``self_repair.restart`` deferred itself on 2026-08-16
    because other jobs were mid-run, that deferral was raised as an ordinary
    error, and the zero-backoff retry burned all three attempts in two
    seconds against a condition that needed minutes. The advice the job
    itself printed — wait for them to finish — was unfollowable. A deferral
    reschedules into the future and does not spend an attempt.
    """

    def __init__(
        self,
        reason: str,
        retry_after_seconds: int = DEFAULT_DEFER_SECONDS,
        max_deferrals: int | None = None,
        condition: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        # None = the default bound (MAX_DEFERRALS). A handler waiting on a
        # human decision (the owner raising the action tier) needs a longer
        # leash than one waiting on a sibling job to finish.
        self.max_deferrals = max_deferrals
        # Which waited-on condition this is. Each named condition counts its
        # own deferrals against its own bound; None uses the shared counter.
        # Without this, waiting hours on one condition (the action tier)
        # spends the allowance of an unrelated one (the daily budget).
        self.condition = condition


# Work blocked by the action tier is waiting on the owner, not on a sibling
# job: poll hourly for a week, then fail loudly (terminal failure escalates to
# the owner) rather than either spinning forever or silently "succeeding".
TIER_BLOCK_RETRY_SECONDS = 3600
TIER_BLOCK_MAX_DEFERRALS = 168


def _tier_blocked(reason: str) -> JobDeferred:
    """The deferral for work the action tier denied: retry when it may have changed."""
    return JobDeferred(
        f"blocked by action tier: {reason}",
        retry_after_seconds=TIER_BLOCK_RETRY_SECONDS,
        max_deferrals=TIER_BLOCK_MAX_DEFERRALS,
    )


def _finish_owned(conn: sqlite3.Connection, row: sqlite3.Row | None) -> dict[str, Any] | None:
    job = _row_to_job(row)
    if job and job["status"] in {"succeeded", "failed"}:
        record_successor(conn, job, now=_now())
    conn.commit()
    return job


def _enrichment_budget_deferral(reason: str, reset_at: str | None = None) -> JobDeferred:
    """Preserve the decision's local calendar boundary across DST and midnight."""
    from math import ceil

    from .enrichment import _quota_now, next_quota_reset

    try:
        reset = datetime.fromisoformat(str(reset_at))
    except ValueError:
        reset = None
    if reset is None or reset.tzinfo is None:
        reset = next_quota_reset(_quota_now())
    wait = max(1, ceil((reset.astimezone(UTC) - _now()).total_seconds()))
    return JobDeferred(
        f"enrichment budget exhausted: {reason}",
        retry_after_seconds=wait,
        max_deferrals=7,
        condition="budget",
    )


def defer_job(
    job_id: str,
    reason: str,
    *,
    retry_after_seconds: int = DEFAULT_DEFER_SECONDS,
    max_deferrals: int = MAX_DEFERRALS,
    condition: str | None = None,
    db_path: Path | None = None,
    attempt_id: str | None = None,
) -> dict[str, Any] | None:
    """Wait without spending an attempt; return None if this claim lost ownership."""
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT attempts, payload_json FROM jobs WHERE id = ? AND status = 'running' AND attempt_id IS ?",
            (job_id, attempt_id),
        ).fetchone()
        if row is None:
            return None
        payload = _json_loads(row["payload_json"]) or {}
        if not isinstance(payload, dict):
            payload = {}
        count_key = f"{DEFERRAL_COUNT_KEY}:{condition}" if condition else DEFERRAL_COUNT_KEY
        deferrals = int(payload.get(count_key) or 0) + 1
        if deferrals > max_deferrals:
            updated = conn.execute(
                """UPDATE jobs SET status = 'failed', finished_at = ?, error = ?, scheduled_for = NULL,
                   started_at = NULL, worker_id = NULL, child_pid = NULL
                   WHERE id = ? AND status = 'running' AND attempt_id IS ? RETURNING *""",
                (_iso(), f"deferred {max_deferrals} times without the condition clearing: {reason}", job_id, attempt_id),
            ).fetchone()
        else:
            payload[count_key] = deferrals
            updated = conn.execute(
                """UPDATE jobs SET status = 'retry_wait', attempts = ?, payload_json = ?, scheduled_for = ?,
                   started_at = NULL, worker_id = NULL, child_pid = NULL, attempt_id = NULL, error = ?
                   WHERE id = ? AND status = 'running' AND attempt_id IS ? RETURNING *""",
                (max(0, int(row["attempts"] or 0) - 1), _json_dumps(payload),
                 _iso(_now() + timedelta(seconds=max(1, int(retry_after_seconds)))),
                 f"deferred ({deferrals}/{max_deferrals}): {reason}", job_id, attempt_id),
            ).fetchone()
        return _finish_owned(conn, updated)
    finally:
        conn.close()


def mark_job_succeeded(
    job_id: str,
    result: Any = None,
    result_ref: str | None = None,
    db_path: Path | None = None,
    *,
    attempt_id: str | None = None,
) -> dict[str, Any] | None:
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        row = conn.execute(
            """UPDATE jobs SET status = 'succeeded', result_json = ?, result_ref = ?, finished_at = ?,
               error = NULL, child_pid = NULL
               WHERE id = ? AND status = 'running' AND attempt_id IS ? RETURNING *""",
            (_json_dumps(result) if result is not None else None, result_ref, _iso(), job_id, attempt_id),
        ).fetchone()
        return _finish_owned(conn, row)
    finally:
        conn.close()


def mark_job_failed(
    job_id: str,
    error: str,
    retry: bool = True,
    db_path: Path | None = None,
    *,
    result: dict[str, Any] | None = None,
    attempt_id: str | None = None,
) -> dict[str, Any] | None:
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        now = _iso()
        row = conn.execute(
            """UPDATE jobs SET
               status = CASE WHEN ? AND attempts < max_attempts THEN 'retry_wait' ELSE 'failed' END,
               scheduled_for = CASE WHEN ? AND attempts < max_attempts THEN ? ELSE NULL END,
               attempt_id = CASE WHEN ? AND attempts < max_attempts THEN NULL ELSE attempt_id END,
               finished_at = ?, error = ?, started_at = NULL, worker_id = NULL, child_pid = NULL,
               result_json = COALESCE(?, result_json)
               WHERE id = ? AND status = 'running' AND attempt_id IS ? RETURNING *""",
            (retry, retry, now, retry, now, str(error),
             _json_dumps(result) if result is not None else None, job_id, attempt_id),
        ).fetchone()
        return _finish_owned(conn, row)
    finally:
        conn.close()


def list_jobs(status: str | None = None, limit: int = 50, db_path: Path | None = None) -> list[dict[str, Any]]:
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        if status:
            rows = conn.execute(
                """
                SELECT *
                FROM jobs
                WHERE status = ?
                ORDER BY created_at DESC, priority ASC, id ASC
                LIMIT ?
                """,
                (status, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT *
                FROM jobs
                ORDER BY created_at DESC, priority ASC, id ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [dict(_row_to_job(row) or {}) for row in rows]
    finally:
        conn.close()


def get_job(job_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row)
    finally:
        conn.close()


def set_child_pid(
    job_id: str, pid: int | None, db_path: Path | None = None, *, attempt_id: str | None = None,
) -> None:
    """Record (or clear) the process a running job spawned. Best-effort."""
    try:
        conn = _connect(db_path)
        try:
            ensure_jobs_table(conn)
            conn.execute(
                "UPDATE jobs SET child_pid = ? WHERE id = ? AND status = 'running' AND attempt_id IS ?",
                (pid, job_id, attempt_id),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _kill_child_group(pid: int) -> bool:
    """SIGKILL the child and every process it started — including commands it
    ran in their own process groups. False when there was nothing to kill."""
    from .proctree import kill_tree

    return kill_tree(pid)


def cancel_job(job_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        now_iso = _iso()
        # A running job with a recorded child is killed, not just relabelled:
        # canceling a delegation must stop the work, not hide it. Mark it
        # canceled first so the worker, seeing the process die, does not
        # overwrite the status with "failed".
        conn.execute("BEGIN IMMEDIATE")
        # An old occurrence is a handle to the entire series. Preserve its
        # outcome and cancel the active tip under the same lock as release.
        source = conn.execute("SELECT series_id FROM jobs WHERE id=?", (job_id,)).fetchone()
        series = (source and source["series_id"]) or job_id
        row = conn.execute(
            """SELECT id, status, child_pid FROM jobs WHERE (id=? OR series_id=?)
               AND status IN ('queued','running','retry_wait','held','pending_recurrence')""",
            (series, series),
        ).fetchone()
        if row:
            job_id = row["id"]
        child_pid = int(row["child_pid"]) if row is not None and row["status"] == "running" and row["child_pid"] else None
        conn.execute(
            """
            UPDATE jobs
            SET status = 'canceled',
                finished_at = ?,
                attempt_id = NULL,
                child_pid = NULL,
                error = COALESCE(error, 'canceled by user')
            WHERE id = ? AND status IN ('queued','running','retry_wait','held','pending_recurrence')
            """,
            (now_iso, job_id),
        )
        conn.commit()
        if child_pid:
            _kill_child_group(child_pid)
        return get_job(job_id, db_path=db_path)
    finally:
        conn.close()


def _job_was_canceled(job_id: Any, db_path: Path | None) -> bool:
    try:
        job = get_job(str(job_id), db_path=db_path)
    except Exception:
        return False
    return bool(job) and job.get("status") == "canceled"


def archive_stale_failures(older_than_days: int = 14, db_path: Path | None = None) -> dict[str, Any]:
    """Move old terminal failures out of the interoceptive field of view.

    A failed row is evidence while the failure is live; once the cause is
    fixed (or the job superseded), the row is history — but the deviation
    scan counts status='failed' forever, so Jake keeps reporting a nine-day
    outage that ended on 2026-07-15 as if it were current. Archiving flips
    the status to 'archived': the record and its error stay intact and
    queryable (`jobs list --status archived`), while audits, deviation
    scans, and self-reports stop treating settled history as a live wound.
    Only terminal states age out; queued/running/retry_wait are never
    touched, and `retry` still accepts a job that was archived by mistake."""
    days = max(int(older_than_days), 1)
    cutoff = _iso(_now() - timedelta(days=days))
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        rows = conn.execute(
            """
            SELECT id, job_type, status, created_at FROM jobs
            WHERE status IN ('failed', 'canceled') AND created_at < ?
            ORDER BY created_at
            """,
            (cutoff,),
        ).fetchall()
        conn.execute(
            "UPDATE jobs SET status = 'archived' WHERE status IN ('failed', 'canceled') AND created_at < ?",
            (cutoff,),
        )
        conn.commit()
        return {
            "archived_count": len(rows),
            "cutoff": cutoff,
            "archived": [
                {"id": r[0], "job_type": r[1], "was_status": r[2], "created_at": r[3]} for r in rows
            ],
        }
    finally:
        conn.close()


def retry_job(job_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        now_iso = _iso()
        conn.execute(
            """
            UPDATE jobs
            SET status = 'queued',
                scheduled_for = ?,
                finished_at = NULL,
                error = NULL,
                started_at = NULL,
                worker_id = NULL,
                attempt_id = NULL,
                child_pid = NULL
            WHERE id = ? AND status IN ('failed', 'retry_wait', 'canceled', 'archived')
                AND (recurrence IS NULL OR status='retry_wait')
            """,
            (now_iso, job_id),
        )
        conn.commit()
        return get_job(job_id, db_path=db_path)
    finally:
        conn.close()


def _normalize_job_result(result: Any) -> tuple[Any, str | None]:
    if result is None:
        return None, None
    if isinstance(result, Path):
        return {"path": str(result)}, str(result)
    if is_dataclass(result):
        data = asdict(result)
        ref = None
        for key in ("report_path", "path", "artifact_path", "state_path", "draft_path"):
            value = data.get(key)
            if value:
                ref = str(value)
                break
        for key, value in list(data.items()):
            if isinstance(value, Path):
                data[key] = str(value)
            elif isinstance(value, list):
                data[key] = [str(item) if isinstance(item, Path) else item for item in value]
        return data, ref
    if isinstance(result, dict):
        ref = None
        for key in ("report_path", "path", "artifact_path", "state_path", "draft_path"):
            value = result.get(key)
            if value:
                ref = str(value)
                break
        return result, ref
    return result, None


def _resolve_vault(payload: dict[str, Any], fallback: Path | None = None) -> Path:
    value = payload.get("vault") or payload.get("vault_path")
    if value:
        return Path(str(value))
    return fallback or vault_root()


def _resolve_db_path(payload: dict[str, Any], fallback: Path | None = None) -> Path | None:
    value = payload.get("db_path")
    if value:
        return Path(str(value))
    return fallback


def _resolve_batch_id(payload: dict[str, Any]) -> str | None:
    value = payload.get("batch_id")
    if value:
        return str(value)
    return None


def dispatch_job(
    job: dict[str, Any],
    *,
    vault: Path | None = None,
    db_path: Path | None = None,
    provider: str | None = None,
    model: str | None = None,
) -> Any:
    payload = job.get("payload") if isinstance(job, dict) else {}
    if not isinstance(payload, dict):
        payload = {}
    job_type = str(job.get("job_type") or "").strip()
    vault = _resolve_vault(payload, fallback=vault)
    db_path = _resolve_db_path(payload, fallback=db_path)
    batch_id = _resolve_batch_id(payload)

    handler = _JOB_HANDLERS.get(job_type)
    if handler is not None:
        return handler(job, payload, job_type, vault, db_path, provider, model, batch_id)

    raise ValueError(f"Unsupported job_type: {job_type}")


# One handler per job type (was a 480-line if-chain inside dispatch_job).
# Each receives the resolved job context; bodies are unchanged.

def _job_index_rebuild_record(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .rebuild_index import rebuild_index

    embeddings_file = Path(str(payload.get("embeddings_file"))) if payload.get("embeddings_file") else None
    return rebuild_index(vault=vault, db_path=db_path, embeddings_file=embeddings_file)


def _job_index_rebuild_all(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .rebuild_index import rebuild_index

    embeddings_file = Path(str(payload.get("embeddings_file"))) if payload.get("embeddings_file") else None
    return rebuild_index(vault=vault, db_path=db_path, embeddings_file=embeddings_file)


def _job_index_embed_pending(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .rebuild_index import embed_pending_records

    embeddings_file = Path(str(payload.get("embeddings_file"))) if payload.get("embeddings_file") else None
    return embed_pending_records(vault=vault, db_path=db_path, embeddings_file=embeddings_file)


def _job_ingest_scan_path(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .ingest import scan_path
    from .ingest_batches import create_batch

    scan_target = payload.get("path") or payload.get("source_path") or payload.get("root")
    if not scan_target:
        raise ValueError("ingest.scan_path requires path")
    if not batch_id:
        batch_id = create_batch(str(Path(str(scan_target)).resolve()), "scan", payload, db_path=db_path)
        payload["batch_id"] = batch_id
    return scan_path(Path(str(scan_target)), vault=vault, db_path=db_path, queue_jobs=True, batch_id=batch_id, batch_mode=str(payload.get("mode") or "scan"), batch_options=payload)


def _job_ingest_parse_file(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .ingest import parse_file

    artifact_id = str(payload.get("artifact_id") or "").strip()
    source_path = str(payload.get("source_path") or "").strip()
    artifact_hash = str(payload.get("artifact_hash") or "").strip()
    if not artifact_id or not source_path or not artifact_hash:
        raise ValueError("ingest.parse_file requires artifact_id, source_path, and artifact_hash")
    return parse_file(
        artifact_id=artifact_id,
        source_path=source_path,
        artifact_hash=artifact_hash,
        file_name=str(payload.get("file_name") or Path(source_path).name),
        file_ext=str(payload.get("file_ext") or Path(source_path).suffix),
        source_type=str(payload.get("source_type") or "text"),
        imported_at=str(payload.get("imported_at") or _iso()),
        modified_at=str(payload.get("modified_at") or _iso()),
        size_bytes=int(payload.get("size_bytes") or 0),
        sensitivity=str(payload.get("sensitivity") or "medium"),
        source_uri=payload.get("source_uri"),
        db_path=db_path,
        vault=vault,
        extracted_text_ref=payload.get("extracted_text_ref"),
        batch_id=batch_id,
    )


def _job_ingest_extract_evidence(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .ingest import extract_evidence

    artifact_id = str(payload.get("artifact_id") or "").strip()
    source_path = str(payload.get("source_path") or "").strip()
    artifact_hash = str(payload.get("artifact_hash") or "").strip()
    if not artifact_id or not source_path or not artifact_hash:
        raise ValueError("ingest.extract_evidence requires artifact_id, source_path, and artifact_hash")
    return extract_evidence(
        artifact_id=artifact_id,
        source_path=source_path,
        artifact_hash=artifact_hash,
        file_name=str(payload.get("file_name") or Path(source_path).name),
        file_ext=str(payload.get("file_ext") or Path(source_path).suffix),
        source_type=str(payload.get("source_type") or "text"),
        imported_at=str(payload.get("imported_at") or _iso()),
        modified_at=str(payload.get("modified_at") or _iso()),
        size_bytes=int(payload.get("size_bytes") or 0),
        sensitivity=str(payload.get("sensitivity") or "medium"),
        extracted_text_ref=payload.get("extracted_text_ref"),
        source_uri=payload.get("source_uri"),
        db_path=db_path,
        vault=vault,
        batch_id=batch_id,
    )


def _job_ingest_reindex_artifact(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .ingest import reindex_artifact

    artifact_id = str(payload.get("artifact_id") or "").strip()
    source_path = str(payload.get("source_path") or "").strip()
    artifact_hash = str(payload.get("artifact_hash") or "").strip()
    if not artifact_id or not source_path or not artifact_hash:
        raise ValueError("ingest.reindex_artifact requires artifact_id, source_path, and artifact_hash")
    return reindex_artifact(
        artifact_id=artifact_id,
        source_path=source_path,
        artifact_hash=artifact_hash,
        batch_id=batch_id,
        db_path=db_path,
        vault=vault,
    )


def _job_analyst_scan(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .analyst_ops import run_analyst_scan

    return run_analyst_scan(vault=vault, provider=provider, model=model)


def _job_analyst_self_scan(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .analyst_ops import run_self_analyst_scan

    return run_self_analyst_scan(vault=vault, provider=provider, model=model, db_path=db_path)


def _job_self_evaluate(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from ..config import load_config
    from .self_eval import run_self_evaluation

    return run_self_evaluation(vault, db_path=db_path, config=load_config())


def _job_self_repair_propose(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from ..config import load_config
    from ..providers.base import LisanLLM
    from .self_repair import propose

    cfg = load_config()
    from .authority import rule as authority_rule

    if not authority_rule("self_repair.propose", vault=vault, config=cfg,
                          detail={"loop": payload.get("loop_id")}).allowed:
        raise _tier_blocked("self-repair proposal action is not enabled")
    loop_id = str(payload.get("loop_id") or "").strip()
    if not loop_id:
        raise ValueError("self_repair.propose requires loop_id")
    llm = LisanLLM(cfg, db_path)

    def author(prompt: str) -> str:
        response = llm.complete(prompt, agent="self_repair_author", significance="high")
        return str(getattr(response, "text", response))

    repo = Path(str(payload.get("repo") or Path(__file__).resolve().parents[2])).resolve()
    candidate_paths = [str(item) for item in (payload.get("candidate_paths") or [])]
    proposal = propose(
        vault=vault,
        repo=repo,
        loop_id=loop_id,
        loop_path=Path(str(payload["loop_path"])) if payload.get("loop_path") else None,
        candidate_paths=candidate_paths or None,
        author=author,
        db_path=db_path,
        test_command=[str(item) for item in payload["test_command"]] if payload.get("test_command") else None,
        targeted_command=[str(item) for item in (payload.get("targeted_command") or [])] or None,
        worktree_root=Path(str(payload["worktree_root"])) if payload.get("worktree_root") else None,
        author_id="resident-agent",
        verifier_id="deterministic-test-harness",
    )
    notified = False
    try:
        from .adjutant_confirmations import confirmation_keyboard
        from .scheduler import _deliver_owner_message

        if proposal.confirmation_id:
            _deliver_owner_message(
                proposal.telegram_message,
                config=cfg,
                reply_markup=confirmation_keyboard(proposal.confirmation_id),
            )
        else:
            _deliver_owner_message(proposal.telegram_message, config=cfg)
        notified = True
    except Exception:
        # The proposal and confirmation remain durable; the scheduler or
        # owner can retry delivery without regenerating the patch.
        pass

    # Owner decision 2026-11-04: a verified proposal applies on its own once
    # action_tier=4 — queue Phase B immediately rather than waiting on a
    # human to run `lisan self apply`. _job_self_repair_apply re-checks the
    # authority rule itself, so this queues even when the tier is too low;
    # it will defer (retry hourly, not succeed) until the owner raises it.
    apply_job_id = enqueue_job(
        "self_repair.apply",
        {"vault": str(vault), "repo": str(repo), "proposal_id": proposal.proposal_id},
        db_path=db_path,
    )
    return {"proposal_id": proposal.proposal_id, "report": str(proposal.report_path),
            "confirmation_id": proposal.confirmation_id, "notified": notified,
            "patch_hash": proposal.patch_hash, "apply_job_id": apply_job_id}


def _job_self_repair_apply(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from ..config import load_config
    from .self_repair import apply_approved_proposal

    cfg = load_config()
    from .authority import rule as authority_rule

    proposal_id = str(payload.get("proposal_id") or "").strip()
    if not authority_rule("self_repair.apply", vault=vault, config=cfg,
                          detail={"proposal": proposal_id}).allowed:
        raise _tier_blocked(f"self-repair apply action is not enabled (proposal {proposal_id})")
    if not proposal_id:
        raise ValueError("self_repair.apply requires proposal_id")
    repo = Path(str(payload.get("repo") or Path(__file__).resolve().parents[2])).resolve()
    applied = apply_approved_proposal(vault=vault, repo=repo, proposal_id=proposal_id, db_path=db_path, config=cfg)
    explanation = _explain_self_repair_apply(vault, applied, cfg, db_path)
    try:
        from .scheduler import _deliver_owner_message

        _deliver_owner_message(
            f"Self-repair applied: {applied.proposal_id} -> commit {applied.commit}\n\n"
            f"{explanation}\n\nRestart queued: {applied.restart_job_id}.",
            config=cfg,
        )
    except Exception:
        # The applied commit and queued restart are durable regardless.
        pass
    return {"proposal_id": applied.proposal_id, "commit": applied.commit,
            "restart_job_id": applied.restart_job_id, "report": str(applied.report_path),
            "explanation": explanation}


def _explain_self_repair_apply(vault: Path, applied: Any, cfg: dict[str, Any], db_path: Path | None) -> str:
    """A few plain-English sentences on what an applied patch changed and
    why, for the owner's Telegram notification. Best-effort: a summarization
    failure must never block the notification that the apply already
    happened, so this always falls back to a deterministic sentence built
    from the loop's own summary and the changed file paths."""
    from ..frontmatter import load_markdown
    from .self_repair import find_loop_summary, read_proposal_patch

    try:
        report_fm = load_markdown(applied.report_path).frontmatter
        loop_id = str(report_fm.get("loop_id") or (report_fm.get("links") or [""])[0] or "")
        patch, paths = read_proposal_patch(applied.report_path)
    except Exception:
        return f"Applied proposal {applied.proposal_id}; could not read its own report for details."
    why = find_loop_summary(vault, loop_id) or loop_id or "a recurring issue the agent noticed on its own"
    changed = ", ".join(paths) or "its proposed files"
    fallback = f"Changed {changed} to address: {why}"

    try:
        from ..providers.base import LisanLLM

        llm = LisanLLM(cfg, db_path)
        prompt = (
            "In 2-3 short, plain-English sentences for a non-programmer owner, explain what this "
            "code patch changes and why. Do not quote the diff or use code syntax.\n\n"
            f"Problem being fixed: {why}\n\n"
            f"Files changed: {', '.join(paths)}\n\n"
            f"Patch:\n{patch}\n"
        )
        response = llm.complete(prompt, agent="self_repair_notifier", significance="low")
        text = str(getattr(response, "text", response) or "").strip()
        return text or fallback
    except Exception:
        return fallback


def _job_self_repair_restart(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .restart import restart_service

    result = restart_service(db_path=db_path, exclude_job_id=str(job.get("id") or ""))
    if result.get("reason") == "jobs_in_flight":
        # Waiting is the whole point of the guard — come back later
        # rather than spending an attempt on a condition that has not
        # had time to change.
        running = ", ".join(str(item.get("id")) for item in result.get("running_jobs") or [])
        raise JobDeferred(
            f"restart is waiting on jobs still mid-run: {running or 'unknown'}",
        )
    if not result.get("restarted"):
        raise RuntimeError(result.get("reason") or "self-repair service restart failed")
    return result


def _job_self_repair_bake_check(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .self_repair import run_bake_check

    proposal_id = str(payload.get("proposal_id") or "").strip()
    if not proposal_id:
        raise ValueError("self_repair.bake_check requires proposal_id")
    repo = Path(str(payload.get("repo") or Path(__file__).resolve().parents[2])).resolve()
    return run_bake_check(vault, proposal_id, repo=repo, db_path=db_path)


def _job_deviation_scan(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from ..config import load_config
    from .deviations import scan_deviations

    return scan_deviations(vault, db_path=db_path, config=load_config())


def _job_enrichment_seek(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from ..config import load_config
    from .enrichment import seek
    from .research import installed_owner_providers, installed_published_providers

    entity_path = str(payload.get("entity_path") or "").strip()
    loop_id = str(payload.get("loop_id") or "").strip()
    deficit_id = str(payload.get("deficit_id") or "").strip()
    deficit = str(payload.get("deficit") or "").strip()
    if not entity_path or not loop_id or not deficit_id or not deficit:
        raise ValueError("enrichment.seek requires entity_path, loop_id, deficit_id, and deficit")
    cfg = load_config()
    providers = installed_owner_providers(vault=vault, config=cfg)
    published_providers = installed_published_providers(config=cfg)
    historical = [Path(str(item)) for item in (payload.get("historical_transcripts") or [])]
    result = seek(
        vault=vault,
        db_path=db_path,
        loop_id=loop_id,
        deficit_id=deficit_id,
        deficit=deficit,
        entity_path=Path(entity_path),
        config=cfg,
        current_transcript=Path(str(payload["current_transcript"])) if payload.get("current_transcript") else None,
        historical_transcripts=historical,
        providers=providers,
        published_providers=published_providers,
    )
    if result.get("status") == "blocked":
        raise _tier_blocked(str(result.get("reason") or "enrichment action tier is not enabled"))
    if result.get("status") == "budget_exhausted":
        # Not a result: the work did not happen. Wait for the cap to reset.
        raise _enrichment_budget_deferral(
            str(result.get("reason") or "daily enrichment cap reached"), result.get("reset_at"),
        )
    if result.get("status") == "failed":
        # entity_path_missing and kin: raise so the worker records a failure
        # (retry, then terminal escalation) instead of a success.
        raise RuntimeError(f"enrichment.seek failed: {result.get('reason') or 'unknown'}")
    if result.get("status") == "pending":
        from .jobs import enqueue_job as _enqueue_job

        _enqueue_job(
            "enrichment.retry_pending",
            {"pending_path": result["pending_path"], "vault": str(vault)},
            max_attempts=3,
            db_path=db_path,
        )
    return result


def _job_enrichment_retry_pending(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .enrichment import retry_pending

    pending_path = str(payload.get("pending_path") or "").strip()
    if not pending_path:
        raise ValueError("enrichment.retry_pending requires pending_path")
    return retry_pending(Path(pending_path), vault=vault, db_path=db_path)


def _job_prediction_reconcile(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .predictions import run_prediction_reconcile

    return run_prediction_reconcile(vault=vault, provider=provider, model=model, db_path=db_path)


def _job_corpus_audit_priors(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .attribution_priors import mine_attribution_priors

    return mine_attribution_priors(vault, db_path=db_path)


def _job_dreamer_maintenance(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .dreamer_ops import run_dreamer_task

    task = str(payload.get("task") or "compress")
    return run_dreamer_task(vault=vault, task=task, provider=provider, model=model)


def _job_dreamer_reconcile_beliefs(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .dreamer_ops import run_dreamer_task

    return run_dreamer_task(vault=vault, task="reconcile", provider=provider, model=model)


def _job_manifest_regenerate(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .manifest_gen import generate_manifests

    manifests = generate_manifests(vault=vault, write=True)
    return {"manifests": sorted(manifests.keys())}


def _job_pattern_audit(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .dreamer_ops import audit_patterns, format_pattern_audit

    report = audit_patterns(vault)
    out = vault / "reports" / f"pattern-audit-{_iso().replace(':', '').replace('-', '').replace('Z', '')}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(format_pattern_audit(report), encoding="utf-8")
    return {"report_path": str(out), "report": report}


def _job_skeptic_review_pattern(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .analyst_ops import review_pattern

    pattern_path = payload.get("pattern_path")
    if not pattern_path and payload.get("pattern_id"):
        pattern_path = _find_pattern_path(vault, str(payload.get("pattern_id")))
    if not pattern_path:
        raise ValueError("skeptic.review_pattern requires pattern_path or pattern_id")
    review = review_pattern(
        vault=vault,
        pattern_path=Path(str(pattern_path)),
        provider=provider,
        model=model,
    )
    if review is None:
        # review_pattern returns None when today's review already exists
        # (new_skeptical_review's FileExistsError, caught there). That is a
        # legitimate same-day no-op, so report it as a status dict rather
        # than opting this type out of the default validator — an opt-out
        # would also let a genuinely broken handler returning None be
        # recorded as succeeded, which is the defect class the default
        # validator exists to catch.
        return {
            "status": "already_reviewed",
            "pattern_path": str(pattern_path),
            "reason": "no new review written; a review for today already exists",
        }
    return review


def _job_writer_extract_turn(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .capture import capture_text

    text = str(payload.get("text") or "")
    if not text:
        raise ValueError("writer.extract_turn requires text")
    return capture_text(
        vault=vault,
        text=text,
        conversation_id=payload.get("conversation_id"),
        speaker=str(payload.get("speaker") or "USER"),
        provider=provider or payload.get("provider"),
        model=model or payload.get("model"),
        conversation_policy=payload.get("conversation_policy") if isinstance(payload.get("conversation_policy"), dict) else None,
        queue_background=False,
        db_path=db_path,
    )


def _job_capture_observe(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .enrichment import resolve_owner_clarification
    from .memory_pipeline import run_memory_pipeline

    text = str(payload.get("text") or "")
    if not text:
        raise ValueError("capture.observe requires text")
    owner_clarification = resolve_owner_clarification(
        vault=vault,
        text=text,
        conversation_id=payload.get("conversation_id"),
        transcript_path=vault / "transcripts" / f"{today_iso()}.md",
        db_path=db_path,
    )
    result = run_memory_pipeline(
        vault=vault,
        text=text,
        conversation_id=payload.get("conversation_id"),
        provider=provider or payload.get("provider"),
        model=model or payload.get("model"),
        db_path=db_path,
        observed_response=str(payload.get("response") or ""),
        observed_tool_calls=payload.get("tool_calls") if isinstance(payload.get("tool_calls"), list) else [],
    )
    # Learning loop, step 1: freeze what this turn did (tool calls, skills
    # used) for the reviewer that comes later. Deterministic, no model call,
    # and it must never be able to fail the capture it observes.
    try:
        from ..config import load_config
        from .learning import record_turn_event

        record_turn_event(
            payload, job_id=str(job.get("id")), vault=vault, db_path=db_path, config=load_config(),
        )
    except Exception as exc:
        try:
            from .log import log_error

            log_error(vault, "learning.record_turn_event", exc)
        except Exception:
            pass
    # Living entity stories: every entity that received new material gets
    # its narrative re-told. This ran inside capture_text on the legacy
    # path; the observer bypasses that, so enqueue the rewrites here — or
    # entity stories never grow past their first stub.
    rewrites = _enqueue_entity_rewrites(
        result, vault=vault, conversation_id=payload.get("conversation_id"), db_path=db_path,
    )
    # Post-turn job planning is the seam the maintenance drives hang off
    # (analyst, dreamer, self-eval, deviation scan). The legacy path runs
    # it inside capture_text; the observer must run it here — bypassing
    # it silenced every drive from 2026-07-05 to 2026-07-15.
    post_turn: list[dict[str, Any]] = []
    if result.action != "skip":
        from .capture import enqueue_post_turn_jobs

        post_turn = enqueue_post_turn_jobs(
            result,
            vault=vault,
            text=text,
            conversation_id=payload.get("conversation_id"),
            db_path=db_path,
        )
    return {
        "action": result.action,
        "mode": result.mode,
        "draft": str(result.draft_path) if result.draft_path else None,
        "skeptic_approved": result.skeptic_approved,
        "owner_clarification": owner_clarification,
        "entity_rewrites_queued": rewrites,
        "post_turn_jobs_queued": post_turn,
    }


def _job_plan_run(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .plans import run_plan_step
    from .scheduler import current_send_fn

    outcome = run_plan_step(
        job,
        vault=vault,
        db_path=db_path,
        provider=provider,
        model=model,
        send_fn=current_send_fn(),
    )
    if outcome.get("status") == "failed":
        # The plan already attempted its single failure report.
        raise OccurrenceFailure(
            outcome.get("reason_code", "plan_step_failed"),
            str(outcome.get("result") or "plan step failed"), result=outcome,
        )
    return outcome


def _job_agent_delegate(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .delegation import run_delegation

    return run_delegation(job, vault=vault, db_path=db_path)


def _job_skill_review(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .scheduler import current_send_fn
    from .skill_review import run_review_job

    return run_review_job(job, vault=vault, db_path=db_path, send_fn=current_send_fn())


def _job_agent_delegate_report(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .delegation import run_delegation_report
    from .scheduler import current_send_fn

    return run_delegation_report(job, vault=vault, db_path=db_path, send_fn=current_send_fn())


def _job_adjutant_cycle(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    # The alarm clock for materialized schedule records: the job only
    # says "check now" — the records decide what is actually due, the
    # gate decides what may act, and the cycle advancing next_run
    # re-materializes the next alarm. Cadence never lives in the DB.
    from .adjutant_runner import run_cycle

    result = run_cycle(vault, db_path)
    return {
        "halted": result.get("halted", False),
        "verdicts": len(result.get("verdicts", [])),
        "executed": len(result.get("executed", [])),
    }


def _job_task(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .scheduler import current_send_fn, run_task_job

    return run_task_job(
        job,
        vault=vault,
        db_path=db_path,
        provider=provider,
        model=model,
        send_fn=current_send_fn(),
    )


def _job_entity_rewrite_story(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .entity_story import rewrite_entity_story

    entity_path_str = str(payload.get("entity_path") or "").strip()
    if not entity_path_str:
        raise ValueError("entity.rewrite_story requires entity_path")
    entity_path = Path(entity_path_str)
    draft_path_str = str(payload.get("draft_path") or "").strip()
    transcript_path_str = str(payload.get("transcript_path") or "").strip()
    return rewrite_entity_story(
        vault=vault,
        entity_path=entity_path,
        draft_path=Path(draft_path_str) if draft_path_str else None,
        transcript_path=Path(transcript_path_str) if transcript_path_str else None,
        conversation_id=payload.get("conversation_id"),
        provider=provider or payload.get("provider"),
        model=model or payload.get("model"),
        db_path=db_path,
        force_compact=bool(payload.get("force_compact")),
    )


def _job_self_update_check(job: dict[str, Any], payload: dict[str, Any], job_type: str, vault: Path, db_path: Path | None, provider: str | None, model: str | None, batch_id: str | None) -> Any:
    from .self_update import run_periodic_check

    return run_periodic_check(vault, db_path=db_path)


_JOB_HANDLERS: dict[str, Any] = {
    "index.rebuild_record": _job_index_rebuild_record,
    "index.rebuild_all": _job_index_rebuild_all,
    "index.embed_pending": _job_index_embed_pending,
    "ingest.scan_path": _job_ingest_scan_path,
    "ingest.parse_file": _job_ingest_parse_file,
    "ingest.extract_evidence": _job_ingest_extract_evidence,
    "ingest.reindex_artifact": _job_ingest_reindex_artifact,
    "analyst.scan": _job_analyst_scan,
    "analyst.self_scan": _job_analyst_self_scan,
    "self.evaluate": _job_self_evaluate,
    "self_repair.propose": _job_self_repair_propose,
    "self_repair.apply": _job_self_repair_apply,
    "self_repair.restart": _job_self_repair_restart,
    "self_repair.bake_check": _job_self_repair_bake_check,
    "deviation.scan": _job_deviation_scan,
    "enrichment.seek": _job_enrichment_seek,
    "enrichment.retry_pending": _job_enrichment_retry_pending,
    "prediction.reconcile": _job_prediction_reconcile,
    "corpus.audit_priors": _job_corpus_audit_priors,
    "dreamer.maintenance": _job_dreamer_maintenance,
    "dreamer.reconcile_beliefs": _job_dreamer_reconcile_beliefs,
    "manifest.regenerate": _job_manifest_regenerate,
    "pattern.audit": _job_pattern_audit,
    "skeptic.review_pattern": _job_skeptic_review_pattern,
    "writer.extract_turn": _job_writer_extract_turn,
    "capture.observe": _job_capture_observe,
    "plan.run": _job_plan_run,
    "agent.delegate": _job_agent_delegate,
    "skill.review": _job_skill_review,
    "agent.delegate_report": _job_agent_delegate_report,
    "adjutant.cycle": _job_adjutant_cycle,
    "self_update.check": _job_self_update_check,
    "task.reminder": _job_task,
    "task.prompt": _job_task,
    "task.run_codex": _job_task,
    "entity.rewrite_story": _job_entity_rewrite_story,
}


def _enqueue_entity_rewrites(result, *, vault: Path, conversation_id, db_path) -> int:
    """Queue an entity.rewrite_story job for each entity this turn advanced.

    Two sources: entities the writer explicitly touched, PLUS existing
    entities named anywhere in the recent conversation thread. The second
    source is essential — a conversation about one person quickly shifts to
    pronouns ("she never married"), and the isolated-turn writer stops naming
    the entity, so without this an ongoing story would freeze the moment the
    user stops repeating the name."""
    from ..frontmatter import load_markdown
    from .job_policy import priority_for_job_type

    touched: dict[str, Path] = {}
    for entity_path in (getattr(result, "entities_touched", None) or []):
        touched[str(entity_path)] = entity_path
    for entity_path in _entities_named_in_conversation(vault, conversation_id):
        touched.setdefault(str(entity_path), entity_path)

    count = 0
    for entity_path in touched.values():
        try:
            entity_id = str(load_markdown(entity_path).frontmatter.get("id") or "").strip()
        except Exception:
            entity_id = ""
        payload = {
            "vault": str(vault),
            "entity_path": str(entity_path),
            "entity_id": entity_id or str(entity_path),
            "draft_path": str(result.draft_path or ""),
            "transcript_path": str(result.transcript_path or ""),
            "conversation_id": conversation_id,
        }
        payload = {k: v for k, v in payload.items() if v not in (None, "")}
        try:
            enqueue_job("entity.rewrite_story", payload, priority=priority_for_job_type("entity.rewrite_story"), db_path=db_path)
            count += 1
        except Exception:
            continue
    return count


def _entities_named_in_conversation(vault: Path, conversation_id, limit: int = 8) -> list[Path]:
    """Existing entity files whose canonical name or first name appears in the
    last few turns of this conversation. Bounded and deterministic — coalescing
    on the queue collapses repeat triggers for the same entity."""
    if not conversation_id:
        return []
    try:
        from ..frontmatter import load_markdown
        from .narrative_state import conversation_history

        turns = conversation_history(vault, conversation_id)
    except Exception:
        return []
    if not turns:
        return []
    window = " ".join(str(t.get("text") or "") for t in turns[-limit:]).lower()
    if not window.strip():
        return []
    found: list[Path] = []
    for entity_path in (vault / "entities").rglob("*.md"):
        try:
            fm = load_markdown(entity_path).frontmatter
        except Exception:
            continue
        name = str(fm.get("canonical_name") or "").strip()
        if not name:
            continue
        # full name, or a distinctive first name (>=4 chars to avoid "Al"/"Jo")
        first = name.split()[0]
        if name.lower() in window or (len(first) >= 4 and f" {first.lower()} " in f" {window} "):
            found.append(entity_path)
    return found



def run_jobs_worker(
    *,
    vault: Path | None = None,
    db_path: Path | None = None,
    provider: str | None = None,
    model: str | None = None,
    worker_id: str | None = None,
    max_jobs: int | None = None,
    job_types: set[str] | None = None,
    exclude_job_types: set[str] | None = None,
    type_limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Drain the queue once and return — claims jobs until none remain (it does
    not sleep waiting for new work). ``job_types`` restricts which job types are
    claimed; ``max_jobs`` bounds how many are processed."""
    db_path = db_path or sqlite_path()
    worker_id = worker_id or f"worker.{_iso().replace(':', '').replace('-', '').replace('Z', '')}.{uuid.uuid4().hex[:8]}"
    processed: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    successes: list[dict[str, Any]] = []
    deferrals: list[dict[str, Any]] = []

    try:
        from .delegation import reap_overdue_delegations

        # Before the generic reclaim: an overdue child is failed, never requeued.
        reap_overdue_delegations(db_path, vault=vault)
    except Exception:
        pass
    _settle_delegation_groups(vault, db_path)  # the guarantee; the per-child call below is the fast path
    reclaimed = reclaim_stale_running_jobs(db_path)
    if reclaimed:
        try:
            from .log import get_logger

            get_logger(vault or vault_root()).info(f"jobs.reclaimed_stale count={reclaimed}")
        except Exception:
            pass
    _drain_recurrences(db_path)
    while True:
        _promote_ready_retry_wait_jobs(db_path)
        job = claim_next_job(
            worker_id, db_path=db_path, job_types=job_types,
            exclude_job_types=exclude_job_types, type_limits=type_limits,
        )
        if job is None:
            break
        try:
            from .wake import hold_awake

            # A claimed job must not be sliced across darkwakes on a
            # sleeping Mac — pin the machine awake for its duration
            # (generous cap: codex runs are legitimately long).
            with hold_awake(f"job {job['id']}", cap_seconds=3600):
                result = dispatch_job(job, vault=vault, db_path=db_path, provider=provider, model=model)
            validate_job_output(str(job.get("job_type") or ""), result)
            result_data, result_ref = _normalize_job_result(result)
            updated = mark_job_succeeded(
                job["id"], result=result_data, result_ref=result_ref, db_path=db_path,
                attempt_id=job["attempt_id"],
            )
            processed.append(updated or get_job(job["id"], db_path=db_path) or job)
            if updated is not None:
                successes.append(updated)
                _record_self_episode(vault, updated, db_path=db_path)
        except OccurrenceFailure as exc:
            updated = mark_job_failed(
                job["id"], str(exc), retry=False, db_path=db_path, result=exc.result,
                attempt_id=job["attempt_id"],
            )
            if updated is None:
                processed.append(get_job(job["id"], db_path=db_path) or job)
            else:
                if exc.notify:
                    from .escalation import escalate_terminal_failure

                    notice = escalate_terminal_failure(job, str(exc), vault=vault, db_path=db_path, notify_only=True)
                    try:
                        updated = _record_occurrence_notice(job["id"], exc.result, notice, db_path=db_path, attempt_id=job["attempt_id"]) or updated
                    except sqlite3.Error:
                        pass  # Do not replay a completed notification attempt on a metadata write error.
                processed.append(updated)
                failures.append(updated)
                _record_self_episode(vault, updated, db_path=db_path)
        except JobDeferred as deferred:
            updated = defer_job(
                job["id"],
                deferred.reason,
                retry_after_seconds=deferred.retry_after_seconds,
                max_deferrals=deferred.max_deferrals if deferred.max_deferrals is not None else MAX_DEFERRALS,
                condition=deferred.condition,
                db_path=db_path,
                attempt_id=job["attempt_id"],
            )
            processed.append(updated or get_job(job["id"], db_path=db_path) or job)
            if updated is not None and updated["status"] == "failed":
                failures.append(updated)
                _record_self_episode(vault, updated, db_path=db_path)
                from .escalation import escalate_terminal_failure

                escalate_terminal_failure(updated, str(updated.get("error") or deferred.reason), vault=vault, db_path=db_path)
            elif updated is not None:
                deferrals.append(updated)
                try:
                    from .log import get_logger

                    get_logger(vault or vault_root()).info(
                        f"jobs.deferred id={job['id']} type={job.get('job_type')} "
                        f"retry_after={deferred.retry_after_seconds}s reason={deferred.reason}"
                    )
                except Exception:
                    pass
        except Exception as exc:
            job_type = str(job.get("job_type") or "")
            # An infrastructure exception can follow an external effect. A
            # scheduled turn/plan is not safe to replay just because it crashed.
            retry_safe = job_type not in {"task.prompt", "plan.run"} and not getattr(exc, "non_retryable", False)
            outcome = None
            if job_type == "task.run_codex":
                from ..providers.codex import ExecutorFailure

                # Even an uncoded exception might follow execution. Only a
                # structured refusal can safely resume the regular cadence.
                retry_safe = False
                failure = exc if isinstance(exc, ExecutorFailure) else ExecutorFailure("executor_error")
                outcome = {
                    "reason_code": failure.code,
                    "effects_status": "pre_effect" if failure.pre_effect else "unknown",
                    "delivery_status": "not_attempted",
                }
                exc = failure
            updated = mark_job_failed(
                job["id"], str(exc), retry=retry_safe, db_path=db_path, attempt_id=job["attempt_id"], result=outcome,
            )
            processed.append(updated or get_job(job["id"], db_path=db_path) or job)
            if updated is not None:
                failures.append(updated)
                if updated["status"] == "failed":
                    _record_self_episode(vault, updated, db_path=db_path)
                    if job_type == "plan.run":
                        from .plans import handle_terminal_failure

                        try:
                            handle_terminal_failure(updated, vault=vault, db_path=db_path)
                        except Exception:
                            pass
                    else:
                        from .escalation import escalate_terminal_failure

                        escalate_terminal_failure(
                            updated, str(exc), vault=vault, db_path=db_path, notify_only=not retry_safe,
                        )
        if updated is not None:
            _drain_recurrences(db_path)
        if str(job.get("job_type")) == "agent.delegate":
            _settle_delegation_groups(vault, db_path)  # fast path: a join may have just become ready
        if max_jobs is not None and len(processed) >= max_jobs:
            break

    return {
        "worker_id": worker_id,
        "processed_count": len(processed),
        "success_count": len(successes),
        "failure_count": len(failures),
        "deferral_count": len(deferrals),
        "processed_jobs": processed,
        "successes": successes,
        "failures": failures,
        "deferrals": deferrals,
    }


def _record_occurrence_notice(
    job_id: str, result: dict[str, Any], notice: dict[str, Any], *, db_path: Path | None, attempt_id: str,
) -> dict[str, Any] | None:
    data = {**result, "failure_notice_status": "acknowledged" if notice.get("notified") else "unconfirmed"}
    conn = _connect(db_path)
    try:
        cursor = conn.execute(
            "UPDATE jobs SET result_json = ? WHERE id = ? AND status = 'failed' AND attempt_id = ? AND result_json = ?",
            (_json_dumps(data), job_id, attempt_id, _json_dumps(result)),
        )
        conn.commit()
        return get_job(job_id, db_path=db_path) if cursor.rowcount else None
    finally:
        conn.close()


def _settle_delegation_groups(vault: Path | None, db_path: Path | None) -> None:
    """Enqueue the continuation of any delegation group whose children are all
    finished. Never raises: a join that cannot settle now settles on the next
    drain, and the group row keeps the promise in between."""
    try:
        from .delegation import settle_groups

        settle_groups(db_path)
    except Exception as exc:
        try:
            from .log import log_error

            log_error(vault or vault_root(), "jobs.settle_delegation_groups", exc)
        except Exception:
            pass


def _record_self_episode(vault: Path | None, job: dict[str, Any], db_path: Path | None = None) -> None:
    """A finished biography-grade job becomes a first-person episode (WO-4).
    Best-effort by design: autobiography must never break job processing."""
    try:
        from ..paths import vault_root
        from .self_episodes import record_job_episode

        record_job_episode(vault or vault_root(), job, db_path=db_path)
    except Exception:
        pass


def _drain_recurrences(db_path: Path | None) -> None:
    """Only promote known-safe slots. Import pre-upgrade intents conservatively."""
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute("SELECT * FROM job_recurrences LIMIT 100").fetchall():
            attempt = row["attempt_id"]
            parent = _row_to_job(conn.execute("SELECT * FROM jobs WHERE attempt_id=?", (attempt,)).fetchone())
            if parent is None:
                # Old stale reapers cleared attempt_id, so attribution is impossible.
                parent = dict(_json_loads(row["job_json"]), attempt_id=attempt,
                              id="unattributed." + attempt, status="failed")
            exists = conn.execute("SELECT 1 FROM jobs WHERE id=?", ("job.recurrence." + attempt,)).fetchone()
            if not exists and parent["status"] != "canceled":
                record_successor(conn, parent, now=_now())
            conn.execute("DELETE FROM job_recurrences WHERE attempt_id=?", (attempt,))
        conn.execute("UPDATE jobs SET status='queued' WHERE status='pending_recurrence'")
        conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()
    finally:
        conn.close()


def _promote_ready_retry_wait_jobs(db_path: Path | None = None) -> int:
    """Best-effort: a transient 'database is locked' here killed the live
    jobs service mid-ingestion (2026-07-05) and orphaned its claims. The
    next cycle promotes whatever this one could not."""
    try:
        conn = _connect(db_path)
    except Exception:
        return 0
    try:
        ensure_jobs_table(conn)
        conn.execute("BEGIN IMMEDIATE")
        promoted = _promote_due_retry_wait_jobs(conn)
        conn.commit()
        return promoted
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def reclaim_stale_running_jobs(db_path: Path | None = None, *, stale_minutes: int = 45) -> int:
    """Jobs claimed by a worker that died stay 'running' forever — there is
    no liveness signal, so age is the heuristic. Idempotent jobs (compaction
    is guarded, indexing converges) are requeued and re-run. Jobs whose side
    effects are unknown (NON_IDEMPOTENT_JOB_TYPES) are failed with a reason
    instead — the docstring used to claim every handler was idempotent, but
    a codex run, a chat-turn prompt, or an Adjutant cycle is not. Delegated
    children are left to delegation.reap_overdue_delegations, which knows
    their wall limits. Returns the number requeued."""
    from datetime import datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(minutes=stale_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        conn = _connect(db_path)
    except Exception:
        return 0
    try:
        ensure_jobs_table(conn)
        conn.execute("BEGIN IMMEDIATE")
        unsafe = sorted(NON_IDEMPOTENT_JOB_TYPES - {"agent.delegate"})
        marks = ",".join("?" for _ in unsafe)
        # Read the attempt ID before clearing ownership. BEGIN IMMEDIATE
        # serializes cancellation and competing reapers with this transition.
        stale_unsafe = (
            "status = 'running' AND started_at IS NOT NULL AND started_at < ? "
            f"AND job_type IN ({marks})"
        )
        for row in conn.execute(
            f"SELECT * FROM jobs WHERE {stale_unsafe} AND recurrence IS NOT NULL",
            (cutoff, *unsafe),
        ).fetchall():
            job = _row_to_job(row)
            if job:
                record_successor(conn, job, now=_now())
        conn.execute(
            "UPDATE jobs SET status = 'failed', finished_at = ?, started_at = NULL, worker_id = NULL, "
            "attempt_id = NULL, child_pid = NULL, "
            "error = 'worker died mid-run; not re-run because its side effects are unknown' "
            f"WHERE {stale_unsafe}",
            (_iso(), cutoff, *unsafe),
        )
        cur = conn.execute(
            "UPDATE jobs SET status = 'queued', started_at = NULL, worker_id = NULL, attempt_id = NULL, child_pid = NULL "
            "WHERE status = 'running' AND started_at IS NOT NULL AND started_at < ? "
            # a delegated child is never silently re-run: delegation.reap_overdue_delegations
            # fails it instead, because its side effects are unknown
            f"AND job_type != 'agent.delegate' AND job_type NOT IN ({marks})",
            (cutoff, *unsafe),
        )
        conn.commit()
        return cur.rowcount or 0
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def audit_jobs(vault: Path | None = None, db_path: Path | None = None) -> dict[str, Any]:
    db_path = db_path or sqlite_path()
    jobs = list_jobs(limit=5000, db_path=db_path)
    counts_by_status: dict[str, int] = {}
    counts_by_type: dict[str, int] = {}
    for job in jobs:
        counts_by_status[job["status"]] = counts_by_status.get(job["status"], 0) + 1
        counts_by_type[job["job_type"]] = counts_by_type.get(job["job_type"], 0) + 1

    failed_jobs = [job for job in jobs if job["status"] == "failed"]
    retry_wait_jobs = [job for job in jobs if job["status"] == "retry_wait"]
    running_jobs = [job for job in jobs if job["status"] == "running"]
    long_running_jobs = [job for job in running_jobs if _is_long_running(job)]
    stuck_jobs = [job for job in running_jobs if _is_stuck(job, DEFAULT_STUCK_TIMEOUT_MINUTES)]
    analyst_success = _last_success(job_type="analyst.scan", db_path=db_path)
    dreamer_success = _last_success(job_type="dreamer.maintenance", db_path=db_path)
    waiting_for_index = [
        job
        for job in jobs
        if job["job_type"] == "index.rebuild_record"
        and job["status"] in {"queued", "retry_wait", "running"}
    ]

    return {
        "counts_by_status": counts_by_status,
        "counts_by_type": counts_by_type,
        "queued_by_type": _counts_by_type([job for job in jobs if job["status"] == "queued"]),
        "held_jobs": list_jobs(status="held", limit=5000, db_path=db_path),
        "failed_jobs": failed_jobs,
        "retry_wait_jobs": retry_wait_jobs,
        "long_running_jobs": long_running_jobs,
        "stuck_jobs": stuck_jobs,
        "stuck_timeout_minutes": DEFAULT_STUCK_TIMEOUT_MINUTES,
        "last_successful_analyst": analyst_success,
        "last_successful_dreamer": dreamer_success,
        "memory_records_waiting_for_index_rebuild": waiting_for_index,
    }


def _counts_by_type(jobs: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for job in jobs:
        counts[job["job_type"]] = counts.get(job["job_type"], 0) + 1
    return counts


def _is_long_running(job: dict[str, Any]) -> bool:
    return _running_duration_minutes(job) >= _LONG_RUNNING_MINUTES


def _is_stuck(job: dict[str, Any], timeout_minutes: int) -> bool:
    return _running_duration_minutes(job) >= timeout_minutes


def _running_duration_minutes(job: dict[str, Any]) -> float:
    started_at = str(job.get("started_at") or "")
    if not started_at:
        return 0.0
    started = _parse_timestamp(started_at)
    if started is None:
        return 0.0
    return (_now() - started).total_seconds() / 60.0




def _last_success(job_type: str, db_path: Path | None = None) -> dict[str, Any] | None:
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        row = conn.execute(
            """
            SELECT *
            FROM jobs
            WHERE job_type = ? AND status = 'succeeded'
            ORDER BY finished_at DESC, created_at DESC
            LIMIT 1
            """,
            (job_type,),
        ).fetchone()
        return _row_to_job(row)
    finally:
        conn.close()


def format_job(job: dict[str, Any]) -> str:
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    payload_summary = payload.get("path") or payload.get("pattern_path") or payload.get("conversation_id") or payload.get("text") or ""
    if isinstance(payload_summary, str) and len(payload_summary) > 80:
        payload_summary = payload_summary[:77] + "..."
    coalesce_key = job.get("coalesce_key") or "-"
    coalesced_count = job.get("coalesced_count", 0)
    batch_id = job.get("batch_id") or payload.get("batch_id") or "-"
    return (
        f"{job['id']} | {job['job_type']} | {job['status']} | prio={job['priority']} | "
        f"attempts={job['attempts']}/{job['max_attempts']} | batch={batch_id} | coalesce={coalesce_key} | merged={coalesced_count} | "
        f"scheduled={job.get('scheduled_for') or '-'} | "
        f"{payload_summary}"
    ).rstrip()


def format_job_list(jobs: list[dict[str, Any]]) -> str:
    if not jobs:
        return "No jobs."
    return "\n".join(format_job(job) for job in jobs)


def format_job_audit(report: dict[str, Any]) -> str:
    lines = ["Job Audit", ""]
    lines.append("Queued jobs by type:")
    queued = report.get("queued_by_type", {})
    if queued:
        for job_type in sorted(queued):
            lines.append(f"- {job_type}: {queued[job_type]}")
    else:
        lines.append("- None")
    lines.append("")
    for held in report.get("held_jobs", []):
        lines.append(f"Held {held['id']} after {held['predecessor_id']} | {held['error']} | inspect before resolving")
    lines.append("Failed jobs:")
    failed_jobs = report.get("failed_jobs", [])
    if failed_jobs:
        for job in failed_jobs:
            lines.append(f"- {job['id']} | {job['job_type']} | {job.get('error') or 'no error text'}")
    else:
        lines.append("- None")
    lines.append("")
    lines.append("Retry-wait jobs:")
    retry_wait_jobs = report.get("retry_wait_jobs", [])
    if retry_wait_jobs:
        for job in retry_wait_jobs:
            lines.append(f"- {job['id']} | {job['job_type']} | next={job.get('scheduled_for') or '-'}")
    else:
        lines.append("- None")
    lines.append("")
    lines.append("Long-running jobs:")
    long_running = report.get("long_running_jobs", [])
    if long_running:
        for job in long_running:
            lines.append(f"- {job['id']} | {job['job_type']} | started={job.get('started_at') or '-'}")
    else:
        lines.append("- None")
    lines.append("")
    lines.append(f"Stuck jobs (>{report.get('stuck_timeout_minutes', DEFAULT_STUCK_TIMEOUT_MINUTES)}m):")
    stuck_jobs = report.get("stuck_jobs", [])
    if stuck_jobs:
        for job in stuck_jobs:
            lines.append(f"- {job['id']} | {job['job_type']} | started={job.get('started_at') or '-'}")
    else:
        lines.append("- None")
    lines.append("")
    lines.append("Last successful Analyst run:")
    analyst = report.get("last_successful_analyst")
    if analyst:
        lines.append(f"- {analyst['id']} | finished={analyst.get('finished_at') or '-'} | ref={analyst.get('result_ref') or '-'}")
    else:
        lines.append("- None")
    lines.append("")
    lines.append("Last successful Dreamer run:")
    dreamer = report.get("last_successful_dreamer")
    if dreamer:
        lines.append(f"- {dreamer['id']} | finished={dreamer.get('finished_at') or '-'} | ref={dreamer.get('result_ref') or '-'}")
    else:
        lines.append("- None")
    lines.append("")
    lines.append("Memory records waiting for index rebuild:")
    waiting = report.get("memory_records_waiting_for_index_rebuild", [])
    if waiting:
        for job in waiting:
            lines.append(f"- {job['id']} | {job['status']} | {job.get('scheduled_for') or '-'}")
    else:
        lines.append("- None")
    return "\n".join(lines).rstrip() + "\n"


def reap_stuck_jobs(
    *,
    db_path: Path | None = None,
    timeout_minutes: int = DEFAULT_STUCK_TIMEOUT_MINUTES,
    retry: bool = True,
) -> dict[str, Any]:
    db_path = db_path or sqlite_path()
    conn = _connect(db_path)
    try:
        ensure_jobs_table(conn)
        stuck_rows = conn.execute(
            """
            SELECT *
            FROM jobs
            WHERE status = 'running'
            """,
        ).fetchall()
        reaped: list[dict[str, Any]] = []
        for row in stuck_rows:
            job = _row_to_job(row)
            if job is None:
                continue
            job_type = str(job.get("job_type") or "")
            limit = max(timeout_minutes, LONG_JOB_MIN_STUCK_MINUTES) if job_type in LONG_JOB_TYPES else timeout_minutes
            if not _is_stuck(job, limit):
                continue
            # A reaped job is not killed — its process may still be running —
            # so requeueing a non-idempotent one could run its side effect twice.
            safe_retry = retry and job_type not in NON_IDEMPOTENT_JOB_TYPES
            reason = f"stuck running job exceeded {limit} minutes"
            if retry and not safe_retry:
                reason += "; not retried because its side effects are unknown"
            updated = mark_job_failed(
                job["id"], reason, retry=safe_retry, db_path=db_path, attempt_id=job.get("attempt_id"),
            )
            if updated is not None:
                reaped.append(updated)
        return {
            "timeout_minutes": timeout_minutes,
            "retry": retry,
            "reaped_count": len(reaped),
            "reaped_jobs": reaped,
        }
    finally:
        conn.close()


def _find_pattern_path(vault: Path, pattern_id: str) -> Path | None:
    patterns_root = vault / "patterns"
    if not patterns_root.exists():
        return None
    for path in sorted(patterns_root.glob("*.md")):
        try:
            from ..frontmatter import load_markdown

            doc = load_markdown(path)
        except Exception:
            continue
        if str(doc.frontmatter.get("id") or "") == pattern_id:
            return path
    return None
