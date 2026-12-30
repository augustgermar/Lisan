from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from lisan.frontmatter import load_markdown, write_markdown
from lisan.paths import ensure_repo_layout, vault_root
from lisan.tools.analyst_ops import run_analyst_scan
from lisan.tools.dreamer_ops import _bundle_approved_patterns, audit_patterns
from lisan.tools.epistemic import review_claim_against_evidence
from lisan.tools.rebuild_index import rebuild_index
from lisan.tools.record_factory import new_claim, new_evidence, new_pattern, new_skeptical_review, new_state
from lisan.tools.retrieval import assemble_context
from lisan.tools.validator import validate_vault


class EvidenceClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db_path = self.root / "lisan.sqlite"
        self.embeddings_path = self.root / "embeddings.bin"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _frontmatter(self, path: Path) -> dict[str, object]:
        return load_markdown(path).frontmatter

    def _backdate_record(self, path: Path, days: int = 10) -> None:
        doc = load_markdown(path)
        backdate = (date.today() - timedelta(days=days)).isoformat()
        updated = dict(doc.frontmatter)
        for field in ["created", "created_at", "updated", "first_seen", "last_reviewed", "review_after", "last_confirmed"]:
            if field in updated and updated[field] is not None:
                updated[field] = backdate
        write_markdown(path, updated, doc.body)

    def test_capture_evidence_keeps_valid_targets_when_a_claim_is_still_pending(self) -> None:
        from lisan.tools.record_fanout import fanout_evidence

        with patch.dict("os.environ", {"LISAN_TEST_RAW_RECORD_WRITES": "0"}):
            existing = new_claim(self.vault, "The synthetic control exists.", claim_class="observation")
            existing_id = self._frontmatter(existing.path)["id"]
            draft = self.vault / "drafts" / "synthetic.md"
            draft.write_text("# Invented draft", encoding="utf-8")
            transcript = self.vault / "transcripts" / "synthetic.md"
            transcript.write_text("# Invented transcript", encoding="utf-8")
            item = {"title": "Synthetic evidence", "linked_claims": [existing_id, "A planned same turn claim."]}
            evidence_ids = fanout_evidence(
                self.vault, {"evidence_to_create": [item]}, transcript, "drafts/synthetic.md"
            )
            self.assertIn("Synthetic evidence", evidence_ids)
            evidence = next((self.vault / "evidence" / "records").glob("*.md"))
            self.assertEqual(self._frontmatter(evidence)["linked_claims"], [existing_id])

    def test_forward_evidence_links_are_reviewable_and_idempotent_under_strict_writes(self) -> None:
        import json
        from contextlib import closing

        from lisan.frontmatter import dump_markdown
        from lisan.tools.rebuild_index import index_single_record, open_index_connection
        from lisan.tools.record_fanout import fanout_evidence_and_claims

        with patch.dict("os.environ", {"LISAN_TEST_RAW_RECORD_WRITES": "0"}):
            draft = self.vault / "drafts" / "2026-07-01-synthetic.md"
            existing = new_claim(self.vault, "A prior control recorded a value.", claim_class="observation")
            existing_id = self._frontmatter(existing.path)["id"]
            entity = self.vault / "entities" / "things" / "instrument.md"
            entity.parent.mkdir(parents=True, exist_ok=True)
            entity.write_text(dump_markdown({"type": "entity", "id": "entity.instrument"}, "# Instrument"),
                              encoding="utf-8")
            transcript = self.vault / "transcripts" / "synthetic.md"
            transcript.write_text("# Invented transcript", encoding="utf-8")
            writer = {
                "claims_to_create": [
                    {"title": "Same-turn reading", "claim_text": "The invented instrument reported a value.",
                     "supporting_evidence": ["Synthetic calibration evidence"], "claim_class": "observation"},
                    {"title": "Ambiguous title", "claim_text": "The first invented control was green."},
                    {"title": "Ambiguous title", "claim_text": "The second invented control was blue."},
                ],
                "evidence_to_create": [{
                    "title": "Synthetic calibration evidence",
                    "artifact_ref": "entities/things/instrument.md",
                    "linked_claims": [existing_id, "Same-turn reading", "Ambiguous title",
                                      "Unrelated prose is not a reference."],
                    "linked_episodes": ["drafts/2026-07-01-synthetic.md"],
                }],
            }
            draft.write_text(dump_markdown(
                {"type": "draft", "id": "draft.synthetic"},
                "# Writer" + chr(10) * 2 + json.dumps(writer),
            ), encoding="utf-8")
            rel = draft.relative_to(self.vault).as_posix()
            conn = open_index_connection(self.db_path)
            with closing(conn):
                index_single_record(existing.path, self.vault, conn)
                index_single_record(entity, self.vault, conn)
                conn.commit()
                ids = fanout_evidence_and_claims(self.vault, writer, transcript, rel, index_conn=conn)
                forward_id = ids["Same-turn reading"]
                evidence = next((self.vault / "evidence" / "records").glob("*.md"))
                fm = self._frontmatter(evidence)
                evidence_id = fm["id"]
                self.assertEqual(fm["source_draft"], rel)
                self.assertEqual(fm["linked_claims"], [existing_id, forward_id])
                self.assertEqual(fm["linked_episodes"], [])
                self.assertEqual(fm["links"], ["entity.instrument", existing_id, forward_id])
                report = self._frontmatter(draft)["pending_evidence_graph_references"]
                self.assertEqual(report, [{"evidence_id": evidence_id, "writer_entry": 0, "claims": 2, "episodes": 1}])
                evidence_bytes, draft_bytes = evidence.read_bytes(), draft.read_bytes()
                with patch("lisan.tools.record_factory.today_iso", return_value="2026-07-02"):
                    fanout_evidence_and_claims(self.vault, writer, transcript, rel, index_conn=conn)
                self.assertEqual(evidence.read_bytes(), evidence_bytes)
                self.assertEqual(draft.read_bytes(), draft_bytes)
                self.assertEqual(len(list(evidence.parent.glob("*.md"))), 1)
                self.assertEqual(len(list((self.vault / "claims").glob("*.md"))), 4)
                self.assertTrue(evidence.name.startswith("2026-07-01-"))
                claims = conn.execute("""
                    SELECT l.target_id FROM links l JOIN files f ON f.id = l.target_id
                    WHERE l.source_id = ? AND relationship_type = 'links_claim' ORDER BY l.target_id
                """, (evidence_id,)).fetchall()
                self.assertEqual([row[0] for row in claims], sorted([existing_id, forward_id]))
                support = conn.execute("""
                    SELECT target_id FROM links WHERE source_id = ? AND relationship_type = 'supports'
                """, (forward_id,)).fetchall()
                self.assertEqual([row[0] for row in support], [evidence_id])

    def test_neutral_email_limits_hostile_interpretation(self) -> None:
        evidence = new_evidence(
            vault=self.vault,
            title="Rollout planning email",
            source_type="email",
            source_uri="mail://thread/123",
            actors=["Person A", "Person B"],
            arena="work",
            compartments=[],
            reliability="high",
            summary="Person A asked Person B to present the project rollout plan to management.",
            observed_facts=[
                "Person A asked Person B to present the rollout plan.",
                "The message references management and a project rollout plan.",
            ],
            linked_episodes=[],
        )
        review = review_claim_against_evidence(
            "Person A tried to scapegoat Person B.",
            evidence_items=[self._frontmatter(evidence.path)],
        )
        self.assertEqual(review["status"], "disputed")
        self.assertIn("mind_reading", review["reasoning_errors"])
        self.assertLess(review["confidence"], 0.5)
        self.assertTrue(review["alternative_hypotheses"])

    def test_calendar_or_ticket_does_not_overstate_intent(self) -> None:
        evidence = new_evidence(
            vault=self.vault,
            title="Planning ticket",
            source_type="ticket",
            source_uri="ticket://JIRA-42",
            actors=["Person B", "Team"],
            arena="work",
            reliability="medium",
            summary="A planning ticket assigned Person B to prepare a rollout brief.",
            observed_facts=["A ticket assigned Person B to prepare a rollout brief."],
        )
        review = review_claim_against_evidence(
            "This proves leadership trusts Person B with strategy.",
            evidence_items=[self._frontmatter(evidence.path)],
        )
        self.assertIn(review["recommended_action"], {"revise", "hold"})
        self.assertLess(review["confidence"], 0.75)

    def test_journal_only_claim_stays_tentative(self) -> None:
        review = review_claim_against_evidence("I feel like everyone is upset with me.")
        self.assertGreaterEqual(len(review["evidence_needed"]), 1)
        self.assertLess(review["confidence"], 0.5)
        self.assertIn("insufficient_alternative_hypotheses", review["reasoning_errors"])

    def test_multiple_evidence_supports_claim(self) -> None:
        evidence_a = new_evidence(
            vault=self.vault,
            title="Rollout request",
            source_type="email",
            source_uri="mail://thread/alpha",
            actors=["Manager", "Person B"],
            arena="work",
            reliability="high",
            summary="Manager asked Person B to present the rollout plan.",
            observed_facts=["Manager asked Person B to present the rollout plan."],
        )
        evidence_b = new_evidence(
            vault=self.vault,
            title="Follow-up note",
            source_type="document",
            source_uri="doc://notes/77",
            actors=["Manager", "Person B"],
            arena="work",
            reliability="high",
            summary="The follow-up note confirmed Person B would present the rollout plan.",
            observed_facts=["The note confirmed Person B would present the rollout plan."],
        )
        review = review_claim_against_evidence(
            "Manager asked Person B to present the rollout plan.",
            evidence_items=[self._frontmatter(evidence_a.path), self._frontmatter(evidence_b.path)],
        )
        self.assertTrue(review["supporting_evidence"])
        self.assertGreater(review["confidence"], 0.5)
        self.assertIn(review["status"], {"active", "confirmed"})

    def test_contradictory_evidence_reduces_confidence(self) -> None:
        evidence = new_evidence(
            vault=self.vault,
            title="Clarifying email",
            source_type="email",
            source_uri="mail://thread/beta",
            actors=["Person A", "Person B"],
            arena="work",
            reliability="high",
            summary="There is no evidence of blame or secrecy in the email.",
            observed_facts=["The email did not mention blame.", "The email did not mention secrecy."],
        )
        review = review_claim_against_evidence(
            "Person A was trying to hide the rollout.",
            evidence_items=[self._frontmatter(evidence.path)],
        )
        self.assertTrue(review["contradicting_evidence"])
        self.assertIn(review["recommended_action"], {"revise", "hold"})
        self.assertLess(review["confidence"], 0.5)

    def test_index_validation_and_retrieval_prioritize_evidence(self) -> None:
        evidence = new_evidence(
            vault=self.vault,
            title="Rollout email",
            source_type="email",
            source_uri="mail://thread/gamma",
            actors=["Person A", "Person B"],
            arena="work",
            reliability="high",
            summary="Person A asked Person B to present the rollout plan to management.",
            observed_facts=["Person A asked Person B to present the rollout plan to management."],
            linked_episodes=[],
        )
        claim = new_claim(
            vault=self.vault,
            claim_text="Person A was trying to scapegoat Person B.",
            claim_class="motive_hypothesis",
            owner="user",
            status="disputed",
            confidence=0.2,
            supporting_evidence=[],
            contradicting_evidence=[str(self._frontmatter(evidence.path)["id"])],
            linked_patterns=["scapegoat"],
            arena="work",
            summary="A hostile interpretation of the rollout request.",
        )
        claim_id = str(self._frontmatter(claim.path)["id"])
        review = new_skeptical_review(
            vault=self.vault,
            reviewed_record_id=claim_id,
            reviewed_record_type="claim",
            summary="Skeptic review of the scapegoat interpretation.",
            approved=False,
            risk="medium",
            recommended_action="revise",
            issues=[{"type": "mind_reading", "message": "The claim overreads intent."}],
            priority_questions=["What did the email actually say?"],
            alternative_hypotheses=["Delegation", "normal coordination"],
            evidence_needed=["Direct wording from the email"],
            claim_updates=[{"claim_text": "Person A was trying to scapegoat Person B.", "status": "disputed"}],
            confidence_adjustments=[{"target": str(self._frontmatter(evidence.path)["id"]), "delta": 0.1}],
            reasoning_errors=["mind_reading"],
        )
        self.assertTrue(review.path.exists())

        report = validate_vault(self.vault)
        self.assertTrue(report.ok, report.summary())

        rebuild_index(vault=self.vault, db_path=self.db_path, embeddings_file=self.embeddings_path)
        context = assemble_context("project rollout management", vault=self.vault, db_path=self.db_path)
        assembled = context
        self.assertIn("## Evidence", assembled)
        self.assertIn("## Claims", assembled)
        self.assertLess(assembled.index("## Evidence"), assembled.index("## Claims"))

    def test_analyst_creates_and_reviews_patterns(self) -> None:
        new_evidence(
            vault=self.vault,
            title="Avoidance note one",
            source_type="journal",
            arena="work",
            summary="I kept avoiding the manager follow-up even though I knew it was due.",
            observed_facts=["The note says the user kept avoiding the manager follow-up."],
            reliability="medium",
        )
        new_evidence(
            vault=self.vault,
            title="Avoidance note two",
            source_type="journal",
            arena="work",
            summary="I delayed the work reply again and avoided the decision.",
            observed_facts=["The note says the user delayed the work reply and avoided the decision."],
            reliability="medium",
        )
        new_evidence(
            vault=self.vault,
            title="Avoidance note three",
            source_type="journal",
            arena="work",
            summary="I put off the manager update one more time.",
            observed_facts=["The note says the user put off the manager update."],
            reliability="medium",
        )
        result = run_analyst_scan(vault=self.vault, provider="mock")
        self.assertTrue(result.pattern_paths)
        self.assertTrue(result.review_paths)
        self.assertCountEqual(
            self._frontmatter(result.report_path)["links"],
            [self._frontmatter(path)["id"] for path in result.pattern_paths + result.review_paths],
        )
        for pattern_path in result.pattern_paths:
            self._backdate_record(pattern_path, days=10)
            pattern = load_markdown(pattern_path).frontmatter
            self.assertEqual(pattern.get("type"), "pattern")
            self.assertGreaterEqual(len(pattern.get("supporting_records") or []), 2)
            self.assertIn("counterexample_search", pattern)
            self.assertTrue(pattern.get("counterexample_search", {}).get("performed"))
        bundle = _bundle_approved_patterns(self.vault)
        self.assertIn("Approved Pattern Hypotheses", bundle)
        self.assertNotIn("- None", bundle)

    def test_record_factory_normalizes_invalid_writer_enums(self) -> None:
        claim = new_claim(
            vault=self.vault,
            claim_text="Person A thinks Person B is hiding something.",
            claim_class="belief",
            owner="Person A",
            status="candidate",
            confidence=0.4,
            summary="A tentative interpretation of motive.",
        )
        evidence = new_evidence(
            vault=self.vault,
            title="Transcript excerpt",
            source_type="transcript_entry",
            sensitivity="personal",
            arena="work",
            summary="A transcript excerpt with a personal observation.",
            observed_facts=["The user described a personal observation."],
        )
        state = new_state(
            vault=self.vault,
            state_category="pets",
            summary="The user has two cats.",
        )

        claim_fm = self._frontmatter(claim.path)
        evidence_fm = self._frontmatter(evidence.path)
        state_fm = self._frontmatter(state.path)

        self.assertEqual(claim_fm["claim_class"], "interpretation")
        self.assertEqual(claim_fm["owner"], "external_actor")
        self.assertEqual(claim_fm["status"], "active")
        self.assertEqual(evidence_fm["source_type"], "markdown")
        self.assertEqual(evidence_fm["sensitivity"], "restricted")
        self.assertEqual(state_fm["domain_primary"], "environmental")

    def test_pattern_without_counterexample_search_is_blocked_from_dreamer(self) -> None:
        # Intentionally invalid legacy input: only fixture construction bypasses writes.
        with patch.dict("os.environ", {"LISAN_TEST_RAW_RECORD_WRITES": "1"}):
            pattern = new_pattern(
                vault=self.vault,
                pattern_type="work_loop",
                hypothesis="Work visibility keeps recurring in the same way.",
                supporting_records=["e1", "e2", "e3"],
                counterexamples=["No explicit counterexamples found in the scanned records."],
                alternative_explanations=["Visibility may be increasing because of routine team coordination."],
                confidence=0.82,
                status="skeptic_reviewed",
                counterexample_search={"performed": False, "search_terms": ["visibility"], "result_summary": "Not run", "counterexamples": []},
                strength_override=False,
                integration_override={"enabled": False, "reason": "", "approved_by": ""},
            )
            self._backdate_record(pattern.path, days=10)
        review = new_skeptical_review(
            vault=self.vault,
            reviewed_record_id=self._frontmatter(pattern.path)["id"],
            reviewed_record_type="pattern",
            summary="Pattern review ready for Dreamer.",
            approved=True,
            approved_for_dreamer=True,
            risk="low",
            recommended_action="approve",
            issues=[],
            priority_questions=[],
            alternative_hypotheses=["Routine coordination"],
            evidence_needed=["Later evidence should confirm the boundary."],
            reasoning_errors=[],
            pattern_status="skeptic_reviewed",
        )
        self.assertTrue(review.path.exists())
        bundle = _bundle_approved_patterns(self.vault)
        self.assertIn("- None", bundle)
        audit = audit_patterns(self.vault)
        reasons = " ".join(" ".join(entry["reasons"]) for entry in audit["blocked"])
        self.assertIn("counterexample_search.performed=false", reasons)

    def test_overgeneralized_visibility_narrative_is_not_promoted(self) -> None:
        new_evidence(
            vault=self.vault,
            title="Visibility note one",
            source_type="journal",
            arena="work",
            summary="I always avoid visibility when a meeting is uncertain.",
            observed_facts=["The note says the user avoided visibility in one meeting."],
            reliability="medium",
        )
        new_evidence(
            vault=self.vault,
            title="Visibility note two",
            source_type="journal",
            arena="work",
            summary="I still shared the update even though I was uneasy.",
            observed_facts=["The note says the user shared an update."],
            reliability="medium",
        )
        result = run_analyst_scan(vault=self.vault, provider="mock")
        self.assertTrue(result.pattern_paths)
        audit = audit_patterns(self.vault)
        blocked_text = " ".join(" ".join(entry["reasons"]) for entry in audit["blocked"])
        self.assertIn("supporting_records<3", blocked_text)
        self.assertIn("age<7d", blocked_text)

    def test_diagnostic_language_fails_validation(self) -> None:
        # Intentionally invalid legacy input: only fixture construction bypasses writes.
        with patch.dict("os.environ", {"LISAN_TEST_RAW_RECORD_WRITES": "1"}):
            new_pattern(
                vault=self.vault,
                pattern_type="other",
                hypothesis="This is a narcissistic pattern.",
                supporting_records=["a", "b", "c"],
                counterexamples=["No explicit counterexamples found in the scanned records."],
                alternative_explanations=["The wording may be imprecise."],
                confidence=0.8,
                status="candidate",
                counterexample_search={"performed": True, "search_terms": ["narcissistic"], "result_summary": "Counterexample search performed.", "counterexamples": ["No explicit counterexamples found in the scanned records."]},
                strength_override=False,
                integration_override={"enabled": False, "reason": "", "approved_by": ""},
            )
        report = validate_vault(self.vault)
        self.assertFalse(report.ok)
        self.assertTrue(any("diagnostic or pathologizing language" in issue.message for issue in report.issues))


if __name__ == "__main__":
    unittest.main()
