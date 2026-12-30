"""WO-5: synthetic callback selection, delivery and suppression checks.

Closed loops never surface; cooldown and the one-per-session cap hold;
staked loops outrank unstaked; tension decays to zero; phrasing is
interrogative by construction; and the metrics markers land in the log.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from lisan.frontmatter import load_markdown, write_markdown
from lisan.tools.drive import loop_score, phrase_question, scored_loops, session_open_callback

NOW = date(2026, 7, 10)


@pytest.fixture(autouse=True)
def _fresh_logger():
    """The lisan logger is a module-global singleton bound to the first
    vault that touches it; rebind per test so log assertions see this
    test's vault."""
    import logging

    import lisan.tools.log as log_mod

    def reset():
        log_mod._logger = None
        logger = logging.getLogger("lisan")
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()

    reset()
    yield
    reset()


def _loop(vault: Path, name: str, **overrides) -> Path:
    fm = {
        "id": f"open_loop.{name}",
        "type": "open_loop",
        "created": "2026-07-01",
        "updated": "2026-07-08",
        "status": "active",
        "significance": "medium",
        "priority": "medium",
        "summary": f"the {name} thing",
        "links": [],
        "domain_primary": "cross_arena",
        "domain_secondary": [],
        "privacy": "personal",
        "confidence": "medium",
        "confidence_basis": "Synthetic fixture",
        "last_confirmed": str(NOW),
        "review_after": str(NOW),
        "owner": "user",
        "next_action": "Review this thread.",
        "blocked_by": None,
    }
    fm.update(overrides)
    for link in fm["links"]:
        if link.startswith("self_episode."):
            from lisan.tools.self_episodes import SelfEvent, write_self_episode

            event_id = link.removeprefix("self_episode.")
            write_self_episode(
                vault, SelfEvent(
                    event_id, "task", str(NOW), "Fake task", "I ran the fake task.", "succeeded", [f"jobs:{event_id}"],
                ),
            )
    path = vault / "open_loops" / f"{name}.md"
    write_markdown(path, fm, "body")
    return path


def test_resolved_and_archived_loops_never_surface(tmp_path):
    _loop(tmp_path, "done", status="resolved")
    _loop(tmp_path, "gone", status="archived")
    assert scored_loops(tmp_path, NOW) == []
    assert session_open_callback(tmp_path, "c1", now=NOW) is None


def test_staked_loops_outrank_unstaked(tmp_path):
    _loop(tmp_path, "user-reminder")
    _loop(tmp_path, "my-own-thread", links=["self_episode.job-9"])
    loops = scored_loops(tmp_path, NOW)
    assert loops[0]["frontmatter"]["id"] == "open_loop.my-own-thread"
    assert loops[0]["score"] > loops[1]["score"]


def test_tension_decays_to_zero_without_refresh(tmp_path):
    stale = {"created": "2026-01-01", "updated": "2026-01-01"}
    assert loop_score({**stale, "significance": "high"}, NOW, max_age_days=45) == 0.0
    fresh = loop_score({"created": "2026-01-01", "updated": str(NOW), "significance": "high"}, NOW)
    assert fresh > 0


def test_question_phrasing_is_interrogative(tmp_path):
    q = phrase_question({"summary": "the fastembed failure we never confirmed."})
    assert q.endswith("?")
    assert "did that ever" in q.lower()
    assert "fastembed failure" in q


def test_agent_owned_loops_are_attributed_to_the_agent(tmp_path):
    q = phrase_question({"summary": "my provider keys were rotating oddly", "owner": "agent"})
    assert q.endswith("?")
    assert "note of my own" in q
    assert "you mentioned" not in q


def test_one_callback_per_session_and_cooldown_stamp(tmp_path):
    path = _loop(tmp_path, "alpha", links=["self_episode.job-1"])
    _loop(tmp_path, "beta")
    q1 = session_open_callback(tmp_path, "c1", now=NOW)
    assert q1 is not None and "alpha" in q1.question
    assert "last_callback" not in load_markdown(path).frontmatter
    q1.render("Base reply")
    assert q1.finish(acknowledged=True, channel="test")
    assert load_markdown(path).frontmatter["last_callback"] == str(NOW)
    # Same "day", next session: alpha is in cooldown; beta is next-best.
    q2 = session_open_callback(tmp_path, "c2", now=NOW)
    assert q2 is not None and "beta" in q2.question
    q2.render("Base reply")
    assert q2.finish(acknowledged=True, channel="test")
    # Both stamped now: a third session stays silent.
    assert session_open_callback(tmp_path, "c3", now=NOW) is None
    log = (tmp_path / "logs" / "lisan.log").read_text(encoding="utf-8")
    assert log.count("drive.callback.delivered") == 2
    assert "drive.callback.suppressed" in log and "reason=cooldown" in log


