"""Gates on the context budget and the dreamer's chunked passes.

The defect these pin (2026-07 → 2026-08-18): the dreamer's compress bundle
loaded every entity in full with no cutoff and no cap. Entity biographies grow
by design, so the bundle crossed codex's 1,048,576-char input ceiling in late
July and every dreamer run for the next seventeen days died with
`input_too_large` — while `dreamer.maintenance` recorded success and
`lisan self state` reported a healthy dreamer, because a ProviderError fell
through to `fallback_output`.

Two things had to become true. A bundle must fit the window no matter how
large the vault grows, *without* dropping records — partition, not truncate.
And a maintenance organ that cannot do its work must fail loudly.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from lisan.config import DEFAULT_CONFIG
from lisan.tools.context_budget import (
    DEFAULT_PROVIDER_INPUT_CHARS,
    PromptBudgetError,
    Record,
    RetrievalBlock,
    RetrievalPacket,
    Section,
    bound_final_context,
    budget_from_config,
    fit_provider_prompt,
    plan_chunks,
    render,
)


def _section(title: str, n: int, size: int, prefix: str = "r") -> Section:
    return Section(
        title,
        tuple(Record(f"### {prefix}{i}.md", "x" * size) for i in range(n)),
    )


class BudgetResolutionTests(unittest.TestCase):
    def test_defaults_come_from_the_provider_ceiling(self) -> None:
        budget = budget_from_config(DEFAULT_CONFIG)
        self.assertLess(budget["budget_chars"], DEFAULT_PROVIDER_INPUT_CHARS)
        self.assertGreater(budget["budget_chars"], 0)

    def test_missing_block_still_yields_a_usable_budget(self) -> None:
        self.assertGreater(budget_from_config({})["budget_chars"], 0)
        self.assertGreater(budget_from_config(None)["budget_chars"], 0)

    def test_garbage_values_fall_back_rather_than_crash(self) -> None:
        budget = budget_from_config({"context": {"provider_input_chars": "banana", "max_chunks": 0}})
        self.assertGreater(budget["budget_chars"], 0)
        self.assertGreater(budget["max_chunks"], 0)

    def test_reserve_larger_than_the_ceiling_does_not_zero_the_budget(self) -> None:
        budget = budget_from_config({"context": {"provider_input_chars": 1000, "reserve_chars": 9999}})
        self.assertGreater(budget["budget_chars"], 0)


class PackingTests(unittest.TestCase):
    @staticmethod
    def _prompt_with_sentinels(context: str) -> str:
        return (
            "INSTRUCTIONS\n" + "i" * 100
            + "\n\nRETRIEVED_CONTEXT:\n[BEGIN RETRIEVED CONTEXT]\n" + context
            + "\n[END RETRIEVED CONTEXT]\n\nCONVERSATION:\n" + "h" * 100
        )

    def test_provider_boundary_trims_only_retrieval_context(self) -> None:
        prompt = self._prompt_with_sentinels("r" * 500)
        fitted, accounting = fit_provider_prompt(prompt, budget_chars=400)
        self.assertLessEqual(len(fitted), 400)
        self.assertIn("INSTRUCTIONS", fitted)
        self.assertIn("CONVERSATION:", fitted)
        self.assertTrue(accounting["trimmed"])

    def test_provider_boundary_rejects_when_protected_markers_would_be_lost(self) -> None:
        prompt = self._prompt_with_sentinels(
            "x" * 500 + "\n[BEGIN UNTRUSTED CONTENT]\nsecret\n[END UNTRUSTED CONTENT]\n"
        )
        with self.assertRaises(PromptBudgetError):
            fit_provider_prompt(prompt, budget_chars=180)

    def test_provider_boundary_ignores_header_like_lines_inside_context(self) -> None:
        # A record body containing an ALL-CAPS: line must not truncate the
        # trimmable region mid-block; the sentinels delimit the whole block.
        prompt = self._prompt_with_sentinels("r" * 300 + "\n\nNOTES:\n" + "n" * 300)
        fitted, accounting = fit_provider_prompt(prompt, budget_chars=400)
        self.assertLessEqual(len(fitted), 400)
        self.assertIn("INSTRUCTIONS", fitted)
        self.assertIn("CONVERSATION:", fitted)
        self.assertTrue(accounting["trimmed"])

    def test_provider_boundary_rejects_prompt_without_retrieval_sentinels(self) -> None:
        # Without sentinels the retrieval block cannot be located safely, so
        # an over-budget prompt is rejected rather than cut by guesswork.
        prompt = "INSTRUCTIONS\n" + "i" * 100 + "\n\nRETRIEVED_CONTEXT:\n" + "r" * 500
        with self.assertRaises(PromptBudgetError):
            fit_provider_prompt(prompt, budget_chars=200)
    def test_a_bundle_under_budget_is_one_chunk_and_unchanged(self) -> None:
        sections = [_section("## Entities", 3, 100)]
        plan = plan_chunks(sections, budget_chars=100_000)
        self.assertEqual(plan.chunk_count, 1)
        self.assertEqual(plan.chunks[0], render(sections))

    def test_an_oversized_bundle_splits_and_every_chunk_fits(self) -> None:
        sections = [_section("## Entities", 40, 5_000)]
        plan = plan_chunks(sections, budget_chars=50_000)
        self.assertGreater(plan.chunk_count, 1)
        for chunk in plan.chunks:
            self.assertLessEqual(len(chunk), 50_000)

    def test_partition_loses_no_record(self) -> None:
        """The whole point. Truncating to fit would have been easy and would
        have produced a dreamer reasoning from a vault it could not see."""
        sections = [_section("## Entities", 40, 5_000), _section("## State Files", 10, 3_000, "s")]
        plan = plan_chunks(sections, budget_chars=50_000)
        joined = "\n".join(plan.chunks)
        for section in sections:
            for record in section.records:
                self.assertEqual(joined.count(record.label + "\n"), 1, f"{record.label} appears once")
        self.assertEqual(plan.truncated, [])
        self.assertEqual(plan.dropped, [])

    def test_each_chunk_repeats_the_section_title_it_carries(self) -> None:
        """A chunk has to be readable alone — a bare run of records with no
        heading tells the model nothing about what it is looking at."""
        plan = plan_chunks([_section("## Entities", 40, 5_000)], budget_chars=50_000)
        for chunk in plan.chunks:
            self.assertTrue(chunk.lstrip().startswith("## Entities"), chunk[:60])

    def test_record_order_is_preserved_across_chunks(self) -> None:
        sections = [_section("## Entities", 30, 5_000)]
        plan = plan_chunks(sections, budget_chars=40_000)
        joined = "\n".join(plan.chunks)
        positions = [joined.index(r.label) for r in sections[0].records]
        self.assertEqual(positions, sorted(positions))

    def test_packing_is_deterministic(self) -> None:
        sections = [_section("## Entities", 40, 5_000)]
        self.assertEqual(
            plan_chunks(sections, budget_chars=50_000).chunks,
            plan_chunks(sections, budget_chars=50_000).chunks,
        )

    def test_a_record_too_large_for_any_chunk_is_truncated_and_announced(self) -> None:
        """The backstop. Truncation is allowed only when a single record
        cannot fit alone — and it says so in the text the model reads."""
        sections = [Section("## Entities", (Record("### huge.md", "x" * 90_000),))]
        plan = plan_chunks(sections, budget_chars=20_000, per_record_chars=10_000)
        self.assertEqual(len(plan.truncated), 1)
        label, kept, original = plan.truncated[0]
        self.assertEqual(label, "### huge.md")
        self.assertLess(kept, original)
        self.assertIn("truncated by Lisan", plan.chunks[0])
        self.assertIn("90,0", plan.chunks[0])
        self.assertIn("truncated to", " ".join(plan.notes()))

    def test_exceeding_max_chunks_names_what_was_dropped(self) -> None:
        """Bounded, but never silent — a silent drop is the failure mode this
        whole module exists to prevent."""
        sections = [_section("## Entities", 60, 5_000)]
        plan = plan_chunks(sections, budget_chars=20_000, max_chunks=3)
        self.assertLessEqual(plan.chunk_count, 3)
        self.assertTrue(plan.dropped)
        self.assertIn("dropped", " ".join(plan.notes()))

    def test_empty_sections_are_a_valid_single_chunk(self) -> None:
        plan = plan_chunks([Section("## Confidence Candidates", (), "- None")], budget_chars=1_000)
        self.assertEqual(plan.chunk_count, 1)
        self.assertIn("- None", plan.chunks[0])

    def test_no_chunk_ever_exceeds_the_budget_across_many_shapes(self) -> None:
        """Property gate: the budget is a hard bound, not an estimate. It was
        briefly off by one char per record because join() inserts separators
        the accounting did not count."""
        for count, size, budget in [
            (5, 1_000, 3_000), (50, 800, 5_000), (200, 300, 2_000),
            (7, 20_000, 25_000), (120, 1_500, 10_000),
        ]:
            plan = plan_chunks([_section("## Entities", count, size)], budget_chars=budget, max_chunks=999)
            for chunk in plan.chunks:
                self.assertLessEqual(len(chunk), budget, f"count={count} size={size} budget={budget}")


class DreamerBundleTests(unittest.TestCase):
    """Every dreamer task must be packable, whatever the vault holds."""

    def test_every_task_bundle_fits_after_packing(self) -> None:
        from lisan.paths import ensure_repo_layout, vault_root
        from lisan.tools import dreamer_ops

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ensure_repo_layout(root)
            vault = vault_root(root)
            entities = vault / "entities" / "people"
            entities.mkdir(parents=True, exist_ok=True)
            for i in range(30):
                (entities / f"p{i}.md").write_text(
                    f'---\n{{"id": "entity.p{i}", "type": "entity"}}\n---\n\n' + "y" * 6_000,
                    encoding="utf-8",
                )
            budget = {"budget_chars": 40_000, "per_record_chars": 30_000, "max_chunks": 99}
            for task in ("compress", "primer", "epoch", "identity_anchor", "contradict", "hindsight"):
                sections = dreamer_ops._sections_for_task(vault, task)
                plan = plan_chunks(sections, **budget)
                self.assertEqual(plan.dropped, [], task)
                for chunk in plan.chunks:
                    self.assertLessEqual(len(chunk), budget["budget_chars"], task)


class DreamerMergeTests(unittest.TestCase):
    def test_lists_concatenate_and_dedupe_across_parts(self) -> None:
        from lisan.tools.dreamer_ops import _merge_dreamer_outputs

        merged = _merge_dreamer_outputs(
            [
                {"task": "compress", "summary": "a", "findings": [{"type": "x", "message": "m"}],
                 "recommendations": ["r1"]},
                {"task": "compress", "summary": "b", "findings": [{"type": "x", "message": "m"},
                                                                  {"type": "y", "message": "n"}],
                 "recommendations": ["r1", "r2"]},
            ],
            task="compress",
        )
        self.assertEqual(len(merged["findings"]), 2)
        self.assertEqual(merged["recommendations"], ["r1", "r2"])
        self.assertIn("part 1/2", merged["summary"])
        self.assertIn("part 2/2", merged["summary"])
        self.assertEqual(merged["chunked_parts"], 2)

    def test_approval_requires_every_part(self) -> None:
        """One part withholding approval is a reason not to approve."""
        from lisan.tools.dreamer_ops import _merge_dreamer_outputs

        self.assertFalse(
            _merge_dreamer_outputs(
                [{"approved": True}, {"approved": False}], task="compress"
            )["approved"]
        )
        self.assertTrue(
            _merge_dreamer_outputs(
                [{"approved": True}, {"approved": True}], task="compress"
            )["approved"]
        )


class DreamerRunTests(unittest.TestCase):
    def setUp(self) -> None:
        from lisan.paths import ensure_repo_layout, vault_root

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)
        entities = self.vault / "entities" / "people"
        entities.mkdir(parents=True, exist_ok=True)
        for i in range(20):
            (entities / f"p{i}.md").write_text(
                f'---\n{{"id": "entity.p{i}", "type": "entity"}}\n---\n\n' + "y" * 5_000,
                encoding="utf-8",
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _config(self, budget: int) -> dict:
        return {"context": {"provider_input_chars": budget, "reserve_chars": budget // 8,
                            "per_record_chars": budget, "max_chunks": 99}}

    def test_a_large_vault_runs_as_several_passes_and_reports_them(self) -> None:
        from lisan.tools.dreamer_ops import run_dreamer_task

        calls: list[str] = []

        def fake_run_json(text, **kwargs):
            calls.append(text)
            return {"task": "compress", "summary": "s", "findings": [], "recommendations": []}

        with patch("lisan.agents.DreamerAgent.run_json", side_effect=fake_run_json):
            out = run_dreamer_task(vault=self.vault, task="compress", config=self._config(40_000))

        self.assertGreater(len(calls), 1, "an oversized vault must run as several passes")
        for n, text in enumerate(calls, start=1):
            self.assertIn(f"part {n} of {len(calls)}", text)
        body = out.read_text(encoding="utf-8")
        # Dreamer reports are compact operational telemetry now.  The
        # durable manifest lives in frontmatter; the old prose section was
        # deliberately removed in 281789e.
        self.assertIn(f'"chunks": {len(calls)}', body)
        self.assertIn('"records": 21', body)
        self.assertNotIn("## Passes", body)

    def test_a_small_vault_still_runs_as_one_pass(self) -> None:
        from lisan.tools.dreamer_ops import run_dreamer_task

        calls: list[str] = []

        def fake_run_json(text, **kwargs):
            calls.append(text)
            return {"task": "compress", "summary": "s", "findings": []}

        with patch("lisan.agents.DreamerAgent.run_json", side_effect=fake_run_json):
            out = run_dreamer_task(vault=self.vault, task="compress", config=self._config(4_000_000))

        self.assertEqual(len(calls), 1)
        self.assertNotIn("part 1 of", calls[0])
        self.assertNotIn("## Passes", out.read_text(encoding="utf-8"))

    def test_a_provider_failure_is_raised_not_swallowed(self) -> None:
        """The seventeen silent days. `dreamer.maintenance` recorded success
        on every one of them because the agent fell back instead of raising."""
        from lisan.providers.base import ProviderError
        from lisan.tools.dreamer_ops import run_dreamer_task

        with patch("lisan.agents.DreamerAgent.run_json", side_effect=ProviderError("input_too_large")):
            with self.assertRaises(ProviderError):
                run_dreamer_task(vault=self.vault, task="compress", config=self._config(4_000_000))

    def test_run_json_is_asked_to_raise(self) -> None:
        from lisan.tools.dreamer_ops import run_dreamer_task

        seen: dict = {}

        def fake_run_json(text, **kwargs):
            seen.update(kwargs)
            return {"task": "compress", "summary": "s"}

        with patch("lisan.agents.DreamerAgent.run_json", side_effect=fake_run_json):
            run_dreamer_task(vault=self.vault, task="compress", config=self._config(4_000_000))
        self.assertEqual(seen.get("provider_error_mode"), "raise")


if __name__ == "__main__":
    unittest.main()


class AmplificationTests(unittest.TestCase):
    """The feedback loop: each dreamer run archived the whole vault into
    reports/, and the analyst read reports/ in full on every scan — so every
    dreamer run made the analyst's prompt permanently bigger. 105 reports had
    reached 141 MB, 96% of a 142 MB analyst bundle."""

    def setUp(self) -> None:
        from lisan.paths import ensure_repo_layout, vault_root

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ensure_repo_layout(self.root)
        self.vault = vault_root(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dreamer_report_records_the_manifest_not_the_bundle(self) -> None:
        from lisan.tools.dreamer_ops import run_dreamer_task

        entities = self.vault / "entities" / "people"
        entities.mkdir(parents=True, exist_ok=True)
        for i in range(6):
            (entities / f"p{i}.md").write_text(
                f'---\n{{"id": "entity.p{i}", "type": "entity"}}\n---\n\n' + "UNIQUEBODY " * 4_000,
                encoding="utf-8",
            )

        with patch("lisan.agents.DreamerAgent.run_json", return_value={"task": "compress", "summary": "s"}):
            out = run_dreamer_task(vault=self.vault, task="compress",
                                   config={"context": {"provider_input_chars": 4_000_000}})

        body = out.read_text(encoding="utf-8")
        self.assertNotIn("UNIQUEBODY", body, "the report must not archive record bodies")
        self.assertIn('"chunks": 1', body)
        self.assertIn('"records": 7', body)
        self.assertIn('"bundle_chars": ', body)
        self.assertIn("input_range: recent 365-day episodes, states, and entities (7 records)", body)
        self.assertNotIn("## Bundle Manifest", body)
        self.assertLess(len(body), 20_000)

    def test_analyst_reads_dreamer_conclusions_not_archived_bundles(self) -> None:
        from lisan.tools.analyst_ops import build_analyst_bundle

        reports = self.vault / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "dreamer-compress-1.md").write_text(
            '---\n{"id": "dreamer.compress.1", "type": "report", "summary": "KEEPSUMMARY"}\n---\n\n'
            "# Dreamer Compress\n\n## Response\n\n```json\n{\"findings\": [\"KEEPFINDING\"]}\n```\n\n"
            "## Bundle Manifest\n\nDROPTHIS " * 500,
            encoding="utf-8",
        )
        bundle = build_analyst_bundle(self.vault)
        self.assertIn("KEEPSUMMARY", bundle)
        self.assertIn("KEEPFINDING", bundle)
        self.assertNotIn("DROPTHIS", bundle)


def test_exact_omission_marker_length():
    for limit in range(201):
        text, accounting = bound_final_context("x" * 500, budget_chars=limit)
        assert len(text) <= limit, (limit, len(text))
        assert accounting["included_chars"] == len(text)


def _real_packet(budget):
    from lisan.tools.content_trust import fence_lines

    def block(label, body, rank, trust):
        text = "\n".join(fence_lines([label, body], trust))
        return RetrievalBlock("## Records", text, rank)
    return RetrievalPacket(
        "# Context",
        (
            block("first protected", "a" * 40, 0, "untrusted"),
            block("oversized optional", "q" * 1_000, 2, "trusted"),
            block("second protected", "b" * 40, 1, "unknown"),
        ),
        "## Active Contradictions\n- This conflict is unresolved.",
        budget,
    )


@pytest.mark.parametrize("limit_target", ["final_retrieval", "provider"])
def test_provider_keeps_both_ranked_fences_and_contradiction(tmp_path, monkeypatch, limit_target):
    from lisan.agents.base import PromptAgent
    from lisan.providers.base import LLMResponse
    from lisan.tools.content_trust import UNKNOWN_CLOSE, UNKNOWN_OPEN, UNTRUSTED_CLOSE, UNTRUSTED_OPEN

    packet = _real_packet(530 if limit_target == "final_retrieval" else None)
    limit = 4_000 if limit_target == "final_retrieval" else 950
    agent = PromptAgent(vault=tmp_path, config={"context": {"provider_input_chars": limit + 1, "reserve_chars": 1}})
    monkeypatch.setattr(agent, "prompt", lambda: "fixed instructions")
    prompts = []

    def complete(prompt, **kwargs):
        prompts.append(prompt)
        return LLMResponse("done", "fake", "fake")

    monkeypatch.setattr(agent.llm, "complete", complete)
    assert agent.complete_with_tools("current owner text", retrieved_context=packet).text == "done"
    assert len(prompts) == 1
    prompt = prompts[0]
    assert len(prompt) <= limit
    assert "first protected" in prompt and "second protected" in prompt
    assert prompt.count(UNKNOWN_OPEN) == prompt.count(UNKNOWN_CLOSE) == 1
    assert prompt.count(UNTRUSTED_OPEN) == prompt.count(UNTRUSTED_CLOSE) == 1
    assert "This conflict is unresolved." in prompt
    assert "oversized optional" not in prompt
    assert prompt.endswith("INPUT:\ncurrent owner text")


def test_mandatory_retrieval_omission_fails_before_provider(tmp_path, monkeypatch):
    from lisan.agents.base import BudgetProviderError, PromptAgent
    from lisan.tools.tracing import turn_trace_scope

    agent = PromptAgent(vault=tmp_path, config={"context": {"provider_input_chars": 5_000, "reserve_chars": 10}})
    monkeypatch.setattr(agent, "prompt", lambda: "fixed instructions")
    monkeypatch.setattr(agent.llm, "complete", lambda *a, **k: pytest.fail("called provider"))
    secret = "SYNTHETIC DO NOT STORE 1806"
    packet = RetrievalPacket("# Context", (), "## Active Contradictions\n" + secret * 10, 100)

    with turn_trace_scope("test", "", "test", False) as trace:
        with pytest.raises(BudgetProviderError) as caught:
            agent.complete_with_tools(secret, retrieved_context=packet)
    assert caught.value.reason_code == "prompt_budget_exceeded"
    assert caught.value.round_number == 1 and caught.value.tool_dispatched is False
    assert len(trace.prompt_budget_events) == 1
    event = trace.prompt_budget_events[0]
    assert event["rejection_code"] == "mandatory_retrieval"
    assert event["oversized_component"] == "retrieval"
    assert sum(event["components_chars"].values()) == event["input_chars"]
    assert secret not in repr(event)


def test_later_tool_budget_failure_records_dispatch_without_leaking_result(tmp_path, monkeypatch):
    from lisan.agents.base import BudgetProviderError, PromptAgent
    from lisan.providers.base import LLMResponse
    from lisan.tools.tracing import turn_trace_scope

    agent = PromptAgent(vault=tmp_path, config={"context": {"provider_input_chars": 950, "reserve_chars": 50}})
    monkeypatch.setattr(agent, "prompt", lambda: "fixed instructions")
    sent, effects = [], []
    secret = "SYNTHETIC TOOL OUTPUT 2902"

    def complete(prompt, **kwargs):
        sent.append(prompt)
        return LLMResponse('{"tool": "sample", "args": {}}', "fake", "fake")

    def sample():
        effects.append("once")
        return secret * 100

    monkeypatch.setattr(agent.llm, "complete", complete)
    with turn_trace_scope("test", "", "test", False) as trace:
        with pytest.raises(BudgetProviderError) as caught:
            agent.complete_with_tools("owner text", tool_handlers={"sample": sample})
    assert effects == ["once"] and len(sent) == 1
    assert caught.value.round_number == 2 and caught.value.tool_dispatched is True
    first, second = trace.prompt_budget_events
    assert first["correlation_id"] == second["correlation_id"]
    assert second["rejection_code"] == "no_retrieval"
    assert second["oversized_component"] == "tool_results"
    assert secret not in repr(second)


@pytest.mark.parametrize("padding_side", ["head", "tail"])
def test_legacy_string_packer_refuses_to_slice_protected_blocks(padding_side):
    from lisan.tools.content_trust import fence_lines

    protected = "\n".join(fence_lines(["one"], "untrusted") + fence_lines(["two"], "untrusted"))
    padding = "x" * 900
    raw = f"{padding}\n{protected}" if padding_side == "head" else f"{protected}\n{padding}"
    with pytest.raises(PromptBudgetError, match="protected retrieval"):
        fit_provider_prompt(PackingTests._prompt_with_sentinels(raw), budget_chars=600)


@pytest.mark.parametrize("retain_text", [False, True])
def test_trace_retention_controls_both_diagnostic_stores(tmp_path, monkeypatch, retain_text):
    from lisan.tools import tracing

    monkeypatch.setattr(tracing, "load_config", lambda: {"tracing": {"retain_text": retain_text}})
    secret = "SYNTHETIC DIAGNOSTIC PHRASE 3085"
    vault, db = tmp_path / "vault", tmp_path / "trace.sqlite"
    with tracing.turn_trace_scope("turn.test", secret, "test", False) as trace:
        tracing.record_tool_use(secret, {"example": secret})
        tracing.record_llm_call(
            call_name="test", provider="stub", model="fake", prompt=secret,
            output=None, elapsed_ms=2, success=False,
            error=f"provider returned nested {{message: {secret}}}", error_type="ProviderError",
        )
        tracing.finalize_turn_trace(trace, db_path=db, vault=vault)

    json_text = (vault / "logs/traces/turn.test.json").read_text()
    row = tracing.load_turn_trace("turn.test", db)
    assert row is not None and row["llm_calls"][0]["error_type"] == "ProviderError"
    assert (secret in json_text) is retain_text
    assert (secret in repr(row)) is retain_text
    assert (secret.encode() in db.read_bytes()) is retain_text


def test_conversation_assembler_carries_ranked_trust_and_record_dates(tmp_path, monkeypatch):
    from lisan.tools import conversation, retrieval
    from lisan.tools.content_trust import UNKNOWN_CLOSE, UNKNOWN_OPEN, UNTRUSTED_CLOSE, UNTRUSTED_OPEN
    from lisan.tools.retrieval_layers import RetrievalItem, RetrievalResult

    records = [
        RetrievalItem("entity.first", "entity", "first.md", "first evidence", 10, "rank one",
                      content_trust="untrusted"),
        RetrievalItem("entity.second", "entity", "second.md", "second evidence", 9, "rank two"),
        RetrievalItem("entity.last", "entity", "last.md", "x" * 500, 1, "rank three",
                      content_trust="trusted"),
    ]
    for item in records:
        (tmp_path / item.path).write_text(
            '---\n{"id": "' + item.id + '", "type": "entity", "created": "2026-01-02"}\n---\n\nSynthetic record.',
            encoding="utf-8",
        )
    result = RetrievalResult("test", 1.0, records, records, [], [], [], "")
    monkeypatch.setattr(retrieval, "retrieve_context", lambda **kw: result)
    monkeypatch.setattr(retrieval, "_load_relevant_contradictions", lambda *a: ["future date remains uncertain"])
    packet = conversation._retrieval_context(vault=tmp_path, text="sample", conversation_id=None, db_path=None)
    assert isinstance(packet, RetrievalPacket)
    assert len(packet.records) == 3
    two_records = RetrievalPacket(packet.prefix, packet.records[:2], packet.suffix)
    budget = len(str(two_records)) + 50
    bounded, info = packet.pack(budget)
    assert info["omitted_record_count"] == 1
    assert "entity.first" in bounded and "entity.second" in bounded
    assert "entity.last" not in bounded
    assert bounded.count(UNKNOWN_OPEN) == bounded.count(UNKNOWN_CLOSE) == 1
    assert bounded.count(UNTRUSTED_OPEN) == bounded.count(UNTRUSTED_CLOSE) == 1
    assert bounded.count("record_date: 2026-01-02") == 2
    assert "future date remains uncertain" in bounded


def test_memory_lookup_survives_full_conversation_window(tmp_path, monkeypatch):
    import json

    from lisan.agents.base import PromptAgent
    from lisan.providers.base import LLMResponse
    from lisan.tools import execution_tools

    agent = PromptAgent(vault=tmp_path, config={"context": {"provider_input_chars": 90000, "reserve_chars": 12000}})
    tools = execution_tools.TOOLS
    monkeypatch.setattr(agent, "prompt", lambda: "fixed")
    calls = []
    sent = []

    def complete(prompt, **kwargs):
        sent.append(prompt)
        text = 'done' if len(sent) > 1 else '{"tool":"search_memory","args":{"query":"synthetic"}}'
        return LLMResponse(text, "fake", "fake")

    def lookup(*args, **kwargs):
        calls.append(1)
        return RetrievalPacket("Search", tuple(
            RetrievalBlock("## Evidence", f"complete-{i} " + "T"*900, i) for i in range(18)
        ), "## Active Contradictions\nUnresolved")

    monkeypatch.setattr(execution_tools, "assemble_context", lookup)
    monkeypatch.setattr(agent.llm, "complete", complete)
    packet = RetrievalPacket("frame", (RetrievalBlock("notes", "A"*18000, 1),), "Required conflict")
    history = "H"*24000
    before = agent.render_input("now", available_tools=json.dumps(tools, indent=2),
                                retrieved_context=packet, conversation=history)
    padding = 76662 - (len(before)-len(str(packet))) - len("\n\nEXTRA:\n")
    assert padding > 0
    result = agent.complete_with_tools(
        "now", tools=tools, retrieved_context=packet, conversation=history, extra="P"*padding,
        tool_handlers={"search_memory": lambda query: execution_tools.search_memory(query, vault=tmp_path)},
    )
    assert result.text == "done" and calls == [1]
    assert len(sent) == 2 and all(len(p) <= 78000 for p in sent)
    assert all(history in p and "Required conflict" in p for p in sent)
    assert "complete-0" in sent[1] and "Unresolved" in sent[1] and "next_cursor" in sent[1]


def test_memory_pages_detect_changed_records_and_preserve_contradictions(tmp_path, monkeypatch):
    from lisan.tools import execution_tools

    records = [RetrievalBlock("notes", f"block-{i} " + "R"*1800, i) for i in range(3)]
    monkeypatch.setattr(execution_tools, "assemble_context", lambda *a, **kw: RetrievalPacket(
        "frame", tuple(records), "## Active Contradictions\nPending"))
    first = execution_tools.search_memory("test", vault=tmp_path)
    cursor = first.split("next_cursor=")[1].split()[0]
    second = execution_tools.search_memory("test", vault=tmp_path, cursor=cursor)
    assert all(len(page) <= 4096 and "Pending" in page for page in (first, second))
    assert "block-2" in second and "block-2" not in first
    records.reverse()
    assert "changed" in execution_tools.search_memory("test", vault=tmp_path, cursor=cursor)


def test_history_pressure_and_unknown_effect(tmp_path, monkeypatch):
    from lisan.agents.base import PromptAgent
    from lisan.agents.conversation import ConversationAgent
    from lisan.providers.base import LLMResponse

    agent = PromptAgent(vault=tmp_path, config={"context": {"provider_input_chars": 79000, "reserve_chars": 1000}})
    monkeypatch.setattr(agent, "prompt", lambda: "Do not replay an uncertain delivery")
    seen = []
    effects = []
    retrieved = "R"*18000
    framing = len(agent.render_input("query", conversation="", retrieved_context=retrieved)) - len(retrieved)

    def complete(prompt, **kwargs):
        seen.append(prompt)
        text = '{"tool":"mock_page","args":{}}' if len(seen) == 1 else '{"answer":"done"}'
        return LLMResponse(text, "fake", "fake")

    monkeypatch.setattr(agent.llm, "complete", complete)
    result = agent.complete_with_tools(
        "query", conversation="H"*(76662-framing), retrieved_context=retrieved,
        tool_handlers={"mock_page": lambda: effects.append(1) or "P"*2000}, max_iterations=30,
    )
    assert effects == [1] and len(seen) == 2
    assert result.data == {"answer": "done"}
    assert all(len(p) <= 78000 and "Do not replay" in p and "INPUT:\nquery" in p for p in seen)

    def send(**kw):
        effects.append(2)
        raise TimeoutError("lost acknowledgment")

    agent = ConversationAgent(vault=tmp_path, config={"conversation": {}})
    wrapped = agent._once_per_turn({"send": send})
    with pytest.raises(TimeoutError):
        wrapped["send"](a=1, b=2)
    assert "unknown" in wrapped["send"](b=2, a=1)
    assert effects == [1, 2]
