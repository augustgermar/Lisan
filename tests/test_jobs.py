from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from lisan.paths import ensure_repo_layout, vault_root
from lisan.tools.job_policy import which_jobs_for_turn
from lisan.tools.jobs import (
    JOB_OUTPUT_VALIDATOR_OPT_OUTS,
    JOB_OUTPUT_VALIDATORS,
    JobOutputEmpty,
    audit_jobs,
    cancel_job,
    claim_next_job,
    enqueue_job,
    format_job_audit,
    get_job,
    list_jobs,
    mark_job_failed,
    mark_job_succeeded,
    reap_stuck_jobs,
    retry_job,
    run_jobs_worker,
    validate_job_output,
)


class JobQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db_path = self.root / "lisan.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_enqueue_claim_and_succeed(self) -> None:
        job_id = enqueue_job(
            "index.rebuild_record",
            {"vault": str(self.vault), "reason": "test"},
            db_path=self.db_path,
        )
        job = claim_next_job("worker-a", db_path=self.db_path)
        self.assertIsNotNone(job)
        self.assertEqual(job["id"], job_id)
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["attempts"], 1)

        mark_job_succeeded(job_id, result={"files": 1}, result_ref="reports/index.md", db_path=self.db_path, attempt_id=job["attempt_id"])
        finished = get_job(job_id, db_path=self.db_path)
        self.assertEqual(finished["status"], "succeeded")
        self.assertEqual(finished["result"], {"files": 1})
        self.assertEqual(finished["result_ref"], "reports/index.md")

    def test_analyst_and_dreamer_coalesce_into_one_queued_job(self) -> None:
        analyst_a = enqueue_job("analyst.scan", {"vault": str(self.vault), "reason": "one"}, db_path=self.db_path)
        analyst_b = enqueue_job("analyst.scan", {"vault": str(self.vault), "reason": "two"}, db_path=self.db_path)
        dreamer_a = enqueue_job("dreamer.maintenance", {"vault": str(self.vault), "task": "compress"}, db_path=self.db_path)
        dreamer_b = enqueue_job("dreamer.maintenance", {"vault": str(self.vault), "task": "primer"}, db_path=self.db_path)

        self.assertEqual(analyst_a, analyst_b)
        self.assertEqual(dreamer_a, dreamer_b)
        self.assertEqual(len(list_jobs(status="queued", db_path=self.db_path)), 2)

        analyst = get_job(analyst_a, db_path=self.db_path)
        dreamer = get_job(dreamer_a, db_path=self.db_path)
        self.assertEqual(analyst["coalesced_count"], 1)
        self.assertEqual(dreamer["coalesced_count"], 1)

    def test_index_rebuild_record_coalesces_per_record_id(self) -> None:
        first = enqueue_job("index.rebuild_record", {"record_id": "claim.alpha", "vault": str(self.vault)}, db_path=self.db_path)
        second = enqueue_job("index.rebuild_record", {"record_id": "claim.alpha", "vault": str(self.vault), "reason": "update"}, db_path=self.db_path)
        other = enqueue_job("index.rebuild_record", {"record_id": "claim.beta", "vault": str(self.vault)}, db_path=self.db_path)
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertEqual(len(list_jobs(status="queued", db_path=self.db_path)), 2)

    def test_writer_extract_turn_does_not_coalesce(self) -> None:
        first = enqueue_job("writer.extract_turn", {"text": "turn one", "vault": str(self.vault)}, db_path=self.db_path)
        second = enqueue_job("writer.extract_turn", {"text": "turn two", "vault": str(self.vault)}, db_path=self.db_path)
        self.assertNotEqual(first, second)
        self.assertEqual(len(list_jobs(status="queued", db_path=self.db_path)), 2)

    def test_running_maintenance_allows_one_follow_up_only(self) -> None:
        first = enqueue_job("dreamer.maintenance", {"vault": str(self.vault), "task": "compress"}, db_path=self.db_path)
        claimed = claim_next_job("worker-maint", db_path=self.db_path)
        self.assertEqual(claimed["id"], first)
        follow_one = enqueue_job("dreamer.maintenance", {"vault": str(self.vault), "task": "primer"}, db_path=self.db_path)
        follow_two = enqueue_job("dreamer.maintenance", {"vault": str(self.vault), "task": "confidence"}, db_path=self.db_path)
        self.assertEqual(follow_one, follow_two)
        queued = list_jobs(status="queued", db_path=self.db_path)
        running = list_jobs(status="running", db_path=self.db_path)
        self.assertEqual(len(queued), 1)
        self.assertEqual(len(running), 1)
        self.assertEqual(queued[0]["replaces_job_id"], first)

    def test_failed_job_does_not_block_new_job(self) -> None:
        failed = enqueue_job("analyst.scan", {"vault": str(self.vault), "reason": "first"}, db_path=self.db_path)
        claim = claim_next_job("fixture", db_path=self.db_path)
        mark_job_failed(failed, "boom", retry=False, db_path=self.db_path, attempt_id=claim["attempt_id"])
        fresh = enqueue_job("analyst.scan", {"vault": str(self.vault), "reason": "second"}, db_path=self.db_path)
        self.assertNotEqual(failed, fresh)
        self.assertEqual(len(list_jobs(status="failed", db_path=self.db_path)), 1)
        self.assertEqual(len(list_jobs(status="queued", db_path=self.db_path)), 1)

    def test_canceled_job_is_not_claimed_and_future_jobs_wait(self) -> None:
        canceled_id = enqueue_job(
            "index.rebuild_record",
            {"vault": str(self.vault)},
            db_path=self.db_path,
        )
        cancel_job(canceled_id, db_path=self.db_path)

        future_id = enqueue_job(
            "index.rebuild_record",
            {"vault": str(self.vault)},
            scheduled_for="2099-01-01T00:00:00Z",
            db_path=self.db_path,
        )
        self.assertIsNone(claim_next_job("worker-b", db_path=self.db_path))
        self.assertEqual(get_job(canceled_id, db_path=self.db_path)["status"], "canceled")
        self.assertEqual(get_job(future_id, db_path=self.db_path)["status"], "queued")

        due_id = enqueue_job(
            "index.rebuild_record",
            {"vault": str(self.vault)},
            scheduled_for=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            db_path=self.db_path,
        )
        claimed = claim_next_job("worker-b", db_path=self.db_path)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], due_id)

    def test_failed_job_retries_until_max_attempts(self) -> None:
        job_id = enqueue_job(
            "analyst.scan",
            {"vault": str(self.vault)},
            max_attempts=2,
            db_path=self.db_path,
        )
        with patch("lisan.tools.analyst_ops.run_analyst_scan", side_effect=[RuntimeError("boom"), {
            "report_path": str(self.root / "reports" / "analyst.md"),
            "pattern_paths": [],
            "review_paths": [],
            "response": {"summary": "ok"},
        }]):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path, worker_id="worker-c")
        job = get_job(job_id, db_path=self.db_path)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["attempts"], 2)
        self.assertEqual(summary["failure_count"], 1)
        self.assertEqual(summary["success_count"], 1)

    def test_job_handler_dispatches_analyst_and_dreamer(self) -> None:
        analyst_job = enqueue_job("analyst.scan", {"vault": str(self.vault)}, db_path=self.db_path)
        dreamer_job = enqueue_job("dreamer.maintenance", {"vault": str(self.vault)}, db_path=self.db_path)
        with patch("lisan.tools.analyst_ops.run_analyst_scan", return_value={
            "report_path": str(self.root / "reports" / "analyst.md"),
            "pattern_paths": [],
            "review_paths": [],
            "response": {"summary": "ok"},
        }) as analyst_mock, patch("lisan.tools.dreamer_ops.run_dreamer_task", return_value=self.root / "reports" / "dreamer.md") as dreamer_mock:
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path, worker_id="worker-d")
        self.assertGreaterEqual(summary["processed_count"], 2)
        self.assertTrue(analyst_mock.called)
        self.assertTrue(dreamer_mock.called)
        self.assertEqual(get_job(analyst_job, db_path=self.db_path)["status"], "succeeded")
        self.assertEqual(get_job(dreamer_job, db_path=self.db_path)["status"], "succeeded")

    def test_jobs_run_drains_index_analyst_and_dreamer_queue(self) -> None:
        index_job = enqueue_job("index.rebuild_record", {"vault": str(self.vault)}, db_path=self.db_path)
        analyst_job = enqueue_job("analyst.scan", {"vault": str(self.vault)}, db_path=self.db_path)
        dreamer_job = enqueue_job("dreamer.maintenance", {"vault": str(self.vault), "task": "compress"}, db_path=self.db_path)

        with patch("lisan.tools.analyst_ops.run_analyst_scan", return_value={
            "report_path": str(self.root / "reports" / "analyst.md"),
            "pattern_paths": [],
            "review_paths": [],
            "response": {"summary": "ok"},
        }), patch("lisan.tools.dreamer_ops.run_dreamer_task", return_value=self.root / "reports" / "dreamer.md"):
            summary = run_jobs_worker(vault=self.vault, db_path=self.db_path, worker_id="worker-drain")

        self.assertEqual(summary["failure_count"], 0)
        self.assertGreaterEqual(summary["success_count"], 3)
        self.assertEqual(list_jobs(status="queued", db_path=self.db_path), [])
        self.assertEqual(get_job(index_job, db_path=self.db_path)["status"], "succeeded")
        self.assertEqual(get_job(analyst_job, db_path=self.db_path)["status"], "succeeded")
        self.assertEqual(get_job(dreamer_job, db_path=self.db_path)["status"], "succeeded")

    def test_audit_output_shows_failures_and_waiting_index_jobs(self) -> None:
        failed_id = enqueue_job("writer.extract_turn", {"text": "hello", "vault": str(self.vault)}, priority=50, db_path=self.db_path)
        retry_wait_id = enqueue_job("writer.extract_turn", {"text": "hello again", "vault": str(self.vault)}, priority=100, db_path=self.db_path)
        index_wait_id = enqueue_job("index.rebuild_record", {"vault": str(self.vault)}, priority=200, db_path=self.db_path)

        claimed = claim_next_job("worker-e", db_path=self.db_path)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], failed_id)
        mark_job_failed(claimed["id"], "boom", retry=False, db_path=self.db_path, attempt_id=claimed["attempt_id"])

        claimed = claim_next_job("worker-e", db_path=self.db_path)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], retry_wait_id)
        mark_job_failed(claimed["id"], "try again", retry=True, db_path=self.db_path, attempt_id=claimed["attempt_id"])

        report = audit_jobs(vault=self.vault, db_path=self.db_path)
        text = format_job_audit(report)

        self.assertIn("Failed jobs:", text)
        self.assertIn(failed_id, text)
        self.assertIn("boom", text)
        self.assertIn("Retry-wait jobs:", text)
        self.assertIn(retry_wait_id, text)
        self.assertIn("Memory records waiting for index rebuild:", text)
        self.assertIn(index_wait_id, text)
        self.assertEqual(report["queued_by_type"].get("index.rebuild_record"), 1)

    def test_audit_reports_stuck_running_jobs(self) -> None:
        job_id = enqueue_job("analyst.scan", {"vault": str(self.vault)}, db_path=self.db_path)
        claimed = claim_next_job("worker-stuck", db_path=self.db_path)
        self.assertEqual(claimed["id"], job_id)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE jobs SET started_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00Z", job_id),
            )
            conn.commit()
        finally:
            conn.close()
        report = audit_jobs(vault=self.vault, db_path=self.db_path)
        text = format_job_audit(report)
        self.assertIn("Stuck jobs", text)
        self.assertIn(job_id, text)
        self.assertTrue(report["stuck_jobs"])

    def test_reap_stuck_jobs_moves_running_job_back_to_retry_wait(self) -> None:
        job_id = enqueue_job("analyst.scan", {"vault": str(self.vault)}, db_path=self.db_path)
        claim_next_job("worker-reap", db_path=self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE jobs SET started_at = ? WHERE id = ?", ("2000-01-01T00:00:00Z", job_id))
            conn.commit()
        finally:
            conn.close()
        result = reap_stuck_jobs(db_path=self.db_path, timeout_minutes=15, retry=True)
        self.assertEqual(result["reaped_count"], 1)
        self.assertEqual(get_job(job_id, db_path=self.db_path)["status"], "retry_wait")

    def test_archive_stale_failures_retires_old_terminal_rows_only(self) -> None:
        from lisan.tools.jobs import archive_stale_failures

        old_failed = enqueue_job("analyst.scan", {"vault": str(self.vault)}, coalesce_key="old", db_path=self.db_path)
        fresh_failed = enqueue_job("analyst.scan", {"vault": str(self.vault)}, coalesce_key="fresh", db_path=self.db_path)
        queued = enqueue_job("analyst.scan", {"vault": str(self.vault)}, db_path=self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE jobs SET status = 'failed', created_at = '2026-01-01T00:00:00Z' WHERE id = ?",
                (old_failed,),
            )
            conn.execute("UPDATE jobs SET status = 'failed' WHERE id = ?", (fresh_failed,))
            conn.commit()
        finally:
            conn.close()

        result = archive_stale_failures(older_than_days=14, db_path=self.db_path)
        self.assertEqual(result["archived_count"], 1)
        self.assertEqual(result["archived"][0]["id"], old_failed)
        self.assertEqual(get_job(old_failed, db_path=self.db_path)["status"], "archived")
        # A live failure and a queued job are untouched.
        self.assertEqual(get_job(fresh_failed, db_path=self.db_path)["status"], "failed")
        self.assertEqual(get_job(queued, db_path=self.db_path)["status"], "queued")
        # An archived job can still be brought back by hand.
        retry_job(old_failed, db_path=self.db_path)
        self.assertEqual(get_job(old_failed, db_path=self.db_path)["status"], "queued")

    def test_list_jobs_includes_payload_and_retry_state(self) -> None:
        job_id = enqueue_job(
            "index.rebuild_record",
            {"vault": str(self.vault), "reason": "test"},
            db_path=self.db_path,
        )
        retry_job(job_id, db_path=self.db_path)
        jobs = list_jobs(db_path=self.db_path)
        self.assertEqual(jobs[0]["id"], job_id)
        self.assertEqual(jobs[0]["payload"]["reason"], "test")

    def test_policy_skips_analyst_and_dreamer_on_trivial_short_turns(self) -> None:
        jobs = which_jobs_for_turn(
            {
                "text": "ok",
                "action": "skip",
                "mode": "skip",
                "vault": str(self.vault),
                "db_path": str(self.db_path),
            },
            db_path=self.db_path,
        )
        self.assertEqual(jobs, [])


if __name__ == "__main__":
    unittest.main()


class StaleReclaimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.db = self.root / "jobs.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def test_stale_running_jobs_are_reclaimed(self):
        """A worker that dies mid-job must not orphan its claim forever —
        seven narratives were stranded exactly this way on 2026-07-05."""
        from lisan.tools.db import connect
        from lisan.tools.jobs import enqueue_job, get_job, reclaim_stale_running_jobs

        job_id = enqueue_job("index.rebuild_record", {"x": 1}, db_path=self.db)
        conn = connect(self.db)
        conn.execute("UPDATE jobs SET status='running', started_at='2026-07-05T00:00:00Z' WHERE id=?", (job_id,))
        conn.commit()
        conn.close()

        self.assertEqual(reclaim_stale_running_jobs(self.db), 1)
        self.assertEqual(get_job(job_id, db_path=self.db)["status"], "queued")
        # a FRESH running claim is left alone
        conn = connect(self.db)
        from datetime import datetime
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (now, job_id))
        conn.commit()
        conn.close()
        self.assertEqual(reclaim_stale_running_jobs(self.db), 0)