def test_cooldown_expires(tmp_path):
    _loop(tmp_path, "gamma", last_callback="2026-07-01")
    q = session_open_callback(tmp_path, "c1", now=NOW)  # 9 days later > 7
    assert q is not None and "gamma" in q.question
    q.finish()


def test_exhausted_loops_retire_for_good(tmp_path):
    """Asked twice without resolution → never asked again, whatever the
    cooldown says (capstone cycle 1: three consecutive sessions of the same
    question is nagging)."""
    _loop(tmp_path, "epsilon", last_callback="2026-06-01", callback_count=2)
    assert session_open_callback(tmp_path, "c1", now=NOW) is None
    log = (tmp_path / "logs" / "lisan.log").read_text(encoding="utf-8")
    assert "reason=exhausted" in log


def test_callback_count_increments_on_delivery(tmp_path):
    path = _loop(tmp_path, "zeta", links=["self_episode.job-1"])
    callback = session_open_callback(tmp_path, "c1", now=NOW)
    assert callback is not None
    callback.render("Base reply")
    assert callback.finish(acknowledged=True, channel="test")
    assert not callback.finish(acknowledged=True, channel="test")
    assert load_markdown(path).frontmatter["callback_count"] == 1


def test_below_threshold_stays_silent(tmp_path):
    _loop(tmp_path, "meh", significance="low", created=str(NOW), updated=str(NOW))
    assert session_open_callback(tmp_path, "c1", now=NOW, config={"drive": {"min_score": 2.0}}) is None


def test_disabled_drive_is_inert(tmp_path):
    _loop(tmp_path, "anything", links=["self_episode.job-1"])
    assert session_open_callback(tmp_path, "c1", now=NOW, config={"drive": {"enabled": False}}) is None


def test_injection_only_on_session_open(tmp_path, monkeypatch):
    """run_conversation_turn asks the drive only on the conversation's very
    first turn (the user's turn is already in the transcript by then), and
    passes the question through as unresolved_thread."""
    import lisan.tools.conversation as conv

    # Dates relative to today, unlike the other tests here, because this one is
    # the only one that does NOT pass an explicit `now`: it goes through
    # run_conversation_turn, so the drive scores against the wall clock. With
    # the fixture's fixed 2026-07-08 the loop aged past the decay threshold and
    # this test began failing on 2026-08-07 — green for thirty days, then not,
    # with no code change. Second detonation of that pattern in a week; the
    # deviations fixture was the first. A fixture that means "recent" has to
    # say recent.
    today = date.today()
    _loop(
        tmp_path, "delta",
        links=["self_episode.job-1"],
        created=(today - timedelta(days=9)).isoformat(),
        updated=(today - timedelta(days=2)).isoformat(),
    )
    captured: dict = {}

    class FakeAgent:
        last_tool_calls: list = []

        def __init__(self, vault=None):
            pass

        def run_json(self, user_input, **kwargs):
            captured.update(kwargs)
            return {"response": "ok"}

    monkeypatch.setattr("lisan.agents.conversation.ConversationAgent", FakeAgent)
    monkeypatch.setattr(conv, "_retrieval_context", lambda **k: "")
    monkeypatch.setattr(conv, "_queue_observation", lambda **k: None)
    monkeypatch.setattr(conv, "cached_capability_index", lambda: "caps")

    conv.run_conversation_turn(vault=tmp_path, text="hi", conversation_id="fresh", enable_drive_callback=True)
    assert captured.get("unresolved_thread") and "delta" in captured["unresolved_thread"]

    captured.clear()
    conv.run_conversation_turn(vault=tmp_path, text="again", conversation_id="fresh", enable_drive_callback=True)
    assert captured.get("unresolved_thread") is None  # second turn: session not open


def test_model_omission_does_not_spend_allowance(tmp_path, monkeypatch):
    from lisan.tools import conversation as conv

    today = date.today()
    path = _loop(tmp_path, "omitted", significance="high", created=str(today), updated=str(today))

    class FakeAgent:
        last_tool_calls = []

        def __init__(self, vault=None):
            pass

        def run_json(self, user_input, **kwargs):
            assert "omitted" in kwargs["unresolved_thread"]
            return {"response": "Good morning."}

    monkeypatch.setattr("lisan.agents.conversation.ConversationAgent", FakeAgent)
    monkeypatch.setattr(conv, "_retrieval_context", lambda **kw: "")
    monkeypatch.setattr(conv, "_queue_observation", lambda **kw: None)
    monkeypatch.setattr(conv, "cached_capability_index", lambda: "caps")
    result = conv.run_conversation_turn(vault=tmp_path, text="hi", conversation_id="first", enable_drive_callback=True)
    assert result["response"] == "Good morning."
    assert "callback_count" not in load_markdown(path).frontmatter


