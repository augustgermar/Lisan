"""Claim lifecycle and the opt-in, durable identity ceremony journal.

Voice Markdown is a display format, not a record of who ratified what.
The journal sits beside the identity kernel and replays events to derive
claim state. No existing vault is migrated implicitly.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from .kernel import ceremony_active, kernel_claim_history_path, kernel_path

STATUSES = {"legacy", "proposed", "ratified", "superseded", "rejected"}
ACTIVE_STATUSES = {"legacy", "ratified"}
_VOICE_RE = re.compile(r"^##[ \t]+Voice[ \t]*$(.*?)(?=^##[ \t]|\Z)", re.M | re.S)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


@dataclass
class IdentityClaim:
    text: str
    dated: str = ""
    provenance: str = ""
    ratified_by: str = ""
    supersedes: str = ""
    status: str = "proposed"
    id: str = field(default_factory=lambda: _new_id("claim"))

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"bad status {self.status!r}")
        if not self.id:
            self.id = _new_id("claim")


@dataclass(frozen=True)
class ClaimEvent:
    id: str
    kind: Literal["legacy_import", "proposal", "ratification"]
    claim_id: str
    actor: str | None
    dated: str | None
    source: str
    predecessor: str = ""
    text: str = ""


def parse_voice_claims(kernel_text: str) -> list[IdentityClaim]:
    """Decode legacy top-level bullets without inventing a ceremony."""
    m = _VOICE_RE.search(kernel_text)
    if not m:
        return []
    return [
        IdentityClaim(text=line[2:].strip(), provenance="primer/identity-core.md#Voice", status="legacy")
        for line in m.group(1).splitlines()
        if line.startswith("- ") and line[2:].strip()
    ]


def serialize_voice_claims(claims: list[IdentityClaim]) -> str:
    lines = ["## Voice", ""]
    lines += [f"- {c.text}" for c in claims if c.status in ACTIVE_STATUSES]
    return "\n".join(lines) + "\n"


def propose_claim(claims: list[IdentityClaim], text: str, provenance: str = "",
                  supersedes: str = "") -> IdentityClaim:
    """In-memory proposal helper. Never activates a claim."""
    c = IdentityClaim(text=text, provenance=provenance, supersedes=supersedes)
    claims.append(c)
    return c


def _activate_claim(claims: list[IdentityClaim], claim_id: str, actor: str, dated: str) -> IdentityClaim:
    by_id = {c.id: c for c in claims}
    claim = by_id[claim_id]
    if claim.status != "proposed":
        raise ValueError(f"claim {claim_id} is {claim.status}, not proposed")
    predecessor = by_id.get(claim.supersedes) if claim.supersedes else None
    if claim.supersedes and (predecessor is None or predecessor.status not in ACTIVE_STATUSES):
        raise ValueError(f"claim predecessor {claim.supersedes} is not active")
    claim.status, claim.ratified_by, claim.dated = "ratified", actor, dated
    if predecessor is not None:
        predecessor.status = "superseded"
    return claim


def ratify_claim(claims: list[IdentityClaim], claim_id: str, ratified_by: str, dated: str) -> IdentityClaim:
    """In-memory transition; caller must be in an owner-authorized ceremony."""
    if not ceremony_active():
        raise PermissionError("ratification requires a ceremony")
    if not ratified_by.strip() or not dated.strip():
        raise ValueError("ratification requires actor and date")
    return _activate_claim(claims, claim_id, ratified_by, dated)


def _event_date(dated: str | None) -> str:
    if dated is None:
        return datetime.now(UTC).isoformat(timespec="seconds")
    value = datetime.fromisoformat(dated)
    if value.tzinfo is None:
        raise ValueError("ceremony history requires a timestamp with timezone")
    return value.isoformat(timespec="seconds")


def _replay(events: list[ClaimEvent]) -> list[IdentityClaim]:
    claims: list[IdentityClaim] = []
    by_id: dict[str, IdentityClaim] = {}
    seen: set[str] = set()
    seen_nonlegacy = False
    for event in events:
        if not all(isinstance(value, str) for value in (event.id, event.claim_id, event.source,
                                                         event.predecessor, event.text)):
            raise ValueError("identity claim event contains non-string fields")
        if not event.id or event.id in seen or not event.claim_id or not event.source.strip():
            raise ValueError("empty or duplicate identity claim event")
        seen.add(event.id)
        if event.kind == "legacy_import":
            if seen_nonlegacy or event.actor is not None or event.dated is not None or event.predecessor:
                raise ValueError("invalid legacy identity claim import")
        elif event.kind in {"proposal", "ratification"}:
            seen_nonlegacy = True
            if not isinstance(event.actor, str) or not event.actor.strip() or not event.dated:
                raise ValueError("identity claim event lacks actor or timestamp")
            _event_date(event.dated)
        else:
            raise ValueError("unknown identity claim event kind")

        if event.kind in {"legacy_import", "proposal"}:
            if event.claim_id in by_id or not event.text.strip() or len(event.text.splitlines()) != 1:
                raise ValueError("invalid or duplicate identity claim")
            claim = IdentityClaim(id=event.claim_id, text=event.text, provenance=event.source,
                                  supersedes=event.predecessor,
                                  status="legacy" if event.kind == "legacy_import" else "proposed")
            by_id[claim.id] = claim
            claims.append(claim)
        else:
            claim = by_id.get(event.claim_id)
            if claim is None or event.predecessor != claim.supersedes or event.text:
                raise ValueError("ratification does not match its proposal")
            assert event.actor is not None and event.dated is not None
            _activate_claim(claims, event.claim_id, event.actor, event.dated)
    return claims


def _read_events(path: Path) -> list[ClaimEvent] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("events"), list):
        raise ValueError("unrecognized identity claim history format")
    try:
        return [ClaimEvent(**event) for event in data["events"]]
    except TypeError as exc:
        raise ValueError("invalid identity claim event format") from exc


@contextmanager
def _locked_store(vault: Path):
    path = kernel_claim_history_path(vault)
    # Lock an adjacent stable inode; replacing the journal must not replace
    # another process's lock. A failed read never clears an existing journal.
    with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path, _read_events(path)


def _save_events(path: Path, events: list[ClaimEvent]) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fh:
        temporary = Path(fh.name)
        try:
            json.dump({"version": 1, "events": [asdict(e) for e in events]}, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
            fh.close()
            temporary.replace(path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)


def initialize_claim_history(vault: Path) -> tuple[ClaimEvent, ...]:
    """Explicit, one-time import; old bullets retain unknown actors and dates."""
    if not ceremony_active():
        raise PermissionError("initializing identity claim history requires a ceremony")
    with _locked_store(vault) as (path, events):
        if events is None:
            legacy = parse_voice_claims(kernel_path(vault).read_text(encoding="utf-8"))
            events = [
                ClaimEvent(_new_id("event"), "legacy_import", c.id, None, None, c.provenance, text=c.text)
                for c in legacy
            ]
            _replay(events)
            _save_events(path, events)
        else:
            _replay(events)
        return tuple(events)


def load_claim_events(vault: Path) -> tuple[ClaimEvent, ...]:
    """Return recorded event history; do not migrate from rendered Voice."""
    events = _read_events(kernel_claim_history_path(vault)) or []
    _replay(events)
    return tuple(events)


def load_identity_claims(vault: Path) -> list[IdentityClaim]:
    """Reconstruct claim versions and their active state after a restart."""
    return _replay(_read_events(kernel_claim_history_path(vault)) or [])


def propose_identity_claim(vault: Path, text: str, *, actor: str, source: str,
                           predecessor: str = "", dated: str | None = None) -> IdentityClaim:
    """Append a proposal event without granting authority to the proposal."""
    event = ClaimEvent(_new_id("event"), "proposal", _new_id("claim"), actor,
                       _event_date(dated), source, predecessor, text.strip())
    with _locked_store(vault) as (path, events):
        if events is None:
            raise FileNotFoundError("initialize identity claim history before proposing")
        updated = events + [event]
        claim = _replay(updated)[-1]
        _save_events(path, updated)
        return claim


def ratify_identity_claim(vault: Path, claim_id: str, *, actor: str, source: str,
                          dated: str | None = None) -> IdentityClaim:
    """Record ratification and supersede its active predecessor atomically."""
    if not ceremony_active():
        raise PermissionError("ratification requires a ceremony")
    with _locked_store(vault) as (path, events):
        if events is None:
            raise FileNotFoundError("initialize identity claim history before ratifying")
        proposed = {claim.id: claim for claim in _replay(events)}[claim_id]
        event = ClaimEvent(_new_id("event"), "ratification", claim_id, actor,
                           _event_date(dated), source, proposed.supersedes)
        updated = events + [event]
        claim = {claim.id: claim for claim in _replay(updated)}[claim_id]
        _save_events(path, updated)
        return claim


def render_claim_voice(vault: Path) -> str:
    """Generate the active Voice view without reading rendered text as history."""
    return serialize_voice_claims(load_identity_claims(vault))


def fidelity_eval(claims: list[IdentityClaim], transcripts: list[str]) -> dict:
    """Fidelity scoring hook; unscored active claims remain visible."""
    active = [c for c in claims if c.status in ACTIVE_STATUSES]
    return {"claims": len(active), "transcripts": len(transcripts),
            "scores": {c.id: None for c in active}, "status": "stub"}
