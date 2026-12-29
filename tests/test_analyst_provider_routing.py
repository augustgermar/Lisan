"""Scheduled analyst scans must call the LLM via routing, not fallback.

Regression: provider=None used to mean deterministic fallback, so scheduled
analyst/self-analyst jobs succeeded without ever calling the analyst.
"""
from unittest.mock import MagicMock, patch

from lisan.tools import analyst_ops


def test_analyst_scan_default_provider_calls_llm(tmp_path):
    fake_agent = MagicMock()
    fake_agent.run_json.return_value = {"summary": "ok", "patterns": [], "notes": []}
    with patch.object(analyst_ops, "AnalystAgent", return_value=fake_agent), \
         patch.object(analyst_ops, "load_existing_patterns", return_value=[]), \
         patch.object(analyst_ops, "eligible_analyst_subjects", return_value=[]), \
         patch.object(analyst_ops, "build_analyst_bundle", return_value="bundle"):
        result = analyst_ops.run_analyst_scan(vault=tmp_path)
    fake_agent.run_json.assert_called_once()
    kwargs = fake_agent.run_json.call_args.kwargs
    assert kwargs["provider"] is None
    assert kwargs["provider_error_mode"] == "raise"
    fake_agent.fallback_output.assert_not_called()
    assert result.response["summary"] == "ok"


def test_review_pattern_default_provider_calls_skeptic(tmp_path):
    pattern_path = tmp_path / "pattern.md"
    pattern_path.write_text('---\n{"id": "pattern.x", "summary": "s"}\n---\nbody\n')
    fake_skeptic = MagicMock()
    fake_skeptic.run_json.return_value = {
        "approved": True, "approved_for_dreamer": True, "summary": "ok",
        "risk": "low", "recommended_action": "approve",
    }
    with patch.object(analyst_ops, "SkepticAgent", return_value=fake_skeptic):
        analyst_ops.review_pattern(tmp_path, pattern_path, {"hypothesis": "h"})
    fake_skeptic.run_json.assert_called_once()
    assert fake_skeptic.run_json.call_args.kwargs["provider_error_mode"] == "raise"
    fake_skeptic.fallback_output.assert_not_called()


def test_skeptic_failure_then_retry_reviews_persisted_pattern(tmp_path):
    """A pattern persisted before the Skeptic call raised must be reviewed
    on the next scan, not skipped as a conflict with itself forever."""
    import pytest

    pattern = {
        "hypothesis": "Work follow-ups get delayed when the manager is involved.",
        "pattern_type": "work_loop",
        "supporting_records": ["evidence.one", "evidence.two"],
        "counterexamples": ["One follow-up was sent on time."],
        "alternative_explanations": ["Workload spikes explain the delays."],
        "confidence": 0.5,
        "status": "candidate",
        "counterexample_search": {
            "performed": True,
            "search_terms": ["follow-up"],
            "result_summary": "Searched.",
            "counterexamples": ["One follow-up was sent on time."],
        },
    }
    fake_agent = MagicMock()
    fake_agent.run_json.return_value = {
        "summary": "ok", "patterns": [pattern], "notes": [],
    }
    fake_skeptic = MagicMock()
    fake_skeptic.run_json.side_effect = [
        RuntimeError("skeptic provider down"),
        {
            "approved": True, "approved_for_dreamer": False,
            "summary": "reviewed on retry", "risk": "low",
            "recommended_action": "approve",
        },
    ]
    # load_existing_patterns stays real: the retry must see the persisted
    # pattern on disk, which is exactly what used to make it skip review.
    with patch.object(analyst_ops, "AnalystAgent", return_value=fake_agent), \
         patch.object(analyst_ops, "SkepticAgent", return_value=fake_skeptic), \
         patch.object(analyst_ops, "eligible_analyst_subjects", return_value=[]), \
         patch.object(analyst_ops, "build_analyst_bundle", return_value="bundle"):
        with pytest.raises(RuntimeError, match="skeptic provider down"):
            analyst_ops.run_analyst_scan(vault=tmp_path)
        persisted = list((tmp_path / "patterns").glob("*.md"))
        assert len(persisted) == 1
        assert not list((tmp_path / "reviews").glob("*.md")) \
            if (tmp_path / "reviews").exists() else True

        result = analyst_ops.run_analyst_scan(vault=tmp_path)

    assert len(result.review_paths) == 1
    assert result.review_paths[0].exists()
    assert fake_skeptic.run_json.call_count == 2
