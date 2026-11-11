from __future__ import annotations

import re
import unittest

from lisan.tools.agent_namer import generate_agent_identity_from_seed
from lisan.tools.callsign import mutual_distance, parse_name


class AgentNamerTests(unittest.TestCase):
    def test_generate_agent_identity_from_seed_is_reproducible(self) -> None:
        identity = generate_agent_identity_from_seed("seed-value")
        again = generate_agent_identity_from_seed("seed-value")

        self.assertEqual(identity, again)
        self.assertEqual(len(identity.sha256), 64)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in identity.sha256))
        self.assertGreaterEqual(len(identity.name), 4)
        self.assertTrue(identity.name[0].isupper())
        self.assertFalse(identity.name[-1].isdigit())

    def test_names_are_spoken_friendly(self) -> None:
        for n in range(12):
            identity = generate_agent_identity_from_seed(f"seed-{n}")
            self.assertIsNotNone(parse_name(identity.name), identity.name)
            self.assertIsNone(re.search(r"[cjqxyw]|g[ei]", identity.name.lower()), identity.name)
            self.assertIn(identity.name[-1], "aoi")
            self.assertRegex(identity.say_it, r"^[a-z]+-[A-Z]+-[a-z]+$")

    def test_avoid_list_changes_the_name_and_keeps_distance(self) -> None:
        plain = generate_agent_identity_from_seed("seed-value")
        avoiding = generate_agent_identity_from_seed("seed-value", avoid=[plain.name, "Alex Morgan"])
        self.assertNotEqual(plain.name, avoiding.name)
        self.assertGreaterEqual(mutual_distance(avoiding.name, plain.name), 1.6)
        self.assertEqual(avoiding, generate_agent_identity_from_seed("seed-value", avoid=[plain.name, "Alex Morgan"]))


if __name__ == "__main__":
    unittest.main()
