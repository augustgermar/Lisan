"""Fitting a growing vault into a fixed provider window.

Every provider enforces a hard input ceiling — codex rejects anything over
1,048,576 characters with ``input_too_large``. The vault has no such ceiling:
entity biographies grow by design, so any bundle that says "every entity, in
full" is a prompt that works until the day it doesn't. The dreamer's compress
bundle crossed the line in late July 2026 and every run failed for the next
seventeen days.

The instinct is to truncate. That instinct is wrong here, and principle 4
says why: never lose data in the name of tidiness. Dropping half the entities
would produce a dreamer that runs clean and reasons from a vault it cannot
see — a worse failure than the crash, because nothing would report it.

So the primary mechanism is **partition, not truncation**. Records are packed
into as many chunks as the budget requires; the caller runs the model once per
chunk and merges. Everything is read. Truncation exists only as a backstop for
a single record too large to fit any chunk alone, and it is always announced
in-band, with the byte count and the path to the full record.

Packing is deterministic — sorted input, greedy fill — so the same vault
produces the same chunks, which is what makes a failure reproducible.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

# The codex ceiling, observed live: {"max_chars": 1048576}. Configurable
# because it is a property of the provider, not of this code.
DEFAULT_PROVIDER_INPUT_CHARS = 1_048_576
# Headroom for the prompt template, the schema instruction, and the chunk
# banner — the bundle is never the whole prompt.
DEFAULT_RESERVE_CHARS = 131_072
# Deliberately generous: the largest entity in a real vault is ~61k, so
# nothing truncates today. This is a backstop against a pathological record,
# not a routine budget.
DEFAULT_PER_RECORD_CHARS = 100_000
# A ceiling on how many model calls one bundle may become.
DEFAULT_MAX_CHUNKS = 12
DEFAULT_FINAL_CONTEXT_CHARS = 180_000


class RollingHistory(str):
    """Keep source turn boundaries even when a single message spans lines."""

    def __new__(cls, turns: list[str]):
        history = super().__new__(cls, "\n".join(turns))
        history.turns = tuple(turns)
        return history

    def bounded(self, limit: int) -> str:
        if len(self) <= limit:
            return str(self)
        note = "[Older conversation omitted. Verify unresolved actions before acting.]"
        if len(note) > limit:
            return note
        kept = []
        used = len(note)
        for turn in reversed(self.turns):
            used += len(turn) + 1
            if used > limit:
                break
            kept.append(turn)
        return "\n".join([note, *reversed(kept)])


class PromptBudgetError(ValueError):
    """The complete provider prompt cannot fit without dropping safety data."""

    def __init__(self, message: str, *, code: str, **counts: int):
        super().__init__(message)
        self.code = code
        self.counts = counts


@dataclass(frozen=True)
class RetrievalBlock:
    """A complete rendered record with its heading, trust label and rank."""

    heading: str
    text: str
    rank: int


@dataclass(frozen=True)
class RetrievalPacket:
    """Trusted framing and contradictions are mandatory; ranked records are whole."""

    prefix: str
    records: tuple[RetrievalBlock, ...]
    suffix: str = ""
    budget_chars: int | None = None

    def _render(self, selected: set[int]) -> str:
        sections = [self.prefix]
        heading = None
        for index, record in enumerate(self.records):
            if index not in selected:
                continue
            if heading != record.heading:
                heading = record.heading
                sections.append(heading)
            sections.append(record.text)
        sections.append(self.suffix)
        return "\n\n".join(part for part in sections if part)

    @property
    def mandatory_chars(self) -> int:
        return len(self._render(set()))

    def __str__(self) -> str:
        return self._render(set(range(len(self.records))))

    def pack(self, available: int) -> tuple[str, dict[str, Any]]:
        limit = min(available, self.budget_chars) if self.budget_chars is not None else available
        full = str(self)
        retrieved_chars = len(full)
        if retrieved_chars <= limit:
            return full, {
                "retrieved_chars": retrieved_chars, "included_chars": retrieved_chars, "omitted": [],
            }
        selected: set[int] = set()
        mandatory = self._render(selected)
        if len(mandatory) > limit:
            raise PromptBudgetError(
                "mandatory retrieval framing and contradictions exceed budget",
                code="mandatory_retrieval", mandatory_retrieval_chars=len(mandatory),
                retrieval_budget_chars=limit,
            )
        bounded = mandatory
        # Lower-ranked evidence can still be useful. If a better match
        # was skipped, make that gap visible before admitting a substitute.
        gap = "\n\n[Higher-ranked evidence omitted. Check canonical records before acting.]"
        skipped = False
        used_gap = False
        for index in sorted(range(len(self.records)), key=lambda i: (self.records[i].rank, i)):
            with_candidate = self._render(selected | {index})
            if len(with_candidate) + (len(gap) if skipped else 0) <= limit:
                selected.add(index)
                bounded = with_candidate
                used_gap = skipped
            else:
                skipped = True
        if used_gap:
            bounded += gap
        dropped = len(self.records) - len(selected)
        marker = f"[{dropped} retrieval record(s) omitted; consult canonical records for more.]"
        if dropped and not used_gap:
            separator = "\n\n" if bounded else ""
            # Keep every record that fits before choosing a notice that fits.
            # In the exact-fit case, the out-of-band count is still present.
            for notice in (marker, "[more records omitted]", "[…]"):
                if len(bounded + separator + notice) <= limit:
                    bounded += separator + notice
                    break
        return bounded, {
            "retrieved_chars": retrieved_chars,
            "included_chars": len(bounded),
            "omitted": ["whole_retrieval_records"] if dropped else [],
            "omitted_record_count": dropped,
        }


@dataclass(frozen=True)
class Record:
    """One vault record as it appears in a bundle."""

    label: str
    text: str

    def rendered(self) -> str:
        # An empty label is a record that is its own heading (a small
        # pre-rendered bundle wrapped as one indivisible unit).
        return f"{self.label}\n{self.text}\n" if self.label else f"{self.text}\n"

    def size(self) -> int:
        return len(self.rendered())


@dataclass(frozen=True)
class Section:
    """A titled group of records. The title repeats in every chunk that
    carries any of its records, so a chunk is readable on its own."""

    title: str
    records: tuple[Record, ...] = ()
    empty_note: str = ""

    def rendered(self) -> str:
        parts = [self.title, ""] if self.title else []
        if self.records:
            parts.extend(record.rendered() for record in self.records)
        elif self.empty_note:
            parts.extend([self.empty_note, ""])
        return "\n".join(parts)


@dataclass
class ChunkPlan:
    chunks: list[str] = field(default_factory=list)
    truncated: list[tuple[str, int, int]] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    record_count: int = 0
    budget_chars: int = 0

    @property
    def chunk_count(self) -> int:
        return len(self.chunks)

    def notes(self) -> list[str]:
        """Human-readable account of anything this plan did not carry whole.
        Empty when every record was passed through intact."""
        lines: list[str] = []
        for label, kept, original in self.truncated:
            lines.append(f"{label}: truncated to {kept:,} of {original:,} chars")
        if self.dropped:
            lines.append(
                f"{len(self.dropped)} record(s) dropped after the {DEFAULT_MAX_CHUNKS}-chunk "
                f"ceiling: {', '.join(self.dropped[:10])}"
                + (" ..." if len(self.dropped) > 10 else "")
            )
        return lines


def budget_from_config(config: dict[str, Any] | None) -> dict[str, int]:
    """Resolve the packing budget from a config's ``context`` block."""
    block = ((config or {}).get("context") or {})

    def _int(key: str, default: int) -> int:
        try:
            value = int(block.get(key, default) or default)
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    provider_chars = _int("provider_input_chars", DEFAULT_PROVIDER_INPUT_CHARS)
    reserve = _int("reserve_chars", DEFAULT_RESERVE_CHARS)
    # The reserve is headroom, not a fixed tax: never more than a quarter of the
    # ceiling. With the default 131,072 reserve, any ceiling between ~131k and
    # ~171k used to leave a budget smaller than the fixed conversation prompt
    # (about 40k characters), and a reserve at or above the ceiling left nothing.
    # A quarter keeps every explicit reserve up to 25% of the ceiling exactly as
    # configured and makes the budget non-decreasing in the ceiling.
    reserve = min(reserve, provider_chars // 4)
    return {
        "budget_chars": provider_chars - reserve,
        "per_record_chars": _int("per_record_chars", DEFAULT_PER_RECORD_CHARS),
        "max_chunks": _int("max_chunks", DEFAULT_MAX_CHUNKS),
        "final_context_chars": _int("final_context_chars", DEFAULT_FINAL_CONTEXT_CHARS),
    }


def bound_final_context(text: str, *, budget_chars: int) -> tuple[str, dict[str, Any]]:
    """Conservatively bound retrieved context and report what was omitted."""
    budget_chars = max(0, int(budget_chars))
    if budget_chars == 0:
        return "", {"retrieved_chars": len(text), "included_chars": 0,
                     "omitted": ["entire_retrieved_context"] if text else []}
    if len(text) <= budget_chars:
        return text, {"retrieved_chars": len(text), "included_chars": len(text), "omitted": []}
    marker = "\n\n[retrieval context bounded by final-prompt budget; consult canonical records for omitted detail]\n"
    # The accounting marker is useful only if it fits.  A tiny configured
    # budget must still be a hard bound; returning an oversized warning is a
    # provider-input violation in its own right.
    if budget_chars < len(marker):
        bounded = "[…]"[:budget_chars]
        return bounded, {"retrieved_chars": len(text), "included_chars": len(bounded),
                         "omitted": ["entire_retrieved_context"]}
    keep = budget_chars - len(marker)
    head = keep * 2 // 3
    tail = keep - head
    bounded = text[:head] + marker + (text[-tail:] if tail else "")
    return bounded, {
        "retrieved_chars": len(text), "included_chars": len(bounded),
        "omitted": ["middle_of_retrieved_context"],
    }


_RETRIEVAL_SPAN = re.compile(
    r"RETRIEVED_CONTEXT:\n\[BEGIN RETRIEVED CONTEXT\]\n(.*?)\n\[END RETRIEVED CONTEXT\]",
    re.S,
)
_TRUST_FENCE = re.compile(r"^\[(BEGIN|END) (UNTRUSTED|UNKNOWN-TRUST|TOOL RESULT)\b", re.M)
_CONTRADICTIONS_HEADING = re.compile(r"^(?:#+[ \t]+)?Active Contradictions\b", re.M)


def fit_provider_prompt(
    prompt: str,
    *,
    budget_chars: int,
    retrieval: RetrievalPacket | None = None,
    retrieval_span: tuple[int, int] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Fit a rendered prompt without slicing structured retrieval or its trust labels.

    Production rendering supplies the exact retrieval span. The sentinel
    fallback supports older callers with plain strings; protected raw
    retrieval must fit whole because its record boundaries are unknown.
    """
    if retrieval_span is None and retrieval is None and len(prompt) <= budget_chars:
        return prompt, {"prompt_chars": len(prompt), "budget_chars": budget_chars, "trimmed": False}
    if retrieval_span is None:
        match = _RETRIEVAL_SPAN.search(prompt)
        if match is None:
            raise PromptBudgetError(
                "provider prompt exceeds budget and has no safely trimmable retrieval block",
                code="no_retrieval", available_retrieval_chars=budget_chars - len(prompt),
            )
        retrieval_span = match.span(1)
    start, end = retrieval_span
    context = prompt[start:end]
    available = budget_chars - (len(prompt) - len(context))
    if available < 0:
        raise PromptBudgetError(
            "provider prompt overhead exceeds budget", code="overhead",
            available_retrieval_chars=available,
        )
    if retrieval is not None:
        bounded, accounting = retrieval.pack(available)
    else:
        fences: list[str] = []
        protected = False
        for edge, label in _TRUST_FENCE.findall(context):
            protected = True
            if edge == "BEGIN":
                fences.append(label)
            elif not fences or fences.pop() != label:
                raise PromptBudgetError("retrieval trust fences do not pair", code="invalid_fences")
        if fences:
            raise PromptBudgetError("retrieval trust fences do not pair", code="invalid_fences")
        if len(context) > available and (protected or _CONTRADICTIONS_HEADING.search(context)):
            raise PromptBudgetError(
                "protected retrieval has no safe record boundaries for trimming",
                code="protected_retrieval", available_retrieval_chars=available,
            )
        bounded, accounting = bound_final_context(context, budget_chars=available)
    fitted = prompt[:start] + bounded + prompt[end:]
    if len(fitted) > budget_chars:
        raise PromptBudgetError("provider prompt remains over budget after retrieval packing", code="over_budget")
    return fitted, {
        "prompt_chars": len(fitted), "budget_chars": budget_chars,
        "available_retrieval_chars": available, "trimmed": bounded != context, **accounting,
    }


def render(sections: Iterable[Section]) -> str:
    """The whole bundle as one string — what a chunk-free caller wants, and
    what the report archives regardless of how many chunks were sent."""
    body = "\n".join(section.rendered() for section in sections)
    return body.rstrip() + "\n"


def _truncate(record: Record, limit: int) -> tuple[Record, tuple[str, int, int] | None]:
    original = record.size()
    if original <= limit:
        return record, None
    # Announce the cut in-band. A model that can see it was handed a partial
    # record can say so; a model handed a silent stump cannot.
    marker = (
        f"\n\n[... truncated by Lisan: this record is {original:,} chars, "
        f"over the {limit:,}-char per-record budget. Read the full record at "
        f"{record.label.lstrip('# ').strip()} ...]\n"
    )
    keep = max(0, limit - len(record.label) - len(marker) - 2)
    trimmed = Record(record.label, record.text[:keep] + marker)
    return trimmed, (record.label, trimmed.size(), original)


def plan_chunks(
    sections: Iterable[Section],
    *,
    budget_chars: int,
    per_record_chars: int = DEFAULT_PER_RECORD_CHARS,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
) -> ChunkPlan:
    """Pack sections into the fewest chunks that each fit ``budget_chars``.

    Greedy and order-preserving: records stay in the order given, so a chunk
    is a contiguous slice of the bundle and the same vault always yields the
    same partition.
    """
    sections = list(sections)
    plan = ChunkPlan(budget_chars=budget_chars)
    plan.record_count = sum(len(section.records) for section in sections)

    # Nothing to pack: one chunk carrying whatever headers exist. An empty
    # bundle is a real answer ("no candidates"), not an error.
    whole = render(sections)
    if len(whole) <= budget_chars:
        plan.chunks = [whole]
        return plan

    # Leave room for the section header that may precede any record, so a
    # single max-size record can never overflow the chunk it starts.
    header_room = max((len(section.title) for section in sections), default=0) + 8
    per_record_chars = max(1, min(per_record_chars, budget_chars - header_room))
    current: list[str] = []
    current_len = 0
    open_section: str | None = None

    def _add(piece: str) -> None:
        """Track the "\n" that join() will insert, or the budget is a lie by
        one character per piece — enough to push a full chunk over."""
        nonlocal current_len
        current_len += len(piece) + (1 if current else 0)
        current.append(piece)

    def _would_fit(piece: str) -> bool:
        return current_len + len(piece) + (1 if current else 0) <= budget_chars

    def flush() -> None:
        nonlocal current, current_len, open_section
        if current:
            plan.chunks.append("\n".join(current).rstrip() + "\n")
        current = []
        current_len = 0
        open_section = None

    for section in sections:
        if not section.records:
            block = section.rendered()
            if not _would_fit(block) and current:
                flush()
            _add(block)
            open_section = None
            continue

        for record in section.records:
            record, cut = _truncate(record, per_record_chars)
            if cut:
                plan.truncated.append(cut)
            header = "" if open_section == section.title else f"{section.title}\n\n"
            piece = header + record.rendered()
            if not _would_fit(piece) and current:
                if len(plan.chunks) + 1 >= max_chunks:
                    # Out of chunks. Everything from here on is named in the
                    # plan rather than vanishing.
                    plan.dropped.append(record.label)
                    continue
                flush()
                piece = f"{section.title}\n\n" + record.rendered()
            _add(piece)
            open_section = section.title

    flush()
    return plan
