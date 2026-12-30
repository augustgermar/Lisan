"""Read-only audit of historical scheduled prompts recorded as successful.

Do not use diagnostic text as a runtime control signal. This audit distinguishes
legacy diagnostic evidence from structured results, and does not repair, send,
or replay anything.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from ..frontmatter import FrontmatterError, MarkdownDocument, parse_markdown
from .self_episodes import _quarantined, _safe_slug

_LEGACY_PROVIDER_DIAGNOSTIC = "The local model provider failed before I could answer."
_CLASSIFICATIONS = (
    "confirmed_generation_failure", "uncertain_external_effect", "already_corrected", "conflicting_evidence",
)
_REPLACEMENT_TITLE = "Scheduled response generation failed"


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _json_digest(value: Any) -> str:
    return _digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _json_object(value: str | None) -> dict[str, Any] | None:
    try:
        result = json.loads(value or "{}")
    except (TypeError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def _episode_inventory(
    vault: Path, wanted_refs: set[str],
) -> tuple[dict[str, list[tuple[Path, MarkdownDocument, str]]], set[str]]:
    matches = defaultdict(list)
    unreadable = set()
    if not wanted_refs:
        return matches, unreadable
    episodes = vault / "self" / "episodes"
    if episodes.resolve() != episodes:
        raise ValueError("Refusing an aliased self-episode directory; select the snapshot directly.")
    for path in sorted(episodes.glob("*.md")):
        try:
            if path.is_symlink() or not path.is_file():
                unreadable.add(path.name)
                continue
            raw = path.read_bytes()
            doc = parse_markdown(raw.decode("utf-8"))
        except (FrontmatterError, OSError, UnicodeError):
            unreadable.add(path.name)
            continue
        refs = doc.frontmatter.get("source_refs")
        if isinstance(refs, list):
            for ref in {item for item in refs if isinstance(item, str)} & wanted_refs:
                matches[ref].append((path, doc, _digest(raw)))
    return matches, unreadable


def _legacy_narration(row: sqlite3.Row, delivered: bool) -> tuple[str, set[str]]:
    payload = _json_object(row["payload_json"]) or {}
    subject = str(
        payload.get("text") or payload.get("message") or payload.get("prompt")
        or payload.get("task") or payload.get("title") or payload.get("brief") or ""
    ).strip()
    title = subject[:70] if subject else f"task.prompt on {str(row['finished_at'] or '')[:10]}"
    completion = "{{self}} carried out a scheduled task for {{principal}}"
    generated = "{{self}} generated a scheduled response for {{principal}}"
    if delivered:
        generated = "{{self}} generated and delivered a scheduled response for {{principal}}"
    suffix = f': "{subject}".' if subject else "."
    return title, {completion + suffix, generated + suffix}


def _body(title: str, summary: str, source_ref: str) -> str:
    return f"# {title}\n\n## What happened\n\n{summary}\n\n## Sources\n\n- `{source_ref}`"


def _correction_id(event_id: str, source_digest: str, episode_digest: str) -> str:
    return "outcome-correction." + _json_digest([1, event_id, source_digest, episode_digest])


def _replacement_summary(delivered: bool, no_dispatch: bool) -> str:
    notice = "The system recorded delivery of a failure diagnostic." if delivered else (
        "Delivery of a failure diagnostic was not confirmed."
    )
    effects = "The recorded generation outcome shows no tool dispatch." if no_dispatch else (
        "Any external effects remain unverified."
    )
    return f"{{{{self}}}} could not generate a scheduled response for {{{{principal}}}}. {notice} {effects}"


def _candidate(
    row: sqlite3.Row,
    result: dict[str, Any],
    vault: Path,
    matches: list[tuple[Path, MarkdownDocument, str]],
    unreadable: set[str],
) -> dict[str, Any]:
    job_id = str(row["id"])
    event_id = f"job-{job_id}"
    source_ref = f"jobs:{job_id}"
    source_hash = _json_digest(dict(row))
    structured_failure = result.get("provider_failure") is True or result.get("generation_status") == "failed"
    delivered = result.get("delivered") is True or result.get("delivery_status") == "acknowledged"
    tool_seen = result.get("tool_dispatched") is True or bool(result.get("tool_calls"))
    no_dispatch = result.get("tool_dispatched") is False or result.get("effects_status") == "no_tool_dispatched"
    result_summary = {
        "event_id": event_id,
        "evidence_ref": source_ref,
        "source_sha256": source_hash,
        "generation_evidence": "structured_failure" if structured_failure else "legacy_provider_diagnostic",
        "diagnostic_delivery_recorded": delivered,
        "external_effects": "no_tool_dispatch_recorded" if no_dispatch and not tool_seen else "unknown",
    }

    def conflict(reason: str) -> dict[str, Any]:
        return {**result_summary, "classification": "conflicting_evidence", "reason": reason}

    if result.get("generation_status") == "generated":
        return conflict("recorded_generation_success_conflicts_with_failure_evidence")
    if result.get("conversation_id") not in (None, f"scheduled-{job_id}"):
        return conflict("recorded_conversation_mismatch")
    if tool_seen and no_dispatch:
        return conflict("tool_dispatch_evidence_conflicts")
    if result.get("delivered") is False and result.get("delivery_status") == "acknowledged":
        return conflict("delivery_evidence_conflicts")
    if not row["finished_at"]:
        return conflict("missing_completion_timestamp")
    expected_file = f"{str(row['finished_at'])[:10]}-{_safe_slug(event_id)}.md"
    if _quarantined(vault, expected_file):
        return conflict("episode_is_quarantined")
    if len(matches) != 1:
        if not matches and expected_file in unreadable:
            return conflict("expected_episode_unreadable")
        return conflict("missing_episode" if not matches else "multiple_episodes_share_source")
    path, doc, previous_hash = matches[0]
    fm = doc.frontmatter
    result_summary["episode_path"] = path.relative_to(vault).as_posix()
    if fm.get("type") != "self_episode" or fm.get("id") != f"self_episode.{_safe_slug(event_id)}":
        return conflict("episode_identity_mismatch")
    if fm.get("source_refs") != [source_ref] or fm.get("status") != "active" or fm.get("event_kind") != "task":
        return conflict("episode_scope_or_provenance_changed")

    replacement = _replacement_summary(delivered, no_dispatch)
    marker = fm.get("outcome_correction")
    if marker is not None:
        if not isinstance(marker, dict) or marker.get("source_sha256") != source_hash:
            return conflict("correction_source_changed")
        prior = marker.get("prior_episode_sha256")
        if (
            not isinstance(prior, str)
            or len(prior) != 64
            or not all(character in "0123456789abcdef" for character in prior)
            or marker.get("correction_id") != _correction_id(event_id, source_hash, prior)
            or fm.get("outcome") != "failed"
            or fm.get("title") != _REPLACEMENT_TITLE
            or fm.get("summary") != replacement
            or doc.body != _body(_REPLACEMENT_TITLE, replacement, source_ref)
        ):
            return conflict("correction_and_episode_disagree")
        return {**result_summary, "classification": "already_corrected", "correction_id": marker["correction_id"]}

    title, narrations = _legacy_narration(row, delivered)
    summary = fm.get("summary")
    if (
        fm.get("outcome") != "succeeded"
        or fm.get("confidence") != "high"
        or fm.get("created") != str(row["finished_at"])[:10]
        or fm.get("privacy") != "personal"
        or fm.get("disclosure", "private") != "private"
        or fm.get("links") != []
        or fm.get("significance") != "low"
        or fm.get("confidence_basis") != "Assembled deterministically from system records"
        or fm.get("title") != title
        or not isinstance(summary, str)
        or summary not in narrations
        or doc.body != _body(title, summary, source_ref)
    ):
        return conflict("episode_not_unchanged_generated_success")
    classification = "confirmed_generation_failure" if structured_failure and no_dispatch else "uncertain_external_effect"
    return {
        **result_summary,
        "classification": classification,
        "proposal": {
            "correction_id": _correction_id(event_id, source_hash, previous_hash),
            "prior_episode_sha256": previous_hash,
            "original_event_id": event_id,
            "source_sha256": source_hash,
            "evidence_ref": source_ref,
            "reason": "recorded_success_disagrees_with_generation_evidence",
            "replacement_title": _REPLACEMENT_TITLE,
            "replacement_summary": replacement,
            "replacement_outcome": "failed",
            "replay_allowed": False,
        },
    }


def audit_historical_prompt_outcomes(vault: Path, db_path: Path) -> dict[str, Any]:
    """Read an explicitly selected DB/vault pair. Report identifiers, never record text."""
    vault = Path(vault).resolve(strict=True)
    if not vault.is_dir():
        raise ValueError("The selected vault is not a directory.")
    db = Path(db_path).resolve(strict=True)
    # Keep live WAL visibility rather than using immutable=1. Do not call the
    # ordinary database opener, rebuild, validator, or repair code from audit.
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            """SELECT id, payload_json, result_json, finished_at FROM jobs
               WHERE job_type='task.prompt' AND status='succeeded' ORDER BY id"""
        ).fetchall()
    candidates = []
    invalid_result_records = 0
    for row in rows:
        result = _json_object(row["result_json"])
        if result is None:
            invalid_result_records += 1
            continue
        response = result.get("response")
        if (
            result.get("provider_failure") is True
            or result.get("generation_status") == "failed"
            or (isinstance(response, str) and response.startswith(_LEGACY_PROVIDER_DIAGNOSTIC))
        ):
            candidates.append((row, result))
    matches, unreadable = _episode_inventory(vault, {f"jobs:{row['id']}" for row, _ in candidates})
    findings = [
        _candidate(row, result, vault, matches.get(f"jobs:{row['id']}", []), unreadable)
        for row, result in candidates
    ]
    counts = Counter(finding["classification"] for finding in findings)
    return {
        "read_only": True,
        "recorded_successes": len(rows),
        "invalid_result_records": invalid_result_records,
        "candidate_count": len(findings),
        "unreadable_episode_count": len(unreadable),
        "classifications": {name: counts[name] for name in _CLASSIFICATIONS},
        "proposed_corrections": sum("proposal" in finding for finding in findings),
        "findings": findings,
    }