def test_simultaneous_opens_and_delivery_retry_spend_once(tmp_path):
    path = _loop(tmp_path, "one", significance="high")
    together = Barrier(2)

    def open_session(number):
        together.wait(timeout=3)
        return session_open_callback(tmp_path, f"c{number}", now=NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        selected = [result for result in pool.map(open_session, [1, 2]) if result]
    assert len(selected) == 1
    first = selected[0]
    first.render("Base reply")
    assert not first.finish(reason="delivery_unacknowledged")
    assert "owner_inquiry_conversation_id" not in load_markdown(path).frontmatter

    retry = session_open_callback(tmp_path, "retry", now=NOW)
    assert retry is not None
    assert retry.render("Base reply").endswith(retry.question)
    assert retry.finish(acknowledged=True, channel="test")
    assert not retry.finish(acknowledged=True, channel="test")
    fm = load_markdown(path).frontmatter
    assert fm["callback_count"] == 1
    assert fm["last_callback"] == str(NOW)
    assert fm["owner_inquiry_conversation_id"] == "retry"
    assert session_open_callback(tmp_path, "c3", now=NOW) is None


def test_failed_generation_releases_callback_for_unanswered_session(tmp_path, monkeypatch):
    from lisan.tools import conversation as conv
    from lisan.tools.narrative_state import conversation_history

    today = date.today()
    path = _loop(tmp_path, "retry", significance="high", created=str(today), updated=str(today))
    generations = 0

    class FakeAgent:
        last_tool_calls = []

        def __init__(self, vault=None):
            pass

        def run_json(self, user_input, **kwargs):
            nonlocal generations
            generations += 1
            assert "retry" in kwargs["unresolved_thread"]
            if generations == 1:
                raise RuntimeError("synthetic failed generation")
            return {
                "response": f"Good morning.\n\n{kwargs['unresolved_thread']}",
                "include_drive_callback": True,
            }

    monkeypatch.setattr("lisan.agents.conversation.ConversationAgent", FakeAgent)
    monkeypatch.setattr(conv, "_retrieval_context", lambda **kw: "")
    monkeypatch.setattr(conv, "_queue_observation", lambda **kw: None)
    monkeypatch.setattr(conv, "cached_capability_index", lambda: "caps")
    turn = dict(vault=tmp_path, text="Good morning!", conversation_id="again", enable_drive_callback=True)
    with pytest.raises(RuntimeError, match="synthetic failed generation"):
        conv.run_conversation_turn(**turn)
    assert "callback_count" not in load_markdown(path).frontmatter

    result = conv.run_conversation_turn(**turn)
    callback = result["_drive_callback"]
    assert result["response"].count(callback.question) == 1
    assert callback.question not in [t["text"] for t in conversation_history(tmp_path, "again")]
    assert callback.finish(acknowledged=True, channel="test")
    assert callback.question in [t["text"] for t in conversation_history(tmp_path, "again")]
    assert load_markdown(path).frontmatter["callback_count"] == 1


def test_telegram_counts_only_acknowledged_callback_reply(tmp_path, monkeypatch):
    from lisan.tools import telegram_bot as telegram

    path = _loop(tmp_path, "transport", significance="high")
    bot = telegram.TelegramBot(token="fake", allowed_user_ids={1}, vault=tmp_path, config={})
    monkeypatch.setattr(bot, "_typing_keepalive", lambda _: (lambda: None))

    def turn(**kwargs):
        assert kwargs["enable_drive_callback"] is True
        reservation = session_open_callback(tmp_path, kwargs["conversation_id"], now=NOW)
        assert reservation
        return {"response": reservation.render("x" * 4100), "_drive_callback": reservation}

    bad_first_chunk = True
    sent = []

    def api(method, params, *, timeout):
        nonlocal bad_first_chunk
        assert method == "sendMessage"
        if bad_first_chunk:
            bad_first_chunk = False
            raise TimeoutError("synthetic timeout")
        sent.append(params["text"])
        return {"ok": True, "result": {"message_id": len(sent)}}

    monkeypatch.setattr(telegram, "_process_chat_turn", turn)
    monkeypatch.setattr(bot, "_call_api", api)
    update = {"message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "Good morning"}}
    bot.handle_update(update)
    assert sent == []  # the last chunk with the callback was not attempted
    assert "callback_count" not in load_markdown(path).frontmatter
    bot.handle_update(update)
    assert sum("transport" in msg for msg in sent) == 1
    assert load_markdown(path).frontmatter["callback_count"] == 1
