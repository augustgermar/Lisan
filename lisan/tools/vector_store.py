from __future__ import annotations

import json
import math
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import load_config
from ..providers.embeddings import EmbeddingProvider
from .anisotropy import anisotropy_settings, apply_correction, compute_calibration

# embeddings.bin format (JSON lines):
#   line 1 (optional header): {"__meta__": {"model": str, "dimension": int, "version": 1}}
#   line n: {"id": <record id>, "embedding": [floats]}
#
# Switching the embedding model changes the dimension and therefore REQUIRES a
# full `rebuild-index`. The header records the model + dimension actually used
# so a stale index is detectable at query time (see VectorScorer.score).
META_KEY = "__meta__"
EMB_VERSION = 1


class EmptyIndexOverwrite(RuntimeError):
    """Raised when a zero-vector index would replace a populated one on disk.

    Loud by design: an empty index is indistinguishable from a working one at
    every layer above this, so the only moment the mistake is visible is the
    write itself."""


@dataclass(slots=True)
class EmbeddingIndex:
    model: str
    dimension: int
    # RAW vectors, exactly as persisted in embeddings.bin. Anything that
    # writes vectors back to disk (embed_pending's merge) MUST use these —
    # persisting a corrected vector would double-correct on the next load.
    vectors: dict[str, list[float]]
    # Anisotropy calibration computed from this corpus (anisotropy.py), or
    # None when correction is off/inapplicable.
    calibration: Any | None = None
    # Corrected vectors for scoring, or None when no calibration applies.
    scoring_vectors: dict[str, list[float]] | None = None

    @property
    def has_meta(self) -> bool:
        return self.dimension > 0

    def vectors_for_scoring(self) -> dict[str, list[float]]:
        return self.scoring_vectors if self.scoring_vectors is not None else self.vectors


def write_embeddings(
    path: Path,
    records: list[tuple[str, list[float] | None]],
    *,
    model: str,
    dimension: int,
) -> None:
    """Write ``embeddings.bin`` with a metadata header line followed by one JSON
    line per record. Records whose vector is ``None`` (skipped, e.g. when the
    embedder was unreachable under ``unreachable_policy: skip``) are omitted —
    no vector is written for them."""
    lines = [json.dumps({META_KEY: {"model": model, "dimension": int(dimension), "version": EMB_VERSION}})]
    written = 0
    for record_id, vector in records:
        if vector is None:
            continue
        lines.append(json.dumps({"id": record_id, "embedding": vector}))
        written += 1

    # Never let an empty index quietly replace a populated one.
    #
    # An index with zero vectors is what you get when the embedder is
    # unreachable under `unreachable_policy: skip` — a legitimate state for a
    # fresh install, and a catastrophe on top of a real one. On 2026-07-27 a
    # test run resolved this path ambiently and replaced 971 production vectors
    # with a 62-byte stub; retrieval silently lost its semantic lane and
    # nothing reported it. The guard is here, at the write, rather than in the
    # callers, because the callers are the part that keeps being wrong: a test,
    # a stray script, a future agent rebuilding with a broken embedder. Losing
    # an index costs a full re-embed of the corpus; refusing costs a log line.
    if written == 0 and path.exists():
        try:
            existing = sum(
                1 for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip() and META_KEY not in line
            )
        except Exception:
            existing = 0
        if existing:
            raise EmptyIndexOverwrite(
                f"refusing to overwrite {path} ({existing} vectors) with an empty index. "
                f"The embedder produced nothing — check that it is reachable "
                f"(`lisan health`), then re-run. To discard the index deliberately, "
                f"delete the file first."
            )

    # Atomic replace: a concurrent reader never sees a half-written index.
    # The temp name is unique per writer — a fixed ".tmp" let two concurrent
    # writers interleave into one temp file before either replaced the index.
    import os
    import uuid

    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()