class JobOutputValidationTests(unittest.TestCase):
    def test_none_result_raises_for_validated_job(self):
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("dreamer.maintenance", None)

    def test_none_result_rejected_for_previously_unvalidated_job(self):
        # UPDATED (was test_none_result_passes_for_unvalidated_job): that test
        # encoded "types with no specific validator accept None". The default
        # validator now rejects it. See PR description.
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("task.reminder", None)

    def test_empty_dict_fails_for_dreamer(self):
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("dreamer.maintenance", {})

    def test_valid_dreamer_output_passes(self):
        validate_job_output("dreamer.maintenance", {"summary": "compacted 3 records"})

    def test_valid_analyst_output_passes(self):
        validate_job_output("analyst.scan", {"summary": "found 2 patterns"})

    def test_self_eval_disabled_passes(self):
        validate_job_output("self.evaluate", {"enabled": False})

    def test_self_eval_zero_judged_with_exchanges_fails(self):
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("self.evaluate", {"enabled": True, "exchanges": 10, "judged": 0})

    def test_self_eval_normal_passes(self):
        validate_job_output("self.evaluate", {"enabled": True, "exchanges": 10, "judged": 8})

    def test_pattern_audit_needs_report(self):
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("pattern.audit", {"something": "else"})

    def test_pattern_audit_with_report_passes(self):
        validate_job_output("pattern.audit", {"report_path": "/tmp/r.md", "report": {}})

    def test_unregistered_job_passes_with_real_output_only(self):
        # UPDATED (was test_unregistered_job_always_passes, which asserted
        # None and {} pass for task.run_codex / capture.observe). Non-empty
        # output still passes; None/{} no longer do.
        validate_job_output("task.run_codex", {"anything": "goes"})
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("task.run_codex", None)
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("capture.observe", {})

    def test_default_validator_rejects_none_empty_blocked_for_every_unvalidated_type(self):
        from lisan.tools.jobs import JOB_TYPES
        unvalidated = sorted(set(JOB_TYPES) - set(JOB_OUTPUT_VALIDATORS) - set(JOB_OUTPUT_VALIDATOR_OPT_OUTS))
        self.assertGreaterEqual(len(unvalidated), 20)
        for jt in unvalidated:
            for bad in (None, {}, [], "", {"status": "blocked", "reason": "tier"}):
                with self.subTest(job_type=jt, result=bad):
                    with self.assertRaises(JobOutputEmpty):
                        validate_job_output(jt, bad)
            validate_job_output(jt, {"ok": 1})  # the other side of the gate

    def test_specific_validator_also_rejects_blocked(self):
        with self.assertRaises(JobOutputEmpty):
            validate_job_output("dreamer.maintenance", {"status": "blocked", "reason": "x", "summary": "s"})

    def test_opt_outs_are_documented_real_types(self):
        from lisan.tools.jobs import JOB_TYPES
        for jt, reason in JOB_OUTPUT_VALIDATOR_OPT_OUTS.items():
            self.assertIn(jt, JOB_TYPES)
            self.assertTrue(str(reason).strip(), f"opt-out for {jt} has no documented reason")

    def test_skeptic_review_pattern_same_day_noop_passes_validation(self):
        # review_pattern returns None when today's review already exists
        # (new_skeptical_review raises FileExistsError, caught there). That
        # is a legitimate no-op, not empty output: the handler must report
        # it as a status dict so the default validator does not turn it
        # into a failure with retries.
        from lisan.tools.jobs import _job_skeptic_review_pattern

        pattern_path = Path("/tmp/pattern.md")
        with patch("lisan.tools.analyst_ops.review_pattern", return_value=None):
            result = _job_skeptic_review_pattern(
                {}, {"pattern_path": str(pattern_path)},
                "skeptic.review_pattern", Path("/tmp/vault"), None, None, None, None,
            )
        self.assertEqual(result["status"], "already_reviewed")
        self.assertEqual(result["pattern_path"], str(pattern_path))
        validate_job_output("skeptic.review_pattern", result)  # must not raise

    def test_all_validated_types_are_real_job_types(self):
        from lisan.tools.jobs import JOB_TYPES
        for jt in JOB_OUTPUT_VALIDATORS:
            self.assertIn(jt, JOB_TYPES, f"validator for {jt} but it's not in JOB_TYPES")


