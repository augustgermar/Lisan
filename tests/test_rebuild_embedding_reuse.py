"""A rebuild must not re-embed passages it already has vectors for.

Passage ids are content-addressed, so an id already present in embeddings.bin
under the same model and dimension carries the same vector. `ingest_files`
triggers a full rebuild; without reuse every call re-embedded the whole vault
(about 95k passages on a real install), pinning every core for hours and, with
two services doing it at once, never finishing.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import lisan.tools.rebuild_index as ri
from lisan.tools.rebuild_index import open_index_connection
from lisan.tools.vector_store import read_raw_vectors, write_embeddings

MODEL = "test-model"


class _Provider:
    """Stands in for EmbeddingProvider; records what it is asked to embed."""

    def __init__(self, *, mode_used="semantic", model=MODEL, dimension=2, mode="auto"):
        self.settings = {"batch_size": 2, "model": MODEL}
        self.mode = mode
        self.calls: list[list[str]] = []
        self._mode_used, self._model, self._dimension = mode_used, model, dimension

    def embed_records(self, contents):
        self.calls.append(list(contents))
        vec = None if self._mode_used == "skip" else [9.0] * self._dimension
        return SimpleNamespace(
            vectors=[vec for _ in contents], mode_used=self._mode_used,
            model=self._model, dimension=self._dimension,
        )

    @property
    def embedded(self) -> list[str]:
        return [c for call in self.calls for c in call]


class EmbeddingReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.emb = self.dir / "embeddings.bin"
        self.conn = open_index_connection(self.dir / "lisan.sqlite")
        self.conn.executemany(
            "INSERT INTO files (id, type, path, created, updated, status) "
            "VALUES (?, 'entity', ?, '2026-11-28', '2026-11-28', 'active')",
            [(f"entity.e{i}", f"entities/e{i}.md") for i in range(4)],
        )
        self.conn.commit()
        self.targets = [(f"entity.e{i}::passage:0:h{i}", f"text {i}") for i in range(4)]

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _run(self, provider, targets=None, **kw):
        with patch.object(ri, "EmbeddingProvider", lambda cfg: provider), patch.object(ri, "load_config", lambda: {}):
            ri._embed_and_write(self.conn, self.targets if targets is None else targets, self.emb, **kw)

    def _seed_index(self, ids, *, model=MODEL, dimension=2, value=1.0):
        write_embeddings(self.emb, [(i, [value] * dimension) for i in ids], model=model, dimension=dimension)

    def test_only_new_passages_reach_the_embedder(self) -> None:
        self._seed_index([t[0] for t in self.targets[:3]])
        provider = _Provider()
        self._run(provider)
        self.assertEqual(provider.embedded, ["text 3"])
        _model, _dim, vectors = read_raw_vectors(self.emb)
        self.assertEqual(set(vectors), {t[0] for t in self.targets})
        self.assertEqual(vectors[self.targets[0][0]], [1.0, 1.0])  # carried over
        self.assertEqual(vectors[self.targets[3][0]], [9.0, 9.0])  # freshly embedded
        statuses = {r[0] for r in self.conn.execute("SELECT embedding_status FROM files")}
        self.assertEqual(statuses, {"embedded"})

    def test_unchanged_vault_never_calls_the_embedder(self) -> None:
        self._seed_index([t[0] for t in self.targets])
        provider = _Provider()
        self._run(provider)
        self.assertEqual(provider.calls, [])
        _model, _dim, vectors = read_raw_vectors(self.emb)
        self.assertEqual(len(vectors), 4)

    def test_unchanged_vault_survives_an_unreachable_embedder(self) -> None:
        """The old path wrote zero vectors here and the empty-index guard fired."""
        self._seed_index([t[0] for t in self.targets])
        provider = _Provider(mode_used="skip")
        self._run(provider)
        self.assertEqual(len(read_raw_vectors(self.emb)[2]), 4)

    def test_removed_passages_are_dropped(self) -> None:
        self._seed_index([t[0] for t in self.targets])
        self._run(_Provider(), targets=self.targets[:2])
        self.assertEqual(set(read_raw_vectors(self.emb)[2]), {t[0] for t in self.targets[:2]})

    def test_model_change_forces_full_reembed(self) -> None:
        self._seed_index([t[0] for t in self.targets], model="some-other-model")
        provider = _Provider()
        self._run(provider)
        self.assertEqual(sorted(provider.embedded), sorted(t[1] for t in self.targets))

    def test_dimension_mismatch_discovered_on_fresh_embed_falls_back_to_full(self) -> None:
        """Same model name, different dimension: only visible once something new
        is embedded. The carried-over vectors must not survive next to it."""
        self._seed_index([t[0] for t in self.targets[:3]], dimension=2)
        provider = _Provider(dimension=3)
        self._run(provider)
        _model, dim, vectors = read_raw_vectors(self.emb)
        self.assertEqual(dim, 3)
        self.assertEqual({len(v) for v in vectors.values()}, {3})
        self.assertEqual(len(vectors), 4)

    def test_hash_fallback_mid_run_does_not_mix_vector_spaces(self) -> None:
        self._seed_index([t[0] for t in self.targets[:3]])
        provider = _Provider(mode_used="hash", model="hash-fallback", dimension=32)
        self._run(provider)
        _model, dim, vectors = read_raw_vectors(self.emb)
        self.assertEqual({len(v) for v in vectors.values()}, {32})  # no stray 2-d vectors
        self.assertEqual(dim, 32)

    def test_hash_mode_never_reuses(self) -> None:
        self._seed_index([t[0] for t in self.targets])
        provider = _Provider(mode="hash", mode_used="hash", model="hash-fallback", dimension=32)
        self._run(provider)
        self.assertEqual(len(provider.embedded), 4)

    def test_reuse_can_be_disabled(self) -> None:
        self._seed_index([t[0] for t in self.targets])
        provider = _Provider()
        self._run(provider, reuse_existing=False)
        self.assertEqual(len(provider.embedded), 4)

    def test_load_index_still_parses_what_write_embeddings_wrote(self) -> None:
        from lisan.tools.vector_store import clear_index_cache, load_index

        self._seed_index(["a", "b"])
        clear_index_cache()
        index = load_index(self.emb, config={"retrieval": {"anisotropy": {"enabled": False}}})
        self.assertEqual((index.model, index.dimension, sorted(index.vectors)), (MODEL, 2, ["a", "b"]))

    def test_read_raw_vectors_handles_missing_and_garbage(self) -> None:
        self.assertEqual(read_raw_vectors(self.dir / "nope.bin"), ("none", 0, {}))
        self.emb.write_text("not json\n" + json.dumps({"id": "x", "embedding": [1, 2]}) + "\n", encoding="utf-8")
        model, dim, vectors = read_raw_vectors(self.emb)
        self.assertEqual((model, dim, vectors), ("legacy", 2, {"x": [1.0, 2.0]}))


if __name__ == "__main__":
    unittest.main()
