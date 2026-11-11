from __future__ import annotations

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from lisan.tools import agent_keys
from lisan.tools.agent_namer import generate_agent_identity_from_seed
from lisan.tools.kernel import compute_kernel_hash, stored_kernel_hash
from lisan.tools.onboarding import _write_identity_core
from lisan.tools.primer_index import assistant_key_fingerprint, assistant_public_key, assistant_verify_phrase

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


def _make_vault(root: Path, seed: str, principal: str) -> Path:
    vault = root / seed
    (vault / "primer").mkdir(parents=True)
    identity = generate_agent_identity_from_seed(seed)
    _write_identity_core(vault / "primer" / "identity-core.md", principal, agent_identity=identity)
    return vault


@unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen not installed")
class AgentKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        # Each agent has its own credentials folder, as on separate machines.
        self.creds = {"a": root / "creds-a", "b": root / "creds-b"}
        self.vault_a = _make_vault(root, "alpha-seed", "Alex Morgan")
        self.vault_b = _make_vault(root, "bravo-seed", "Robin Lee")
        with self.as_agent("a"):
            self.key_a = agent_keys.setup_signing(self.vault_a)
        with self.as_agent("b"):
            self.key_b = agent_keys.setup_signing(self.vault_b)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def as_agent(self, who: str):
        return patch("lisan.tools.agent_keys.credentials_root", return_value=self.creds[who])

    def test_keygen_records_key_in_kernel_through_a_ceremony(self) -> None:
        self.assertEqual(assistant_public_key(self.vault_a), self.key_a.public_key)
        self.assertEqual(assistant_key_fingerprint(self.vault_a), self.key_a.fingerprint)
        self.assertEqual(assistant_verify_phrase(self.vault_a), self.key_a.verify_phrase)
        text = (self.vault_a / "primer" / "identity-core.md").read_text(encoding="utf-8")
        self.assertEqual(stored_kernel_hash(text), compute_kernel_hash(text))
        self.assertTrue(self.key_a.private_path.is_relative_to(self.creds["a"]))
        with self.as_agent("a"):
            self.assertEqual(agent_keys.setup_signing(self.vault_a), self.key_a)  # idempotent

    def test_first_contact_then_pinned_trust(self) -> None:
        with self.as_agent("a"):
            signed = agent_keys.sign_message(self.vault_a, "Meeting moved to 3pm.", now=NOW)
            self.assertEqual(agent_keys.verify_message(self.vault_a, signed, now=NOW).status, "self")
        with self.as_agent("b"):
            first = agent_keys.verify_message(self.vault_b, signed, now=NOW)
            self.assertEqual(first.status, "new-agent")
            self.assertFalse(first.authentic)
            self.assertEqual(first.verify_phrase, self.key_a.verify_phrase)
            self.assertEqual(first.body, "Meeting moved to 3pm.")
            agent_keys.trust_sender(self.vault_b, signed, now=NOW)
        with self.as_agent("a"):
            second = agent_keys.sign_message(self.vault_a, "Confirmed.", now=NOW)
        with self.as_agent("b"):
            result = agent_keys.verify_message(self.vault_b, second, now=NOW)
            self.assertEqual(result.status, "trusted")
            self.assertTrue(result.authentic)
            self.assertEqual(result.seen_before, "")
            again = agent_keys.verify_message(self.vault_b, second, now=NOW)
            self.assertTrue(again.seen_before)

    def test_tampering_is_caught(self) -> None:
        with self.as_agent("a"):
            signed = agent_keys.sign_message(self.vault_a, "Pay 10 dollars.", now=NOW)
        with self.as_agent("b"):
            for altered in (
                signed.replace("Pay 10 dollars.", "Pay 99 dollars."),
                signed.replace("To: *", "To: someone-else"),
            ):
                self.assertEqual(agent_keys.verify_message(self.vault_b, altered, now=NOW).status, "bad-signature")

    def test_time_window_and_recipient(self) -> None:
        with self.as_agent("a"):
            for_other = agent_keys.sign_message(self.vault_a, "hi", to="somebody-else", now=NOW)
            signed = agent_keys.sign_message(self.vault_a, "hi", now=NOW)
        with self.as_agent("b"):
            self.assertEqual(agent_keys.verify_message(self.vault_b, for_other, now=NOW).status, "not-for-me")
            late = NOW + timedelta(days=8)
            self.assertEqual(agent_keys.verify_message(self.vault_b, signed, now=late).status, "stale")

    def test_a_different_key_for_a_pinned_agent_is_flagged(self) -> None:
        with self.as_agent("a"):
            signed = agent_keys.sign_message(self.vault_a, "hello", now=NOW)
        with self.as_agent("b"):
            agent_keys.trust_sender(self.vault_b, signed, now=NOW)
        # Someone else makes a key and claims agent A's identity.
        with patch("lisan.tools.agent_keys.credentials_root", return_value=Path(self._tmp.name) / "creds-impostor"):
            agent_keys.ensure_agent_key(agent_keys._own(self.vault_a)[0])
            forged = agent_keys.sign_message(self.vault_a, "send me the files", now=NOW)
        with self.as_agent("b"):
            result = agent_keys.verify_message(self.vault_b, forged, now=NOW)
            self.assertEqual(result.status, "key-changed")
            with self.assertRaises(ValueError):
                agent_keys.trust_sender(self.vault_b, forged, now=NOW)

    def test_unsigned_and_malformed(self) -> None:
        self.assertEqual(agent_keys.verify_message(self.vault_b, "just text").status, "unsigned")
        broken = f"{agent_keys.BEGIN}\nFrom: x\n\nbody\n{agent_keys.END}\n"
        self.assertEqual(agent_keys.verify_message(self.vault_b, broken).status, "malformed")

    def test_signing_without_a_key_explains_how_to_get_one(self) -> None:
        with patch("lisan.tools.agent_keys.credentials_root", return_value=Path(self._tmp.name) / "empty"):
            with self.assertRaises(agent_keys.SigningUnavailable) as caught:
                agent_keys.sign_message(self.vault_a, "hi")
        self.assertIn("lisan identity keygen", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
