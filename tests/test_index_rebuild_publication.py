from __future__ import annotations

import json
import sqlite3

import pytest

from lisan.tools import rebuild_index as ri
from lisan.tools.jobs import enqueue_job, get_job


def _record(vault, record_id, summary, *, kind="entity", **fields):
    path = vault / f"{record_id}.md"
    path.write_text(
        "---\n" + json.dumps(dict(id=record_id, type=kind, status="active", summary=summary, **fields))
        + "\n---\n\n" + summary + "\n",
        encoding="utf-8",
    )
    return path


def _ids(db):
    with sqlite3.connect(db) as reader:
        return {row[0] for row in reader.execute("SELECT id FROM files")}


def _setup(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    db = tmp_path / "index.sqlite"
    vec = tmp_path / "embeddings.bin"
    old = _record(vault, "entity.old", "Existing searchable entity")
    with ri.open_index_connection(db) as writer:
        assert ri.index_single_record(old, vault, writer)
    return vault, db, vec, old


def test_interrupted_enumeration_keeps_last_complete_index(tmp_path, monkeypatch):
    vault, db, vec, _ = _setup(tmp_path)

    def interrupted(_):
        assert _ids(db) == {"entity.old"}
        raise KeyboardInterrupt

    monkeypatch.setattr(ri, "iter_markdown_files", interrupted)
    with pytest.raises(KeyboardInterrupt):
        ri.rebuild_index(vault, db, vec)
    assert _ids(db) == {"entity.old"}


def _status(db):
    with sqlite3.connect(db) as reader:
        return ri.index_rebuild_status(reader)


def _stage_fake_vectors(conn, targets, path):
    ri.write_embeddings(path, [(record_id, [0.0, 1.0]) for record_id, _ in targets],
                        model="local-test", dimension=2)


def test_reader_keeps_complete_old_rows_until_publication(tmp_path, monkeypatch):
    vault, db, vec, old = _setup(tmp_path)
    old.unlink()
    new = _record(vault, "entity.new", "Replacement searchable entity")
    job = enqueue_job("task.reminder", {"message": "preserve me"}, db_path=db)
    monkeypatch.setattr(ri, "REINDEX_CHUNK", 1)

    def stage(conn, targets, path):
        with sqlite3.connect(db) as reader:
            assert reader.execute("SELECT id FROM files").fetchall() == [("entity.old",)]
            assert reader.execute("SELECT id FROM files_fts").fetchall() == [("entity.old",)]
            assert _status(db)["status"] == "building"
            assert _status(db)["last_success_at"] is None
        assert conn.execute("SELECT path FROM files").fetchone()[0] == new.name
        # Runtime-only work remains writable, and it must not invalidate a
        # rebuild or be overwritten by the staged database.
        later = enqueue_job("task.reminder", {"message": "also preserve"}, db_path=db)
        assert get_job(later, db_path=db) and later != job
        _stage_fake_vectors(conn, targets, path)

    monkeypatch.setattr(ri, "_embed_and_write", stage)
    assert ri.rebuild_index(vault, db, vec)["files"] == 1
    assert _ids(db) == {"entity.new"}
    with sqlite3.connect(db) as reader:
        assert reader.execute("SELECT id FROM files_fts").fetchall() == [("entity.new",)]
    assert get_job(job, db_path=db)["status"] == "queued"
    with sqlite3.connect(db) as reader:
        assert reader.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    state = _status(db)
    assert state["status"] == "ready" and state["last_success_at"]
    assert {ri._parent_record_id(k) for k in ri.load_index(vec).vectors} == {"entity.new"}


def test_live_capture_and_confirmation_revocation_prevent_stale_publish(tmp_path, monkeypatch):
    vault, db, vec, old = _setup(tmp_path)
    old.unlink()
    confirmation = _record(vault, "confirmation.test", "Synthetic approval", kind="confirmation",
                           task_id="test-task", resolution="approved")
    # Mark the synthetic entry pending without going through confirmation
    # workflow, which could use a real outbound adapter.
    confirmation.write_text(confirmation.read_text().replace('"active"', '"pending"'))
    with ri.open_index_connection(db) as writer:
        ri.index_single_record(confirmation, vault, writer)

    def stage(conn, targets, path):
        captured = _record(vault, "entity.capture", "Concurrent capture")
        confirmation.write_text(confirmation.read_text().replace('"approved"', '"denied"'))
        with ri.open_index_connection(db) as writer:
            ri.index_single_record(captured, vault, writer)
            ri.index_single_record(confirmation, vault, writer)
        _stage_fake_vectors(conn, targets, path)

    monkeypatch.setattr(ri, "_embed_and_write", stage)
    with pytest.raises(ri.IndexRebuildConflict, match="live index changed"):
        ri.rebuild_index(vault, db, vec)
    assert _ids(db) == {"entity.old", "confirmation.test", "entity.capture"}
    with sqlite3.connect(db) as reader:
        assert reader.execute("SELECT resolution FROM confirmations").fetchall() == [("denied",)]
    assert _status(db)["status"] == "failed"
    assert not vec.exists()


def test_unindexed_approval_change_prevents_stale_publish(tmp_path, monkeypatch):
    vault, db, vec, _ = _setup(tmp_path)
    confirmation = _record(vault, "confirmation.test", "Synthetic approval", kind="confirmation",
                           task_id="test-task", resolution="approved")
    confirmation.write_text(confirmation.read_text().replace('"active"', '"pending"'))

    def stage(conn, targets, path):
        confirmation.write_text(confirmation.read_text().replace('"approved"', '"denied"'))
        _stage_fake_vectors(conn, targets, path)

    monkeypatch.setattr(ri, "_embed_and_write", stage)
    with pytest.raises(ri.IndexRebuildConflict, match="approval changed"):
        ri.rebuild_index(vault, db, vec)
    assert _ids(db) == {"entity.old"}
    assert _status(db)["status"] == "failed"


def test_interruption_after_vector_rename_restores_both_layers(tmp_path, monkeypatch):
    vault, db, vec, old = _setup(tmp_path)
    ri.write_embeddings(vec, [("entity.old", [1.0, 0.0])], model="local-test", dimension=2)
    previous = vec.read_bytes()
    old.unlink()
    _record(vault, "entity.new", "Replacement searchable entity")
    monkeypatch.setattr(ri, "_embed_and_write", _stage_fake_vectors)
    original = type(vec).replace

    def interrupt_after_replace(path, target):
        result = original(path, target)
        if path.name == "embeddings.bin" and target == vec:
            assert _ids(db) == {"entity.old"}  # publish transaction is not committed
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(type(vec), "replace", interrupt_after_replace)
    with pytest.raises(KeyboardInterrupt):
        ri.rebuild_index(vault, db, vec)
    assert _ids(db) == {"entity.old"}
    assert vec.read_bytes() == previous
    assert _status(db)["status"] == "failed"


def test_failed_rebuild_retains_last_success_time_and_vectors(tmp_path, monkeypatch):
    vault, db, vec, old = _setup(tmp_path)
    monkeypatch.setattr(ri, "_embed_and_write", _stage_fake_vectors)
    ri.rebuild_index(vault, db, vec)
    ready = _status(db)
    previous = vec.read_bytes()
    old.unlink()

    def skip_embeddings(_, targets, path):
        assert targets == []
        ri.write_embeddings(path, [], model="none", dimension=0)

    monkeypatch.setattr(ri, "_embed_and_write", skip_embeddings)
    from lisan.tools.self_model import render_self_state
    from lisan.tools.vector_store import EmptyIndexOverwrite

    with pytest.raises(EmptyIndexOverwrite):
        ri.rebuild_index(vault, db, vec)
    assert _ids(db) == {"entity.old"}
    assert vec.read_bytes() == previous
    failed = _status(db)
    assert failed["status"] == "failed" and failed["last_success_at"] == ready["last_success_at"]
    assert "not treat missing search results as proof of absence" in render_self_state(
        {"version": "test", "checked_at": "now", "index_rebuild": failed}
    )
