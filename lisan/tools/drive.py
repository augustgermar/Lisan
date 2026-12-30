"""The drive system, v1: session-open callbacks (Phase 2 WO-5).

Zeigarnik as architecture: open loops in the narrative ARE the motivation.
The deficit scorer ranks unresolved loops; the single delivery seam is
session open (the v1 action budget — queue-for-next-session only), and the
callback is always phrased as a question, because closure detection can be
wrong and epistemic humility in the phrasing buys fault tolerance in the
detection: a wrong question degrades to checking in; a wrong assertion is
a hard frame drop.

Failure-mode defenses, all mechanical:
- *Nagging*: at most one callback per session open; per-loop cooldown
  (default 7 days), stamped into the loop's ``last_callback``.
- *Resurrection*: only ``status: active`` loops are ever considered, and
  the phrasing is interrogative by construction.
- *Immortal tension*: salience decays linearly to zero unless the loop is
  refreshed (its ``updated`` date advances); a loop nobody has touched in
  ``max_age_days`` goes silent on its own.
- *To-do-app smell*: loops linked to a first-person episode (the agent did
  work, made a commitment, was wrong) carry a stake bonus and outrank pure
  user reminders.

Selection, inclusion, channel acknowledgment and confirmed allowance
consumption have distinct ``drive.callback.*`` markers. A channel
acknowledgment is not evidence that the owner read or answered.
"""
from __future__ import annotations

import fcntl
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, TextIO

from ..frontmatter import load_markdown, write_markdown
from .log import get_logger, log_error

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "cooldown_days": 7,
    "min_score": 2.0,
    "max_age_days": 45,
    # A loop asked about this many times without being resolved retires from
    # callbacks for good — asking a third time is nagging, whatever the
    # cooldown says. (Capstone cycle 1 finding.)
    "max_callbacks": 2,
}

_SALIENCE = {"low": 1.0, "medium": 2.0, "high": 3.0}


def drive_config(config: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULTS)
    out.update((config or {}).get("drive") or {})
    return out


