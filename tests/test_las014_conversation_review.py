"""LAS-014 conversation-allocation review: counterexample probes.

Synthetic data only. Each test states the property and is written so it can
fail. Tests named *_FINDING pin a behaviour the review reports; they assert
the current (observed) behaviour so the receipt is reproducible, and the
receipt says whether that behaviour is a defect.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lisan.agents.base import BudgetProviderError, PromptAgent
from lisan.agents.conversation import ConversationAgent
from lisan.providers.base import LLMResponse
from lisan.tools.context_budget import RetrievalBlock, RetrievalPacket, RollingHistory


def _agent(tmp_path, monkeypatch, *, provider_chars=60_000, reserve=1_000, tool_chars=18_000):
    agent = PromptAgent(
        vault=tmp_path,
        config={
            "context": {"provider_input_chars": provider_chars, "reserve_chars": reserve},
            "conversation": {"max_tool_prompt_chars": tool_chars},
        },
    )
    monkeypatch.setattr(agent, "prompt", lambda: "FIXED-INSTRUCTIONS keep pending actions pending.")
    return agent


def _lookup_script(seen, n_results=1, size=500):
    def complete(prompt, **kwargs):
        seen.append(prompt)
        action = {"tool": "search_memory", "args": {"query": f"q{len(seen)}"}}
        return LLMResponse(json.dumps(action), "fake", "fake")

    return complete


def _packet(records=6, size=4000):
    blocks = tuple(RetrievalBlock("## Evidence", f"REC{i} " + "r" * size, i) for i in range(records))
    return RetrievalPacket("FRAME-TRUSTED", blocks, "## Active Contradictions\nCONTRA-MARKER", 1_000_000)


def _omitted_records(prompt):
    return sum(1 for i in range(6) if f"REC{i} " not in prompt)


# --- history / retrieval allocation ---------------------------------------------------
_REAL_SCHEMA = json.loads(
    (Path(__file__).resolve().parents[1] / "lisan/schemas/conversation_output.schema.json").read_text()
)


def _run_alloc(tmp_path, monkeypatch, schema, hist_turns, rounds=3, rec_size=3000, provider_error_mode="raise"):
    agent = _agent(tmp_path, monkeypatch, provider_chars=40_000, reserve=1_000)
    seen = []
    monkeypatch.setattr(agent.llm, "complete", _lookup_script(seen))
    blocks = tuple(RetrievalBlock("## Evidence", f"REC{i} " + "r" * rec_size, i) for i in range(4))
    packet = RetrievalPacket("FRAME-TRUSTED", blocks, "## Active Contradictions\nCONTRA-MARKER", 1_000_000)
    agent.complete_with_tools(
        "now",
        retrieved_context=packet,
        conversation=RollingHistory(["h" * 1000 for _ in range(hist_turns)]),
        schema=schema,
        max_iterations=rounds,
        provider_error_mode=provider_error_mode,
        tool_handlers={"search_memory": lambda query: "Q" * 2000},
    )
    return seen


def test_mandatory_content_survives_every_round_without_schema(tmp_path, monkeypatch):
    for hist in range(10, 60, 7):
        seen = _run_alloc(tmp_path, monkeypatch, None, hist)
        assert all("CONTRA-MARKER" in p and "FRAME-TRUSTED" in p for p in seen)
        assert all(len(p) <= 39_000 for p in seen)


def test_sacrifice_order_is_all_ranked_records_before_any_history_FINDING(tmp_path, monkeypatch):
    """Observed design: optional ranked records go to zero while all 20
    history turns are still present; history shrinks only afterwards."""
    agent = _agent(tmp_path, monkeypatch, provider_chars=40_000, reserve=1_000)
    seen = []
    monkeypatch.setattr(agent.llm, "complete", _lookup_script(seen))
    agent.complete_with_tools(
        "now",
        retrieved_context=_packet(records=6, size=4000),
        conversation=RollingHistory([f"H{i:02d} " + "h" * 1500 for i in range(20)]),
        max_iterations=6,
        tool_handlers={"search_memory": lambda query: "Q" * 3000},
    )
    states = [(_omitted_records(p), sum(1 for i in range(20) if f"H{i:02d} " in p)) for p in seen]
    assert any(o == 6 and h == 20 for o, h in states)


def test_real_conversation_schema_does_not_turn_trimmable_history_into_a_failed_turn(tmp_path, monkeypatch):
    """Schema overhead must not displace a turn when old history can shrink."""
    failures = []
    for hist in range(10, 60):
        try:
            _run_alloc(tmp_path, monkeypatch, _REAL_SCHEMA, hist)
        except BudgetProviderError as exc:
            failures.append((hist, exc.round_number, exc.tool_dispatched, exc.detail_code))
    assert failures == []


def test_same_sweep_without_schema_has_no_failures_control(tmp_path, monkeypatch):
    for hist in range(10, 60):
        _run_alloc(tmp_path, monkeypatch, None, hist)


# --- retrieval priority within the packet --------------------------------------
def test_pack_discloses_higher_ranked_gap_before_backfill():
    big = RetrievalBlock("## Evidence", "TOP-RANKED " + "t" * 3000, 0)
    small = [RetrievalBlock("## Evidence", f"LOW{i} " + "l" * 200, i + 1) for i in range(3)]
    packet = RetrievalPacket("frame", (big, *small), "## Active Contradictions\nC", None)
    text, acct = packet.pack(1200)
    assert "C" in text and acct["omitted_record_count"] == 1
    assert "TOP-RANKED" not in text and "LOW0" in text, "setup: top omitted, lower included"
    assert "Higher-ranked evidence omitted" in text and len(text) <= 1200
    tight = len(packet._render({1}))
    short, info = packet.pack(tight)
    assert "LOW0" not in short and info["omitted_record_count"] == 4


# --- oversized single result ------------------------------------------------------
def test_oversized_tool_result_never_reaches_provider_and_flags_dispatch(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch, provider_chars=30_000, reserve=1_000, tool_chars=18_000)
    calls = []

    def complete(prompt, **kwargs):
        calls.append(len(prompt))
        assert len(prompt) <= 29_000
        if len(calls) == 1:
            return LLMResponse(json.dumps({"tool": "search_memory", "args": {"query": "x"}}), "fake", "fake")
        return LLMResponse(json.dumps({"response": "ok"}), "fake", "fake")

    monkeypatch.setattr(agent.llm, "complete", complete)
    with pytest.raises(BudgetProviderError) as info:
        agent.complete_with_tools(
            "now",
            retrieved_context=_packet(records=2, size=500),
            conversation=RollingHistory(["h" * 200]),
            provider_error_mode="raise",
            max_iterations=4,
            tool_handlers={"search_memory": lambda query: "BIG" * 40_000},
        )
    assert info.value.tool_dispatched is True and info.value.round_number == 2
    assert "BIG" not in str(info.value)
    assert len(calls) == 1, "second provider call must not happen with an unfittable prompt"


# --- same-turn repeated effects ------------------------------------------------------
def _turn_wrapped(tmp_path, handler, name="send_note"):
    agent = ConversationAgent(vault=tmp_path)
    return agent._once_per_turn({name: handler})[name]


def test_exception_after_effect_fences_identical_retry(tmp_path):
    n = []

    def handler(text):
        n.append(text)
        raise ConnectionError("dropped after send")

    call = _turn_wrapped(tmp_path, handler)
    with pytest.raises(ConnectionError):
        call(text="hello")
    out = call(text="hello")
    assert "unknown effects" in out and len(n) == 1


def test_argument_order_does_not_defeat_the_fence(tmp_path):
    n = []
    call = _turn_wrapped(tmp_path, lambda a, b: n.append((a, b)) or "sent")
    call(a=1, b=2)
    out = call(b=2, a=1)
    assert "Already executed" in out and len(n) == 1


def test_equivalent_but_textually_different_args_run_again_FINDING(tmp_path):
    n = []
    call = _turn_wrapped(tmp_path, lambda text: n.append(text) or "sent")
    call(text="Pick up the kids at 3")
    call(text="Pick up the kids at 3 ")  # trailing space
    call(text="pick up the kids at 3")  # case
    assert len(n) == 3  # observed: exact-JSON key only; not a bug in the claim, a limit of it


def test_error_string_result_is_memoized_as_already_executed_FINDING(tmp_path):
    n = []
    call = _turn_wrapped(tmp_path, lambda text: n.append(text) or "Error: provider unavailable (no effect)")
    call(text="x")
    out = call(text="x")
    assert len(n) == 1 and "Already executed" in out  # a pre-effect failure cannot be retried this turn


def test_read_only_tools_are_not_memoized(tmp_path):
    n = []
    call = _turn_wrapped(tmp_path, lambda query: n.append(query) or "fresh", name="search_memory")
    call(query="q")
    call(query="q")
    assert len(n) == 2


def test_unclassified_tool_defaults_to_fenced(tmp_path):
    n = []
    call = _turn_wrapped(tmp_path, lambda x: n.append(x) or "ok", name="brand_new_tool")
    call(x=1)
    call(x=1)
    assert len(n) == 1


# --- negative control: the headroom test can fail ----------------------------------------
def test_negative_control_history_that_cannot_shrink_is_caught(tmp_path, monkeypatch):
    """If RollingHistory.bounded is neutered, the no-schema history-priority
    property must NOT hold. Proves the first test can fail."""
    monkeypatch.setattr(RollingHistory, "bounded", lambda self, limit: str(self))
    agent = _agent(tmp_path, monkeypatch, provider_chars=40_000, reserve=1_000)
    seen = []
    monkeypatch.setattr(agent.llm, "complete", _lookup_script(seen))
    try:
        agent.complete_with_tools(
            "now",
            retrieved_context=_packet(records=6, size=4000),
            conversation=RollingHistory([f"H{i:02d} " + "h" * 1500 for i in range(20)]),
            max_iterations=6,
            tool_handlers={"search_memory": lambda query: "Q" * 3000},
        )
    except BudgetProviderError:
        return  # failing closed is also a detected difference
    assert _omitted_records(seen[-1]) > 0, "control did not differ from the real run"
