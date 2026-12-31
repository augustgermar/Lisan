"""A deferral is not a failure.

The defect these pin (2026-08-16): `lisan restart` correctly refused to
bounce the service over jobs that were mid-run and said so — "wait for them
to finish". The self_repair.restart job handler raised that advice as an
ordinary error, and job retries carry no backoff, so the job re-fired three
times in two seconds while the very same jobs were still running, then took
its one second chance, then died. The applied repair never got its restart,
and the owner got a failure alarm for a guard working exactly as designed.

Waiting had to become a first-class outcome: rescheduled into the future,
no attempt spent, no alarm — but bounded, so a condition that never clears
still reaches the owner.
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from lisan.paths import ensure_repo_layout, vault_root
from lisan.tools.jobs import (
    DEFERRAL_COUNT_KEY,
    MAX_DEFERRALS,
    JobDeferred,
    _promote_ready_retry_wait_jobs,
    claim_next_job,
    defer_job,
    enqueue_job,
    get_job,
    run_jobs_worker,
)


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))


class DeferJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db_path = self.root / "lisan.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _claimed_job(self) -> dict:
        enqueue_job("self_repair.restart", {"vault": str(self.vault)}, db_path=self.db_path)
        job = claim_next_job("worker.test", db_path=self.db_path)
        assert job is not None
        return job

    def test_deferral_reschedules_into_the_future_and_refunds_the_attempt(self) -> None:
        job = self._claimed_job()
        self.assertEqual(job["attempts"], 1)

        deferred = defer_job(job["id"], "waiting on mid-run jobs", retry_after_seconds=300, db_path=self.db_path, attempt_id=job["attempt_id"])

        self.assertEqual(deferred["status"], "retry_wait")
        self.assertEqual(deferred["attempts"], 0, "a deferral must not spend an attempt")
        self.assertGreater(_parse(deferred["scheduled_for"]), datetime.now(UTC))
        self.assertIn("waiting on mid-run jobs", deferred["error"])

    def test_deferral_is_not_immediately_reclaimable(self) -> None:
        """The 08-16 shape: zero backoff meant the retry re-fired while the
        condition it was waiting on was still true."""
        job = self._claimed_job()
        defer_job(job["id"], "still busy", retry_after_seconds=300, db_path=self.db_path, attempt_id=job["attempt_id"])
        self.assertIsNone(claim_next_job("worker.test", db_path=self.db_path))

    def test_deferrals_accumulate_in_the_payload(self) -> None:
        job = self._claimed_job()
        for expected in (1, 2, 3):
            defer_job(job["id"], "busy", retry_after_seconds=1, db_path=self.db_path, attempt_id=job["attempt_id"])
            self.assertEqual(get_job(job["id"], db_path=self.db_path)["payload"][DEFERRAL_COUNT_KEY], expected)
            due = _parse(get_job(job["id"], db_path=self.db_path)["scheduled_for"])
            with patch("lisan.tools.jobs._now", return_value=due):
                _promote_ready_retry_wait_jobs(self.db_path)
                job = claim_next_job("worker.test", db_path=self.db_path)

    def test_bounded_waiting_ends_in_a_terminal_failure(self) -> None:
        """Waiting forever is its own silent failure. Once the budget is
        spent the job fails for real and takes the escalation ladder."""
        job = self._claimed_job()
        for _ in range(MAX_DEFERRALS):
            defer_job(job["id"], "busy", retry_after_seconds=1, db_path=self.db_path, attempt_id=job["attempt_id"])
            due = _parse(get_job(job["id"], db_path=self.db_path)["scheduled_for"])
            with patch("lisan.tools.jobs._now", return_value=due):
                _promote_ready_retry_wait_jobs(self.db_path)
                job = claim_next_job("worker.test", db_path=self.db_path)
        final = defer_job(job["id"], "busy", retry_after_seconds=1, db_path=self.db_path, attempt_id=job["attempt_id"])
        self.assertEqual(final["status"], "failed")
        self.assertIn(f"deferred {MAX_DEFERRALS} times", final["error"])

    def test_unknown_job_returns_none(self) -> None:
        self.assertIsNone(defer_job("job.missing", "busy", db_path=self.db_path))


class RestartHandlerTests(unittest.TestCase):
    """The handler's own contract: which restart outcomes are deferrals and
    which are genuine failures."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db_path = self.root / "lisan.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _dispatch(self, restart_result: dict):
        from lisan.tools.jobs import dispatch_job

        job = {"id": "job.test", "job_type": "self_repair.restart", "payload": {"vault": str(self.vault)}}
        with patch("lisan.tools.restart.restart_service", return_value=restart_result):
            return dispatch_job(job, vault=self.vault, db_path=self.db_path)

    def test_jobs_in_flight_defers_and_names_the_blocking_jobs(self) -> None:
        with self.assertRaises(JobDeferred) as ctx:
            self._dispatch({
                "restarted": False,
                "reason": "jobs_in_flight",
                "running_jobs": [{"id": "job.busy", "job_type": "capture.observe"}],
                "hint": "wait",
            })
        self.assertIn("job.busy", str(ctx.exception))

    def test_a_real_restart_failure_is_still_a_failure(self) -> None:
        """Only the wait-and-see case is a deferral; a service manager that
        refuses must not be retried quietly forever."""
        with self.assertRaises(RuntimeError) as ctx:
            self._dispatch({"restarted": False, "reason": "launchctl: no such service"})
        self.assertNotIsInstance(ctx.exception, JobDeferred)
        self.assertIn("no such service", str(ctx.exception))

    def test_successful_restart_returns_the_report(self) -> None:
        result = self._dispatch({"restarted": True, "command": "launchctl kickstart -k"})
        self.assertTrue(result["restarted"])


class WorkerDeferralTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db_path = self.root / "lisan.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_worker_defers_without_alarming_the_owner(self) -> None:
        """The whole point: the owner heard "2 self-restart attempts failed"
        for a guard doing its job. A deferral raises no escalation."""
        job_id = enqueue_job("self_repair.restart", {"vault": str(self.vault)}, db_path=self.db_path)
        escalate = MagicMock()
        with (
            patch("lisan.tools.restart.restart_service", return_value={
                "restarted": False,
                "reason": "jobs_in_flight",
                "running_jobs": [{"id": "job.busy", "job_type": "capture.observe"}],
                "hint": "wait",
            }),
            patch("lisan.tools.escalation.escalate_terminal_failure", escalate),
        ):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)

        escalate.assert_not_called()
        self.assertEqual(summary["failure_count"], 0)
        self.assertEqual(summary["deferral_count"], 1)
        job = get_job(job_id, db_path=self.db_path)
        self.assertEqual(job["status"], "retry_wait")
        self.assertEqual(job["attempts"], 0)

    def test_worker_drain_terminates_rather_than_spinning_on_a_deferral(self) -> None:
        """A deferred job must not be re-claimed by the same drain."""
        enqueue_job("self_repair.restart", {"vault": str(self.vault)}, db_path=self.db_path)
        with patch("lisan.tools.restart.restart_service", return_value={
            "restarted": False,
            "reason": "jobs_in_flight",
            "running_jobs": [],
            "hint": "wait",
        }):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        self.assertEqual(summary["processed_count"], 1)


