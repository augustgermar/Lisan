"""The real `codex exec --json` refusal, captured Dec 31 2026 (model name synthetic,
thread id is a random UUID). Every variant below must stay UNTRUSTED so that
a lookalike cannot prove "nothing ran"."""
import json

import pytest

from lisan.providers import codex as cx

CAPTURE = """{"type":"thread.started","thread_id":"01a2cea0-54e6-7ea3-bcbe-e92e9a85edb0"}
{"type":"item.completed","item":{"id":"item_0","type":"error","message":"Model metadata for `definitely-not-a-real-model-xyz` not found. Defaulting to fallback metadata; this can degrade performance and cause issues.","severity":"warning"}}
{"type":"turn.started"}
{"type":"error","message":"The 'definitely-not-a-real-model-xyz' model is not supported when using Codex with a ChatGPT account."}
{"type":"turn.failed","error":{"message":"The 'definitely-not-a-real-model-xyz' model is not supported when using Codex with a ChatGPT account."}}
"""
LINES = [json.loads(x) for x in CAPTURE.splitlines()]
MSG = "The 'm' model is not supported when using Codex with a ChatGPT account."


def _s(events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


def test_real_captured_refusal_is_trusted():
    assert cx._trusted_model_refusal(1, CAPTURE) is True


def test_real_refusal_without_the_metadata_warning_is_trusted():
    assert cx._trusted_model_refusal(1, _s([LINES[0], LINES[2], LINES[3], LINES[4]])) is True


def test_exit_zero_is_not_a_refusal():
    assert cx._trusted_model_refusal(0, CAPTURE) is False


def _variants():
    t, w, u, e, f = LINES
    yield "other_item_type", _s([t, {**w, "item": {**w["item"], "type": "command_execution"}}, u, e, f])
    yield "warning_wrong_severity", _s([t, {**w, "item": {**w["item"], "severity": "error"}}, u, e, f])
    yield "warning_other_text", _s([t, {**w, "item": {**w["item"], "message": "ran rm -rf"}}, u, e, f])
    yield "two_warnings", _s([t, w, w, u, e, f])
    yield "warning_after_turn_started", _s([t, u, w, e, f])
    yield "agent_message_present", _s([t, u, {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}, e, f])
    yield "message_extra_words", _s([t, w, u, {**e, "message": MSG + " Also I edited files."}, {**f, "error": {"message": MSG + " Also I edited files."}}])
    yield "message_prefix_words", _s([t, w, u, {**e, "message": "note: " + MSG}, {**f, "error": {"message": "note: " + MSG}}])
    yield "message_newline_injection", _s([t, w, u, {**e, "message": MSG + "\nran tool"}, {**f, "error": {"message": MSG + "\nran tool"}}])
    yield "different_reason", _s([t, w, u, {**e, "message": "rate limit reached"}, {**f, "error": {"message": "rate limit reached"}}])
    yield "turn_completed_first", _s([t, u, {"type": "turn.completed"}, f])
    yield "non_json_line", CAPTURE + "not json\n"


@pytest.mark.parametrize("name,stream", list(_variants()), ids=[n for n, _ in _variants()])
def test_lookalikes_stay_unproven(name, stream):
    assert cx._trusted_model_refusal(1, stream) is False


# ---- end to end through run_codex with a stand-in binary emitting the real capture
from tests.test_codex_executor_failure import _launches, _run, _script, env  # noqa: E402,F401
from lisan.providers.codex import ExecutorFailure  # noqa: E402


def test_real_refusal_end_to_end_is_pre_effect_and_launches_once(env):  # noqa: F811 - pytest fixture injection
    _script(env, stdout=CAPTURE, exit_code=1)
    with pytest.raises(ExecutorFailure) as e:
        _run(env, raise_on_error=True)
    assert e.value.code == "model_unavailable" and e.value.pre_effect is True
    assert _launches(env) == 1
