from contextlib import nullcontext

import pytest

from lisan.tools import jobs, wake
from lisan.tools.db import connect


@pytest.mark.parametrize("transition", ["success", "failure", "defer"])
@pytest.mark.parametrize("superseded", ["cancel", "reclaim"])
def test_losing_attempt_cannot_update_winning_row(tmp_path, transition, superseded):
    db = tmp_path / "queue.sqlite"
    key = jobs.enqueue_job("analyst.scan", {}, db_path=db)
    old = jobs.claim_next_job("same-worker-name", db_path=db)
    before = old["attempt_id"]
    if superseded == "cancel":
        jobs.cancel_job(key, db_path=db)
    else:
        conn = connect(db)
        try:
            conn.execute("UPDATE jobs SET started_at = '2000-01-01T00:00:00Z' WHERE id = ?", (key,))
            conn.commit()
        finally:
            conn.close()
        assert jobs.reclaim_stale_running_jobs(db) == 1
        new = jobs.claim_next_job("same-worker-name", db_path=db)
        assert new["attempt_id"] != before
    winning_row = jobs.get_job(key, db_path=db)
    if transition == "success":
        result = jobs.mark_job_succeeded(key, {"finished": True}, db_path=db, attempt_id=before)
    elif transition == "failure":
        result = jobs.mark_job_failed(key, "late fail", db_path=db, attempt_id=before)
    else:
        result = jobs.defer_job(key, "late wait", db_path=db, attempt_id=before)
    assert result is None
    assert jobs.get_job(key, db_path=db) == winning_row


def test_upgrade_adds_attempt_id_to_existing_database(tmp_path):
    db = tmp_path / "queue.sqlite"
    conn = connect(db)
    try:
        conn.executescript(jobs.JOBS_SCHEMA_SQL.replace(",\n    attempt_id TEXT\n", "\n", 1))
        assert "attempt_id" not in [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]
    finally:
        conn.close()
    key = jobs.enqueue_job("analyst.scan", {}, db_path=db)
    claim = jobs.claim_next_job("worker", db_path=db)
    assert claim["id"] == key and claim["attempt_id"]
    assert jobs.mark_job_succeeded(key, {"ok": True}, db_path=db, attempt_id=claim["attempt_id"])


def test_restart_drains_durable_recurrence_once(tmp_path, monkeypatch):
    db, vault = tmp_path / "queue.sqlite", tmp_path / "vault"
    vault.mkdir()
    key = jobs.enqueue_job("task.reminder", {"message": "fixture reminder"}, recurrence="every:1h", db_path=db)
    monkeypatch.setattr(wake, "hold_awake", lambda *a, **k: nullcontext())
    monkeypatch.setattr(jobs, "dispatch_job", lambda *a, **k: {"ok": True})
    with monkeypatch.context() as crash:
        crash.setattr(jobs, "_drain_recurrences", lambda *a, **k: None)
        jobs.run_jobs_worker(vault=vault, db_path=db, max_jobs=1)
    assert jobs.get_job(key, db_path=db)["status"] == "succeeded"
    assert not jobs.list_jobs(status="queued", db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db)
    [next_job] = jobs.list_jobs(status="queued", db_path=db)
    assert next_job["id"].startswith("job.recurrence.")
    assert next_job["recurrence"] == "every:1h"
