"""Scheduling after a terminal attempt. A held row is a future slot, never a retry."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .job_policy import NON_IDEMPOTENT_JOB_TYPES


def needs_hold(job: dict[str, Any]) -> bool:
    if job["status"] == "succeeded" or job["job_type"] not in NON_IDEMPOTENT_JOB_TYPES:
        return False
    outcome = job.get("result") or {}
    if not isinstance(outcome, dict) or outcome.get("delivery_status") == "uncertain":
        return True
    return not (
        outcome.get("effects_status") in ("no_tool_dispatched", "pre_effect")
        and outcome.get("delivery_status") == "not_attempted"
    )


def record_successor(conn: sqlite3.Connection, job: dict[str, Any], *, now: datetime) -> None:
    """Runs in the same write transaction as completion or stale reclaim."""
    from .scheduler import _to_iso, next_occurrence

    rule = job.get("recurrence")
    if not rule:
        return
    attempt = job.get("attempt_id") or "legacy." + job["id"]
    held = needs_hold(job)
    try:
        due = _to_iso(next_occurrence(rule, after=now))
    except (ValueError, OverflowError):
        held, due = True, None  # Invalid rules stay visible and can only be canceled.
    payload = dict(job["payload"])
    payload["due"] = due
    conn.execute(
        """INSERT INTO jobs
           (id, job_type, status, priority, payload_json, max_attempts, created_at,
            scheduled_for, recurrence, series_id, predecessor_id, error, batch_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "job.recurrence." + attempt,
            job["job_type"],
            "held" if held else "pending_recurrence",
            job["priority"],
            json.dumps(payload),
            job["max_attempts"],
            _to_iso(now),
            due,
            rule,
            job.get("series_id") or job["id"],
            job["id"],
            "Invalid recurrence" if not due else "Prior effect unresolved" if held else None,
            job.get("batch_id"),
        ),
    )


@dataclass(frozen=True)
class Operation:
    """A verifier must identify the prior attempt and its exact payload, including destination."""

    job_id: str
    attempt_id: str
    job_type: str
    payload_json: str


@dataclass(frozen=True)
class Proof:
    operation: Operation
    outcome: str


def reconcile(
    successor_id: str,
    *,
    db_path: Path | None = None,
    verify: Callable[[Operation], Proof | None] | None = None,
    manual: str | None = None,
    catch_up: bool = False,
) -> str:
    """Trusted control plane only. Missing evidence never establishes non-delivery.

    No network I/O under the writer lock. A stale decision cannot release a
    canceled job or a different occurrence. Neither resolution retries the parent.
    """
    from . import jobs
    from .scheduler import _to_iso, next_occurrence

    if manual not in (None, "confirmed", "no_effect"):
        raise ValueError("invalid manual decision")
    conn = jobs._connect(db_path)
    try:
        jobs.ensure_jobs_table(conn)
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (successor_id,)).fetchone()
        if row is None or not row["predecessor_id"]:
            raise ValueError("expected a successor ID")
        if row["status"] != "held" or not row["scheduled_for"]:
            return row["status"]
        parent = conn.execute("SELECT * FROM jobs WHERE id=?", (row["predecessor_id"],)).fetchone()
        if parent is None:
            return "held"
        op = Operation(
            parent["id"], row["id"].removeprefix("job.recurrence."), parent["job_type"], parent["payload_json"]
        )
        proof = verify(op) if verify else None
        if proof is not None:
            if proof.operation != op or proof.outcome not in ("confirmed", "no_effect"):
                return "held"
            decision = "verified:" + proof.outcome
        elif manual is not None:
            decision = "manual:" + manual
        else:
            return "held"

        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM jobs WHERE id=?", (successor_id,)).fetchone()
        if current is None or current["status"] != "held":
            return current["status"] if current else "missing"
        if dict(current) != dict(row):
            return "held"
        source = conn.execute("SELECT * FROM jobs WHERE id=?", (op.job_id,)).fetchone()
        if not source or source["payload_json"] != op.payload_json or source["job_type"] != op.job_type:
            return "held"
        now = jobs._now()
        due = datetime.fromisoformat(row["scheduled_for"]).astimezone(UTC)
        if due <= now:
            # Only a missed successor may run now. A later completion schedules
            # from the current time, never from the oldest overdue slot.
            due = now if catch_up else next_occurrence(row["recurrence"], after=now)
            if catch_up:
                decision += ":catch_up"
        payload = json.loads(row["payload_json"])
        payload["due"] = _to_iso(due)
        conn.execute(
            """UPDATE jobs SET status='queued', scheduled_for=?, payload_json=?,
               resolution=?, resolved_at=?, error=NULL WHERE id=? AND status='held'""",
            (_to_iso(due), json.dumps(payload), decision, _to_iso(now), successor_id),
        )
        conn.commit()
        return "queued"
    finally:
        conn.close()