def _parse_day(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def loop_score(fm: dict[str, Any], now: date | None = None, *, max_age_days: int = 45) -> float:
    """Deterministic deficit score for one active loop. Zero means silent."""
    now = now or date.today()
    created = _parse_day(fm.get("created")) or now
    updated = _parse_day(fm.get("updated")) or created
    age_days = max(0, (now - created).days)
    staleness = max(0, (now - updated).days)

    decay = max(0.0, 1.0 - staleness / float(max_age_days))
    if decay == 0.0:
        return 0.0
    salience = _SALIENCE.get(str(fm.get("significance") or "low"), 1.0)
    if str(fm.get("priority") or "") == "high":
        salience += 1.0
    stake = 2.0 if any(str(link).startswith("self_episode.") for link in (fm.get("links") or [])) else 0.0
    age_component = min(2.0, age_days / 7.0)  # tension builds over the first two weeks
    return round((salience + stake + age_component) * decay, 3)


def phrase_question(fm: dict[str, Any]) -> str:
    """Interrogative by construction — never an assertion — and attributed
    to whoever actually owns the thread: an agent-owned loop is the agent's
    own note, not something the user said (capstone cycle 1 finding)."""
    owner_question = str(fm.get("owner_question") or "").strip()
    if owner_question:
        question = owner_question.rstrip()
        if not question.endswith("?"):
            question += "?"
        return question
    subject = str(fm.get("summary") or fm.get("title") or "that open thread").strip().rstrip(".!")
    if str(fm.get("owner") or "") == "agent":
        question = f'I have an open note of my own — "{subject}" — did that ever get sorted?'
    else:
        question = f'Earlier you mentioned "{subject}" — did that ever get anywhere?'
    assert question.endswith("?")
    return question


def scored_loops(vault: Path, now: date | None = None, *, max_age_days: int = 45) -> list[dict[str, Any]]:
    """All active loops with their scores, best first."""
    out: list[dict[str, Any]] = []
    root = vault / "open_loops"
    if not root.exists():
        return out
    for path in sorted(root.glob("*.md")):
        try:
            fm = dict(load_markdown(path).frontmatter)
        except Exception:
            continue
        if str(fm.get("type") or "") != "open_loop":
            continue
        if str(fm.get("status") or "") != "active":
            continue
        out.append({"path": path, "frontmatter": fm, "score": loop_score(fm, now, max_age_days=max_age_days)})
    out.sort(key=lambda item: (-item["score"], str(item["frontmatter"].get("id") or "")))
    return out


def _in_cooldown(fm: dict[str, Any], now: date, cooldown_days: int) -> bool:
    last = _parse_day(fm.get("last_callback"))
    return last is not None and (now - last).days < cooldown_days


@dataclass(slots=True)
class CallbackReservation:
    """An in-flight callback held until the presenting transport finishes.

    The nonblocking vault-local lock excludes other CLI/bot opens across
    processes. Closing the handle also releases it on process exit. No
    allowance, cooldown or owner-inquiry write happens at selection.
    """

    vault: Path
    path: Path
    loop_id: str
    question: str
    conversation_id: str | None
    lock: TextIO
    clock_day: date | None
    included: bool = False

    def render(self, response: str) -> str:
        """Append the selected question, never model-supplied callback text."""
        doc = load_markdown(self.path)
        fm = doc.frontmatter
        if (
            self.lock.closed
            or fm.get("status") != "active"
            or str(fm.get("id") or self.path.stem) != self.loop_id
            or " ".join(phrase_question(fm).split()) != self.question
        ):
            return response
        self.included = True
        get_logger(self.vault).info(f"drive.callback.included loop={self.loop_id}")
        return f"{response}\n\n{self.question}"

    def finish(
        self, *, acknowledged: bool = False, channel: str = "", reason: str = "omitted",
    ) -> bool:
        """Consume one allowance on channel acknowledgment, not selection."""
        if self.lock.closed:
            return False
        try:
            logger = get_logger(self.vault)
            if not self.included or not acknowledged:
                logger.info(f"drive.callback.released loop={self.loop_id} reason={reason}")
                return False
            acknowledged_at = datetime.now(UTC)
            logger.info(f"drive.callback.acknowledged loop={self.loop_id} channel={channel}")
            doc = load_markdown(self.path)
            fm = doc.frontmatter
            if (
                fm.get("status") != "active"
                or str(fm.get("id") or self.path.stem) != self.loop_id
                or " ".join(phrase_question(fm).split()) != self.question
            ):
                logger.info(f"drive.callback.unrecorded loop={self.loop_id} reason=loop_changed")
                return False
            write_markdown(
                self.path,
                {
                    **fm,
                    "last_callback": (self.clock_day or acknowledged_at.astimezone().date()).isoformat(),
                    "callback_count": int(fm.get("callback_count") or 0) + 1,
                    "owner_inquiry_conversation_id": self.conversation_id or "",
                    "owner_inquiry_delivered_at": acknowledged_at.isoformat(),
                },
                doc.body,
            )
            logger.info(
                f"drive.callback.delivered loop={self.loop_id} conversation={self.conversation_id or '-'}"
            )
            # A reply is handled separately by enrichment, and only once the
            # acknowledged inquiry has a conversation ID stamped on its loop.
            if self.conversation_id:
                from .transcripts import append_transcript

                try:
                    append_transcript(
                        vault=self.vault, conversation_id=self.conversation_id,
                        speaker="LISAN", text=self.question,
                    )
                except Exception as exc:
                    log_error(self.vault, f"drive.callback transcript failed for {self.loop_id}", exc)
            return True
        except Exception as exc:
            log_error(self.vault, f"drive.callback finalize failed for {self.loop_id}", exc)
            return False
        finally:
            self.lock.close()


def session_open_callback(
    vault: Path,
    conversation_id: str | None = None,
    *,
    config: dict[str, Any] | None = None,
    now: date | None = None,
) -> CallbackReservation | None:
    """Reserve at most one candidate without spending its allowance."""
    cfg = drive_config(config)
    if not cfg.get("enabled", True):
        return None
    from .authority import rule as authority_rule

    if not authority_rule("drive.session_callback", vault=vault, config=config, audit=False).allowed:
        return None
    root = vault / "open_loops"
    if not root.is_dir():
        return None
    day = now or date.today()
    logger = get_logger(vault)
    handle = (root / ".callback.lock").open("a", encoding="utf-8")
    reservation = None
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("drive.callback.suppressed reason=reserved")
            return None
        for item in scored_loops(vault, day, max_age_days=int(cfg["max_age_days"])):
            fm, path, score = item["frontmatter"], item["path"], item["score"]
            loop_id = str(fm.get("id") or path.stem)
            if score < float(cfg["min_score"]):
                break  # sorted: nothing below threshold can follow
            if int(fm.get("callback_count") or 0) >= int(cfg["max_callbacks"]):
                logger.info(f"drive.callback.suppressed loop={loop_id} reason=exhausted")
                continue
            if _in_cooldown(fm, day, int(cfg["cooldown_days"])):
                logger.info(f"drive.callback.suppressed loop={loop_id} reason=cooldown")
                continue
            logger.info(f"drive.callback.selected loop={loop_id} score={score}")
            reservation = CallbackReservation(
                vault, path, loop_id, " ".join(phrase_question(fm).split()),
                conversation_id, handle, now,
            )
            return reservation
        return None
    finally:
        if reservation is None:
            handle.close()
