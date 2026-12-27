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
