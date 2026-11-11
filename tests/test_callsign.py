from __future__ import annotations

import unittest

from lisan.tools.callsign import (
    ACCEPT,
    assess_name,
    g2p,
    match_addressee,
    mutual_distance,
    verify_phrase,
)

TEAM = ["Nipashi", "Mizuga", "Temuva", "Zofibo", "Doshevi", "Rishavo", "Bokumi", "Shinozi"]


class CallsignDistanceTests(unittest.TestCase):
    def test_confusable_sounds_are_close_and_different_ones_far(self) -> None:
        self.assertLess(mutual_distance("Bokumi", "Pokumi"), mutual_distance("Bokumi", "Lokumi"))
        self.assertLess(mutual_distance("Mizuga", "Nizuga"), 0.5)
        self.assertGreater(mutual_distance("Mizuga", "Rishavo"), 2.0)

    def test_letters_to_sounds_handles_common_spellings(self) -> None:
        self.assertEqual(g2p("coda"), ("k", "o", "d", "a"))
        self.assertEqual(g2p("phone"), ("f", "o", "n"))
        self.assertEqual(g2p("shoe"), ("S", "o"))


class CallsignMatchTests(unittest.TestCase):
    def test_garbled_transcripts_reach_the_right_agent(self) -> None:
        cases = {
            "hey bo kumi can you run the tests": "Bokumi",
            "rishabh oh what do you think": "Rishavo",
            "nipa she, pull the logs": "Nipashi",
            "okay doshevvy": "Doshevi",
            "temoova stop": "Temuva",
            "me zuga": "Mizuga",
        }
        for transcript, expected in cases.items():
            result = match_addressee(transcript, TEAM)
            self.assertEqual(result["status"], "match", transcript)
            self.assertEqual(result["addressed"], [expected], transcript)

    def test_ordinary_speech_addresses_nobody(self) -> None:
        for transcript in ("can you pass the salt", "hey maria", "what time is it"):
            self.assertEqual(match_addressee(transcript, TEAM)["status"], "none", transcript)

    def test_broadcast_and_group(self) -> None:
        self.assertEqual(match_addressee("everyone listen up", TEAM)["status"], "broadcast")
        group = match_addressee("zofi bo and mizuga both of you", TEAM)
        self.assertEqual(group["status"], "group")
        self.assertEqual(sorted(group["addressed"]), ["Mizuga", "Zofibo"])

    def test_close_call_is_ambiguous_not_a_guess(self) -> None:
        result = match_addressee("hey bokumi", ["Bokumi", "Pokumi"])
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["addressed"], [])

    def test_every_listener_agrees(self) -> None:
        first = match_addressee("rishabh oh what do you think", TEAM)
        self.assertEqual(first, match_addressee("rishabh oh what do you think", list(reversed(TEAM))))
        self.assertLessEqual(first["candidates"][0]["distance"], ACCEPT)


class CallsignAssessTests(unittest.TestCase):
    def test_short_or_wordlike_names_get_warnings(self) -> None:
        self.assertTrue(assess_name("Jake"))
        self.assertTrue(assess_name("Coffee"))
        self.assertTrue(assess_name("Alexis", avoid=["Alexa"]))

    def test_generated_style_name_passes(self) -> None:
        self.assertEqual(assess_name("Rishavo"), [])

    def test_verify_phrase_is_stable_and_speakable(self) -> None:
        phrase = verify_phrase("SHA256:abc")
        self.assertEqual(phrase, verify_phrase("SHA256:abc"))
        self.assertNotEqual(phrase, verify_phrase("SHA256:abd"))
        self.assertRegex(phrase, r"^[a-z]+-[a-z]+-[a-z]+$")


if __name__ == "__main__":
    unittest.main()
