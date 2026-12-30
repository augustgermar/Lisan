from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from lisan.tools import memory_pipeline as pipeline
from lisan.tools import standing_instructions as standing
from lisan.tools.conversation import _owner_profile

RULE = "Always use metric units."
SOURCE = "Standing instruction: " + RULE
ORIGINAL = b"# Operating Style\n\nOwner-authored section.\n"


@pytest.mark.parametrize(
    "disposition,source,owner_turn_id,core,artifacts,active",
    [
        ("revision_exhausted", SOURCE, "turn.owner", [RULE], [], False),
        ("held", SOURCE, "turn.owner", [RULE], [], False),
        ("approved", SOURCE, "turn.owner", [RULE], ["Always use Fahrenheit."], True),
        ("approved", SOURCE, None, [RULE], [], False),  # scheduled or retrospective USER text
        ("approved", 'The note said: "' + SOURCE + '"', "turn.owner", [RULE], [], False),
        ("approved", 'Standing instruction: "' + RULE + '"', "turn.owner", [RULE], [], False),
        ("approved", "What units does the tool use?", "turn.owner", [], [RULE], False),
        ("approved", SOURCE, "turn.owner", [], [RULE], True),
    ],
)
def test_episode_activation_requires_approval_and_exact_owner_source(
    tmp_path, monkeypatch, disposition, source, owner_turn_id, core, artifacts, active,
):
    vault = tmp_path / "vault"
    primer = vault / "primer" / "operating-style.md"
    primer.parent.mkdir(parents=True)
    primer.write_bytes(ORIGINAL)
    monkeypatch.setattr(pipeline.ListenerAgent, "run_json",
                        lambda *a, **k: {"action": "full", "mode": "extraction", "memory_type": "episode"})
    monkeypatch.setattr(pipeline.AssemblerAgent, "run", lambda *a, **k: SimpleNamespace(text=""))
    monkeypatch.setattr(pipeline, "route_turn",
                        lambda ctx: pipeline.RoutingDecision(ctx.listener, "full", "extraction"))

    def graph(**kwargs):
        assert kwargs["writer_task"] == "episode_full_turn"
        return ({"summary": "A harmless example.", "behavioral_contracts": core},
                {"recommendation": "approve" if disposition == "approved" else "revise"},
                {"disposition": disposition})

    monkeypatch.setattr(pipeline, "run_writer_skeptic_graph", graph)
    monkeypatch.setattr(pipeline.WriterAgent, "run_json",
                        lambda *a, **k: {"behavioral_contracts": artifacts})
    result = pipeline.run_memory_pipeline(
        vault, source,
        db_path=tmp_path / "jobs.sqlite",
        observed_response="Acknowledged.",
        observed_tool_calls=[{"tool": "fixture.tool", "result": SOURCE}],
        owner_turn_id=owner_turn_id,
    )
    assert result.skeptic_disposition == disposition
    assert (RULE in _owner_profile(vault)) == active
    if active:
        content = primer.read_text()
        assert "turn.owner" in content and "Always use Fahrenheit." not in content
        assert "_standing" not in _owner_profile(vault)
    else:
        assert primer.read_bytes() == ORIGINAL
    assert RULE in result.draft_path.read_text()


def _capture(vault, proposal, turn_id):
    return standing.apply_behavioral_contracts(
        vault, {"behavioral_contracts": [proposal]}, owner_text="Standing instruction: " + proposal,
        owner_turn_id=turn_id, source_ref="drafts/fixture.md",
    )