class SelfRepairAutoChainTests(unittest.TestCase):
    """Owner decision 2026-11-04: a verified proposal applies itself once
    action_tier=4, with no `lisan self apply` or owner confirmation needed."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.db_path = self.root / "lisan.sqlite"

        import subprocess

        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True)
        (self.repo / "ordinary.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _tier4_config(self):
        return {"drive": {"action_tier": 4}}

    def test_propose_job_enqueues_an_apply_job_automatically(self):
        from lisan.tools import jobs as jobs_module
        from lisan.tools import self_repair as self_repair_module
        from lisan.tools.self_repair import Proposal

        self._write_loop()
        fake_proposal = Proposal(
            proposal_id="sr-fake-0001", loop_id="loop.self-repair-1",
            base_commit="deadbeefbase", patch_hash="deadbeef",
            worktree=self.repo, report_path=self.repo / "report.md",
            confirmation_id="confirmation.fake", telegram_message="fake proposal",
        )

        with patch.object(self_repair_module, "propose", return_value=fake_proposal), \
             patch("lisan.tools.authority.rule", return_value=type("R", (), {"allowed": True})()), \
             patch("lisan.providers.base.LisanLLM"), \
             patch("lisan.tools.scheduler._deliver_owner_message"):
            job = {"job_type": "self_repair.propose",
                   "payload": {"vault": str(self.vault), "db_path": str(self.db_path),
                               "loop_id": "loop.self-repair-1", "repo": str(self.repo)}}
            result = jobs_module.dispatch_job(job, vault=self.vault, db_path=self.db_path)

        self.assertEqual(result["proposal_id"], "sr-fake-0001")
        self.assertTrue(result.get("apply_job_id"))
        queued = get_job(result["apply_job_id"], db_path=self.db_path)
        self.assertIsNotNone(queued)
        self.assertEqual(queued["job_type"], "self_repair.apply")
        self.assertEqual(queued["payload"]["proposal_id"], "sr-fake-0001")

    def test_apply_job_handler_applies_without_any_approval(self):
        from lisan.tools import jobs as jobs_module
        from lisan.tools.self_repair import propose
        from tests.test_self_repair import _author

        proposal = propose(
            vault=self.vault, repo=self.repo, loop_id="loop.self-repair-1",
            loop_path=self._write_loop(), author=_author, db_path=self.db_path,
            test_command=["python3", "-c", "print('suite')"],
            targeted_command=["python3", "-c", "print('target')"],
            worktree_root=self.root / "worktrees",
        )
        self.assertEqual(
            get_job_frontmatter_status(proposal.report_path), "active",
        )

        with patch("lisan.config.load_config", return_value=self._tier4_config()), \
             patch("lisan.providers.base.LisanLLM", side_effect=RuntimeError("no provider in test")), \
             patch("lisan.tools.scheduler._deliver_owner_message") as deliver:
            job = {"job_type": "self_repair.apply",
                   "payload": {"vault": str(self.vault), "db_path": str(self.db_path),
                               "repo": str(self.repo), "proposal_id": proposal.proposal_id}}
            result = jobs_module.dispatch_job(job, vault=self.vault, db_path=self.db_path)

        self.assertTrue(result["commit"])
        self.assertEqual((self.repo / "ordinary.py").read_text(encoding="utf-8"), "VALUE = 2\n")
        self.assertEqual(get_job_frontmatter_status(proposal.report_path), "applied")

        # Explanation falls back deterministically when the LLM is unavailable,
        # and the owner notification carries it, not just the commit hash.
        self.assertIn("ordinary.py", result["explanation"])
        self.assertIn("ordinary behavior needs repair", result["explanation"])
        self.assertEqual(deliver.call_count, 1)
        sent_text = deliver.call_args.args[0]
        self.assertIn("Self-repair applied", sent_text)
        self.assertIn(result["explanation"], sent_text)

    def test_apply_notification_uses_the_llm_summary_when_available(self):
        from lisan.tools import jobs as jobs_module
        from lisan.tools.self_repair import propose
        from tests.test_self_repair import _author

        proposal = propose(
            vault=self.vault, repo=self.repo, loop_id="loop.self-repair-1",
            loop_path=self._write_loop(), author=_author, db_path=self.db_path,
            test_command=["python3", "-c", "print('suite')"],
            targeted_command=["python3", "-c", "print('target')"],
            worktree_root=self.root / "worktrees",
        )

        fake_llm = type("FakeLLM", (), {
            "complete": lambda self, prompt, **kw: type("R", (), {"text": "Fixed a bug in ordinary.py."})(),
        })()

        with patch("lisan.config.load_config", return_value=self._tier4_config()), \
             patch("lisan.providers.base.LisanLLM", return_value=fake_llm), \
             patch("lisan.tools.scheduler._deliver_owner_message") as deliver:
            job = {"job_type": "self_repair.apply",
                   "payload": {"vault": str(self.vault), "db_path": str(self.db_path),
                               "repo": str(self.repo), "proposal_id": proposal.proposal_id}}
            result = jobs_module.dispatch_job(job, vault=self.vault, db_path=self.db_path)

        self.assertEqual(result["explanation"], "Fixed a bug in ordinary.py.")
        self.assertIn("Fixed a bug in ordinary.py.", deliver.call_args.args[0])

    def _write_loop(self):
        from lisan.frontmatter import write_markdown

        loop_path = self.vault / "open_loops" / "loop.md"
        write_markdown(loop_path, {
            "id": "loop.self-repair-1", "type": "open_loop", "created": "2026-08-01",
            "updated": "2026-08-01", "status": "active", "origin": "self",
            "summary": "ordinary behavior needs repair",
            "domain_primary": "cross_arena", "domain_secondary": [],
            "significance": "low", "privacy": "personal", "links": [],
            "confidence": "high", "confidence_basis": "Synthetic test fixture",
            "last_confirmed": "2026-08-01", "review_after": "2027-08-01",
            "priority": "medium", "owner": "self", "blocked_by": [],
            "next_action": "Propose a repair",
        }, "A loop")
        return loop_path


def get_job_frontmatter_status(report_path):
    from lisan.frontmatter import load_markdown

    return load_markdown(report_path).frontmatter["status"]
