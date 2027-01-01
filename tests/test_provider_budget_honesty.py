"""Reserve cap and honest provider-failure naming. Synthetic only; fake providers."""
from __future__ import annotations

import pytest

from lisan.agents.base import BudgetProviderError
from lisan.providers import base
from lisan.providers.base import LLMResponse, ProviderError
from lisan.tools import chat
from lisan.tools.context_budget import budget_from_config

FIXED_CONVERSATION_PROMPT = 40_081  # measured on an empty vault with input "hi"


def _budget(ceiling, **ctx):
    return budget_from_config({"context": {"provider_input_chars": ceiling, **ctx}})["budget_chars"]


def test_budget_never_drops_as_the_ceiling_rises_with_default_reserve():
    prev = 0
    for ceiling in range(8_192, 1_048_577, 4_096):
        assert _budget(ceiling) >= prev, ceiling
        prev = _budget(ceiling)


def test_any_ceiling_of_64k_or_more_fits_the_fixed_prompt_with_default_reserve():
    assert [c for c in range(65_536, 400_000, 1_024) if _budget(c) < FIXED_CONVERSATION_PROMPT + 8_000] == []


def test_default_budget_unchanged_and_explicit_small_reserve_respected():
    assert _budget(1_048_576) == 917_504
    assert _budget(90_000, reserve_chars=12_000) == 78_000  # Jake's verified values: untouched
    assert _budget(150_000, reserve_chars=30_000) == 120_000


def test_budget_refusal_says_no_provider_was_called_and_never_blames_local():
    exc = BudgetProviderError(round_number=1, tool_dispatched=False, detail_code="overhead", component="current_input")
    msg = chat._provider_failure_message(exc, chat._short_provider_reason(exc))
    assert "no provider was called" in msg
    assert "current_input" in msg and "provider_input_chars" in msg
    assert "local" not in msg.lower()


def test_provider_failure_names_every_provider_tried(monkeypatch):
    class Fake:
        def __init__(self, name):
            self.name = name

        def complete(self, prompt, **kw):
            raise ProviderError(f"{self.name}: usage limit reached")

    monkeypatch.setattr(base, "_client_for", lambda p, cfg: Fake(p))
    monkeypatch.setattr(base, "record_llm_call", lambda **k: None)
    monkeypatch.setattr(base, "_log_call", lambda **k: None)
    cfg = {"routing": {"default": {"medium": "claude"}},
           "providers": {"claude": {"fallback": "codex"}, "codex": {}},
           "provider_resilience": {"transient_retries": 0}}
    with pytest.raises(ProviderError) as e:
        base.LisanLLM(cfg, db_path=None).complete("synthetic")
    assert [a["provider"] for a in e.value.provider_attempts] == ["claude", "codex"]
    msg = chat._provider_failure_message(e.value, chat._short_provider_reason(e.value))
    assert "claude (ProviderError)" in msg and "codex (ProviderError)" in msg
    assert "local" not in msg.lower()


def test_attempt_record_carries_no_provider_text(monkeypatch):
    class Fake:
        def complete(self, prompt, **kw):
            raise ProviderError("SYNTH-SECRET-MARK in provider output")

    monkeypatch.setattr(base, "_client_for", lambda p, cfg: Fake())
    monkeypatch.setattr(base, "record_llm_call", lambda **k: None)
    monkeypatch.setattr(base, "_log_call", lambda **k: None)
    cfg = {"routing": {"default": {"medium": "claude"}}, "providers": {"claude": {}},
           "provider_resilience": {"transient_retries": 0}}
    with pytest.raises(ProviderError) as e:
        base.LisanLLM(cfg, db_path=None).complete("synthetic")
    assert "SYNTH-SECRET-MARK" not in repr(e.value.provider_attempts)


def test_reserve_at_or_above_the_ceiling_still_leaves_a_budget():
    assert _budget(8_192, reserve_chars=8_192) == 6_144
    assert _budget(8_192, reserve_chars=999_999) == 6_144
