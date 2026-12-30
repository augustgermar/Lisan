"""The conversational agent: one tool-bearing call per turn, full history.

This is the conversation layer's spine. Every non-trivial turn — question,
story, request, aside — goes to a single agent that sees the rolling
conversation verbatim, retrieved memory context, and its own capability
index, with every tool available. It answers in one model call; the memory
pipeline runs afterwards, in the background, as an observer of the finished
exchange (the `capture.observe` job).

The design lesson behind it: a router in front of the model misroutes, and
an agent that never sees the conversation cannot hold a thread. The model
routes implicitly, with context; memory capture never again stands between
the user and the reply.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..paths import vault_root
from .context_budget import RetrievalPacket
from .freshness import file_line
from .log import get_logger, log_error
from .narrative_state import conversation_history
from .self_model import cached_capability_index
from .tracing import record_inline_step, record_jobs_queued
from .transcripts import append_transcript

_HISTORY_TURNS = 30
# Tool-bearing replies commonly contain a short runbook or ticket details.
# Nine thousand characters was small enough to cut the useful part of a
# recent exchange, even after multiline parsing was fixed.
_HISTORY_CHARS = 24000


def run_conversation_turn(
    *,
    vault: Path | None = None,
    text: str,
    conversation_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    db_path: Path | None = None,
    approval_fn: Callable[[str, dict[str, Any]], bool] | None = None,
    queue_capture: bool = True,
    capture_text: str | None = None,
    owner_turn_id: str | None = None,
    enable_drive_callback: bool = False,
    unattended: bool = False,
) -> dict[str, Any]:
    """One conversational turn: transcript in, one agent call, transcript out,
    capture observed in the background.

    ``queue_capture=False`` is the /forget contract: the exchange is answered
    but never handed to the memory pipeline. ``capture_text`` lets the caller
    give the pipeline the owner's original words (e.g. with the /remember
    flag the heuristics key on) while the agent sees the stripped text.
    An interactive caller opting into callbacks must finish the returned
    reservation after channel acceptance or failure; it is never serialized.
    """
    from ..agents.conversation import ConversationAgent

    vault = vault or vault_root()
    record_inline_step("conversation.turn")
    observed_at = datetime.now(UTC).isoformat()
    append_transcript(vault=vault, conversation_id=conversation_id, speaker="USER", text=text)

    # Fail visibly if the transcript write succeeded but the conversation
    # reader cannot reconstruct the turn.  This protects the live path from
    # silently degrading back into stateless behavior after a parser or vault
    # regression.
    persisted: list[dict[str, str]] | None = None
    try:
        persisted = conversation_history(vault, conversation_id)
        if not any(turn.get("speaker") == "USER" and turn.get("text") == text for turn in persisted):
            log_error(
                vault,
                "conversation.transcript_round_trip",
                ValueError("new user turn was written but could not be read back"),
            )
    except Exception as exc:
        log_error(vault, "conversation.transcript_round_trip", exc)

    history = _rolling_history(vault, conversation_id)
    context = _retrieval_context(vault=vault, text=text, conversation_id=conversation_id, db_path=db_path)
    profile = _owner_profile(vault)
    self_story = _self_story_context(vault, text)
    active_focus = _active_ingestion_context(vault)

    # WO-GROUND Seam A: on a self-referential turn the model does not get to
    # choose whether to consult ground truth — the truth is already in front
    # of it before it answers. (The self_state tool stays, for turns the
    # deterministic detector misses.)
    ground_truth = None
    try:
        from .self_questions import detect_self_question, render_ground_truth

        needed = detect_self_question(text)
        if needed:
            ground_truth = render_ground_truth(needed, vault=vault, db_path=db_path)
    except Exception as exc:
        log_error(vault, "conversation.ground_truth", exc)

    # IIP Phase 1: an interpretation-of-a-person turn carries a hard protocol
    # — locus-diverse hypotheses, discriminators, a convergent action —
    # injected as a directive and enforced deterministically after the call.
    # Independent of GROUND_TRUTH: a turn about a person AND the system
    # ("why does she keep asking about my reminders?") carries both blocks.
    interpretation_directive = None
    try:
        from .interpretation import INTERPRETATION_DIRECTIVE, is_interpretation_query

        if is_interpretation_query(text):
            interpretation_directive = INTERPRETATION_DIRECTIVE
    except Exception as exc:
        log_error(vault, "conversation.interpretation_detect", exc)

    # Only an interactive caller that can acknowledge delivery may request
    # a callback. Prior unanswered USER turns (e.g. provider failure) do not
    # disqualify a session whose first answer has not yet been generated.
    reservation = None
    if enable_drive_callback and persisted is not None and persisted and all(
        turn.get("speaker") == "USER" for turn in persisted
    ):
        try:
            from .drive import session_open_callback

            reservation = session_open_callback(vault, conversation_id)
        except Exception as exc:
            log_error(vault, "conversation.drive_callback", exc)
    unresolved_thread = reservation.question if reservation else None

    handed_off = False
    release_reason = "turn_failed"
    try:
        agent = ConversationAgent(vault=vault)
        record_inline_step("conversation.agent")

        # Section order is cache order (render_input preserves kwargs order):
        # stable blocks first (capabilities, owner profile), volatile last
        # (retrieval, the growing conversation, and the minute-resolution
        # clock) — so a provider's prefix cache survives across turns instead
        # of missing on the first volatile byte. validator_feedback, when a
        # regeneration needs it, appends after everything.
        def _call_agent(validator_feedback: str | None = None) -> dict[str, Any]:
            return agent.run_json(
                json.dumps({"user_message": text}, indent=2, ensure_ascii=True),
                significance="medium",
                provider=provider,
                model=model,
                provider_error_mode="raise",
                capabilities=cached_capability_index(),
                owner_profile=profile or None,
                retrieved_context=context or None,
                self_story=self_story or None,
                recent_ingestion=active_focus or None,
                ground_truth=ground_truth,
                interpretation_protocol=interpretation_directive,
                unresolved_thread=unresolved_thread,
                conversation=history or None,
                today=_today_line(),
                validator_feedback=validator_feedback,
                db_path=db_path,
                conversation_id=conversation_id,
                approval_fn=approval_fn,
                unattended=unattended,
            )

        out = _call_agent()
        if unattended and (out.get("error") or not str(out.get("response") or "").strip()):
            # An interactive retry or fallback is not a completed job. The
            # first attempt may already have called tools. Leave the user-side
            # prompt in the transcript, but append no invented answer.
            return {
                "response": "",
                "error": out.get("error"),
                "tool_calls": list(getattr(agent, "last_tool_calls", []) or []),
            }
        if interpretation_directive is not None:
            out = _enforce_interpretation_protocol(
                out, _call_agent, text=text, vault=vault, db_path=db_path,
                allow_regeneration=not unattended,
            )
        response = str(out.get("response") or "").strip()
        tool_calls = list(getattr(agent, "last_tool_calls", []) or [])
        if not response:
            log_error(vault, "conversation.empty_response", ValueError(f"empty response for: {text[:120]!r}"))
            out = _call_agent()
            response = str(out.get("response") or "").strip()
            tool_calls = list(getattr(agent, "last_tool_calls", []) or [])
            if not response:
                out = {}  # fallback prose is not an eligible callback response
                log_error(vault, "conversation.empty_response_retry", ValueError(f"retry also empty for: {text[:120]!r}"))
                response = (
                    "I wasn't able to process that — can you try again?"
                )

        if reservation:
            # Providers may echo the supplied question despite the contract.
            # Do not show an exact echoed line unless the structured opt-in is
            # present; render that line ourselves at most once.
            response = "\n".join(
                line for line in response.splitlines() if line.strip() != reservation.question
            ).strip()
            if not response:
                response = "I wasn't able to process that — can you try again?"
                out = {}
        append_transcript(vault=vault, conversation_id=conversation_id, speaker="LISAN", text=response)

        queued: list[dict[str, Any]] = []
        if queue_capture:
            queued_job = _queue_observation(
                vault=vault,
                text=capture_text or text,
                response=response,
                observed_at=observed_at,
                owner_turn_id=owner_turn_id,
                tool_calls=tool_calls,
                conversation_id=conversation_id,
                db_path=db_path,
            )
            if queued_job:
                queued.append(queued_job)
                record_jobs_queued(1)

        result = {
            "response": response,
            "route": "conversation",
            "tool_calls": tool_calls,
            "queued_jobs": queued,
        }
        release_reason = "omitted" if out else "empty_generation"
        if reservation and out.get("include_drive_callback") is True:
            release_reason = "not_rendered"
            try:
                result["response"] = reservation.render(response)
            except Exception as exc:
                log_error(vault, "conversation.drive_callback render failed", exc)
            if reservation.included:
                result["_drive_callback"] = reservation
                handed_off = True
        return result
    finally:
        if reservation and not handed_off:
            reservation.finish(reason=release_reason)


def _today_line() -> str:
    from datetime import datetime

    now = datetime.now().astimezone()
    return now.strftime("%A, %B %d, %Y, %H:%M %Z")


def _owner_profile(vault: Path) -> str:
    """Who the user is, always in context: the primer profile plus the
    identity-core roster. Kinship shorthand ("the girls", "my brother") can
    only ground against an always-present cast — retrieval echoes are too
    situational to anchor it."""
    parts: list[str] = []
    try:
        identity_path = vault / "primer" / "identity.md"
        identity = identity_path.read_text(encoding="utf-8").strip()
        if identity:
            body = identity.split("---")[-1].strip()
            parts.append("PRINCIPAL_PROFILE\n" + file_line(identity_path, default_ttl_days=30) + "\n" + body[:1500])
    except Exception as exc:
        log_error(vault, "conversation.owner_profile identity load failed", exc)
    try:
        from .primer_index import _identity_core

        core = _identity_core(vault) or {}
        roster = core.get("roster") or []
        if roster:
            people = "; ".join(
                f"{r.get('name')} ({r.get('relation')})" if isinstance(r, dict) else str(r)
                for r in roster
            )
            parts.append("IDENTITY_CORE\n" + file_line(vault / "primer" / "identity-core.md", stable=True) + f"\nHousehold cast: {people}")
    except Exception as exc:
        log_error(vault, "conversation.owner_profile roster load failed", exc)
    try:
        style = (vault / "primer" / "operating-style.md").read_text(encoding="utf-8")
        from .standing_instructions import render_standing_instructions

        standing, omitted = render_standing_instructions(style)
        if standing:
            parts.append("Standing instructions from the user about how to behave "
                         "(honor these every turn):\n" + file_line(
                             vault / "primer" / "operating-style.md", default_ttl_days=30,
                         ) + "\n" + standing)
        if omitted:
            get_logger(vault).info("conversation.standing_instructions.omitted count=%s ids=%s",
                                   len(omitted), ",".join(omitted))
    except FileNotFoundError:
        pass
    except Exception as exc:
        log_error(vault, "conversation.owner_profile operating-style load failed", exc)
    parts.append(_self_identity_line(vault))
    return "\n\n".join(p for p in parts if p)


_SELF_STORY_TRIGGER = __import__("re").compile(
    r"\b(about (yourself|you\b)|your (story|history|life|past|origin|beginnings|memory of yourself)"
    r"|who are you|how did you (start|begin|come to be)|tell me about you\b"
    r"|what have you (done|been through)|your own (words|experience))\b",
    __import__("re").IGNORECASE,
)


def _self_story_context(vault: Path, text: str) -> str:
    """When the user asks about the agent itself, inject the autobiography:
    recent self-episodes (Layer B), ratified beliefs, and voice provenance.
    Deterministic — assembled from records, so the story cannot be
    confabulated; a thin Layer B yields a thin (honest) story."""
    if not _SELF_STORY_TRIGGER.search(text or ""):
        return ""
    parts: list[str] = []
    episodes_dir = vault / "self" / "episodes"
    if episodes_dir.exists():
        from ..frontmatter import load_markdown

        rows = []
        for p in sorted(episodes_dir.glob("*.md"), reverse=True)[:12]:
            try:
                fm = load_markdown(p).frontmatter
                rows.append(f"- ({fm.get('created')}) {fm.get('summary')}")
            except Exception:
                continue
        if rows:
            parts.append("Recent events in your own life (deterministic records — safe to narrate):\n" + "\n".join(rows))
    beliefs_dir = vault / "self" / "beliefs"
    if beliefs_dir.exists():
        from ..frontmatter import load_markdown

        rows = []
        for p in sorted(beliefs_dir.glob("*.md"))[:8]:
            try:
                fm = load_markdown(p).frontmatter
                rows.append(f"- {fm.get('summary') or p.stem}")
            except Exception:
                continue
        if rows:
            parts.append("Your ratified self-beliefs:\n" + "\n".join(rows))
    try:
        core = (vault / "primer" / "identity-core.md").read_text(encoding="utf-8")
        if "Voice Provenance" in core:
            prov = core.split("## Voice Provenance", 1)[1].strip()[:500]
            parts.append("How your voice was formed (provenance):\n" + prov)
    except Exception:
        pass
    if not parts:
        return ""
    return "SELF_STORY (your own autobiography, from your records):\n\n" + "\n\n".join(parts)


def _self_identity_line(vault: Path) -> str:
    """The assistant's name identity, stated deterministically from the
    kernel every turn. The prompt's {{self}} token renders as the nickname,
    while kernel materials carry the canonical name — without this line the
    model reconciles the two by disowning one of its own names (observed at
    the first live Wipe Test: the agent disowned its own canonical name)."""
    try:
        from .primer_index import _identity_core

        assistant = (_identity_core(vault) or {}).get("assistant") or {}
        canonical = str(assistant.get("canonical_name") or assistant.get("name") or "").strip()
        nickname = str(assistant.get("nickname") or "").strip()
        if not canonical:
            return ""
        freshness = file_line(vault / "primer" / "identity-core.md", stable=True)
        if nickname and nickname != canonical:
            return (f"Your identity kernel: your canonical name is {canonical}; you go by {nickname}. "
                    f"{freshness} Both are your names.")
        return f"Your identity kernel: your name is {canonical}. {freshness}"
    except Exception as exc:
        log_error(vault, "conversation.self_identity load failed", exc)
        return ""


def _rolling_history(vault: Path, conversation_id: str | None) -> str:
    """The last stretch of this conversation, verbatim. The agent must see
    the actual back-and-forth — summaries alone cannot hold a thread."""
    try:
        turns = conversation_history(vault, conversation_id)
    except Exception:
        return ""
    if not turns:
        return ""
    turns = turns[-_HISTORY_TURNS:]
    lines = []
    for turn in turns:
        speaker = str(turn.get("speaker") or "").strip() or "USER"
        lines.append(f"{speaker}: {turn.get('text', '')}")
    history = "\n".join(lines)
    if len(history) > _HISTORY_CHARS:
        history = history[-_HISTORY_CHARS:]
        cut = history.find("\n")
        if cut > 0:
            history = history[cut + 1:]
    return history


def _retrieval_context(
    *, vault: Path, text: str, conversation_id: str | None, db_path: Path | None,
) -> str | RetrievalPacket:
    try:
        from ..config import load_config
        from .context_budget import budget_from_config
        from .retrieval import assemble_context

        record_inline_step("conversation.retrieval")
        # Retain complete ranked records until the provider boundary. That
        # boundary applies both caps even when the provider window is wider.
        budget = budget_from_config(load_config())["final_context_chars"]
        return assemble_context(
            text, vault=vault, conversation_id=conversation_id, db_path=db_path,
            lean=True, budget_chars=budget,
        )
    except Exception as exc:
        log_error(vault, "conversation.retrieval", exc)
        return ""


def _active_ingestion_context(vault: Path) -> str:
    """If files or documents were recently assimilated into the vault (last 24h),
    keep a concise focus block in context so follow-up questions have
    immediate working awareness of those documents without relying solely
    on cold vector retrieval."""
    try:
        path = vault / "state" / "active_ingestion.json"
        if not path.exists():
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ""
        timestamp = data.get("timestamp")
        if timestamp:
            from datetime import datetime
            try:
                ingested_at = datetime.fromisoformat(timestamp)
                if (datetime.now() - ingested_at).total_seconds() > 86400:
                    return ""
            except Exception:
                pass
        source = data.get("source_path") or "recent import"
        summary = data.get("summary") or ""
        files = data.get("files") or []
        lines = [f"RECENT_INGESTION_FOCUS (documents recently assimilated from {source}):"]
        if summary:
            lines.append(f"Summary: {summary}")
        if files:
            file_sample = files[:12]
            lines.append("Key files:")
            for f in file_sample:
                lines.append(f"- {f}")
            if len(files) > 12:
                lines.append(f"- ... and {len(files) - 12} more files")
        return "\n".join(lines)
    except Exception:
        return ""


def _enforce_interpretation_protocol(
    out: dict[str, Any],
    call_agent,
    *,
    text: str,
    vault: Path,
    db_path: Path | None,
    allow_regeneration: bool = True,
) -> dict[str, Any]:
    """Deterministic IIP enforcement (never an LLM judging an LLM): validate
    the structured hypothesis space, regenerate with the validator's
    complaint at most `iip.max_regenerations` times (owner-set: 1), and on
    exhaustion render the best attempt with an explicit incompleteness
    notice — the requirement is never silently dropped. Every detector fire
    is logged, pass or fail, so detector precision stays visible. The
    whole ladder is disabled at runtime by `iip.validator_enabled`."""
    from ..config import load_config
    from .interpretation import (
        incompleteness_notice,
        log_iip_event,
        query_digest,
        validate_interpretation,
    )

    cfg = load_config().get("iip") or {}
    event: dict[str, Any] = {"detector": "interpretation", "query_digest": query_digest(text)}
    try:
        if not cfg.get("validator_enabled", True):
            event["validated"] = "disabled"
            return out
        max_regens = int(cfg.get("max_regenerations", 1)) if allow_regeneration else 0
        complaints = validate_interpretation(out, db_path=db_path)
        event["first_pass_complaints"] = list(complaints)
        regens = 0
        while complaints and regens < max_regens:
            regens += 1
            feedback = (
                "Your previous answer failed the interpretation protocol: "
                + "; ".join(complaints)
                + ". Produce the full response again with a compliant interpretation object. "
                "Do not mention this correction to the user."
            )
            try:
                out = call_agent(feedback)
            except Exception as exc:
                log_error(vault, "conversation.iip_regeneration", exc)
                break
            complaints = validate_interpretation(out, db_path=db_path)

        # IIP Phase 2: a structurally valid answer can still be wholly
        # in-register — every hypothesis wearing one of the corpus's own
        # favorite frames. The challenge shares the regeneration budget.
        if not complaints:
            try:
                from .attribution_priors import (
                    challenge_feedback,
                    hypotheses_all_in_register,
                    load_attribution_register,
                )

                register = load_attribution_register(vault)
                matched = hypotheses_all_in_register(out, register)
                if matched:
                    challenge: dict[str, Any] = {"priors_matched": matched}
                    event["challenge"] = challenge
                    if regens < max_regens:
                        regens += 1
                        try:
                            out = call_agent(challenge_feedback(matched))
                            complaints = validate_interpretation(out, db_path=db_path)
                            still = None if complaints else hypotheses_all_in_register(out, register)
                            challenge["outcome"] = (
                                "structure_regressed" if complaints
                                else ("still_in_register" if still else "cleared")
                            )
                        except Exception as exc:
                            log_error(vault, "conversation.iip_challenge_regen", exc)
                            challenge["outcome"] = "regeneration_failed"
                    else:
                        challenge["outcome"] = "exhausted"
                    if challenge["outcome"] in {"exhausted", "still_in_register"}:
                        response = str(out.get("response") or "").strip()
                        if response:
                            out = dict(out)
                            out["response"] = (
                                f"{response}\n\n(A note on my own reasoning: every reading "
                                "here leans on frames my records already favor about these "
                                "people — hold them extra loosely.)"
                            )
            except Exception as exc:
                log_error(vault, "conversation.iip_challenge", exc)

        event["regenerations"] = regens
        if complaints:
            event["validated"] = "incomplete"
            event["final_complaints"] = list(complaints)
            response = str(out.get("response") or "").strip()
            if response:
                out = dict(out)
                out["response"] = f"{response}\n\n{incompleteness_notice(complaints)}"
        else:
            event["validated"] = "pass"
        return out
    finally:
        log_iip_event(vault, event)


def _queue_observation(
    *,
    vault: Path,
    text: str,
    response: str,
    tool_calls: list[dict[str, Any]],
    conversation_id: str | None,
    db_path: Path | None,
    owner_turn_id: str | None = None,
    observed_at: str | None = None,
) -> dict[str, Any] | None:
    """Memory capture as an observer: the exchange is finished; the pipeline
    extracts what to remember without the user waiting on it."""
    try:
        from .db import retry_locked
        from .jobs import enqueue_job

        payload = {
            "vault": str(vault),
            "text": text,
            "response": response,
            "turn_observed_at": observed_at,
            "tool_calls": _compact_tool_calls(tool_calls),
            # For the learning loop only: the pipeline above reads the compact
            # form (it goes into a prompt), but what an executor reported back is
            # exactly what a reviewer needs and 1 in 5 real results was cut at
            # 1500 characters. Generous caps; never read by the memory pipeline.
            "tool_calls_full": _full_tool_calls(tool_calls),
            "conversation_id": conversation_id,
        }
        if owner_turn_id:
            payload["owner_turn_id"] = owner_turn_id
        # Retried, not just best-effort: dropping this silently is a real
        # memory-capture loss (the turn is never seen again), not inert
        # telemetry — worth a few hundred ms of retry against transient
        # writer contention (e.g. a reindex mid-chunk).
        job_id = retry_locked(lambda: enqueue_job("capture.observe", payload, db_path=db_path))
        return {"job_type": "capture.observe", "job_id": job_id}
    except Exception as exc:
        log_error(vault, "conversation.queue_observation", exc)
        return None


_FULL_CALLS = 40
_FULL_RESULT_CHARS = 20_000


def _full_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for call in tool_calls[:_FULL_CALLS]:
        result = str(call.get("result") or "")
        if len(result) > _FULL_RESULT_CHARS:
            result = result[: _FULL_RESULT_CHARS - 1] + "…"
        out.append({"tool": call.get("tool"), "args": call.get("args"), "result": result})
    return out


def _compact_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compact = []
    for call in tool_calls[:10]:
        result = str(call.get("result") or "")
        compact.append({
            "tool": call.get("tool"),
            "args": call.get("args"),
            "result": result if len(result) <= 1500 else result[:1497] + "...",
        })
    return compact
