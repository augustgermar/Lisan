from contextlib import nullcontext

import pytest

from lisan.tools import chat, jobs, plans, scheduler, self_episodes, wake
from lisan.tools.rebuild_index import ensure_index_schema, open_index_connection


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    vault, db = tmp_path / "vault", tmp_path / "test.sqlite"
    vault.mkdir()
    conn = open_index_connection(db)
    try:
        ensure_index_schema(conn)
        conn.commit()
    finally:
        conn.close()
    notices = []
    monkeypatch.setattr(wake, "hold_awake", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(scheduler, "current_send_fn", lambda: lambda text, cid: notices.append(text))
    monkeypatch.setattr("lisan.tools.escalation._notify_owner", lambda text, **kw: notices.append(text) or True)
    return vault, db, notices


def failed_turn(**kwargs):
    return {"response": "nonempty diagnostic", "error": "budget",
            "provider_failure": True, "provider_error_type": "ProviderError"}


def test_failed_generation_is_not_a_completed_task(isolated, monkeypatch):
    vault, db, notices = isolated
    monkeypatch.setattr(chat, "_process_chat_turn", failed_turn)
    key = jobs.enqueue_job("task.prompt", {"prompt": "test"}, db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db, max_jobs=1)
    row = jobs.get_job(key, db_path=db)
    events = [e.outcome for e in self_episodes.job_events(db) if e.event_id == f"job-{key}"]
    assert (row["status"], events) == ("failed", ["failed"])


def test_failed_generation_does_not_advance_plan(isolated, monkeypatch):
    vault, db, notices = isolated
    monkeypatch.setattr(chat, "_process_chat_turn", failed_turn)
    _, ok = plans._execute_step(
        {"kind": "prompt", "description": "test"},
        {"goal": "test", "plan_id": "p"},
        vault=vault, db_path=db, provider=None, model=None, config={})
    assert not ok



@pytest.mark.parametrize(
    ("result", "code"),
    [
        ({"error": "no answer", "response": "readable diagnostic"}, "generation_error"),
        ({"response": " \n "}, "empty_response"),
        ({"provider_failure": True, "reason_code": "prompt_budget_exceeded",
          "round_number": 2, "tool_dispatched": True}, "prompt_budget_exceeded"),
    ],
)
def test_generation_failure_has_one_notice_and_one_held_successor(isolated, monkeypatch, result, code):
    vault, db, notices = isolated
    monkeypatch.setattr(chat, "_process_chat_turn", lambda **kwargs: result)
    key = jobs.enqueue_job("task.prompt", {"prompt": "test"}, recurrence="every:1h", db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db, max_jobs=1)
    row = jobs.get_job(key, db_path=db)
    assert row["status"] == "failed"
    assert row["result"]["reason_code"] == code
    assert row["result"]["delivery_status"] == "not_attempted"
    assert row["result"]["failure_notice_status"] == "acknowledged"
    assert row["result"]["effects_status"] == "unknown"
    assert len(notices) == 1 and "won't replay" in notices[0]
    assert not jobs.list_jobs(status="queued", db_path=db)
    pending = jobs.list_jobs(status="held", db_path=db)
    assert len(pending) == 1
    assert pending[0]["recurrence"] == "every:1h"
    assert scheduler._parse_iso(pending[0]["scheduled_for"]) > scheduler._now_utc()
    assert not jobs.list_jobs(status="retry_wait", db_path=db)


def test_legacy_response_is_generated_and_delivered_without_claiming_effect(isolated, monkeypatch):
    vault, db, notices = isolated
    monkeypatch.setattr(chat, "_process_chat_turn", lambda **kwargs: {"response": "plain response"})
    key = jobs.enqueue_job("task.prompt", {"prompt": "test"}, db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db, max_jobs=1)
    row = jobs.get_job(key, db_path=db)
    assert row["status"] == "succeeded"
    assert row["result"]["generation_status"] == "generated"
    assert row["result"]["delivery_status"] == "acknowledged"
    assert len(notices) == 1 and "plain response" in notices[0]
    event = next(e for e in self_episodes.job_events(db) if e.event_id == f"job-{key}")
    assert "generated and delivered" in event.narration
    assert "carried out" not in event.narration


def test_delivery_timeout_retains_generation_and_never_replays(isolated, monkeypatch):
    vault, db, notices = isolated
    effects = []

    def generate(**kwargs):
        effects.append("invented tool call")
        return {"response": "retained result", "tool_calls": [{"tool": "invented"}]}

    def send(text, cid):
        notices.append(text)
        raise TimeoutError("acknowledgment lost")

    monkeypatch.setattr(chat, "_process_chat_turn", generate)
    monkeypatch.setattr(scheduler, "current_send_fn", lambda: send)
    key = jobs.enqueue_job("task.prompt", {"prompt": "test"}, db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db)
    row = jobs.get_job(key, db_path=db)
    assert row["status"] == "failed"
    assert row["result"]["generation_status"] == "generated"
    assert row["result"]["response"] == "retained result"
    assert row["result"]["delivery_status"] == "uncertain"
    assert row["result"]["effects_status"] == "unknown"
    # Another worker pass against the reopened database must not replay the effect.
    jobs.run_jobs_worker(vault=vault, db_path=db, max_jobs=1)
    assert jobs.get_job(key, db_path=db) == row
    assert len(notices) == len(effects) == len(jobs.list_jobs(db_path=db)) == 1


def test_plan_diagnostic_is_not_replayed_or_passed_to_next_step(isolated, monkeypatch):
    vault, db, notices = isolated
    calls = []
    monkeypatch.setattr(chat, "_process_chat_turn", lambda **kw: calls.append(kw["text"]) or failed_turn())
    monkeypatch.setattr(plans, "_report_to_memory", lambda *a, **kw: None)
    monkeypatch.setattr(plans, "_record_learning", lambda *a, **kw: None)
    plans.create_plan(goal="test", steps=[
        {"kind": "prompt", "description": "first", "retries": 2},
        {"kind": "prompt", "description": "must not run"},
    ], db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db)
    [row] = jobs.list_jobs(db_path=db)
    assert row["status"] == "failed"
    assert [s["status"] for s in row["payload"]["steps"]] == ["failed", "skipped"]
    assert row["result"]["reason_code"] == "provider_failure"
    assert len(calls) == len(notices) == 1
    assert "nonempty diagnostic" not in notices[0]
    assert [e.outcome for e in self_episodes.job_events(db)] == ["failed"]


def test_cancellation_wins_against_failing_prompt(isolated, monkeypatch):
    vault, db, notices = isolated
    key = jobs.enqueue_job("task.prompt", {"prompt": "test"}, recurrence="every:1h", db_path=db)

    def generate(**kwargs):
        jobs.cancel_job(key, db_path=db)
        return failed_turn()

    monkeypatch.setattr(chat, "_process_chat_turn", generate)
    jobs.run_jobs_worker(vault=vault, db_path=db)
    assert jobs.get_job(key, db_path=db)["status"] == "canceled"
    assert not notices and not self_episodes.job_events(db)
    assert len(jobs.list_jobs(db_path=db)) == 1



def test_plan_failure_after_tool_execution_is_not_replayed(isolated, monkeypatch):
    vault, db, notices = isolated
    calls = []
    monkeypatch.setattr(chat, "_process_chat_turn", lambda **kw: calls.append(kw["text"]) or {"response": "done"})
    monkeypatch.setattr(plans, "_report_to_memory", lambda *a, **kw: None)
    monkeypatch.setattr(plans, "_record_learning", lambda *a, **kw: None)
    monkeypatch.setattr("lisan.tools.run_ledger.finish_run", lambda *a, **kw: (_ for _ in ()).throw(OSError("ledger failure")))
    monkeypatch.setattr(scheduler, "_deliver_owner_message", lambda text, **kw: notices.append(text))
    plans.create_plan(goal="fixture", steps=[{"kind": "prompt", "description": "work"}], db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db)
    [row] = jobs.list_jobs(db_path=db)
    assert row["status"] == "failed"
    assert len(calls) == len(notices) == 1
    assert "Plan failed" in notices[0]



def test_empty_live_chat_path_does_not_retry_or_write_a_fake_answer(isolated, monkeypatch):
    from lisan.agents.conversation import ConversationAgent
    from lisan.tools.narrative_state import conversation_history

    vault, db, notices = isolated
    calls = []

    def generate(self, *args, **kwargs):
        assert kwargs["unattended"] is True
        calls.append("one attempt with an invented effect")
        self.last_tool_calls = [{"tool": "invented"}]
        return {"response": " "}

    monkeypatch.setattr(ConversationAgent, "run_json", generate)
    key = jobs.enqueue_job("task.prompt", {"prompt": "Explain why sleepy cats like warm windows."}, db_path=db)
    jobs.run_jobs_worker(vault=vault, db_path=db)
    row = jobs.get_job(key, db_path=db)
    assert row["status"] == "failed"
    assert row["result"]["reason_code"] == "empty_response"
    assert row["result"]["effects_status"] == "unknown"
    assert len(calls) == len(notices) == 1
    assert [turn["speaker"] for turn in conversation_history(vault, f"scheduled-{key}")] == ["USER"]


@pytest.mark.parametrize("after_tool", [False, True])
@pytest.mark.parametrize("budget", [False, True])
def test_provider_failure_preserves_dispatch_evidence(isolated, monkeypatch, after_tool, budget):
    from lisan.agents import conversation
    from lisan.providers.base import LLMResponse, ProviderError
    from lisan.tools import context_budget

    vault, db, _ = isolated
    effects = []
    agent = conversation.ConversationAgent(vault=vault, config={"conversation": {"max_tool_iterations": 3}})
    monkeypatch.setattr(conversation, "build_tool_handlers", lambda **kw: {
        "self_state": lambda: effects.append("attempt") or "mock result",
    })

    def complete(prompt, **kwargs):
        if after_tool and not effects:
            return LLMResponse(text='{"tool":"self_state","args":{}}', provider="fake", model="fake")
        raise ProviderError("synthetic failure")

    if budget:
        original = context_budget.fit_provider_prompt

        def check(prompt, **kwargs):
            if not after_tool or effects:
                raise context_budget.PromptBudgetError("synthetic rejection", code="overhead")
            return original(prompt, **kwargs)

        monkeypatch.setattr("lisan.agents.base.fit_provider_prompt", check)
    monkeypatch.setattr(agent.llm, "complete", complete)
    with pytest.raises(ProviderError) as caught:
        agent.run_json("synthetic request", provider_error_mode="raise", unattended=True, db_path=db)
    assert len(effects) == int(after_tool)
    assert caught.value.tool_dispatched is after_tool
    assert caught.value.round_number == 1 + int(after_tool)
    if budget:
        assert caught.value.reason_code == "prompt_budget_exceeded"


@pytest.mark.parametrize("timeout", [True, False])
def test_reminder_never_replays_uncertain_delivery(isolated, monkeypatch, timeout):
    vault, db, notices = isolated

    def send(text, cid):
        notices.append(text)
        if timeout:
            raise TimeoutError("after acceptance")
        return False

    monkeypatch.setattr(scheduler, "current_send_fn", lambda: send)
    key = jobs.enqueue_job("task.reminder", {"message": "test"}, db_path=db)
    for _ in range(2):
        jobs.run_jobs_worker(vault=vault, db_path=db, max_jobs=1)
    row = jobs.get_job(key, db_path=db)
    assert row["status"] == "failed"
    assert row["result"]["delivery_status"] == "uncertain"
    assert len(notices) == 1


def test_reminder_crash_after_send_does_not_requeue(isolated):
    vault, db, notices = isolated
    key = jobs.enqueue_job("task.reminder", {"message": "test"}, db_path=db)
    claim = jobs.claim_next_job("first-worker", db_path=db)
    assert claim["id"] == key
    conn = open_index_connection(db)
    try:
        conn.execute("UPDATE jobs SET started_at = '2000-01-01T00:00:00Z' WHERE id = ?", (key,))
        conn.commit()
    finally:
        conn.close()
    jobs.reclaim_stale_running_jobs(db)
    jobs.run_jobs_worker(vault=vault, db_path=db, max_jobs=1)
    row = jobs.get_job(key, db_path=db)
    assert row["status"] == "failed" and "unknown" in row["error"]
    assert not notices
