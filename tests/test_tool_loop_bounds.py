"""The tool loop stays inside a prompt budget and says honestly when it
runs out of rounds."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lisan.agents.base import _render_tool_rounds
from lisan.agents.conversation import ConversationAgent
from lisan.providers.base import LLMResponse


def test_old_results_are_elided_newest_kept():
    rounds = [{"call": f'{{"tool": "read_file", "n": {i}}}', "result": "x" * 5000} for i in range(10)]
    out = _render_tool_rounds(rounds, budget=12_000)
    assert len(out) < 13_000
    assert out.count("x" * 5000) >= 1
    assert out.rstrip().endswith("final JSON response now.")
    assert all(f'"n": {i}' in out for i in range(10))  # every call still visible


def test_running_out_of_rounds_is_reported_as_such(tmp_path: Path):
    agent = ConversationAgent(vault=tmp_path, config={"conversation": {"max_tool_iterations": 2}})

    class Looping:
        def complete(self, prompt, **kwargs):
            return LLMResponse(text='{"tool": "self_state", "args": {}}', provider="fake", model="fake")

    agent.llm = Looping()
    out = agent.run_json(json.dumps({"user_message": "go"}), provider_error_mode="raise")
    assert "ran out of steps" in out["response"]
    assert "2 tool calls" in out["response"]


@pytest.mark.parametrize("with_schema", [False, True])
def test_thirty_lookups_repack_history_while_preserving_conflicts(tmp_path, monkeypatch, with_schema):
    schema_path = Path(__file__).resolve().parents[1] / "lisan/schemas/conversation_output.schema.json"
    schema = json.loads(schema_path.read_text()) if with_schema else None
    allowance = 256 + len(json.dumps(schema, indent=2)) if schema else 0
    from lisan.agents.base import PromptAgent
    from lisan.tools.context_budget import RetrievalBlock, RetrievalPacket, RollingHistory

    agent = PromptAgent(vault=tmp_path, config={
        "context": {"provider_input_chars": 79000, "reserve_chars": 1000},
        "conversation": {"max_tool_prompt_chars": 18000},
    })
    monkeypatch.setattr(agent, "prompt", lambda: "Keep the current action pending until confirmed.")
    seen, calls = [], []

    def complete(prompt, **kwargs):
        assert "current action pending" in prompt and "Never retry" in prompt
        assert len(prompt) + allowance <= 78000 and "INPUT:\nnow" in prompt
        seen.append(len(prompt))
        action = {"tool": "search_memory", "args": {"query": "q"*320 + str(len(seen))}}
        return LLMResponse(json.dumps(action), "fake", "fake")

    monkeypatch.setattr(agent.llm, "complete", complete)
    packet = RetrievalPacket("frame", (RetrievalBlock("notes", "A"*18000, 1),), "Never retry an unknown effect")
    result = agent.complete_with_tools(
        "now", retrieved_context=packet, conversation=RollingHistory(["H"*999 for _ in range(24)]),
        extra="P"*47600, max_iterations=30, schema=schema,
        tool_handlers={"search_memory": lambda query: calls.append(query) or "Q"*500},
    )
    assert result.outcome_error == "tool_round_limit"
    assert len(set(calls)) == len(seen) == 30
