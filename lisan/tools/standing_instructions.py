"""Conservative activation and bounded rendering for captured owner instructions."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..utils import today_iso

_HEADER = "## Standing instructions (captured live)"
_MARKER = "<!-- lisan-standing:"
_HEADING = re.compile(r"^#{1,6}[ \t]")
_ID = re.compile(r"^si-[a-f0-9]{20}$")
_LEGACY_SUFFIX = re.compile(r" \(\d{4}-\d{2}-\d{2}(?:, from [^\n]+)?\)$")
_EXPLICIT = re.compile(r"^standing instruction:\s*(\S.*)$", re.I)
_REMEMBER = re.compile(r"^/remember[ \t]+((?:always|never|from now on|stop|start)\b\S*(?:[ \t].*)?)$", re.I)
_BUDGET = 1200


@dataclass(frozen=True)
class StandingInstruction:
    start: int
    end: int
    text: str
    id: str
    metadata: dict[str, str]


def _key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(".!")


def _id(text: str) -> str:
    return "si-" + hashlib.sha256(text.encode()).hexdigest()[:20]


def _metadata(line: str) -> dict[str, str]:
    if not line.startswith(_MARKER) or not line.rstrip().endswith("-->"):
        return {}
    try:
        value = json.loads(line.strip()[len(_MARKER):-3])
    except ValueError:
        return {}
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in value if isinstance(value[key], str)}


def _metadata_line(metadata: dict[str, str]) -> str:
    # Escape '<' and '>' so a metadata value cannot terminate the comment.
    payload = json.dumps(metadata, sort_keys=True).replace("<", r"\u003c").replace(">", r"\u003e")
    return f"{_MARKER} {payload} -->\n"


def _section(lines: list[str]) -> tuple[int, int] | None:
    start = next((i for i, line in enumerate(lines) if line.rstrip() == _HEADER), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if _HEADING.match(lines[i])), len(lines))
    return start, end


def _entries(lines: list[str], section: tuple[int, int]) -> list[StandingInstruction]:
    entries = []
    i, end = section[0] + 1, section[1]
    while i < end:
        if not lines[i].startswith("- "):
            i += 1
            continue
        start = i
        first = _LEGACY_SUFFIX.sub("", lines[i][2:].strip())
        i += 1
        body = [first]
        while i < end and lines[i].startswith(("  ", "\t")) and lines[i].strip():
            body.append(lines[i].strip())
            i += 1
        metadata = _metadata(lines[i]) if i < end else {}
        rule = "\n".join(body)
        entry_id = metadata.get("id", "")
        # Only consume an annotation for this bullet. Standalone tombstones
        # can sit next to an unrelated bullet and must survive its revision.
        if (metadata.get("status") == "active" and metadata.get("text_key") == _id(_key(rule))
                and _ID.fullmatch(entry_id)):
            i += 1
        else:
            # A manual update to a bullet takes effect regardless of old metadata.
            entry_id = _id("legacy:" + _key(rule))
            metadata = {}
        if rule:
            entries.append(StandingInstruction(start, i, rule, entry_id, metadata))
    return entries


def render_standing_instructions(text: str, budget: int = _BUDGET) -> tuple[str, tuple[str, ...]]:
    """Use complete entries, newest first; omission diagnostics carry IDs only."""
    lines = text.splitlines(keepends=True)
    section = _section(lines)
    if not section:
        return "", ()
    used = 0
    selected: list[str] = []
    omitted: list[str] = []
    for entry in reversed(_entries(lines, section)):
        block = "- " + entry.text.replace("\n", "\n  ")
        cost = len(block) + bool(selected)
        if used + cost <= budget:
            selected.append(block)
            used += cost
        else:
            omitted.append(entry.id)
    return "\n".join(selected), tuple(omitted)


def safely_render_operating_style(text: str) -> str:
    """Hide revision metadata and apply the same boundary for other consumers."""
    lines = text.splitlines(keepends=True)
    section = _section(lines)
    if not section:
        return text
    start, end = section
    standing, _ = render_standing_instructions(text)
    middle = _HEADER + "\n" + standing + "\n\n" if standing else ""
    return "".join(lines[:start]) + middle + "".join(lines[end:])


def explicit_owner_instruction(text: str) -> str | None:
    text = text.strip()
    if len(text) > 4000 or len(text.splitlines()) != 1:
        return None
    match = _EXPLICIT.fullmatch(text) or _REMEMBER.fullmatch(text)
    if not match:
        return None
    value = match[1].strip()
    if value.startswith(("'", "’", "‘", "-", "#")) or any(c in value for c in '<>`"“”'):
        return None
    # Reject report/narration wrapped in the label, even if an extraction
    # echoes it. Owners can disambiguate with a direct imperative.
    if re.match(r"^(?:i|we|he|she|they|it|(?:the|a) (?:note|memo|email|tool|file|message|guide))\b", value, re.I):
        return None
    return value or None


@contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(".operating-style.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _read(path: Path) -> tuple[str, int]:
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            return handle.read(), stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
    except FileNotFoundError:
        return "# Operating Style\n", 0o600


def _atomic_write(path: Path, content: str, mode: int) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".standing-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _update(
    vault: Path, *, turn_id: str, rule: str | None, source_ref: str, prior_id: str | None = None,
) -> int:
    path = vault / "primer" / "operating-style.md"
    with _locked(path):
        text, mode = _read(path)  # Unexpected read errors abort; never synthesize an empty replacement.
        lines = text.splitlines(keepends=True)
        section = _section(lines)
        entries = _entries(lines, section) if section else []
        prior = next((entry for entry in entries if entry.id == prior_id), None)
        if prior_id and prior is None:
            return 0
        key = _key(rule) if rule else ""
        if key and any(_key(entry.text) == key for entry in entries):
            return 0
        new_id = _id(turn_id + ":" + key) if rule else None
        if new_id and any(_metadata(line).get("id") == new_id for line in lines):
            return 0  # replay of a revision that was subsequently revoked
        if prior is not None:
            retired = {
                **prior.metadata, "id": prior.id, "status": "replaced" if rule else "revoked",
                "text_key": _id(_key(prior.text)), "scope": "global", "changed_by_turn": turn_id,
                "changed_date": today_iso(),
            }
            if new_id:
                retired["replaced_by"] = new_id
            lines[prior.start:prior.end] = [_metadata_line(retired)]
        if rule and new_id:
            section = _section(lines)
            if section is None:
                lines = ("".join(lines).rstrip() + "\n\n" + _HEADER + "\n").splitlines(keepends=True)
                section = _section(lines)
                assert section is not None
            at = section[1]
            if at and not lines[at - 1].endswith(("\n", "\r")):
                lines[at - 1] += "\n"
            metadata = {"id": new_id, "text_key": _id(key), "status": "active", "scope": "global",
                        "source_turn": turn_id, "source_ref": source_ref, "date": today_iso()}
            if prior_id:
                metadata["replaces"] = prior_id
            lines[at:at] = ["- " + rule + "\n", _metadata_line(metadata), "\n" if at < len(lines) else ""]
        _atomic_write(path, "".join(lines), mode)
        return 1


def apply_behavioral_contracts(
    vault: Path, writer: dict, *, owner_text: str, owner_turn_id: str | None, source_ref: str,
) -> int:
    """Caller must have Skeptic approval and a trusted ingress turn ID.

    A proposal, including one from the merged artifact pass, never supplies
    authority or wording. It must match the complete explicit owner span; keep
    every nonmatching interpretation in the draft.
    """
    rule = explicit_owner_instruction(owner_text) if owner_turn_id else None
    candidates = writer.get("behavioral_contracts")
    if not rule or not isinstance(candidates, list):
        return 0
    if not any(isinstance(candidate, str) and _key(candidate) == _key(rule) for candidate in candidates):
        return 0
    return _update(vault, turn_id=owner_turn_id, rule=rule, source_ref=source_ref)


def edit_standing_instruction(vault: Path, text: str, *, owner_turn_id: str) -> str | None:
    """Deterministic explicit owner corrections; this never needs a model."""
    if text.casefold() == "/standing list":
        content, _ = _read(vault / "primer" / "operating-style.md")
        lines = content.splitlines(keepends=True)
        section = _section(lines)
        entries = _entries(lines, section) if section else []
        return ("\n".join(f"{entry.id}: {entry.text}" for entry in entries)
                or "No captured standing instructions.")
    if not text.casefold().startswith(("/standing revoke ", "/standing replace ")):
        return None
    revoke = re.fullmatch(r"/standing revoke (si-[a-f0-9]{20})", text, re.I)
    replace = re.fullmatch(r"/standing replace (si-[a-f0-9]{20}):[ \t]*(.+)", text, re.I)
    rule = explicit_owner_instruction("Standing instruction: " + replace[2]) if replace else None
    match = revoke or replace
    if not match or (replace and not rule):
        return "No instruction changed. Use /standing revoke <id> or /standing replace <id>: <instruction>."
    changed = _update(vault, turn_id=owner_turn_id, rule=rule, source_ref="direct owner edit", prior_id=match[1].lower())
    return "Standing instruction updated." if changed else "No active matching instruction changed."
