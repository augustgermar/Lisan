"""The deviation-sourced drive: inward-pointing, bounded, satiable.

Uses the invented cast only (privacy hard rule)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from lisan.frontmatter import dump_markdown, load_markdown
from lisan.paths import ensure_repo_layout, vault_root
from lisan.tools.deviations import detect, scan_deviations


def _entity(vault: Path, stem: str, name: str, kind: str, *, body: str = "", significance: str = "low", updated: str | None = None) -> Path:
    folder = vault / "entities" / ("people" if kind == "person" else "things")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}.md"
    # `updated` defaults to *today*, not a literal. The stale detector measures
    # a gap against the wall clock, so a fixture that hardcodes "recently
    # updated" as a fixed date is a time bomb: this one read 2026-07-05 and
    # detonated on 2026-08-04, when the control entity in
    # test_stale_high_significance_detected aged past stale_after_days and
    # started aching on its own. A fixture that means "now" has to say now.
    fm = {
        "id": f"entity.{stem}", "type": "entity", "canonical_name": name, "kind": kind,
        "significance": significance, "created": (date.today() - timedelta(days=60)).isoformat(),
        "updated": updated or date.today().isoformat(), "links": [],
    }
    path.write_text(dump_markdown(fm, f"# {name}\n\n{body}\n"), encoding="utf-8")
    return path


class _Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db = self.root / "lisan.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def _index(self):
        from lisan.tools.rebuild_index import rebuild_index

        # Explicit embeddings path: an ambient one resolves into the live
        # install and shares state across tests (2026-07-27).
        rebuild_index(self.vault, db_path=self.db, embeddings_file=self.root / "embeddings.bin")


class DetectorTests(_Env):
    def test_cross_kind_duplicate_detected(self):
        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        found = [d for d in detect(self.vault) if d["klass"] == "cross_kind"]
        self.assertEqual(len(found), 1)
        self.assertIn("fragmented", found[0]["summary"])

    def test_dangling_link_detected(self):
        _entity(self.vault, "ruth", "Ruth Varga", "person")
        path = self.vault / "entities" / "people" / "ruth.md"
        doc = load_markdown(path)
        fm = dict(doc.frontmatter)
        fm["links"] = ["drafts/2026-01-01-never-written.md"]
        path.write_text(dump_markdown(fm, doc.body), encoding="utf-8")
        found = [d for d in detect(self.vault) if d["klass"] == "dangling"]
        self.assertEqual(len(found), 1)
        self.assertIn("never resolved", found[0]["summary"])

    def test_thin_person_needs_recurring_mentions(self):
        _entity(self.vault, "dana", "Dana Feld", "person", body="A person.")
        for i in range(3):
            d = self.vault / "episodes" / f"2026-07-0{i+1}-dana-{i}.md"
            d.parent.mkdir(parents=True, exist_ok=True)
            d.write_text(dump_markdown(
                {"id": f"episode.dana-{i}", "type": "episode", "created": "2026-07-01",
                 "updated": "2026-07-01", "summary": f"Talked with Dana Feld about the garden, part {i}."},
                f"# Episode {i}\n\nDana Feld came up again.\n"), encoding="utf-8")
        self._index()
        found = [d for d in detect(self.vault, db_path=self.db) if d["klass"] == "thin"]
        self.assertEqual(len(found), 1)
        self.assertIn("Dana Feld", found[0]["summary"])
        # a thin person nobody mentions does NOT ache — boundedness
        _entity(self.vault, "silent", "Silent Stranger", "person", body="A person.")
        self._index()
        fps = {d["fingerprint"] for d in detect(self.vault, db_path=self.db)}
        self.assertNotIn("thin-silent-stranger", fps)

    def test_stale_high_significance_detected(self):
        old = (date.today() - timedelta(days=45)).isoformat()
        _entity(self.vault, "homestead", "The Homestead", "place", significance="high", updated=old)
        _entity(self.vault, "fresh", "Fresh Thing", "place", significance="high")
        found = [d for d in detect(self.vault) if d["klass"] == "stale"]
        self.assertEqual(len(found), 1)
        self.assertIn("Homestead", found[0]["summary"])

    def test_interoception_failed_jobs(self):
        self._index()
        conn = sqlite3.connect(self.db)
        for _ in range(6):
            conn.execute("INSERT INTO jobs (job_type, status, payload_json, priority, attempts, max_attempts, created_at) "
                         "VALUES ('x', 'failed', '{}', 50, 1, 1, '2026-07-05T00:00:00Z')")
        conn.commit()
        conn.close()
        found = [d for d in detect(self.vault, db_path=self.db) if d["klass"] == "interocept"]
        self.assertTrue(any("machinery" in d["summary"] for d in found))


class EmissionTests(_Env):
    def test_a_new_ache_is_announced_once(self):
        from unittest.mock import patch

        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        with patch("lisan.tools.escalation._notify_owner", return_value=True) as notify:
            scan_deviations(self.vault, db_path=self.db)
            scan_deviations(self.vault, db_path=self.db)  # already aching: nothing new to say
        self.assertEqual(notify.call_count, 1)

    def test_emitted_loop_is_first_class_and_agent_owned(self):
        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        result = scan_deviations(self.vault, db_path=self.db)
        self.assertEqual(result["emitted"], 1)
        loops = list((self.vault / "open_loops").glob("*.md"))
        self.assertEqual(len(loops), 1)
        fm = dict(load_markdown(loops[0]).frontmatter)
        self.assertEqual(fm["origin"], "self")
        self.assertEqual(fm["owner"], "agent")
        self.assertEqual(fm["status"], "active")
        self.assertCountEqual(fm["links"], ["entity.larkspur-person", "entity.larkspur-place"])
        self.assertEqual(result["rejected_writes"], 0)
        self.assertEqual(scan_deviations(self.vault, db_path=self.db)["emitted"], 0)
        # flows through the existing scorer and question phrasing unchanged
        from lisan.tools.drive import loop_score, phrase_question

        self.assertGreater(loop_score(fm), 0.0)
        q = phrase_question(fm)
        self.assertTrue(q.endswith("?"))
        self.assertIn("note of my own", q)  # agent-owned attribution

    def test_idempotent_rescans_never_refile(self):
        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        scan_deviations(self.vault, db_path=self.db)
        again = scan_deviations(self.vault, db_path=self.db)
        self.assertEqual(again["emitted"], 0)
        self.assertEqual(len(list((self.vault / "open_loops").glob("*.md"))), 1)

    def test_missing_cross_kind_endpoint_is_counted_and_deferred(self):
        from unittest.mock import patch

        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        person = _entity(self.vault, "larkspur-person", "Larkspur", "person")
        candidates = detect(self.vault)
        person.unlink()
        with patch("lisan.tools.deviations.detect", return_value=candidates):
            result = scan_deviations(self.vault)
        self.assertEqual(result["emitted"], 0)
        self.assertEqual(result["unresolved_references"], 1)
        self.assertEqual(result["deferred_candidates"], 1)
        self.assertEqual(result["rejected_writes"], 0)

    def test_dangling_deviation_links_to_valid_source(self):
        path = _entity(self.vault, "source", "Synthetic source", "person")
        doc = load_markdown(path)
        path.write_text(dump_markdown(
            dict(doc.frontmatter) | {"links": ["entities/people/no-source.md"]}, doc.body
        ), encoding="utf-8")
        result = scan_deviations(self.vault)
        self.assertEqual(result["emitted"], 1)
        loop = next((self.vault / "open_loops").glob("*.md"))
        self.assertEqual(load_markdown(loop).frontmatter["links"], ["entity.source"])

    def test_daily_cap_bounds_the_appetite(self):
        # four distinct cross-kind deviations, cap of 2 → exactly 2 loops
        for stem in ("alpha", "bravo", "carol", "delta"):
            _entity(self.vault, f"{stem}-place", stem.title(), "place")
            _entity(self.vault, f"{stem}-person", stem.title(), "person")
        result = scan_deviations(self.vault, db_path=self.db, config={"deviations": {"daily_cap": 2}})
        self.assertGreaterEqual(result["detected"], 4)
        self.assertEqual(result["emitted"], 2)

    def test_transcript_recovery_surfaces_capture_defect(self):
        report = self.vault / "reports" / "enrichment-audit.jsonl"
        report.parent.mkdir(parents=True, exist_ok=True)
        from lisan.utils import today_iso

        report.write_text(
            f'{{"date":"{today_iso()}","terminal_outcome":"resolved_by_transcript","stop_ring":"transcript"}}\n',
            encoding="utf-8",
        )
        found = [d for d in detect(self.vault, db_path=self.db) if d["klass"] == "capture_defect"]
        self.assertEqual(len(found), 1)
        self.assertIn("raw conversation", found[0]["summary"])

    def test_resolved_loop_is_not_refiled_while_deviation_persists(self):
        """The owner answered; the ache must not come back the next day."""
        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        scan_deviations(self.vault, db_path=self.db)
        loop = next((self.vault / "open_loops").glob("*.md"))
        doc = load_markdown(loop)
        loop.write_text(dump_markdown({**dict(doc.frontmatter), "status": "resolved"}, doc.body), encoding="utf-8")
        again = scan_deviations(self.vault, db_path=self.db)
        self.assertEqual(again["emitted"], 0)

    def test_enabled_enrichment_is_queued_for_emitted_entity_deficit(self):
        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        result = scan_deviations(
            self.vault,
            db_path=self.db,
            config={"drive": {"action_tier": 3}, "self_repair": {"targeted_command": ["python3", "-c", "pass"]}},
        )
        self.assertEqual(result["emitted"], 1)
        from lisan.tools.jobs import list_jobs

        jobs = [j for j in list_jobs(db_path=self.db) if j["job_type"] == "enrichment.seek"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["payload"]["deficit_id"], "cross-kind-larkspur")
        self.assertEqual(
            jobs[0]["payload"]["entity_path"], str(self.vault / "entities/people/larkspur-person.md")
        )
        repair_jobs = [j for j in list_jobs(db_path=self.db) if j["job_type"] == "self_repair.propose"]
        self.assertEqual(len(repair_jobs), 1)
        self.assertEqual(repair_jobs[0]["payload"]["loop_id"], "open_loop.deviation-cross-kind-larkspur")


class SatiationTests(_Env):
    def test_a_healed_ache_is_announced_with_what_the_scanner_knows(self):
        from unittest.mock import patch

        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        with patch("lisan.tools.escalation._notify_owner", return_value=True) as notify:
            scan_deviations(self.vault, db_path=self.db)
            notify.reset_mock()
            scan_deviations(self.vault, db_path=self.db)  # still aching: silence
            notify.assert_not_called()
            (self.vault / "entities" / "people" / "larkspur-person.md").unlink()
            scan_deviations(self.vault, db_path=self.db)
        self.assertEqual(notify.call_count, 1)
        text = notify.call_args.args[0]
        self.assertIn("cleared up", text)
        self.assertIn("larkspur", text)

    def test_healed_deviation_closes_its_own_loop(self):
        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        _entity(self.vault, "larkspur-person", "Larkspur", "person")
        scan_deviations(self.vault, db_path=self.db)
        # the fragmentation gets fixed (one entity archived)
        (self.vault / "entities" / "people" / "larkspur-person.md").unlink()
        result = scan_deviations(self.vault, db_path=self.db)
        self.assertEqual(result["satiated"], 1)
        fms = [dict(load_markdown(p).frontmatter) for p in (self.vault / "open_loops").glob("*.md")]
        fm = next(f for f in fms if f.get("deviation_fingerprint") == "cross-kind-larkspur")
        self.assertEqual(fm["status"], "resolved")
        self.assertEqual(fm["resolved_by"], "deviation.scan")
        # and resolving it must not spawn a follow-up ache about itself
        self.assertEqual(result["emitted"], 0)


class PolicyTests(_Env):
    def test_enrichment_is_one_owner_enabled_capability(self):
        from lisan.tools.action_policy import action_allowed

        for tier in (0, 1, 2):
            self.assertFalse(action_allowed("enrich", {"drive": {"action_tier": tier}}))
        self.assertTrue(action_allowed("enrich", {"drive": {"action_tier": 3}}))
        self.assertTrue(action_allowed("enrich", {"drive": {"action_tier": 99}}))


if __name__ == "__main__":
    unittest.main()


class SatiationOwnershipTests(_Env):
    """Only the producer that can re-detect an ache may declare it healed."""

    def _self_eval_loop(self):
        from datetime import date

        from lisan.tools.deviations import _emit, deviations_config

        _emit(self.vault, [{"klass": "self_eval", "fingerprint": "self-eval-dim-warmth",
                            "summary": "Warmth scores slipped"}],
              deviations_config(None), date.today(), db_path=self.db)
        return next((self.vault / "open_loops").glob("*self-eval-dim-warmth*.md"))

    def test_the_daily_scan_leaves_self_eval_loops_alone(self):
        loop = self._self_eval_loop()
        result = scan_deviations(self.vault, db_path=self.db)
        self.assertEqual(result["satiated"], 0)
        self.assertEqual(load_markdown(loop).frontmatter["status"], "active")

    def test_self_eval_heals_its_own_loop_when_the_suggestion_is_gone(self):
        from lisan.tools.self_eval import _satiate_self_eval_loops

        loop = self._self_eval_loop()
        self.assertEqual(_satiate_self_eval_loops(
            self.vault, [{"fingerprint": "self-eval-dim-warmth"}], db_path=self.db, config=None), 0)
        self.assertEqual(_satiate_self_eval_loops(self.vault, [], db_path=self.db, config=None), 1)
        fm = load_markdown(loop).frontmatter
        self.assertEqual((fm["status"], fm["resolved_by"]), ("resolved", "self.evaluate"))


class RecurrenceTests(_Env):
    def test_a_healed_ache_that_returns_is_reported_again(self):
        from datetime import date, timedelta

        _entity(self.vault, "larkspur-place", "Larkspur", "place")
        person = _entity(self.vault, "larkspur-person", "Larkspur", "person")
        scan_deviations(self.vault, db_path=self.db)
        saved = person.read_text(encoding="utf-8")
        person.unlink()
        self.assertEqual(scan_deviations(self.vault, db_path=self.db)["satiated"], 1)
        person.write_text(saved, encoding="utf-8")  # the defect comes back
        again = scan_deviations(self.vault, db_path=self.db, now=date.today() + timedelta(days=1))
        self.assertEqual(again["emitted"], 1)
        fms = [dict(load_markdown(p).frontmatter) for p in (self.vault / "open_loops").glob("*.md")]
        active = [f for f in fms if f.get("status") == "active"]
        self.assertEqual(len(active), 1)
        self.assertTrue(active[0].get("recurrence"))
        self.assertEqual(len({f["id"] for f in fms}), 2)


class SelfEvalReachesRepairTests(_Env):
    def test_a_self_eval_finding_can_queue_a_repair_proposal(self):
        from lisan.tools.jobs import list_jobs
        from lisan.tools.self_eval import _emit_suggestions

        report = self.vault / "reports" / "self-eval-x.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("x", encoding="utf-8")
        config = {"drive": {"action_tier": 3},
                  "self_repair": {"targeted_command": ["python3", "-c", "pass"]}}
        emitted = _emit_suggestions(
            self.vault,
            [{"klass": "self_eval", "fingerprint": "self-eval-dim-warmth", "summary": "Warmth slipped"}],
            report, db_path=self.db, config=config,
        )
        self.assertEqual(len(emitted), 1)
        jobs = [j for j in list_jobs(db_path=self.db) if j["job_type"] == "self_repair.propose"]
        self.assertEqual(len(jobs), 1)

    def test_the_owners_daily_cap_applies_to_self_eval(self):
        from lisan.tools.self_eval import _emit_suggestions

        report = self.vault / "reports" / "self-eval-y.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("y", encoding="utf-8")
        many = [{"klass": "self_eval", "fingerprint": f"self-eval-dim-d{i}", "summary": f"d{i}"} for i in range(5)]
        emitted = _emit_suggestions(self.vault, many, report, db_path=self.db,
                                    config={"deviations": {"daily_cap": 1}})
        self.assertEqual(len(emitted), 1)


class NearDupNeverReachesCodeRepairTests(_Env):
    """A near-dup deviation's remedy is merging two vault records, not a code
    patch — routing it to self_repair.propose only ever produced patches to
    the dedup detector's own tests, which validate_patch_paths refuses
    outright (observed live: 4 failed propose attempts in a row)."""

    def test_a_near_dup_deviation_is_never_sent_to_the_code_self_repair_loop(self):
        from unittest.mock import patch

        from lisan.tools.deviations import _queue_self_repair

        loop_path = self.vault / "open_loops" / "x.md"
        loop_fm = {"id": "x", "status": "active"}
        deviation = {"klass": "near_dup", "fingerprint": "near-dup-x", "summary": "looks like a dup"}
        config = {"drive": {"action_tier": 3}, "self_repair": {"targeted_command": ["pytest", "-q"]}}
        with patch("lisan.tools.action_policy.action_allowed", return_value=True), \
                patch("lisan.tools.jobs.enqueue_job") as enqueue:
            _queue_self_repair(self.vault, self.db, loop_path, loop_fm, deviation, config)
        enqueue.assert_not_called()
