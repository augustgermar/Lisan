"""The kernel voice invariant (a typical reply is 2-4 sentences) must reach the model.

Defect (dispatch 2026-12-29): the ratified voice says a typical reply runs 2-4
sentences, but live replies ran 15-30. The only length guidance the live chat
prompt carried was "if one clean sentence answers, five is a waste" — no budget
by kind of turn, and no rule for sending long output to a document instead of
the chat. These tests pin the budget in `conversation_v1.md`, the prompt the
live chat path loads. Scope is deliberately that one prompt: other agents'
prompts (interlocutor, writers) are not user-facing replies and stay untouched.

They pin the prompt text, not model behaviour: a model can still ignore it.
What they prevent is the budget silently disappearing, and the budget growing
into something that trims honesty.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _prompt() -> str:
    return (REPO / "prompts" / "conversation_v1.md").read_text(encoding="utf-8")


def _budget_section() -> str:
    text = _prompt()
    match = re.search(r"^## Length budget\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    assert match, "conversation_v1.md has no '## Length budget' section"
    return " ".join(match.group(1).split())


class LengthBudgetTests(unittest.TestCase):
    def test_budget_section_exists(self) -> None:
        _budget_section()

    def test_conversation_budget_matches_the_kernel_invariant(self) -> None:
        section = _budget_section()
        self.assertRegex(section, r"Conversation[^.]*:\*\* 2-4 sentences")

    def test_every_numeric_ceiling_for_chat_kinds_is_small(self) -> None:
        """A budget of '2-40 sentences' would pass a naive presence check."""
        section = _budget_section()
        for kind in ("Conversation", "Action confirmations"):
            m = re.search(rf"\*\*{kind}[^*]*\*\*[^0-9]*(\d+)-(\d+) sentences", section)
            self.assertIsNotNone(m, f"no numeric budget for {kind}")
            self.assertLessEqual(int(m.group(2)), 4, f"{kind} ceiling too high")

    def test_budget_is_by_task_type(self) -> None:
        section = _budget_section().lower()
        for kind in ("conversation", "action confirmations", "status", "failures"):
            self.assertIn(kind, section)

    def test_receipt_vs_chat_split(self) -> None:
        section = _budget_section().lower()
        self.assertIn("receipt vs chat", section)
        self.assertIn("file or report", section)
        self.assertRegex(section, r"chat then carries 1-3 sentences")

    def test_budget_never_trims_failure_reports(self) -> None:
        """Other side of the gate: brevity must not eat the owner-decreed honesty rule."""
        section = _budget_section()
        self.assertIn("never trims an error", section)
        self.assertIn("Be blunt about failures and limits", _prompt())

    def test_budget_is_a_ceiling_not_a_pad_target(self) -> None:
        section = _budget_section().lower()
        self.assertIn("not targets", section)
        self.assertIn("never pad", section)


class ScopeTests(unittest.TestCase):
    def test_other_agents_prompts_carry_no_length_budget(self) -> None:
        for name in ("interlocutor_v1.md", "advice_v1.md", "writer_episode_v1.md"):
            text = (REPO / "prompts" / name).read_text(encoding="utf-8")
            self.assertNotIn("## Length budget", text, name)


if __name__ == "__main__":
    unittest.main()
