"""Real SQLite ownership transitions with synthetic effects only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import pytest

from lisan.tools import jobs, scheduler
from lisan.tools.job_recurrence import Proof, reconcile


@pytest.fixture
def held(tmp_path):
    db = tmp_path / "state.sqlite"
    key = jobs.enqueue_job("task.reminder", {"message": "fixture", "chat_id": 47}, db_path=db, recurrence="every:1h")
    claim = jobs.claim_next_job("original", db)
    jobs.mark_job_failed(key, "lost acknowledgment", False, db, attempt_id=claim["attempt_id"])
    return db, key, "job.recurrence." + claim["attempt_id"]


def test_reopen_overdue_never_claimed_or_retried(held, monkeypatch):
    db, key, child = held
    later = jobs._now() + timedelta(days=30)
    monkeypatch.setattr(jobs, "_now", lambda: later)
    for _ in range(3):
        jobs._drain_recurrences(db)
        jobs.reclaim_stale_running_jobs(db)
        jobs._promote_ready_retry_wait_jobs(db)
        jobs.retry_job(key, db)
        jobs.retry_job(child, db)
        assert jobs.claim_next_job("restarted", db) is None
    assert [j["id"] for j in jobs.list_jobs("held", db_path=db)] == [child]
    assert child in jobs.format_job_audit(jobs.audit_jobs(db_path=db))
    assert scheduler.list_tasks(db_path=db, limit=1)[0]["id"] == child
    assert jobs.get_job(key, db)["status"] == "failed"


@pytest.mark.parametrize("name", ["old", "held"])
def test_cancel_wins_even_when_verification_started(held, name):
    db, key, child = held

    def verify(op):
        jobs.cancel_job(key if name == "old" else child, db)
        return Proof(op, "confirmed")

    assert reconcile(child, db_path=db, verify=verify) == "canceled"
    assert reconcile(child, db_path=db, manual="no_effect", catch_up=True) == "canceled"
    assert jobs.retry_job(child, db)["status"] == "canceled"
    assert jobs.get_job(key, db)["status"] == "failed"


def test_deterministic_evidence_bound_to_prior_attempt_and_destination(held):
    db, key, child = held
    for field in ("attempt_id", "payload_json", "job_type", "job_id"):

        def unrelated(op):
            return Proof(replace(op, **{field: "other"}), "confirmed")

        assert reconcile(child, db_path=db, verify=unrelated, manual="confirmed") == "held"
    assert reconcile(child, db_path=db, verify=lambda op: None) == "held"

    def evidence(op):
        assert op.job_id == key and "47" in op.payload_json
        return Proof(op, "confirmed")

    assert reconcile(child, db_path=db, verify=evidence, manual="no_effect") == "queued"
    assert jobs.get_job(child, db)["resolution"] == "verified:confirmed"
    assert jobs.claim_next_job("early", db) is None


@pytest.mark.parametrize("catch_up", [True, False])
def test_competing_resolutions_collapse_missed_slots(held, monkeypatch, catch_up):
    db, key, child = held
    later = jobs._now() + timedelta(days=30)
    monkeypatch.setattr(jobs, "_now", lambda: later)
    barrier = Barrier(4)

    def resolve(_):
        barrier.wait(timeout=10)
        return reconcile(child, db_path=db, manual="no_effect", catch_up=catch_up)

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(resolve, range(4))) == ["queued"] * 4
    [one] = jobs.list_jobs("queued", db_path=db)
    assert one["id"] == child and one["scheduled_for"] == one["payload"]["due"]
    assert one["resolution"] == ("manual:no_effect:catch_up" if catch_up else "manual:no_effect")
    reconcile(child, db_path=db, manual="confirmed", catch_up=True)
    assert jobs.get_job(child, db) == one
    if catch_up:
        slot = jobs.claim_next_job("first", db)
        assert slot["id"] == child
        jobs.mark_job_succeeded(child, {}, db_path=db, attempt_id=slot["attempt_id"])
        jobs._drain_recurrences(db)
    assert jobs.claim_next_job("second", db) is None
    [future] = jobs.list_jobs("queued", db_path=db)
    assert future["scheduled_for"] == jobs._iso(later + timedelta(hours=1))
    assert jobs.cancel_job(key, db)["id"] == future["id"]
    assert jobs.get_job(future["id"], db)["status"] == "canceled"


def test_cancel_while_regular_continuation_pending(tmp_path):
    db = tmp_path / "queue"
    key = jobs.enqueue_job("task.prompt", {"prompt": "fixture"}, db_path=db, recurrence="every:1h")
    job = jobs.claim_next_job("w", db)
    jobs.mark_job_succeeded(key, {}, db_path=db, attempt_id=job["attempt_id"])
    jobs.cancel_job(key, db)
    jobs._drain_recurrences(db)
    assert not jobs.list_jobs("queued", db_path=db)


def test_reaper_and_stale_claim_race(tmp_path):
    db = tmp_path / "queue"
    key = jobs.enqueue_job("task.run_codex", {"task": "fixture"}, db_path=db, recurrence="every:1h")
    claim = jobs.claim_next_job("dead", db)
    with closing(jobs._connect(db)) as conn:
        conn.execute("UPDATE jobs SET started_at='2000-01-01T00:00:00Z'")
        conn.commit()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda f: f(db_path=db), [jobs.reap_stuck_jobs, jobs.reclaim_stale_running_jobs] * 2))
    assert jobs.mark_job_failed(key, "late", db_path=db, attempt_id=claim["attempt_id"]) is None
    [child] = jobs.list_jobs("held", db_path=db)
    assert child["predecessor_id"] == key
    assert not jobs.list_jobs("queued", db_path=db)


def test_no_tools_proven_before_failure(tmp_path):
    db = tmp_path / "queue"
    key = jobs.enqueue_job("task.prompt", {"prompt": "fixture"}, db_path=db, recurrence="every:1h")
    claim = jobs.claim_next_job("worker", db)
    jobs.mark_job_failed(
        key,
        "preflight",
        False,
        db,
        attempt_id=claim["attempt_id"],
        result={"effects_status": "no_tool_dispatched", "delivery_status": "not_attempted"},
    )
    jobs._drain_recurrences(db)
    assert len(jobs.list_jobs("queued", db_path=db)) == 1


def test_restart_in_fresh_interpreter_and_manual_cli(held):
    import subprocess
    import sys

    db, key, child = held
    command = [sys.executable, "-m", "lisan", "jobs"]

    def run(*args):
        return subprocess.check_output([*command, *args, "--db-path", str(db)], text=True, timeout=25)

    assert child in run("list", "--status", "held")
    assert run("resolve", child, "--manual", "confirmed").strip() == "queued"
    assert run("resolve", child, "--manual", "no_effect").strip() == "queued"
    assert jobs.get_job(child, db)["resolution"] == "manual:confirmed"
    assert jobs.get_job(key, db)["status"] == "failed"


def test_successor_write_failure_rolls_back_parent(tmp_path):
    import sqlite3

    db = tmp_path / "queue"
    key = jobs.enqueue_job("task.reminder", {"message": "fixture"}, db_path=db, recurrence="every:1h")
    claim = jobs.claim_next_job("w", db)
    with closing(jobs._connect(db)) as conn:
        conn.execute("""CREATE TRIGGER injected BEFORE INSERT ON jobs
                        BEGIN SELECT RAISE(ABORT, 'simulated fault'); END""")
        conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        jobs.mark_job_failed(key, "uncertain", False, db, attempt_id=claim["attempt_id"])
    assert jobs.get_job(key, db)["status"] == "running"
    assert not jobs.list_jobs("held", db_path=db)


def test_upgrade_unattributed_pending_intent_is_never_queued(tmp_path):
    import json

    db = tmp_path / "queue"
    with closing(jobs._connect(db)) as conn:
        jobs.ensure_jobs_table(conn)
        data = {
            "job_type": "task.reminder",
            "recurrence": "every:1h",
            "payload": {"message": "old"},
            "priority": 30,
            "max_attempts": 3,
        }
        conn.execute("INSERT INTO job_recurrences VALUES (?,?)", ("old", json.dumps(data)))
        conn.commit()
    jobs._drain_recurrences(db)
    jobs._drain_recurrences(db)
    [slot] = jobs.list_jobs(db_path=db)
    assert slot["status"] == "held"
    assert reconcile(slot["id"], db_path=db, manual="confirmed") == "held"
    assert jobs.cancel_job(slot["id"], db)["status"] == "canceled"
