from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lisan.paths import ensure_repo_layout, vault_root
from lisan.providers.base import LisanLLM, LLMResponse
from lisan.tools.conversation import run_conversation_turn
from lisan.tools.jobs import list_jobs
from lisan.tools.narrative_state import conversation_history
from lisan.tools.transcripts import append_transcript


class ConversationTurnTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        self.db = self.root / "jobs.sqlite"
        self.prompts: list[str] = []

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_complete(self, reply: str):
        def complete(_self, prompt, *, agent="x", **kwargs):
            self.prompts.append(prompt)
            return LLMResponse(text=json.dumps({"response": reply}), provider="stub", model="s")

        return complete

    def _turn(self, text: str, conversation_id="conv-1", reply="Sounds good."):
        with patch.object(LisanLLM, "complete", self._fake_complete(reply)):
            return run_conversation_turn(
                vault=self.vault, text=text, conversation_id=conversation_id, db_path=self.db,
            )

    def test_agent_sees_the_rolling_conversation(self):
        append_transcript(vault=self.vault, conversation_id="conv-1", speaker="USER",
                          text="lets ingest my obsidian notes")
        append_transcript(vault=self.vault, conversation_id="conv-1", speaker="LISAN",
                          text="Which file should we start with?")
        self._turn("you pick")
        prompt = self.prompts[-1]
        self.assertIn("lets ingest my obsidian notes", prompt)
        self.assertIn("Which file should we start with?", prompt)
        self.assertIn("CONVERSATION", prompt)
        self.assertIn("you pick", prompt)

    def test_multiline_turns_and_bullets_survive_history_reconstruction(self):
        append_transcript(
            vault=self.vault,
            conversation_id="conv-1",
            speaker="LISAN",
            text=(
                "Ticket details:\n\n"
                "- Rob: rwarner@csuchico.edu\n"
                "- Zak: zjann@csuchico.edu\n"
                "The requested role is Read: only."
            ),
        )

        history = conversation_history(self.vault, "conv-1")

        self.assertEqual(len(history), 1)
        self.assertIn("rwarner@csuchico.edu", history[0]["text"])
        self.assertIn("zjann@csuchico.edu", history[0]["text"])
        self.assertIn("Read: only", history[0]["text"])

    def test_both_sides_are_transcribed(self):
        self._turn("hello there friend", reply="Hey. Good to see you.")
        transcript = next((self.vault / "transcripts").glob("*.md")).read_text()
        self.assertIn("hello there friend", transcript)
        self.assertIn("Hey. Good to see you.", transcript)

    def test_capture_observes_in_background(self):
        result = self._turn("I met Dana for coffee today")
        observe = [j for j in list_jobs(db_path=self.db) if j["job_type"] == "capture.observe"]
        self.assertEqual(len(observe), 1)
        payload = observe[0]["payload"]
        self.assertEqual(payload["text"], "I met Dana for coffee today")
        self.assertEqual(payload["response"], "Sounds good.")
        self.assertEqual(result["route"], "conversation")

    def test_empty_reply_retries_then_succeeds(self):
        call_count = 0
        def complete_empty_then_ok(_self, prompt, *, agent="x", **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return LLMResponse(text=json.dumps({"response": ""}), provider="stub", model="s")
            return LLMResponse(text=json.dumps({"response": "Here you go."}), provider="stub", model="s")

        with patch.object(LisanLLM, "complete", complete_empty_then_ok):
            result = run_conversation_turn(
                vault=self.vault, text="tell me something", conversation_id="conv-1", db_path=self.db,
            )
        self.assertEqual(result["response"], "Here you go.")
        self.assertEqual(call_count, 2)

    def test_empty_reply_after_retry_shows_fallback(self):
        result = self._turn("say nothing", reply="")
        self.assertIn("wasn't able to process", result["response"])

    def test_capabilities_present_every_turn(self):
        self._turn("what can you do?")
        self.assertIn("CAPABILITIES", self.prompts[-1])


class ConversationPromptTests(unittest.TestCase):
    """The LIVE chat path loads conversation_v1.md — NOT interlocutor_v1.md.
    On 2026-07-26 an action-attempt rule added only to the interlocutor
    prompt changed nothing on Telegram; the agent kept refusing a mkdir
    from a superseded 'sandbox' claim and its own prior refusal."""

    def _prompt(self) -> str:
        from pathlib import Path as _P

        return (_P(__file__).resolve().parents[1] / "lisan" / "prompt_templates" / "conversation_v1.md").read_text(encoding="utf-8")

    def test_commands_demand_a_live_attempt_not_a_remembered_refusal(self):
        text = self._prompt()
        self.assertIn("WHEN THE USER COMMANDS AN ACTION", text)
        self.assertIn("records of the PAST, not instruments of the present", text)
        self.assertIn("Your OWN earlier refusals", text)
        self.assertIn("Only a live tool result from THIS turn may be reported as the outcome", text)

    def test_superseded_records_are_dead_facts(self):
        self.assertIn("superseded, stale, or rejected is a DEAD fact", self._prompt())


class TelegramApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        from lisan.tools.telegram_bot import TelegramBot

        self.bot = TelegramBot(token="TEST", allowed_user_ids={1}, vault=vault_root(self.root), config={})
        self.sent: list[str] = []
        self.replies: list[dict] = []

        def call_api(method, params, *, timeout=0):
            if method == "sendMessage":
                self.sent.append(params["text"])
                return {"ok": True, "result": []}
            if method == "getUpdates":
                batch, self.replies = self.replies, []
                return {"ok": True, "result": batch}
            return {"ok": True, "result": []}

        self.bot._call_api = call_api

    def tearDown(self):
        self.tmp.cleanup()

    def _reply(self, text, user_id=1, chat_id=7, update_id=1):
        return {"update_id": update_id,
                "message": {"text": text, "chat": {"id": chat_id}, "from": {"id": user_id}}}

    def test_yes_approves(self):
        self.replies = [self._reply("yes")]
        approve = self.bot._approval_fn_for(7)
        self.assertTrue(approve("execute_task", {"task": "ingest the folder"}))
        self.assertIn("approval", self.sent[0].lower())
        self.assertTrue(any("Approved" in s for s in self.sent))

    def test_explicit_no_declines(self):
        self.replies = [self._reply("no")]
        approve = self.bot._approval_fn_for(7)
        self.assertFalse(approve("execute_task", {"task": "ingest the folder"}))

    def test_conversation_mid_prompt_buffers_then_times_out(self):
        """A non-verdict message is conversation, not a decline: it buffers,
        the wait continues, and with no verdict the prompt times out."""
        self.bot.approval_timeout_seconds = 0.05
        chatter = self._reply("hmm not now, tell me about the weather")
        self.replies = [chatter]
        approve = self.bot._approval_fn_for(7)
        self.assertFalse(approve("execute_task", {"task": "ingest the folder"}))
        self.assertIn(chatter, self.bot._pending_updates)
        self.assertTrue(any("No reply in time" in s for s in self.sent))

    def test_unrelated_chat_message_is_buffered_not_consumed(self):
        other = self._reply("what's the weather", chat_id=99, update_id=5)
        self.replies = [other, self._reply("yes", update_id=6)]
        approve = self.bot._approval_fn_for(7)
        self.assertTrue(approve("execute_task", {"task": "x"}))
        self.assertIn(other, self.bot._pending_updates)


    def test_button_tap_approves(self):
        callback = {"update_id": 9, "callback_query": {"id": "cb1", "from": {"id": 1}, "data": "approve:PLACEHOLDER"}}
        # nonce is generated inside approve(); capture it from the sent keyboard
        sent_markup = {}

        def call_api(method, params, *, timeout=0):
            if method == "sendMessage" and "reply_markup" in params:
                data = params["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                callback["callback_query"]["data"] = data
                sent_markup["keyboard"] = params["reply_markup"]
                return {"ok": True, "result": []}
            if method == "sendMessage":
                self.sent.append(params["text"])
                return {"ok": True, "result": []}
            if method == "getUpdates":
                return {"ok": True, "result": [callback]}
            return {"ok": True, "result": []}

        self.bot._call_api = call_api
        approve = self.bot._approval_fn_for(7)
        self.assertTrue(approve("execute_task", {"task": "x"}))
        self.assertIn("inline_keyboard", sent_markup["keyboard"])

    def test_foreign_button_tap_is_ignored(self):
        stale = {"update_id": 9, "callback_query": {"id": "cb1", "from": {"id": 999}, "data": "approve:whatever"}}
        yes = self._reply("yes", update_id=10)
        self.replies = [stale, yes]
        approve = self.bot._approval_fn_for(7)
        self.assertTrue(approve("execute_task", {"task": "x"}))

if __name__ == "__main__":
    unittest.main()


class SelfStoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name)
        (self.vault / "self" / "episodes").mkdir(parents=True)
        (self.vault / "primer").mkdir(parents=True)
        (self.vault / "self" / "episodes" / "2026-07-05-e1.md").write_text(
            "---\n{\"id\": \"self_episode.e1\", \"created\": \"2026-07-05\", "
            "\"summary\": \"{{self}} survived a full memory wipe with identity intact.\"}\n---\n\n# e1\n",
            encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_self_questions_inject_the_autobiography(self):
        from lisan.tools.conversation import _self_story_context

        out = _self_story_context(self.vault, "Tell me about yourself — your story so far")
        self.assertIn("SELF_STORY", out)
        self.assertIn("memory wipe", out)

    def test_ordinary_questions_do_not(self):
        from lisan.tools.conversation import _self_story_context

        self.assertEqual(_self_story_context(self.vault, "what's on my calendar for tomorrow?"), "")
        self.assertEqual(_self_story_context(self.vault, "tell me about Ruth"), "")


def test_prompt_routes_sandbox_failures_to_the_tool_not_the_owner():
    """2026-08-22: asked to run gcloud, the agent ran it inline in its own
    read-only session, got a permission error, and told the owner the
    environment could not write — with zero tool calls in its trace. It
    had run_codex available the whole time."""
    from pathlib import Path as _P

    text = (_P(__file__).resolve().parents[1] / "lisan" / "prompt_templates" / "conversation_v1.md").read_text(encoding="utf-8")
    assert "SANDBOX ERRORS MEAN USE YOUR TOOL" in text
    lowered = text.lower()
    assert "read-only" in lowered and "execute_task" in lowered
