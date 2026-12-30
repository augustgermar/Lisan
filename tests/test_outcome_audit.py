from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from lisan.cli import main
from lisan.frontmatter import load_markdown, write_markdown
from lisan.tools.outcome_audit import audit_historical_prompt_outcomes
from lisan.tools.rebuild_index import ensure_index_schema
from lisan.tools.self_episodes import job_events, write_self_episode

_WARNING = "The local model provider failed before I could answer."
_PRIVATE = "Invented private marker PloverTumbledSeven"
_WHEN = "2026-07-01T08:00:00Z"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LISAN_TEST_RAW_RECORD_WRITES", "0")
    vault, db = tmp_path / "vault", tmp_path / "test.sqlite"
    vault.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        ensure_index_schema(conn)
        conn.commit()
    return vault, db


def _job(db, job_id, result, *, job_type="task.prompt", status="succeeded"):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            """INSERT INTO jobs (id, job_type, status, created_at, finished_at, payload_json, result_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (job_id, job_type, status, _WHEN, _WHEN, json.dumps({"prompt": _PRIVATE}),
             json.dumps(result)),
        )
        conn.commit()


def _episode(vault, db, job_id):
    event = next(e for e in job_events(db) if e.event_id == f"job-{job_id}")
    return write_self_episode(vault, event, db)


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_audit_join_by_exact_ref_and_proposals_do_not_mutate_or_expose_text(store, capsys):
    vault, db = store
    _job(db, "job.legacy", {"response": _WARNING + " " + _PRIVATE, "delivered": True})
    _job(db, "job.legacy-similar", {"response": "A normal result"})
    _job(db, "job.structured", {"generation_status": "failed", "tool_dispatched": False})
    _job(db, "job.failed", {"response": _WARNING}, status="failed")
    _job(db, "job.other", {"response": _WARNING}, job_type="plan.run")
    legacy = _episode(vault, db, "job.legacy")
    structured = _episode(vault, db, "job.structured")
    _episode(vault, db, "job.legacy-similar")
    before = (_hash(db), _hash(legacy), _hash(structured))
    report = audit_historical_prompt_outcomes(vault, db)
    assert report == audit_historical_prompt_outcomes(vault, db)
    assert report["recorded_successes"] == 3
    assert report["candidate_count"] == report["proposed_corrections"] == 2
    a, b = report["findings"]
    assert a["classification"] == "uncertain_external_effect"
    assert a["external_effects"] == "unknown"
    assert a["generation_evidence"] == "legacy_provider_diagnostic"
    assert a["proposal"]["prior_episode_sha256"] == before[1]
    assert a["proposal"]["original_event_id"] == "job-job.legacy"
    assert a["proposal"]["evidence_ref"] == "jobs:job.legacy"
    assert a["proposal"]["replay_allowed"] is False
    assert "recorded delivery" in a["proposal"]["replacement_summary"]
    assert b["classification"] == "confirmed_generation_failure"
    assert b["external_effects"] == "no_tool_dispatch_recorded"
    assert main(["jobs", "audit-outcomes", "--vault", str(vault), "--db-path", str(db)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == report
    assert _PRIVATE not in output and _WARNING not in output
    assert before == (_hash(db), _hash(legacy), _hash(structured))


def test_missing_duplicate_owner_edit_quarantine_and_tool_conflicts_are_separate(store):
    vault, db = store
    for job_id in ("missing", "duplicate", "edited", "quarantined"):
        _job(db, job_id, {"response": _WARNING})
    _job(db, "tool-conflict", {"provider_failure": True, "tool_dispatched": False, "tool_calls": ["attempted"]})
    _job(db, "tool-unknown", {"provider_failure": True, "tool_dispatched": True})
    _job(db, "generation-conflict", {"generation_status": "generated", "response": _WARNING})
    duplicate = _episode(vault, db, "duplicate")
    duplicate.with_name("legacy-copy.md").write_bytes(duplicate.read_bytes())
    edited = _episode(vault, db, "edited")
    with edited.open("a", encoding="utf-8") as f:
        f.write("Owner hand edit.\n")
    quarantined = _episode(vault, db, "quarantined")
    quarantine_dir = vault.parent / "quarantine-test" / "self-episodes"
    quarantine_dir.mkdir(parents=True)
    quarantined.rename(quarantine_dir / quarantined.name)
    _episode(vault, db, "tool-unknown")
    results = {item["evidence_ref"]: item for item in audit_historical_prompt_outcomes(vault, db)["findings"]}
    expected = {
        "missing": "missing_episode",
        "duplicate": "multiple_episodes_share_source",
        "edited": "episode_not_unchanged_generated_success",
        "quarantined": "episode_is_quarantined",
        "tool-conflict": "tool_dispatch_evidence_conflicts",
        "generation-conflict": "recorded_generation_success_conflicts_with_failure_evidence",
    }
    for job_id, reason in expected.items():
        report = results[f"jobs:{job_id}"]
        assert (report["classification"], report["reason"]) == ("conflicting_evidence", reason)
        assert "proposal" not in report
    unknown = results["jobs:tool-unknown"]
    assert unknown["classification"] == "uncertain_external_effect"
    assert "unverified" in unknown["proposal"]["replacement_summary"]
    assert unknown["proposal"]["replay_allowed"] is False


def test_synthetic_applied_marker_is_idempotent_and_source_change_is_conflict(store):
    vault, db = store
    _job(db, "job.fixed", {"response": _WARNING, "delivered": True})
    episode = _episode(vault, db, "job.fixed")
    prior = episode.read_bytes()
    (finding,) = audit_historical_prompt_outcomes(vault, db)["findings"]
    proposal = finding["proposal"]
    doc = load_markdown(episode)
    saved = {**doc.frontmatter, "title": proposal["replacement_title"],
             "summary": proposal["replacement_summary"], "outcome": "failed",
             "outcome_correction": {key: proposal[key] for key in (
                 "correction_id", "source_sha256", "prior_episode_sha256",
             )}}
    body = (
        f"# {saved['title']}\n\n## What happened\n\n{saved['summary']}\n\n"
        f"## Sources\n\n- `{proposal['evidence_ref']}`\n"
    )
    # This represents an explicitly approved edit on a disposable fixture,
    # not an operation the production audit command can perform.
    write_markdown(episode, saved, body)
    corrected_hash = _hash(episode)
    report = audit_historical_prompt_outcomes(vault, db)
    assert report["classifications"]["already_corrected"] == 1
    assert report["proposed_corrections"] == 0
    assert report == audit_historical_prompt_outcomes(vault, db)
    assert _hash(episode) == corrected_hash
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE jobs SET result_json = ? WHERE id = 'job.fixed'",
                     (json.dumps({"response": _WARNING + " changed.", "delivered": True}),))
        conn.commit()
    (conflict,) = audit_historical_prompt_outcomes(vault, db)["findings"]
    assert conflict["reason"] == "correction_source_changed"
    assert "proposal" not in conflict
    assert _hash(episode) == corrected_hash
    episode.write_bytes(prior)
    assert _hash(episode) == proposal["prior_episode_sha256"]


def test_synthetic_rollback_restores_lexical_and_vector_views(store, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from lisan.providers.embeddings import QueryEmbedding
    from lisan.tools import rebuild_index
    from lisan.tools.self_episodes import assemble_self_episodes
    from lisan.tools.vector_store import build_query_scorer

    class FakeEmbeddings:
        """Predictable stand-in for the semantic transport; no model call."""

        settings = {}

        def __init__(self, _config=None):
            pass

        def embed_records(self, texts):
            vectors = [[1.0, 0.0] if "could not generate" in text else [0.0, 1.0] for text in texts]
            return SimpleNamespace(vectors=vectors, mode_used="semantic", dimension=2, model="synthetic-test")

        def embed_query(self, query):
            return QueryEmbedding([1.0, 0.0] if query == "generation failed" else [0.0, 1.0], "semantic", 2, True)

    monkeypatch.setattr(rebuild_index, "EmbeddingProvider", FakeEmbeddings)
    vault, db = store
    vectors = tmp_path / "test-vectors.bin"
    _job(db, "job.verified", {"response": _WARNING, "delivered": True})
    episode = _episode(vault, db, "job.verified")
    doc = load_markdown(episode)
    record_id = doc.frontmatter["id"]
    (finding,) = audit_historical_prompt_outcomes(vault, db)["findings"]
    proposal = finding["proposal"]
    rollback = tmp_path / "rollback.json"
    rollback.write_text(json.dumps({
        "correction_id": proposal["correction_id"],
        "old_content": episode.read_text(encoding="utf-8"),
        "old_digest": proposal["prior_episode_sha256"],
        "index_steps": ["reindex affected record", "refresh its pending vectors"],
    }), encoding="utf-8")

    def check_view(expected_score, search_term):
        scores = build_query_scorer("generation failed", embeddings_file=vectors, provider=FakeEmbeddings())
        assert scores.active and scores.mode_used == "semantic"
        assert scores.score(record_id) == pytest.approx(expected_score)
        with closing(sqlite3.connect(db)) as conn:
            ids = conn.execute("SELECT id FROM files_fts WHERE files_fts MATCH ?", (search_term,)).fetchall()
            assert ids == [(record_id,)]
            status = conn.execute("SELECT status FROM jobs WHERE id='job.verified'").fetchone()
            assert status == ("succeeded",)

    rebuild_index.embed_pending_records(vault, db, vectors)
    check_view(0.0, "PloverTumbledSeven")
    updated = {
        **doc.frontmatter, "title": proposal["replacement_title"], "summary": proposal["replacement_summary"],
        "outcome": proposal["replacement_outcome"],
        "outcome_correction": {key: proposal[key] for key in (
            "correction_id", "source_sha256", "prior_episode_sha256",
        )},
    }
    body = chr(10).join([
        "# " + updated["title"], "", "## What happened", "", updated["summary"], "", "## Sources", "",
        "- `" + proposal["evidence_ref"] + "`",
    ])
    write_markdown(episode, updated, body)
    rebuild_index.reindex_record(episode, vault, db)
    rebuild_index.embed_pending_records(vault, db, vectors)
    check_view(1.0, "unverified")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT id FROM files_fts WHERE files_fts MATCH 'PloverTumbledSeven'").fetchall() == []
    assert assemble_self_episodes(vault, db)["written"] == 0
    assert audit_historical_prompt_outcomes(vault, db)["proposed_corrections"] == 0

    prior = json.loads(rollback.read_text(encoding="utf-8"))
    episode.write_text(prior["old_content"], encoding="utf-8")
    assert _hash(episode) == prior["old_digest"]
    rebuild_index.reindex_record(episode, vault, db)
    rebuild_index.embed_pending_records(vault, db, vectors)
    check_view(0.0, "PloverTumbledSeven")


def test_missing_db_is_not_created(tmp_path):
    db = tmp_path / "absent.sqlite"
    with pytest.raises(FileNotFoundError):
        audit_historical_prompt_outcomes(tmp_path, db)
    assert not db.exists()