class TierBlockedJobsDeferTests(unittest.TestCase):
    """Work the action tier denies must wait, not be recorded as succeeded.

    Defect: the self_repair.propose/apply and enrichment.seek handlers returned
    {"status": "blocked"}; the worker marks any non-raising result succeeded,
    so work queued before the owner raised the tier was silently consumed.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db_path = self.root / "lisan.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _deny(self):
        from lisan.tools.authority import Ruling
        return patch("lisan.tools.authority.rule", return_value=Ruling("deny", "tier", ()))

    def _allow(self):
        from lisan.tools.authority import Ruling
        return patch("lisan.tools.authority.rule", return_value=Ruling("allow", "ok", ()))

    def _assert_deferred(self, job_id: str, summary: dict) -> dict:
        job = get_job(job_id, db_path=self.db_path)
        self.assertNotEqual(job["status"], "succeeded", "blocked work was consumed as succeeded")
        self.assertEqual(job["status"], "retry_wait")
        self.assertEqual(job["attempts"], 0)
        self.assertIn("blocked by action tier", job["error"])
        self.assertEqual(summary["deferral_count"], 1)
        self.assertEqual(summary["success_count"], 0)
        return job

    def test_blocked_self_repair_apply_defers(self) -> None:
        job_id = enqueue_job("self_repair.apply", {"vault": str(self.vault), "proposal_id": "p1"}, db_path=self.db_path)
        with self._deny():
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        self._assert_deferred(job_id, summary)

    def test_blocked_self_repair_propose_defers(self) -> None:
        job_id = enqueue_job("self_repair.propose", {"vault": str(self.vault), "loop_id": "l1"}, db_path=self.db_path)
        with self._deny():
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        self._assert_deferred(job_id, summary)

    def test_blocked_enrichment_seek_defers(self) -> None:
        entity = self.vault / "entity.md"
        entity.write_text("x", encoding="utf-8")
        job_id = enqueue_job(
            "enrichment.seek",
            {"vault": str(self.vault), "entity_path": str(entity), "loop_id": "l1",
             "deficit_id": "d1", "deficit": "who is X"},
            db_path=self.db_path,
        )
        with self._deny():
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        self._assert_deferred(job_id, summary)

    # --- enrichment.seek non-tier non-success results (same class as blocked) ---

    def _enrichment_job(self, entity: Path) -> str:
        return enqueue_job(
            "enrichment.seek",
            {"vault": str(self.vault), "entity_path": str(entity), "loop_id": "l1",
             "deficit_id": "d1", "deficit": "who is X"},
            db_path=self.db_path,
        )

    def _cap_config(self, cap: int):
        return patch("lisan.config.load_config", return_value={"enrichment": {"daily_cap": cap}})

    def _fill_ledger(self, rows: int) -> None:
        from lisan.utils import today_iso
        audit = self.vault / "reports" / "enrichment-audit.jsonl"
        audit.parent.mkdir(parents=True, exist_ok=True)
        audit.write_text(
            "".join(f'{{"date":"{today_iso()}","terminal_outcome":"unresolved","stop_ring":"owner"}}\n'
                    for _ in range(rows)),
            encoding="utf-8",
        )

    def test_budget_exhausted_enrichment_seek_defers_not_succeeds(self) -> None:
        entity = self.vault / "entity.md"
        entity.write_text("x", encoding="utf-8")
        self._fill_ledger(1)
        job_id = self._enrichment_job(entity)
        with self._allow(), self._cap_config(1):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        job = get_job(job_id, db_path=self.db_path)
        self.assertNotEqual(job["status"], "succeeded", "budget_exhausted was consumed as succeeded")
        self.assertEqual(job["status"], "retry_wait")
        self.assertEqual(job["attempts"], 0, "a cap deferral must not spend an attempt")
        self.assertIn("daily", job["error"])
        self.assertEqual(summary["deferral_count"], 1)
        self.assertEqual(summary["success_count"], 0)
        self.assertEqual(summary["failure_count"], 0)
        self.assertGreater(_parse(job["scheduled_for"]), datetime.now(UTC))

    def test_budget_deferral_waits_for_the_cap_to_reset_not_an_hour(self) -> None:
        from lisan.tools.jobs import _enrichment_budget_deferral
        exc = _enrichment_budget_deferral("daily enrichment cap reached")
        self.assertIsInstance(exc, JobDeferred)
        self.assertGreaterEqual(exc.retry_after_seconds, 60)
        self.assertLessEqual(exc.retry_after_seconds, 86400 + 600)

    def test_missing_entity_enrichment_seek_fails_visibly(self) -> None:
        job_id = self._enrichment_job(self.vault / "does-not-exist.md")
        with self._allow(), self._cap_config(5):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        job = get_job(job_id, db_path=self.db_path)
        self.assertNotEqual(job["status"], "succeeded", "entity_path_missing was consumed as succeeded")
        self.assertIn("entity_path_missing", job["error"])
        self.assertEqual(summary["success_count"], 0)
        self.assertGreaterEqual(summary["failure_count"], 1)
        self.assertEqual(job["status"], "failed", "must end failed (terminal, escalates), not wait forever")
        self.assertEqual(job["attempts"], job["max_attempts"], "a real failure spends attempts")

    def test_enrichment_seek_still_succeeds_under_the_cap(self) -> None:
        """Other side of the gate: a real result is still recorded as succeeded."""
        entity = self.vault / "entity.md"
        entity.write_text("x", encoding="utf-8")
        job_id = self._enrichment_job(entity)
        with (
            self._allow(),
            patch("lisan.tools.enrichment.seek", return_value={"status": "resolved", "source": "vault"}),
        ):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        self.assertEqual(get_job(job_id, db_path=self.db_path)["status"], "succeeded")
        self.assertEqual(summary["failure_count"], 0)
        self.assertEqual(summary["deferral_count"], 0)

    def _seed_payload(self, job_id: str, **extra) -> None:
        import json

        from lisan.tools.jobs import _connect
        conn = _connect(self.db_path)
        row = conn.execute("SELECT payload_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
        payload = json.loads(row["payload_json"])
        payload.update(extra)
        conn.execute("UPDATE jobs SET payload_json = ? WHERE id = ?", (json.dumps(payload), job_id))
        conn.commit()
        conn.close()

    def test_prior_tier_waiting_does_not_spend_the_budget_allowance(self) -> None:
        """Codex finding on PR #29: a job that already waited many hours on the
        action tier must still get its own budget deferrals afterwards."""
        from lisan.tools.jobs import DEFERRAL_COUNT_KEY
        entity = self.vault / "entity.md"
        entity.write_text("x", encoding="utf-8")
        self._fill_ledger(1)
        job_id = self._enrichment_job(entity)
        self._seed_payload(job_id, **{DEFERRAL_COUNT_KEY: 100})  # 100 hourly tier waits
        with self._allow(), self._cap_config(1):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        job = get_job(job_id, db_path=self.db_path)
        self.assertEqual(job["status"], "retry_wait", job.get("error"))
        self.assertEqual(summary["failure_count"], 0)

    def test_budget_deferrals_are_still_bounded_by_their_own_counter(self) -> None:
        """Other side: the budget wait must still end (7 deferrals), not wait forever."""
        entity = self.vault / "entity.md"
        entity.write_text("x", encoding="utf-8")
        self._fill_ledger(1)
        job_id = self._enrichment_job(entity)
        self._seed_payload(job_id, **{"deferred_count:budget": 7})
        with self._allow(), self._cap_config(1):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        job = get_job(job_id, db_path=self.db_path)
        self.assertEqual(job["status"], "failed")
        self.assertGreaterEqual(summary["failure_count"], 1)

    def test_budget_waiting_does_not_spend_the_tier_allowance(self) -> None:
        """Symmetry: seven budget deferrals leave the tier wait's allowance intact."""
        entity = self.vault / "entity.md"
        entity.write_text("x", encoding="utf-8")
        job_id = self._enrichment_job(entity)
        self._seed_payload(job_id, **{"deferred_count:budget": 7})
        with self._deny():
            run_jobs_worker(vault=self.vault, db_path=self.db_path)
        job = get_job(job_id, db_path=self.db_path)
        self.assertEqual(job["status"], "retry_wait", job.get("error"))
        self.assertIn("blocked by action tier", job["error"])

    def test_budget_deferred_enrichment_runs_once_the_cap_clears(self) -> None:
        entity = self.vault / "entity.md"
        entity.write_text("x", encoding="utf-8")
        self._fill_ledger(1)
        job_id = self._enrichment_job(entity)
        with self._allow(), self._cap_config(1):
            run_jobs_worker(vault=self.vault, db_path=self.db_path)
        from lisan.tools.jobs import _connect
        conn = _connect(self.db_path)
        conn.execute("UPDATE jobs SET scheduled_for = '2000-01-01T00:00:00Z' WHERE id = ?", (job_id,))
        conn.commit()
        conn.close()
        with (
            self._allow(),
            patch("lisan.tools.enrichment.seek", return_value={"status": "resolved"}),
        ):
            run_jobs_worker(vault=self.vault, db_path=self.db_path)
        final = get_job(job_id, db_path=self.db_path)
        self.assertEqual(final["status"], "succeeded", final.get("error"))

    def test_deferred_job_runs_once_tier_is_raised(self) -> None:
        """Raising the tier later re-runs the job (the consumed-work defect)."""
        job_id = enqueue_job("self_repair.apply", {"vault": str(self.vault), "proposal_id": "p1"}, db_path=self.db_path)
        with self._deny():
            run_jobs_worker(vault=self.vault, db_path=self.db_path)
        from lisan.tools.jobs import _connect
        conn = _connect(self.db_path)
        conn.execute("UPDATE jobs SET scheduled_for = '2000-01-01T00:00:00Z' WHERE id = ?", (job_id,))
        conn.commit()
        conn.close()
        applied = MagicMock(proposal_id="p1", commit="abc", restart_job_id="r1", report_path=self.root / "r.md")
        with (
            self._allow(),
            patch("lisan.tools.self_repair.apply_approved_proposal", return_value=applied),
            patch("lisan.tools.jobs._explain_self_repair_apply", return_value="done"),
            patch("lisan.tools.scheduler._deliver_owner_message"),
        ):
            run_jobs_worker(vault=self.vault, db_path=self.db_path)
        final = get_job(job_id, db_path=self.db_path)
        self.assertEqual(final["status"], "succeeded", final.get("error"))

    def test_tier_block_deferral_has_long_bound_and_fails_loudly_when_exhausted(self) -> None:
        from lisan.tools.jobs import TIER_BLOCK_MAX_DEFERRALS, _tier_blocked
        exc = _tier_blocked("x")
        self.assertEqual(exc.max_deferrals, TIER_BLOCK_MAX_DEFERRALS)
        self.assertGreater(exc.max_deferrals, MAX_DEFERRALS)
        self.assertGreaterEqual(exc.retry_after_seconds, 3600)

    def test_normal_successful_job_still_succeeds(self) -> None:
        """Other side of the gate: real output is recorded as succeeded."""
        job_id = enqueue_job("self_repair.bake_check", {"vault": str(self.vault), "proposal_id": "p1"}, db_path=self.db_path)
        with patch("lisan.tools.self_repair.run_bake_check", return_value={"proposal_id": "p1", "verdict": "ok"}):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path)
        self.assertEqual(get_job(job_id, db_path=self.db_path)["status"], "succeeded")
        self.assertEqual(summary["failure_count"], 0)

    def test_empty_result_from_unvalidated_type_does_not_succeed(self) -> None:
        job_id = enqueue_job("self_repair.bake_check", {"vault": str(self.vault), "proposal_id": "p1"},
                             max_attempts=1, db_path=self.db_path)
        with (
            patch("lisan.tools.self_repair.run_bake_check", return_value={}),
            patch("lisan.tools.escalation.escalate_terminal_failure"),
        ):
            run_jobs_worker(vault=self.vault, db_path=self.db_path)
        self.assertNotEqual(get_job(job_id, db_path=self.db_path)["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
