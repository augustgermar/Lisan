"""Round-2 synthetic eval regressions (2027-01-01)."""
import tempfile
import unittest
from pathlib import Path

from lisan.frontmatter import load_markdown
from lisan.tools.entity_resolution import _create_entity_stubs
from lisan.tools.ingest import _classify_sensitivity
from lisan.tools.record_factory import new_claim, new_open_loop, supersede_record


def _vault(root: Path) -> Path:
    for d in ["entities/people", "primer", "claims", "open_loops", "quarantine"]:
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


class Round2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = _vault(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_open_loop_due_persisted_without_task_kind(self):
        r = new_open_loop(vault=self.vault, title="Renew card", summary="renew", due="2027-03-15")
        self.assertEqual(load_markdown(r.path).frontmatter.get("due"), "2027-03-15")

    def test_supersede_without_index(self):
        c = new_claim(vault=self.vault, claim_text="Marta lives in Denver.", summary="Denver")
        rid = load_markdown(c.path).frontmatter["id"]
        self.assertTrue(supersede_record(self.vault, rid, db_path=self.vault / "missing.sqlite"))
        self.assertEqual(load_markdown(c.path).frontmatter["status"], "superseded")
        self.assertFalse(supersede_record(self.vault, rid, db_path=self.vault / "missing.sqlite"))

    def test_sensitivity_token_matching(self):
        cases = {
            "syntax-notes.md": "medium", "author-bio.md": "medium",
            "workshop-plan.md": "medium", "therapist-notes.md": "restricted",
            "counseling.md": "restricted", "tax2026.md": "high",
            "clientSecret.md": "sealed", "medicalRecords.md": "restricted",
            "passwords.md": "sealed", "DBPassword.md": "sealed",
            "AWSSecret.md": "sealed", "SQLCredentials.md": "sealed",
        }
        for name, expected in cases.items():
            self.assertEqual(_classify_sensitivity(Path(name), "markdown"), expected, name)

    def test_silent_drop_logged_and_quarantine_resolved_on_mint(self):
        def stubs(name, source):
            w = {"entities_to_create": [{"name": name, "subtype": "person", "summary": "x"}]}
            return _create_entity_stubs(self.vault, w, "drafts/a.md", source)

        self.assertEqual(stubs("Person A", "My name is Person A."), [])
        self.assertEqual(stubs("Zelda Quinn", "Zelda Quinn was mentioned."), [])
        log = (self.vault / "quarantine/identity-candidates/decisions.jsonl").read_text()
        self.assertIn('"decision": "drop"', log)
        self.assertTrue(stubs("Zelda Quinn", "My friend Zelda Quinn visited."))
        candidates = list((self.vault / "quarantine/identity-candidates").glob("*.md"))
        self.assertTrue(candidates)
        for path in candidates:
            self.assertEqual(load_markdown(path).frontmatter["status"], "resolved_minted")


if __name__ == "__main__":
    unittest.main()
