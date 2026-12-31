"""manifest.regenerate had a handler, priority and coalescing but no
producer: nothing ever enqueued it, so vault manifests went stale
indefinitely. The daily cadence gate in which_jobs_for_turn is the
producer; these tests fail if it is removed."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lisan.paths import ensure_repo_layout, vault_root
from lisan.tools.job_policy import which_jobs_for_turn
from lisan.tools.jobs import claim_next_job, enqueue_job, mark_job_succeeded


class ManifestProducerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db = self.root / "jobs.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def _metadata(self) -> dict:
        return {
            "vault": str(self.vault),
            "conversation_id": "c1",
            "text": "a substantial turn about the family schedule this week",
            "action": "full",
            "mode": "structured",
            "records_written": 2,
        }

    def test_manifest_queues_when_never_run(self):
        jobs = {j["job_type"] for j in which_jobs_for_turn(self._metadata(), db_path=self.db)}
        self.assertIn("manifest.regenerate", jobs)

    def test_manifest_rests_after_successful_run(self):
        job_id = enqueue_job("manifest.regenerate", {"vault": str(self.vault)}, db_path=self.db)
        claimed = claim_next_job("manifest-test", db_path=self.db)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], job_id)
        completed = mark_job_succeeded(
            job_id, result={"manifests": []}, db_path=self.db, attempt_id=claimed["attempt_id"]
        )
        self.assertEqual(completed["status"], "succeeded")
        jobs = {j["job_type"] for j in which_jobs_for_turn(self._metadata(), db_path=self.db)}
        self.assertNotIn("manifest.regenerate", jobs)


if __name__ == "__main__":
    unittest.main()