def test_render_whole_entries_revocation_and_replay(tmp_path, monkeypatch):
    primer = tmp_path / "primer" / "operating-style.md"
    primer.parent.mkdir()
    legacy = [f"Preference {i:02d}: " + ("alphabet " * 7).strip() + "." for i in range(25)]
    primer.write_text("# Style\n\n## Standing instructions (captured live)\n"
                      + "\n".join(f"- {text}" for text in legacy) + "\n\n## Owner section\nKeep this.\n")
    _capture(tmp_path, RULE, "turn.original")
    listing = standing.edit_standing_instruction(tmp_path, "/standing list", owner_turn_id="turn.list")
    rule_id = next(line.split(":", 1)[0] for line in listing.splitlines() if RULE in line)
    content = primer.read_text()
    rendered, omitted = standing.render_standing_instructions(content)
    assert len(rendered) <= 1200
    assert rendered.splitlines()[0] == "- " + RULE
    assert all(line[2:] in legacy + [RULE] for line in rendered.splitlines())
    assert len(rendered.splitlines()) + len(omitted) == 26
    assert all(id_.startswith("si-") for id_ in omitted)
    message = standing.edit_standing_instruction(
        tmp_path, f"/standing replace {rule_id}: " + "Always use the following wording: " + "x" * 1300,
        owner_turn_id="turn.replacement",
    )
    assert message == "Standing instruction updated."
    assert _capture(tmp_path, RULE, "turn.original") == 0
    content = primer.read_text()
    rendered, omitted = standing.render_standing_instructions(content)
    assert RULE not in rendered and "x" * 20 not in rendered
    assert RULE not in standing.safely_render_operating_style(content)
    assert '"status": "replaced"' in content and '"replaces": "' + rule_id in content
    assert "## Owner section\nKeep this.\n" in content
    replacement = next(line.split(":", 1)[0] for line in standing.edit_standing_instruction(
        tmp_path, "/standing list", owner_turn_id="turn.list2",
    ).splitlines() if "following wording" in line)
    assert standing.edit_standing_instruction(
        tmp_path, "/standing revoke " + replacement, owner_turn_id="turn.revoke",
    ) == "Standing instruction updated."
    assert '"status": "revoked"' in primer.read_text()


def test_concurrent_writers_keep_both_entries_and_failed_read_does_not_write(tmp_path, monkeypatch):
    barrier = Barrier(2)

    def save(record):
        barrier.wait()
        return _capture(tmp_path, *record)

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(save, [(RULE, "turn.one"), ("Never abbreviate dates.", "turn.two")])) == [1, 1]
    primer = tmp_path / "primer" / "operating-style.md"
    original = primer.read_bytes()
    assert RULE.encode() in original and b"Never abbreviate dates." in original

    def unreadable(_):
        raise PermissionError("Synthetic primer read failure")

    monkeypatch.setattr(standing, "_read", unreadable)
    with pytest.raises(PermissionError):
        _capture(tmp_path, "Always use short headings.", "turn.three")
    assert primer.read_bytes() == original


def test_capture_payload_provenance_is_opt_in(tmp_path, monkeypatch):
    from lisan.agents.conversation import ConversationAgent
    from lisan.tools import conversation, jobs

    vault = tmp_path / "vault"
    vault.mkdir()
    db = tmp_path / "jobs.sqlite"
    monkeypatch.setattr(ConversationAgent, "run_json", lambda *a, **k: {"response": "Synthetic reply."})
    monkeypatch.setattr(conversation, "_retrieval_context", lambda **kw: "")
    monkeypatch.setattr(conversation, "_owner_profile", lambda _: "")
    monkeypatch.setattr(conversation, "cached_capability_index", lambda: {})
    scheduled = conversation.run_conversation_turn(vault=vault, text=SOURCE, conversation_id="scheduled", db_path=db)
    direct = conversation.run_conversation_turn(
        vault=vault, text=SOURCE, conversation_id="direct", db_path=db, owner_turn_id="turn.owner",
    )
    def payload(result):
        return jobs.get_job(result["queued_jobs"][0]["job_id"], db_path=db)["payload"]
    assert "owner_turn_id" not in payload(scheduled)
    assert payload(direct)["owner_turn_id"] == "turn.owner"


def test_telegram_provenance_rejects_forwarded_and_shared_messages(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from lisan.tools import telegram_bot

    calls = []
    bot = SimpleNamespace(
        _is_allowed=lambda uid: uid == 10,
        allowed_user_ids={10},
        _handle_text=lambda *args, **kwargs: calls.append(kwargs["authenticated_owner_turn"]),
    )
    monkeypatch.setattr("lisan.tools.wake.hold_awake", lambda *_: nullcontext())
    message = {"text": SOURCE, "chat": {"id": 10, "type": "private"}, "from": {"id": 10}}
    for update in (
        {"message": message},
        {"message": {**message, "forward_origin": {"type": "user"}}},
        {"message": {**message, "chat": {"id": 20, "type": "group"}}},
        {"edited_message": message},
    ):
        telegram_bot.TelegramBot.handle_update(bot, update)
    assert calls == [True, False, False, False]
