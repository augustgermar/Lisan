"""Exercise the real enrichment queue with a synthetic local quota and frozen clocks."""
import json
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from lisan.tools import authority, enrichment, jobs


@pytest.fixture
def pacific(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("requires a process-local timezone setting")
    try:
        with monkeypatch.context() as clock:
            clock.setenv("TZ", "America/Los_Angeles")
            time.tzset()
            yield ZoneInfo("America/Los_Angeles")
    finally:
        time.tzset()


@pytest.mark.parametrize(("local", "worker", "expected"), [
    ("2027-02-04T23:58", "2027-02-04T23:58", "2027-02-05T08:01:00Z"),
    ("2027-02-04T23:59:59", "2027-02-05T00:00:05", "2027-02-05T08:01:00Z"),
    ("2027-03-14T00:30", "2027-03-14T00:30", "2027-03-15T07:01:00Z"),
    ("2027-11-07T00:30", "2027-11-07T00:30", "2027-11-08T08:01:00Z"),
])
def test_last_quota_wait_uses_decision_clock(tmp_path, monkeypatch, pacific, local, worker, expected):
    decision = datetime.fromisoformat(local).replace(tzinfo=pacific)
    current = datetime.fromisoformat(worker).replace(tzinfo=pacific)
    monkeypatch.setattr(jobs, "_now", lambda: current.astimezone(UTC))
    monkeypatch.setattr(enrichment, "_quota_now", lambda: decision, raising=False)
    monkeypatch.setattr(enrichment, "today_iso", lambda: current.date().isoformat())
    monkeypatch.setattr(authority, "rule", lambda *a, **kw: authority.Ruling("allow", "test", ()))
    monkeypatch.setattr("lisan.config.load_config", lambda *a, **kw: {"enrichment": {"daily_cap": 1}})
    db = tmp_path / "test.sqlite"
    entity = tmp_path / "item.md"
    entity.write_text("synthetic")
    audit = tmp_path / "reports/enrichment-audit.jsonl"
    audit.parent.mkdir()
    audit.write_text(json.dumps({"date": decision.date().isoformat(), "terminal_outcome": "unresolved"}) + "\n")
    budget = jobs.DEFERRAL_COUNT_KEY + ":budget"
    key = jobs.enqueue_job("enrichment.seek", {
        "vault": str(tmp_path), "entity_path": str(entity), "loop_id": "fixture", "deficit_id": "d",
        "deficit": "test", budget: 6, jobs.DEFERRAL_COUNT_KEY: 100,
    }, db_path=db)
    jobs.run_jobs_worker(vault=tmp_path, db_path=db, max_jobs=1)
    job = jobs.get_job(key, db_path=db)
    assert job["status"] == "retry_wait"
    assert job["scheduled_for"] == expected
    assert job["payload"][budget] == 7 and job["payload"][jobs.DEFERRAL_COUNT_KEY] == 100
    assert json.loads(audit.read_text().splitlines()[-1])["date"] == decision.date().isoformat()
    current = datetime.fromisoformat(expected).astimezone(pacific)
    assert enrichment._attempts_today(tmp_path) == 0
    monkeypatch.setattr(enrichment, "seek", lambda **kw: {"status": "resolved", "source": "fixture"})
    jobs.run_jobs_worker(vault=tmp_path, db_path=db, max_jobs=1)
    assert jobs.get_job(key, db_path=db)["status"] == "succeeded"


def test_denials_do_not_consume_allowance(tmp_path):
    audit = tmp_path / "reports/enrichment-audit.jsonl"
    audit.parent.mkdir()
    audit.write_text(json.dumps({"date": enrichment.today_iso(), "terminal_outcome": "budget_exhausted"}) + "\n")
    assert enrichment._attempts_today(tmp_path) == 0


@pytest.mark.parametrize("missing", [None, "broken", "2027-03-14T00:01:00"])
def test_missing_or_invalid_reset_uses_next_local_day(monkeypatch, pacific, missing):
    now = datetime(2027, 3, 14, 0, 30, tzinfo=pacific)
    monkeypatch.setattr(jobs, "_now", lambda: now.astimezone(UTC))
    monkeypatch.setattr(enrichment, "_quota_now", lambda: now, raising=False)
    wait = jobs._enrichment_budget_deferral("synthetic", missing).retry_after_seconds
    assert wait == (22 * 60 + 31) * 60