@contextmanager
def embeddings_lock(path: Path):
    """Serialize read-merge-write cycles on one embeddings file.

    embed_pending loads the index, merges new vectors, and rewrites the whole
    file. Two drains at once (the capture's inline drain and the job worker)
    each merged into the snapshot they loaded, and the later write erased the
    earlier one's vectors while their rows stayed marked "embedded". Holders
    of this lock must (re)load the index inside it."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover — non-POSIX
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            clear_index_cache()
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# (mtime, size) -> EmbeddingIndex, keyed by resolved path string.
_INDEX_CACHE: dict[str, tuple[float, int, EmbeddingIndex]] = {}


def clear_index_cache() -> None:
    _INDEX_CACHE.clear()


def _read_embeddings_file(path: Path) -> tuple[str, int, dict[str, list[float]]]:
    """Parse ``embeddings.bin`` into ``(model, dimension, {id: raw vector})``.

    No calibration, no caching — just the bytes on disk. Shared by
    :func:`load_index` and :func:`read_raw_vectors`."""
    model = "legacy"
    dimension = 0
    vectors: dict[str, list[float]] = {}
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            if META_KEY in payload:
                meta = payload[META_KEY] or {}
                model = str(meta.get("model", "legacy"))
                dimension = int(meta.get("dimension", 0) or 0)
                continue
            record_id = payload.get("id")
            embedding = payload.get("embedding")
            if record_id is None or not isinstance(embedding, list):
                continue
            vectors[str(record_id)] = [float(x) for x in embedding]

    # Legacy files (no header) have no recorded dimension; infer it from the
    # first vector so the dim-mismatch guard still has something to compare.
    if dimension == 0 and vectors:
        dimension = len(next(iter(vectors.values())))
    return model, dimension, vectors


def read_raw_vectors(path: Path) -> tuple[str, int, dict[str, list[float]]]:
    """Raw ``(model, dimension, {id: vector})`` from an existing index, or
    ``("none", 0, {})`` when the file is missing or unreadable. Unlike
    :func:`load_index` this skips anisotropy calibration, so it is cheap enough
    to call at the start of a rebuild to find vectors worth reusing."""
    if not path.exists():
        return "none", 0, {}
    try:
        return _read_embeddings_file(path)
    except (OSError, ValueError):
        return "none", 0, {}


def load_index(path: Path, *, config: dict[str, Any] | None = None) -> EmbeddingIndex:
    """Load ``embeddings.bin`` into an in-memory ``{id: vector}`` map exactly
    once, cached keyed by file path + mtime + size. Subsequent calls within the
    same process reuse the parsed map until the file changes on disk.

    When anisotropy correction is enabled (the default) and the corpus is a
    real semantic space (not the hash fallback), the loaded vectors are
    corrected once here and the calibration rides the cache."""
    if not path.exists():
        return EmbeddingIndex(model="none", dimension=0, vectors={})
    stat = path.stat()
    key = str(path.resolve())
    cached = _INDEX_CACHE.get(key)
    if cached is not None and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]

    model, dimension, vectors = _read_embeddings_file(path)

    calibration = None
    scoring_vectors = None
    settings = anisotropy_settings(config or load_config())
    if settings["enabled"] and vectors and "hash" not in model.lower():
        calibration = compute_calibration(
            list(vectors.values()),
            components=int(settings["components"]),
            min_corpus=int(settings["min_corpus"]),
        )
        if calibration is not None:
            scoring_vectors = {
                record_id: apply_correction(vector, calibration)
                for record_id, vector in vectors.items()
            }

    index = EmbeddingIndex(
        model=model,
        dimension=dimension,
        vectors=vectors,
        calibration=calibration,
        scoring_vectors=scoring_vectors,
    )
    _INDEX_CACHE[key] = (stat.st_mtime, stat.st_size, index)
    return index


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Strict cosine similarity. Returns 0.0 when either vector is empty or the
    dimensions differ — it never truncates to the shorter length."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    a_sq = 0.0
    b_sq = 0.0
    for x, y in zip(a, b):
        xf = float(x)
        yf = float(y)
        dot += xf * yf
        a_sq += xf * xf
        b_sq += yf * yf
    norm = math.sqrt(a_sq) * math.sqrt(b_sq)
    if norm == 0.0:
        return 0.0
    return dot / norm


@dataclass(slots=True)
class VectorScorer:
    """Scores candidates against a preloaded index using a query vector that was
    embedded exactly once. Construct via :func:`build_query_scorer` so the query
    embed and the file load each happen a single time per retrieval call."""

    query_vector: list[float] | None
    index: EmbeddingIndex
    mode_used: str  # semantic | hash | skip
    _warned: bool = field(default=False, repr=False)
    _passages: dict[str, list[list[float]]] | None = field(default=None, repr=False)

    def _passage_vectors(self, vectors: dict[str, list[float]], file_id: str) -> list[list[float]]:
        # Grouped once per scorer: a prefix scan of the whole index on every
        # score() call made each retrieval quadratic in the index size.
        if self._passages is None:
            grouped: dict[str, list[list[float]]] = {}
            for key, value in vectors.items():
                if "::passage:" in key:
                    grouped.setdefault(key.split("::passage:", 1)[0], []).append(value)
            self._passages = grouped
        return self._passages.get(file_id, [])

    @property
    def active(self) -> bool:
        return bool(self.query_vector) and bool(self.index.vectors)

    def score(self, file_id: Any) -> float:
        if not self.query_vector or not self.index.vectors:
            return 0.0
        vectors = self.index.vectors_for_scoring()
        vector = vectors.get(str(file_id))
        if vector is None:
            passage_vectors = self._passage_vectors(vectors, str(file_id))
            if not passage_vectors:
                return 0.0
            index_dim = self.index.dimension or len(passage_vectors[0])
            if len(self.query_vector) != index_dim:
                self._warn_dim_mismatch(index_dim)
                return 0.0
            return max(cosine_similarity(self.query_vector, candidate) for candidate in passage_vectors)
        index_dim = self.index.dimension or len(vector)
        if len(self.query_vector) != index_dim:
            self._warn_dim_mismatch(index_dim)
            return 0.0
        return cosine_similarity(self.query_vector, vector)

    def _warn_dim_mismatch(self, index_dim: int) -> None:
        if self._warned:
            return
        self._warned = True
        print(
            "WARNING [embeddings] dimension mismatch: live query model emits "
            f"{len(self.query_vector or [])}-dim vectors but the index "
            f"(model='{self.index.model}') stores {index_dim}-dim vectors. "
            "The vector retrieval leg is being SKIPPED. Run `lisan rebuild-index` "
            "to rebuild the index with the current embedding model.",
            file=sys.stderr,
        )


_NOTED: set[str] = set()


def terminal_note(reason: str, fix: str) -> None:
    """Tell a person at a terminal that semantic search is off, once per reason.

    ``unreachable_policy: skip`` keeps retrieval alive on keyword search, which
    is the right fallback and a terrible secret. This is the loud half: a
    plain-text note on stderr, only when stderr is a TTY. Services (the
    Telegram bot, the Adjutant) run with stderr redirected to a log file, so
    nothing here ever reaches a chat; their log still gets the warn-once line
    from the embedding provider."""
    if reason in _NOTED:
        return
    _NOTED.add(reason)
    try:
        if not sys.stderr.isatty():
            return
        print(f"\n  ! semantic search is OFF ({reason}); answers use keyword search only.\n    fix: {fix}\n",
              file=sys.stderr, flush=True)
    except Exception:
        pass


def reset_terminal_notes() -> None:
    _NOTED.clear()


def _check_scorer(scorer: VectorScorer, embeddings_file: Path) -> None:
    index = scorer.index
    if not scorer.query_vector:
        terminal_note("the embedder is unavailable", "pip install fastembed, then `lisan rebuild-index`")
    elif not index.vectors:
        terminal_note(f"no vector index at {embeddings_file.name}", "`lisan rebuild-index`")
    elif index.dimension and len(scorer.query_vector) != index.dimension:
        terminal_note(
            f"index is {index.dimension}-dim but the model emits {len(scorer.query_vector)}-dim",
            "`lisan rebuild-index`",
        )


def build_query_scorer(
    query: str,
    *,
    embeddings_file: Path,
    config: dict[str, Any] | None = None,
    provider: EmbeddingProvider | None = None,
) -> VectorScorer:
    """Embed the query once and load the index once, returning a scorer ready to
    rank candidates. ``mode_used`` reflects what actually happened
    (``semantic`` | ``hash`` | ``skip``) for telemetry."""
    config = config or load_config()
    provider = provider or EmbeddingProvider(config)
    query_embedding = provider.embed_query(query)
    index = load_index(embeddings_file, config=config)
    query_vector = query_embedding.vector
    if index.calibration is not None and query_vector:
        query_vector = apply_correction(query_vector, index.calibration)
    scorer = VectorScorer(
        query_vector=query_vector,
        index=index,
        mode_used=query_embedding.mode_used,
    )
    _check_scorer(scorer, embeddings_file)
    return scorer
