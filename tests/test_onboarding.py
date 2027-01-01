from __future__ import annotations

import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lisan.tools.agent_namer import AgentIdentity, generate_agent_identity, generate_agent_identity_from_seed
from lisan.tools.onboarding import _write_identity_core, run_onboarding


class OnboardingTests(unittest.TestCase):
    def test_fresh_onboarding_writes_third_person_primer_and_self_entity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "primer").mkdir(parents=True, exist_ok=True)

            fixed_identity = AgentIdentity(
                seed="seed-value",
                sha256="a" * 64,
                konstel_hash="KONSTEL",
                name="Nova",
            )
            stdout = io.StringIO()
            inputs = iter(["Alex Morgan", "1", "I work in finance and play in a band.", "1"])
            with (
                patch("lisan.tools.onboarding.generate_agent_identity", return_value=fixed_identity),
                patch("lisan.tools.chat.startup_check", return_value=True),
                patch("builtins.input", side_effect=lambda *_: next(inputs)),
                contextlib.redirect_stdout(stdout),
            ):
                completed = run_onboarding(vault)

            self.assertTrue(completed)
            identity = vault / "primer" / "identity.md"
            core = vault / "primer" / "identity-core.md"
            operating = vault / "primer" / "operating-style.md"
            high_stakes = vault / "primer" / "high-stakes.yaml"
            self_entity = vault / "entities" / "agents" / "nova.md"

            self.assertTrue(identity.exists())
            self.assertTrue(core.exists())
            self.assertTrue(operating.exists())
            self.assertTrue(high_stakes.exists())
            self.assertTrue(self_entity.exists())

            identity_text = identity.read_text(encoding="utf-8")
            core_text = core.read_text(encoding="utf-8")
            self_text = self_entity.read_text(encoding="utf-8")

            self.assertIn("# About the Principal", identity_text)
            self.assertNotIn("You are", identity_text)
            self.assertIn("The principal is Alex Morgan.", identity_text)
            self.assertIn("I / me / Nova", core_text)
            self.assertIn('hash: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"', core_text)
            self.assertIn('seed: "seed-value"', core_text)
            self.assertIn("kind", self_text)
            self.assertIn("Nova is a freshly initialized Lisan instance", self_text)
            if shutil.which("ssh-keygen"):
                self.assertIn('public_key: "ssh-ed25519 ', core_text)
                self.assertIn('key_fingerprint: "SHA256:', core_text)
                self.assertIn("verify_phrase:", core_text)

    def test_agent_name_is_chosen_away_from_the_principal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "primer").mkdir(parents=True, exist_ok=True)
            (vault / "entities" / "people").mkdir(parents=True)
            (vault / "entities" / "people" / "robin-lee.md").write_text("x", encoding="utf-8")
            inputs = iter(["Alex Morgan", "1", "", "2"])
            with (
                patch("lisan.tools.onboarding.generate_agent_identity", wraps=generate_agent_identity) as gen,
                patch("lisan.tools.chat.startup_check", return_value=True),
                patch("builtins.input", side_effect=lambda *_: next(inputs)),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(run_onboarding(vault))
            avoid = gen.call_args.kwargs["avoid"]
            self.assertIn("Alex Morgan", avoid)
            self.assertIn("Alex", avoid)
            self.assertIn("robin", avoid)

    def test_regenerate_then_custom_name_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "primer").mkdir(parents=True, exist_ok=True)
            # name, regenerate, custom "Coffee" (warned) declined, a typo, custom "Rishavo", background, update mode
            inputs = iter(["Alex Morgan", "2", "3", "Coffee", "n", "9", "3", "Rishavo", "", "2"])
            stdout = io.StringIO()
            # Fixed identities: a random one can sound close to the custom name below, which adds a
            # confirmation prompt and exhausts the scripted inputs (about 4% of runs).
            fixed = [generate_agent_identity_from_seed("seed-a"), generate_agent_identity_from_seed("seed-b")]
            with (
                patch("lisan.tools.onboarding.generate_agent_identity", side_effect=fixed) as gen,
                patch("lisan.tools.chat.startup_check", return_value=True),
                patch("builtins.input", side_effect=lambda *_: next(inputs)),
                contextlib.redirect_stdout(stdout),
            ):
                self.assertTrue(run_onboarding(vault))
            self.assertIn("may be hard to use by voice", stdout.getvalue())
            # Only "2" makes a new identity; a declined custom name or a typo keeps the current one.
            self.assertEqual(gen.call_count, 2)
            core_text = (vault / "primer" / "identity-core.md").read_text(encoding="utf-8")
            self.assertIn('nickname: "Rishavo"', core_text)

    def test_existing_core_skips_regeneration_and_repairs_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "primer").mkdir(parents=True, exist_ok=True)
            identity = AgentIdentity(
                seed="seed-value",
                sha256="b" * 64,
                konstel_hash="KONSTEL",
                name="Nova",
            )
            _write_identity_core(vault / "primer" / "identity-core.md", "Alex Morgan", agent_identity=identity)

            stdout = io.StringIO()
            with (
                patch("lisan.tools.onboarding.generate_agent_identity") as mock_generate,
                patch("builtins.input") as mock_input,
                contextlib.redirect_stdout(stdout),
            ):
                completed = run_onboarding(vault)

            self.assertTrue(completed)
            mock_generate.assert_not_called()
            mock_input.assert_not_called()
            self.assertTrue((vault / "primer" / "identity.md").exists())
            self.assertTrue((vault / "primer" / "operating-style.md").exists())
            self.assertTrue((vault / "primer" / "high-stakes.yaml").exists())
            self.assertTrue((vault / "entities" / "agents" / "nova.md").exists())


if __name__ == "__main__":
    unittest.main()
