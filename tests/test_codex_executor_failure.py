"""LAS-018 (revise): a failed `codex exec` is an allowlisted code with a fixed
explanation, never executor output; only a trusted structured refusal is
pre-effect; the worker never replays; oversize input never launches.

Synthetic only: a stand-in `codex` script, temp HOME/vault/DB, no network,
LISAN_NO_OUTBOUND=1. Each test is written so it can fail (see the receipt's
before/after table, run against the unmodified 515e67d tree).
"""

from __future__ import annotations

import json
import stat
import types

import pytest

from lisan.config import load_config
from lisan.tools import execution_tools as ex

MARK = "SYNTH-MARKER-4f9c1e"  # appears only in executor output / prompt
MARK2 = "SYNTH-OTHER-MARKER-77b0aa"
CONTEXT = "SYNTH-RETRIEVED-VAULT-CONTEXT-" + MARK

ALLOWLIST = {
    "model_unavailable",
    "prompt_too_large",
    "authority_refused",
    "binary_unlaunchable",
    "exec_timeout",
    "exec_failed_unknown",
    "executor_error",
}

# Behaviour is chosen by files the test writes: FAKE_STDOUT / FAKE_STDERR are
# emitted verbatim, FAKE_ECHO=1 echoes the whole prompt to stderr first.
FAKE = """#!/bin/bash
cat > "$FAKE_LOG.stdin"
printf '%s\\n' "$*" >> "$FAKE_LOG.args"
[ -n "$FAKE_ECHO" ] && { cat "$FAKE_LOG.stdin" >&2; echo >&2; }
[ -f "$FAKE_LOG.stderr" ] && cat "$FAKE_LOG.stderr" >&2
[ -f "$FAKE_LOG.stdout" ] && cat "$FAKE_LOG.stdout"
exit "${FAKE_EXIT:-0}"
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    fake = tmp_path / "fake_codex.sh"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("CODEX_BIN", str(fake))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "fake"))
    monkeypatch.setenv("LISAN_NO_OUTBOUND", "1")
    monkeypatch.delenv("FAKE_ECHO", raising=False)
    vault = tmp_path / "vault"
    vault.mkdir()
    import lisan.tools.authority as au

    monkeypatch.setattr(au, "rule", lambda *a, **k: types.SimpleNamespace(allowed=True, rule="", reasons=[]))
    monkeypatch.setattr(ex, "assemble_context", lambda *a, **k: "# Assembled Context\n" + CONTEXT)
    cfg = load_config()
    return types.SimpleNamespace(vault=vault, cfg=cfg, db=tmp_path / "t.db", tmp=tmp_path, mp=monkeypatch)


def _script(env, *, stdout="", stderr="", exit_code=1, echo=False):
    (env.tmp / "fake.stdout").write_text(stdout)
    (env.tmp / "fake.stderr").write_text(stderr)
    env.mp.setenv("FAKE_EXIT", str(exit_code))
    if echo:
        env.mp.setenv("FAKE_ECHO", "1")


def _launches(env) -> int:
    path = env.tmp / "fake.args"
    return len(path.read_text().splitlines()) if path.exists() else 0


def _run(env, **kw):
    return ex.run_codex("write a note", vault=env.vault, config=env.cfg, db_path=env.db, **kw)


def _everything_written(env) -> str:
    """All text the system persisted under the temp tree (logs, vault, DB bytes)."""
    chunks = []
    for path in env.tmp.rglob("*"):
        if path.is_file() and path.name not in {"fake.stdin", "fake.stdout", "fake.stderr", "fake_codex.sh"}:
            try:
                chunks.append(path.read_bytes().decode("utf-8", "replace"))
            except OSError:
                pass
    return "\n".join(chunks)


def _events(*events) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


REFUSAL_MSG = (
    'unexpected status 400 Bad Request: {"error":{"code":"model_not_found","message":'
    '"The model gpt-x does not exist or you do not have access to it."}}'
)
REAL_SHAPED_REFUSAL = _events(
    {"type": "thread.started", "thread_id": "t-1"},
    {"type": "turn.started"},
    {"type": "error", "message": REFUSAL_MSG},
    {"type": "turn.failed", "error": {"message": REFUSAL_MSG}},
)


# ------------------------------------------------------------------ R1 no leak
LEAK_SCENARIOS = {
    "plain_stderr_tail": dict(stderr=f"warning: something\nfailed: {MARK}\n"),
    "error_line_before_another_error": dict(stderr=f"ERROR: first {MARK}\nERROR: second {MARK2}\n"),
    "stdout_alone": dict(stdout=f"{MARK} printed on stdout only\n"),
    "large_echoed_input": dict(echo=True, stderr=f"ERROR: final line {MARK2}\n"),
}


@pytest.mark.parametrize("name", sorted(LEAK_SCENARIOS))
def test_no_executor_text_in_response_result_log_or_delivery(env, name):
    _script(env, **LEAK_SCENARIOS[name])
    from lisan.tools.scheduler import run_task_job

    # chat/tool path: text handed back to the model
    text = _run(env)
    assert all(m not in text for m in (MARK, MARK2, CONTEXT)), name
    assert text.startswith("[") and text[1 : text.index("]")] in ALLOWLIST

    # scheduled path: the exception that becomes the stored job error
    sent = []
    with pytest.raises(Exception) as err:
        run_task_job(
            {"job_type": "task.run_codex", "payload": {"task": "write a note"}},
            vault=env.vault,
            db_path=env.db,
            config=env.cfg,
            send_fn=lambda *a, **k: sent.append(a),
        )
    rendered = repr(err.value) + str(err.value) + repr(getattr(err.value, "__cause__", None)) + str(sent)
    assert all(m not in rendered for m in (MARK, MARK2, CONTEXT)), name
    assert not sent, "a failure must not deliver a success-shaped message"
    # logs / any persisted file
    assert all(m not in _everything_written(env) for m in (MARK, MARK2, CONTEXT)), name


def test_progress_feed_does_not_carry_stderr_echo(env):
    from lisan.tools.tracing import reset_progress_listener, set_progress_listener

    _script(env, echo=True, stderr=f"ERROR: tail {MARK2}\n")
    events = []
    token = set_progress_listener(events.append)
    try:
        _run(env)
    finally:
        reset_progress_listener(token)
    assert events, "listener path should have produced progress events"
    blob = json.dumps(events)
    assert MARK not in blob and MARK2 not in blob and CONTEXT not in blob


def test_codes_are_allowlisted_and_messages_fixed(env):
    from lisan.providers.codex import EXECUTOR_FAILURES, ExecutorFailure

    assert set(EXECUTOR_FAILURES) == ALLOWLIST
    assert str(ExecutorFailure("not-in-the-list")).startswith("[executor_error]")
    one = str(ExecutorFailure("exec_failed_unknown"))
    assert one == str(ExecutorFailure("exec_failed_unknown", chars=5))  # counts never enter the text


# ------------------------------------------------- R2 pre-effect is proof-based
def _classify(env, **script):
    _script(env, **script)
    with pytest.raises(Exception) as err:
        _run(env, raise_on_error=True)
    return err.value


def test_real_shaped_structured_refusal_is_pre_effect(env):
    exc = _classify(env, stdout=REAL_SHAPED_REFUSAL)
    assert exc.code == "model_unavailable" and exc.pre_effect is True and exc.hold is False
    assert _launches(env) == 1


def test_spoofed_stderr_text_is_not_pre_effect(env):
    """The copied-ERROR-line case: stderr says model_not_found, then the stream drops."""
    exc = _classify(
        env, echo=True, stderr=f'ERROR: {{"error":{{"code":"model_not_found"}}}}\nERROR: stream disconnected {MARK}\n'
    )
    assert exc.code == "exec_failed_unknown" and exc.pre_effect is False and exc.hold is True


def test_refusal_text_in_plain_stdout_is_not_pre_effect(env):
    exc = _classify(env, stdout="ERROR: model_not_found\nERROR: connection closed by peer\n")
    assert exc.code == "exec_failed_unknown" and exc.pre_effect is False


def test_refusal_followed_by_a_disconnect_event_is_not_pre_effect(env):
    stream = _events(
        {"type": "turn.started"},
        {"type": "error", "message": REFUSAL_MSG},
        {"type": "error", "message": "stream disconnected before completion"},
    )
    assert _classify(env, stdout=stream).code == "exec_failed_unknown"


def test_malformed_event_output_is_not_pre_effect(env):
    stream = REAL_SHAPED_REFUSAL + '{"type":"item.started","item":{"type":"comm'  # truncated line
    assert _classify(env, stdout=stream).pre_effect is False


def test_any_execution_event_defeats_the_proof(env):
    for extra in (
        {"type": "item.started", "item": {"type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "model_not_found"}},
        {"type": "turn.completed", "usage": {}},
        {"type": "something.new"},
    ):
        stream = _events({"type": "turn.started"}, extra, {"type": "turn.failed", "error": {"message": REFUSAL_MSG}})
        assert _classify(env, stdout=stream).pre_effect is False, extra


def test_refusal_text_inside_item_content_cannot_spoof(env):
    stream = _events(
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": '{"type":"error","message":"model_not_found"}'},
        },
    )
    assert _classify(env, stdout=stream).pre_effect is False


def test_exit_zero_is_never_a_refusal(env):
    from lisan.providers.codex import _trusted_model_refusal

    assert _trusted_model_refusal(0, REAL_SHAPED_REFUSAL) is False


def test_success_with_event_stream_still_returns_the_reply(env):
    stream = _events(
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "all done"}},
        {"type": "turn.completed", "usage": {}},
    )
    _script(env, stdout=stream, exit_code=0)
    assert _run(env) == "all done"


def test_success_with_plain_stdout_unchanged(env):
    _script(env, stdout="done\n", exit_code=0)
    assert _run(env) == "done"


# --------------------------------------------- R3 worker disposition + restart
@pytest.fixture()
def worker(env):
    from lisan.tools import escalation, scheduler

    notes, delivered = [], []
    env.mp.setattr(escalation, "_notify_owner", lambda text, **k: notes.append(text) or True)
    env.mp.setattr(scheduler, "current_send_fn", lambda: lambda text, cid: delivered.append(text))
    env.mp.setenv("HOME", str(env.tmp / "home"))
    env.notes, env.delivered = notes, delivered
    return env


def _enqueue(env, *, recurrence=None):
    from lisan.tools.jobs import enqueue_job

    return enqueue_job("task.run_codex", {"task": "write a note"}, db_path=env.db, recurrence=recurrence)


def _drain(env):
    from lisan.tools.jobs import run_jobs_worker

    return run_jobs_worker(vault=env.vault, db_path=env.db, max_jobs=10)


def _jobs(env):
    from lisan.tools.jobs import list_jobs

    return list_jobs(limit=50, db_path=env.db)


def test_confirmed_refusal_is_one_attempt_no_retry_no_success_across_restart(worker):
    env = worker
    _script(env, stdout=REAL_SHAPED_REFUSAL)
    job_id = _enqueue(env)
    first = _drain(env)
    assert first["success_count"] == 0 and first["failure_count"] == 1
    (job,) = [j for j in _jobs(env) if j["id"] == job_id]
    assert job["status"] == "failed" and int(job["attempts"]) == 1
    assert "[model_unavailable]" in str(job["error"]) and MARK not in str(job["error"])
    assert _launches(env) == 1
    assert env.delivered == [], "no success notification"
    assert len(env.notes) == 1 and "model_unavailable" in env.notes[0] and "won't replay" in env.notes[0]
    # restart: a fresh worker pass, stale reclaim included, must not launch again
    again = _drain(env)
    assert again["processed_count"] == 0 and _launches(env) == 1
    assert len(env.notes) == 1, "no second page, no investigation, no second-chance job"
    assert [j for j in _jobs(env) if j["status"] in {"queued", "retry_wait", "running"}] == []


def test_unknown_effect_is_held_surfaced_and_never_replayed_across_restart(worker):
    env = worker
    _script(env, echo=True, stderr=f"ERROR: stream disconnected {MARK}\n")
    job_id = _enqueue(env, recurrence="every:1h")
    _drain(env)
    (job,) = [j for j in _jobs(env) if j["id"] == job_id]
    assert job["status"] == "failed" and int(job["attempts"]) == 1
    assert "[exec_failed_unknown]" in str(job["error"])
    assert _launches(env) == 1 and env.delivered == []
    assert len(env.notes) == 1 and "may be unknown" in env.notes[0] and MARK not in env.notes[0]
    [slot] = [j for j in _jobs(env) if j["id"] != job_id]
    assert slot["status"] == "held" and slot["predecessor_id"] == job_id
    _drain(env)
    _drain(env)
    assert _launches(env) == 1 and len(env.notes) == 1


def test_a_worker_that_died_mid_run_is_not_rerun(worker):
    from lisan.tools.jobs import _connect, claim_next_job, reclaim_stale_running_jobs

    env = worker
    _script(env, stdout="done\n", exit_code=0)
    job_id = _enqueue(env)
    claim_next_job("dead-worker", db_path=env.db)  # claimed, then the worker "dies"
    conn = _connect(env.db)
    conn.execute("UPDATE jobs SET started_at = '2020-01-01T00:00:00Z' WHERE id = ?", (job_id,))
    conn.commit()
    conn.close()
    assert reclaim_stale_running_jobs(env.db) == 0
    _drain(env)
    assert _launches(env) == 0
    (job,) = [j for j in _jobs(env) if j["id"] == job_id]
    assert job["status"] == "failed" and "not re-run" in str(job["error"])


def test_recurring_series_continues_after_a_confirmed_refusal(worker):
    env = worker
    _script(env, stdout=REAL_SHAPED_REFUSAL)
    job_id = _enqueue(env, recurrence="every:1h")
    _drain(env)
    queued = [j for j in _jobs(env) if j["id"] != job_id and j["status"] == "queued"]
    assert len(queued) == 1 and _launches(env) == 1  # future occurrence, not run now


def test_success_path_still_succeeds_and_delivers_once(worker):
    env = worker
    _script(env, stdout="done\n", exit_code=0)
    _enqueue(env)
    out = _drain(env)
    assert out["success_count"] == 1 and _launches(env) == 1
    assert len(env.delivered) == 1 and "done" in env.delivered[0]


def test_authority_refusal_fails_a_scheduled_task_visibly(worker):
    env = worker
    import lisan.tools.authority as au

    env.mp.setattr(au, "rule", lambda *a, **k: types.SimpleNamespace(allowed=False, rule="no-run", reasons=["x"]))
    _enqueue(env)
    out = _drain(env)
    assert out["success_count"] == 0 and out["failure_count"] == 1
    assert _launches(env) == 0 and env.delivered == []


# ------------------------------------------------------- R4 input preflight
def _measure(env):
    """chars/bytes of the exact stdin the executor receives, via a permissive run."""
    _script(env, stdout="ok\n", exit_code=0)
    _run(env)
    raw = (env.tmp / "fake.stdin").read_bytes()
    (env.tmp / "fake.args").unlink()
    return len(raw.decode("utf-8")), len(raw)


def test_input_limit_below_at_above_in_chars(env):
    chars, _ = _measure(env)
    for limit, should_run in ((chars + 1, True), (chars, True), (chars - 1, False)):
        env.cfg["context"]["provider_input_chars"] = limit
        before = _launches(env)
        _script(env, stdout="ok\n", exit_code=0)
        if should_run:
            assert _run(env) == "ok"
            assert _launches(env) == before + 1
        else:
            with pytest.raises(Exception) as err:
                _run(env, raise_on_error=True)
            assert err.value.code == "prompt_too_large" and err.value.pre_effect is True
            assert _launches(env) == before, "zero subprocess launches on rejection"


def test_multibyte_input_counts_chars_and_bytes_separately(env):
    env.mp.setattr(ex, "assemble_context", lambda *a, **k: "# Assembled Context\n" + "é" * 3000)
    chars, nbytes = _measure(env)
    assert nbytes > chars + 2900  # é is 2 bytes in UTF-8
    env.cfg["context"]["provider_input_chars"] = chars  # exactly at the char limit: allowed
    _script(env, stdout="ok\n", exit_code=0)
    assert _run(env) == "ok"
    n = _launches(env)
    env.cfg["providers"]["codex"]["max_input_bytes"] = nbytes - 1  # one byte over a byte limit
    with pytest.raises(Exception) as err:
        _run(env, raise_on_error=True)
    assert err.value.code == "prompt_too_large"
    assert err.value.counts == {"chars": chars, "bytes": nbytes, "limit_chars": chars, "limit_bytes": nbytes - 1}
    assert _launches(env) == n
    env.cfg["providers"]["codex"]["max_input_bytes"] = nbytes  # exactly at the byte limit: allowed
    assert _run(env) == "ok"


def test_oversize_is_refused_whole_never_truncated(env):
    chars, _ = _measure(env)
    env.cfg["context"]["provider_input_chars"] = chars - 5
    with pytest.raises(Exception):
        _run(env, raise_on_error=True)
    assert _launches(env) == 0  # nothing, not a shortened prompt, was sent
    env.cfg["context"]["provider_input_chars"] = chars
    _script(env, stdout="ok\n", exit_code=0)
    _run(env)
    sent = (env.tmp / "fake.stdin").read_text()
    assert "write a note" in sent and CONTEXT in sent  # whole prompt intact when it fits


def test_schema_instruction_counts_toward_the_limit(env):
    from lisan.providers.codex import CodexClient, ExecutorFailure

    cfg = load_config()
    cfg["context"]["provider_input_chars"] = 400
    schema = {"type": "object", "properties": {"x": {"type": "string", "description": "d" * 300}}}
    with pytest.raises(ExecutorFailure) as err:
        CodexClient(cfg).complete("p" * 100, schema=schema)
    assert err.value.code == "prompt_too_large" and err.value.counts["chars"] > 400
    assert _launches(env) == 0


def test_prompt_size_is_separate_from_model_refusal(env):
    """Both causes are distinguishable by code: size is checked first, with no launch."""
    chars, _ = _measure(env)
    env.cfg["context"]["provider_input_chars"] = chars - 1
    _script(env, stdout=REAL_SHAPED_REFUSAL)
    with pytest.raises(Exception) as err:
        _run(env, raise_on_error=True)
    assert err.value.code == "prompt_too_large" and _launches(env) == 0


def test_free_text_inside_error_event_is_not_proof(env):
    stream = REAL_SHAPED_REFUSAL.replace("unexpected status 400 Bad Request:", "copied text: ")
    assert _classify(env, stdout=stream).hold


def test_progress_error_does_not_publish_prompt(env):
    from lisan.tools.tracing import reset_progress_listener, set_progress_listener

    stream = _events({"type": "error", "message": MARK}, {"type": "turn.failed", "error": {"message": MARK}})
    _script(env, stdout=stream)
    events = []
    token = set_progress_listener(events.append)
    try:
        _run(env)
    finally:
        reset_progress_listener(token)
    assert events and MARK not in json.dumps(events)


def test_exit_zero_with_failure_stream_is_never_delivered_as_text(env):
    _script(env, stdout=_events({"type": "turn.failed", "error": {"message": MARK}}), exit_code=0)
    text = _run(env)
    assert MARK not in text and "exec_failed_unknown" in text


def test_success_then_missing_delivery_holds_future_slot(worker):
    from lisan.tools import scheduler

    env = worker
    _script(env, stdout="complete", exit_code=0)
    env.mp.setattr(scheduler, "current_send_fn", lambda: lambda text, cid: False)
    key = _enqueue(env, recurrence="every:1h")
    _drain(env)
    _drain(env)
    [future] = [j for j in _jobs(env) if j["id"] != key]
    assert future["status"] == "held" and _launches(env) == 1
