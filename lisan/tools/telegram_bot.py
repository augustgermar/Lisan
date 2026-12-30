"""Telegram bridge for Lisan.

Drives the same chat-turn pipeline as the interactive CLI
(:func:`lisan.tools.chat._process_chat_turn`) over Telegram long-polling.
Pure standard library (``urllib``) — no third-party dependency, matching
Lisan's stdlib-only core.

Configuration is read from the environment (never committed):

    LISAN_TELEGRAM_TOKEN     Bot token from @BotFather (required).
    LISAN_TELEGRAM_ALLOWED   Comma-separated numeric Telegram user IDs allowed
                             to talk to the bot. Empty/unset means refuse
                             everyone (safe default) — set it to your own id.

A ``telegram`` block in ``config.json`` may supply the same values
(``token`` / ``allowed_user_ids``); the environment takes precedence.
"""
from __future__ import annotations

import json
import os
import platform
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import load_config
from ..paths import vault_root
from ..utils import today_iso
from .chat import _process_chat_turn, startup_check
from .log import get_logger, log_error
from .transcripts import append_transcript

_API_URL = "https://api.telegram.org/bot{token}/{method}"
_MSG_LIMIT = 4096          # Telegram hard limit per message
_POLL_TIMEOUT = 50         # long-poll seconds (server holds the request)
_HTTP_MARGIN = 15          # socket timeout beyond the long-poll window
_SPLIT_THRESHOLD = 3500    # a text this close to the 4096 cap is likely a client-split fragment
_SPLIT_FOLLOWUP_SECONDS = 8.0  # how long to wait for the rest of a split message

_HELP_TEXT = (
    "Lisan over Telegram.\n\n"
    "Just send a message and I'll respond and remember what matters.\n\n"
    "Commands:\n"
    "/new — start a fresh conversation\n"
    "/domain <name> — pin the retrieval domain (no arg clears it)\n"
    "/trust 30m — run approval-gated actions without asking, for a while (/trust off to end)\n"
    "/logs [N] [errors] — recent log lines; 'errors' shows only warnings/errors\n"
    "/status — read-only live service, queue, and confirmation status\n"
    "/confirmations — pending Adjutant confirmations\n"
    "approve <id> / deny <id> — resolve a confirmation\n"
    "/help — this message"
)

# Telegram displays these entries when the owner types ``/``. Commands that
# require an id or free-form text remain documented in /help instead.
_TELEGRAM_COMMANDS = [
    {"command": "help", "description": "Show help and available commands"},
    {"command": "status", "description": "Show read-only service and queue status"},
    {"command": "confirmations", "description": "Review pending confirmations"},
    {"command": "new", "description": "Start a fresh conversation"},
    {"command": "domain", "description": "Set or clear the retrieval domain"},
    {"command": "trust", "description": "Temporarily manage approval trust"},
    {"command": "logs", "description": "Show recent logs"},
]


def _telegram_api(token: str, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    """Call a Telegram Bot API method. Stdlib-only; raises on transport error."""
    url = _API_URL.format(token=token, method=method)
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class _ChatState:
    """Per-Telegram-chat state, mirroring what run_chat threads between turns."""

    def __init__(self, conversation_id: str) -> None:
        self.conversation_id = conversation_id
        self.advice_history: list[dict[str, str]] = []
        self.advice_context_active = False
        self.advice_topic: str | None = None
        self.domain_override: str | None = None
        self.trust_until: float = 0.0  # /trust — standing approval expiry (epoch seconds)


def _fragment_key(update: dict[str, Any]) -> tuple[int, int] | None:
    """(chat_id, user_id) for a plain text message update, else None.
    Only these are candidates for split-message coalescing."""
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    text = message.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    chat_id = (message.get("chat") or {}).get("id")
    user_id = (message.get("from") or {}).get("id")
    if chat_id is None or user_id is None:
        return None
    return int(chat_id), int(user_id)


def _coalesce_split_messages(updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rejoin messages the sender's Telegram client split at the 4096-char cap.

    A long paste arrives as back-to-back fragments, each its own update; left
    alone, each becomes a separate turn — and an instruction like "save all of
    this" lands in a turn that no longer contains the "this" (2026-07-25: a
    three-part brief lost two parts exactly this way). A fragment is recognized
    by running up against the message limit: only a text message of
    _SPLIT_THRESHOLD chars or more absorbs the next text message from the same
    chat and sender. Normal rapid-fire messages stay separate turns."""
    out: list[dict[str, Any]] = []
    last_fragment_len = 0
    for update in updates:
        key = _fragment_key(update)
        if key is not None and out and _fragment_key(out[-1]) == key and last_fragment_len >= _SPLIT_THRESHOLD:
            text = update["message"]["text"]
            out[-1]["message"]["text"] += "\n" + text
            last_fragment_len = len(text)
            continue
        out.append(update)
        last_fragment_len = len(update["message"]["text"]) if key is not None else 0
    return out


def _chunk(text: str, limit: int = _MSG_LIMIT) -> list[str]:
    """Split text into <=limit pieces, preferring newline boundaries."""
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def _status_text(vault: Path, db_path: Path | None) -> str:
    """Compact, deterministic status card for Telegram; never invokes an LLM."""
    from .adjutant_confirmations import list_pending
    from .self_model import render_self_state, snapshot_self_state

    state = snapshot_self_state(vault, db_path)
    lines = ["Lisan status (read-only)", render_self_state(state)]
    pending = list_pending(db_path)
    lines.append(f"Pending confirmations: {len(pending)}")
    conn = None
    try:
        from .db import connect
        from .rebuild_index import ensure_index_schema

        conn = connect(db_path)
        ensure_index_schema(conn)
        approved = conn.execute(
            "SELECT COUNT(*) FROM confirmations WHERE status='pending' AND resolution='approved'"
        ).fetchone()[0]
        orphaned = conn.execute(
            """SELECT COUNT(*) FROM confirmations c
               LEFT JOIN files f ON f.id = c.task_id
               WHERE c.status='pending' AND c.resolution='approved'
                 AND (f.id IS NULL OR f.task_kind IS NULL)"""
        ).fetchone()[0]
        lines.append(f"Approved awaiting execution: {approved}")
        if orphaned:
            lines.append(f"WARNING: orphaned approved confirmations: {orphaned}")
    except Exception:
        lines.append("Approved awaiting execution: unavailable")
    finally:
        if conn is not None:
            conn.close()
    reports = vault / "reports" / "self-repair-proposals"
    proposal_states: dict[str, int] = {}
    if reports.exists():
        from ..frontmatter import load_markdown

        for path in reports.glob("*.md"):
            try:
                status = str(load_markdown(path).frontmatter.get("status") or "unknown")
            except Exception:
                status = "unreadable"
            proposal_states[status] = proposal_states.get(status, 0) + 1
    if proposal_states:
        lines.append("Self-repair proposals: " + ", ".join(f"{k}={v}" for k, v in sorted(proposal_states.items())))
    return "\n".join(lines)


class TelegramBot:
    def __init__(
        self,
        *,
        token: str,
        allowed_user_ids: set[int],
        vault: Path,
        provider: str | None = None,
        model: str | None = None,
        db_path: Path | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.token = token
        self.allowed_user_ids = allowed_user_ids
        self.vault = vault
        self.provider = provider
        self.model = model
        self.db_path = db_path
        self.config = config if config is not None else load_config()
        self._chats: dict[int, _ChatState] = {}
        self._offset: int | None = None
        self._pending_updates: list[dict[str, Any]] = []

    # ── Telegram transport (mockable in tests) ──────────────────────────────
    def _call_api(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        return _telegram_api(self.token, method, params, timeout=timeout)

    def _send_message(
        self, chat_id: int, text: str, *, reply_markup: dict[str, Any] | None = None,
        require_ack: bool = False,
    ) -> bool:
        pieces = _chunk(text)
        if not pieces:
            return False
        acknowledged = True
        for index, piece in enumerate(pieces):
            try:
                params: dict[str, Any] = {"chat_id": chat_id, "text": piece}
                if reply_markup is not None and index == len(pieces) - 1:
                    params["reply_markup"] = reply_markup
                result = self._call_api("sendMessage", params, timeout=30)
                if result.get("ok") is not True:
                    acknowledged = False
            except Exception as exc:  # network hiccup shouldn't kill the bot
                log_error(self.vault, "telegram sendMessage failed", exc)
                acknowledged = False
            if require_ack and not acknowledged:
                # The callback is last. Don't continue to it if an earlier
                # response chunk was rejected or did not give us a receipt.
                break
        return acknowledged

    def _typing(self, chat_id: int) -> None:
        try:
            self._call_api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
        except Exception:
            pass  # purely cosmetic

    def _typing_keepalive(self, chat_id: int):
        """Telegram shows a chat action for only ~5 seconds; a turn takes
        8-25. Refresh the indicator until the reply is ready, so the pause
        never reads as the bot having gone quiet. Returns a stop callable."""
        stop = threading.Event()

        interval = float(getattr(self, "typing_refresh_seconds", 4.0))

        def _loop() -> None:
            while not stop.is_set():
                self._typing(chat_id)
                stop.wait(interval)

        thread = threading.Thread(target=_loop, daemon=True, name="typing-keepalive")
        thread.start()
        return stop.set

    # ── State + auth ────────────────────────────────────────────────────────
    def _is_allowed(self, user_id: int) -> bool:
        return user_id in self.allowed_user_ids

    def _state_for(self, chat_id: int) -> _ChatState:
        state = self._chats.get(chat_id)
        if state is None:
            state = _ChatState(conversation_id=f"telegram-{chat_id}-{today_iso()}")
            self._chats[chat_id] = state
        return state

    # ── Update handling (unit-tested without network) ───────────────────────
    def handle_update(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            self._handle_callback_query(callback)
            return
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id = chat.get("id")
        user_id = sender.get("id")
        if chat_id is None or user_id is None:
            return

        if not self._is_allowed(int(user_id)):
            self._send_message(int(chat_id), "Not authorized.")
            get_logger(self.vault).warning("telegram: rejected unauthorized user %s", user_id)
            return

        # A message often arrives inside a ~45s darkwake on a sleeping Mac;
        # without pinning the machine awake, a turn that outgrows the window
        # freezes mid-reply until the next wake (2026-07-06: 15 minutes,
        # read as a crashed agent and got the process killed).
        from .wake import hold_awake

        with hold_awake(f"telegram turn chat={chat_id}"):
            # An access-list member is not necessarily the owner. Require
            # a sole authorized user in a direct, original, unquoted message.
            owner_turn = (chat.get("type") == "private" and int(chat_id) == int(user_id)
                          and len(self.allowed_user_ids) == 1 and update.get("message") is message
                          and not any(key in message for key in (
                              "forward_origin", "forward_date", "is_automatic_forward", "via_bot",
                              "reply_to_message", "external_reply", "quote", "sender_chat",
                          )))
            self._handle_text(int(chat_id), text.strip(), authenticated_owner_turn=owner_turn)

    def _handle_text(self, chat_id: int, text: str, *, authenticated_owner_turn: bool = False) -> None:
        state = self._state_for(chat_id)
        lowered = text.lower()

        if lowered in ("/start", "/help"):
            self._send_message(chat_id, _HELP_TEXT)
            return
        if lowered in ("/status", "/health"):
            try:
                self._send_message(chat_id, _status_text(self.vault, self.db_path))
            except Exception as exc:
                log_error(self.vault, "telegram status failed", exc)
                self._send_message(chat_id, f"Status unavailable (it is logged): {exc}")
            return
        if lowered in ("/new", "/reset"):
            from .narrative_state import reset_narrative_state

            reset_narrative_state(self.vault, state.conversation_id)
            state.conversation_id = f"telegram-{chat_id}-{int(time.time())}"
            state.advice_history = []
            state.advice_context_active = False
            state.advice_topic = None
            state.trust_until = 0.0  # standing trust does not survive a conversation reset
            self._send_message(chat_id, "Started a fresh conversation.")
            return
        if lowered.startswith("/domain") or lowered.startswith("/arena"):
            parts = text.split(maxsplit=1)
            state.domain_override = parts[1].strip().lower() if len(parts) > 1 and parts[1].strip() else None
            msg = f"Domain set to: {state.domain_override}" if state.domain_override else "Domain cleared (auto-detect)."
            self._send_message(chat_id, msg)
            return
        if lowered.startswith("/trust"):
            self._send_message(chat_id, self._trust_command(state, text))
            return
        # Adjutant confirmations: approve/deny/list, handled before the
        # model ever sees the text — authority decisions are deterministic.
        from .adjutant_confirmations import confirmation_command_response

        confirmation_reply = confirmation_command_response(self.vault, text, db_path=self.db_path)
        if confirmation_reply is not None:
            markup = None
            if lowered in ("/confirmations", "/pending"):
                from .adjutant_confirmations import pending_confirmation_keyboard

                markup = pending_confirmation_keyboard(self.vault, self.db_path)
            self._send_message(chat_id, confirmation_reply, reply_markup=markup)
            return
        if lowered.startswith("/logs"):
            from .log import tail_log

            n = 20
            errors_only = False
            for part in lowered.split()[1:]:
                if part in ("errors", "error", "err"):
                    errors_only = True
                    continue
                try:
                    n = int(part)
                except ValueError:
                    pass
            self._send_message(chat_id, tail_log(self.vault, lines=n, errors_only=errors_only) or "(no logs)")
            return

        # Normal turn — keep "typing" alive while the model works, then reply.
        stop_typing = self._typing_keepalive(chat_id)
        try:
            result = _process_chat_turn(
                vault=self.vault,
                conversation_id=state.conversation_id,
                text=text,
                provider=self.provider,
                model=self.model,
                advice_history=state.advice_history,
                advice_context_active=state.advice_context_active,
                advice_topic=state.advice_topic,
                domain_override=state.domain_override,
                db_path=self.db_path,
                approval_fn=self._approval_fn_for(chat_id),
                authenticated_owner_turn=authenticated_owner_turn,
                enable_drive_callback=True,
            )
        except Exception as exc:
            stop_typing()
            log_error(self.vault, "telegram turn failed", exc)
            self._send_message(chat_id, f"Something went wrong handling that: {exc}")
            return

        stop_typing()
        callback = result.get("_drive_callback")
        acknowledged = False
        try:
            response = str(result.get("response") or "").strip()
            self._update_state_after_turn(state, result, text, response)
            if not response:
                # An empty response means the pipeline swallowed an error (it only
                # sets result["error"] on the generic-exception path). Silence reads
                # as the bot ignoring the user — always say what happened instead.
                err = str(result.get("error") or "").strip()
                response = (
                    f"Something went wrong handling that (it's logged): {err}"
                    if err else
                    "I couldn't produce a response to that one — the failure is logged."
                )
            if callback:
                acknowledged = self._send_message(chat_id, response, require_ack=True)
            else:
                self._send_message(chat_id, response)
        finally:
            if callback:
                callback.finish(
                    acknowledged=acknowledged, channel="telegram", reason="delivery_unacknowledged",
                )

    def _handle_callback_query(self, callback: dict[str, Any]) -> None:
        """Handle durable confirmation buttons outside an approval wait."""
        sender = (callback.get("from") or {}).get("id")
        callback_id = str(callback.get("id") or "")
        data = str(callback.get("data") or "")
        if sender is None or not self._is_allowed(int(sender)):
            if callback_id:
                try:
                    self._call_api(
                        "answerCallbackQuery",
                        {"callback_query_id": callback_id, "text": "Not authorized.", "show_alert": True},
                        timeout=10,
                    )
                except Exception:
                    pass
            return
        from .adjutant_confirmations import confirmation_callback_response

        reply, _confirmation_id = confirmation_callback_response(self.vault, data, db_path=self.db_path)
        if reply is None:
            return
        if callback_id:
            try:
                self._call_api(
                    "answerCallbackQuery",
                    {"callback_query_id": callback_id, "text": reply[:200]},
                    timeout=10,
                )
            except Exception:
                pass
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        if chat_id is not None and message_id is not None:
            try:
                self._call_api(
                    "editMessageReplyMarkup",
                    {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
                    timeout=10,
                )
            except Exception:
                pass
        if chat_id is not None:
            self._send_message(int(chat_id), reply)

    def _update_state_after_turn(self, state: _ChatState, result: dict[str, Any], text: str, response: str) -> None:
        """Mirror run_chat's advice-context bookkeeping so multi-turn advice works."""
        if response and not result.get("provider_failure") and result.get("route") == "advice":
            state.advice_context_active = True
            state.advice_topic = str(result.get("topic") or state.advice_topic or "")
            state.advice_history.append({"speaker": "user", "text": str(result.get("content_text") or text)})
            state.advice_history.append({"speaker": "assistant", "text": response})
            append_transcript(vault=self.vault, conversation_id=state.conversation_id, speaker="LISAN", text=response)
        else:
            state.advice_context_active = False
            if result.get("route") != "advice":
                state.advice_topic = None

    # ── Standing trust (/trust) ─────────────────────────────────────────────
    _TRUST_MAX_SECONDS = 8 * 3600.0
    _TRUST_ARG_RE = re.compile(r"^(\d+)\s*(s|sec|secs|m|min|mins|h|hr|hrs)?$")

    def _trust_command(self, state: _ChatState, text: str) -> str:
        """Session-scoped standing approval: while active, approval-gated
        actions run without the per-step prompt, each one announced. Expires
        on its own, on /trust off, and on /new — trust is a window the owner
        opens, never a switch that stays flipped."""
        parts = text.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        now = time.time()
        if not arg:
            if state.trust_until > now:
                minutes = int((state.trust_until - now) // 60) + 1
                return (
                    f"Standing trust is ON for another ~{minutes} min — gated actions run "
                    "without asking (I announce each one). /trust off to end it."
                )
            return "Standing trust is off — every gated action asks first. /trust 30m or /trust 2h to open a window."
        if arg in ("off", "stop", "end", "0"):
            state.trust_until = 0.0
            return "Standing trust ended — back to per-action approvals."
        match = self._TRUST_ARG_RE.match(arg)
        if not match:
            return "I didn't understand that window. Try /trust 30m, /trust 2h, or /trust off."
        value, unit = int(match.group(1)), (match.group(2) or "m")
        seconds = value * (3600.0 if unit.startswith("h") else 1.0 if unit.startswith("s") else 60.0)
        seconds = min(seconds, self._TRUST_MAX_SECONDS)
        state.trust_until = now + seconds
        get_logger(self.vault).info("telegram: standing trust granted for %ds", int(seconds))
        return (
            f"Standing trust ON for the next {int(seconds // 60)} min: I'll run gated actions "
            "without asking and tell you each time. /trust off ends it early."
        )

    # ── Interactive approval over chat ──────────────────────────────────────
    _APPROVE_WORDS = {"yes", "y", "approve", "approved", "go", "go ahead", "do it", "ok", "okay", "sure", "yep"}
    _DENY_WORDS = {"no", "n", "deny", "denied", "nope", "stop", "cancel", "don't", "dont", "do not", "skip", "skip it"}
    approval_timeout_seconds = 180.0

    def _approval_fn_for(self, chat_id: int):
        """Ask the owner in-chat and wait for their reply. This is the
        approval gate, live on Telegram: the action runs only on an explicit
        yes, and every other message is buffered as normal conversation."""

        def approve(tool_name: str, args: dict[str, Any]) -> bool:
            import uuid

            description = str(args.get("task") or json.dumps(args, ensure_ascii=True)[:400])
            state = self._state_for(chat_id)
            if tool_name not in {"create_skill", "update_skill"} and time.time() < state.trust_until:
                get_logger(self.vault).info("telegram: %s auto-approved (standing trust): %s", tool_name, description[:200])
                self._send_message(chat_id, f"⚙️ Auto-approved (standing trust): {description[:300]}")
                return True

            nonce = uuid.uuid4().hex[:10]
            keyboard = {
                "inline_keyboard": [[
                    {"text": "✅ Approve", "callback_data": f"approve:{nonce}"},
                    {"text": "❌ Deny", "callback_data": f"deny:{nonce}"},
                ]]
            }
            try:
                approval_text = f"⚙️ I need your approval to run this:\n\n{description}"
                # Skill proposals can be several thousand characters. Telegram
                # limits a message to 4096 characters, so send review text in
                # readable chunks and attach the approval buttons to the last.
                chunks = [approval_text[index:index + 3000] for index in range(0, len(approval_text), 3000)]
                for index, chunk in enumerate(chunks):
                    payload = {"chat_id": chat_id, "text": chunk}
                    if index == len(chunks) - 1:
                        payload["reply_markup"] = keyboard
                    self._call_api("sendMessage", payload, timeout=30)
            except Exception as exc:
                log_error(self.vault, "telegram approval prompt failed", exc)
                return False
            verdict = self._await_approval(chat_id, nonce, timeout=float(self.approval_timeout_seconds))
            if verdict is None:
                self._send_message(chat_id, "No reply in time — skipping it. Ask again when you're ready.")
                return False
            if verdict:
                self._send_message(chat_id, "Approved — on it.")
                return True
            self._send_message(chat_id, "Okay — not running it.")
            return False

        return approve

    def _await_approval(self, chat_id: int, nonce: str, timeout: float) -> bool | None:
        """Wait for a button tap (callback query carrying our nonce) or a
        typed yes/no from the owner. Everything else buffers as conversation.
        Returns True/False on a verdict, None on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            params: dict[str, Any] = {"timeout": 10}
            if self._offset is not None:
                params["offset"] = self._offset
            try:
                payload = self._call_api("getUpdates", params, timeout=10 + _HTTP_MARGIN)
            except Exception:
                continue
            for update in payload.get("result") or []:
                self._offset = int(update["update_id"]) + 1

                callback = update.get("callback_query") or {}
                if callback:
                    sender = (callback.get("from") or {}).get("id")
                    data = str(callback.get("data") or "")
                    if sender is not None and self._is_allowed(int(sender)) and data.endswith(f":{nonce}"):
                        try:
                            self._call_api("answerCallbackQuery", {"callback_query_id": callback.get("id")}, timeout=10)
                        except Exception:
                            pass
                        return data.startswith("approve:")
                    continue  # stale/foreign button tap: drop

                message = update.get("message") or {}
                sender = (message.get("from") or {}).get("id")
                chat = (message.get("chat") or {}).get("id")
                text = message.get("text")
                if chat == chat_id and sender is not None and self._is_allowed(int(sender)) and isinstance(text, str):
                    lowered = text.strip().lower().rstrip(".!")
                    if lowered in self._APPROVE_WORDS:
                        return True
                    if lowered in self._DENY_WORDS:
                        return False
                    # Anything else from the owner is conversation, not a
                    # verdict: buffer it and keep waiting for the buttons or
                    # a yes/no. (Until 2026-07-26 any non-yes text counted as
                    # a decline — a split-message fragment landing mid-prompt
                    # silently vetoed the action.)
                    self._pending_updates.append(update)
                    continue
                self._pending_updates.append(update)
        return None

    # ── Long-poll loop ──────────────────────────────────────────────────────
    def poll_once(self) -> int:
        """Fetch and dispatch one batch of updates. Returns the count handled."""
        # Messages that arrived while we were waiting on an approval reply
        # were buffered; they are part of the conversation and go first.
        while self._pending_updates:
            pending, self._pending_updates = self._pending_updates, []
            for update in _coalesce_split_messages(pending):
                try:
                    self.handle_update(update)
                except Exception as exc:
                    log_error(self.vault, "telegram pending update error", exc)
        params: dict[str, Any] = {"timeout": _POLL_TIMEOUT}
        if self._offset is not None:
            params["offset"] = self._offset
        payload = self._call_api("getUpdates", params, timeout=_POLL_TIMEOUT + _HTTP_MARGIN)
        updates = list(payload.get("result") or [])
        for update in updates:
            self._offset = int(update["update_id"]) + 1
        updates.extend(self._collect_split_continuations(updates))
        for update in _coalesce_split_messages(updates):
            try:
                self.handle_update(update)
            except Exception as exc:  # one bad update must not kill the loop
                log_error(self.vault, "telegram handle_update error", exc)
        return len(updates)

    def _collect_split_continuations(self, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """When a batch ends in a limit-sized text fragment, the rest of the
        split message is still in flight — poll briefly for it so the whole
        instruction lands as one turn. Waiting a few seconds here is cheap
        next to the 8-25s turn that would otherwise run on half a message."""
        tail: list[dict[str, Any]] = []
        deadline = time.monotonic() + _SPLIT_FOLLOWUP_SECONDS
        while time.monotonic() < deadline:
            batch = tail or updates
            if not batch:
                break
            last = batch[-1]
            if _fragment_key(last) is None or len(last["message"]["text"]) < _SPLIT_THRESHOLD:
                break
            params: dict[str, Any] = {"timeout": 2}
            if self._offset is not None:
                params["offset"] = self._offset
            try:
                payload = self._call_api("getUpdates", params, timeout=2 + _HTTP_MARGIN)
            except Exception:
                break  # transport hiccup: dispatch what we have
            for update in payload.get("result") or []:
                self._offset = int(update["update_id"]) + 1
                tail.append(update)
        return tail

    def run(self, *, _forever: bool = True, _on_idle: Callable[[], None] | None = None) -> int:
        backoff = 1
        while True:
            try:
                self.poll_once()
                backoff = 1
            except KeyboardInterrupt:
                return 0
            except Exception as exc:
                if _is_poll_timeout(exc):
                    # Routine long-poll churn: the connection outlived its
                    # window with nothing to say. One WARN line — a full
                    # traceback 15-20x a day buried real errors — and no
                    # backoff: backing off here made the bot deaf for up to
                    # a minute per lull.
                    get_logger(self.vault).warning("telegram long-poll timeout; reconnecting")
                elif isinstance(exc, urllib.error.URLError):
                    log_error(self.vault, f"telegram poll network error; retry in {backoff}s", exc)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                else:
                    log_error(self.vault, f"telegram poll error; retry in {backoff}s", exc)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 60)
            if not _forever:
                if _on_idle:
                    _on_idle()
                return 0


def _is_poll_timeout(exc: BaseException) -> bool:
    """A read timeout on the getUpdates long poll — expected, not an error."""
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError):
        return True
    return False


def telegram_credentials_path() -> Path:
    """Where the bot token lives: ``<credentials_root>/telegram.json``."""
    from ..paths import credentials_root

    return credentials_root() / "telegram.json"


def _token_from_credentials_file() -> str:
    """Read the bot token from the credentials store, or "" if absent.

    Never raises: a missing or malformed file means "no token here", and the
    caller falls back to config. Losing the bot because a credential file has a
    stray comma would be a worse failure than the one this move prevents.
    """
    try:
        path = telegram_credentials_path()
        if not path.is_file():
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    return str((data or {}).get("token") or "").strip() if isinstance(data, dict) else ""


def _resolve_settings(config: dict[str, Any], *, include_env: bool = True) -> tuple[str, set[int]]:
    """Token + allowlist from env, the credentials store, or the config block.

    ``include_env=False`` resolves without the environment — used to check what
    a detached service (which never inherits this shell's env) will actually
    see. The credentials file IS visible to a detached service, so it is
    consulted in both modes.

    Precedence: environment, then ``<credentials_root>/telegram.json``, then
    ``config.telegram.token``. The config fallback is deliberate and stays:
    this token used to live there, `backup.create_backup` copies config.json
    into every archive, and an install that has not migrated must keep working
    rather than silently losing its bot. `lisan telegram setup` writes to the
    credentials store now, so migration happens by using the tool.
    """
    tg_cfg = config.get("telegram", {}) if isinstance(config.get("telegram"), dict) else {}

    env_token = os.environ.get("LISAN_TELEGRAM_TOKEN") if include_env else None
    token = (env_token or _token_from_credentials_file() or str(tg_cfg.get("token") or "")).strip()

    raw_allowed = os.environ.get("LISAN_TELEGRAM_ALLOWED") if include_env else None
    if raw_allowed is None:
        raw_allowed = tg_cfg.get("allowed_user_ids") or ""
    if isinstance(raw_allowed, (list, tuple)):
        allowed_iter = [str(x) for x in raw_allowed]
    else:
        allowed_iter = str(raw_allowed).split(",")
    allowed = {int(x.strip()) for x in allowed_iter if str(x).strip().lstrip("-").isdigit()}

    return token, allowed


def run_telegram_bot(
    *,
    vault: Path | None = None,
    provider: str | None = None,
    model: str | None = None,
    db_path: Path | None = None,
) -> int:
    vault = vault or vault_root()
    config = load_config()
    token, allowed = _resolve_settings(config)

    if not token:
        print("✗ No Telegram bot token. Set LISAN_TELEGRAM_TOKEN (from @BotFather).")
        return 1
    if not allowed:
        print(
            "✗ No allowed users. Set LISAN_TELEGRAM_ALLOWED to your numeric Telegram\n"
            "  user id (from @userinfobot) so only you can talk to the bot."
        )
        return 1

    # Surface provider reachability up front (informational; doesn't block).
    # defer_embedder=True: don't load the ONNX model (~700 MB) at startup;
    # the retrieval layer will load it on the first real query and the TTL
    # eviction in embeddings.py will release it after idle minutes.
    try:
        startup_check(vault, config, defer_embedder=True)
    except Exception:
        pass
    try:
        from .self_model import ensure_capabilities_primer

        ensure_capabilities_primer(vault)
    except Exception:
        pass

    bot = TelegramBot(
        token=token,
        allowed_user_ids=allowed,
        vault=vault,
        provider=provider,
        model=model,
        db_path=db_path,
        config=config,
    )
    if not set_my_commands(token):
        get_logger(vault).warning("telegram command menu update failed; continuing without blocking startup")
    scheduler_thread, stop_scheduler = _start_scheduler_thread(
        bot, vault=vault, db_path=db_path, provider=provider, model=model, allowed=allowed, config=config
    )
    print(f"⚕ Lisan Telegram bot running — {len(allowed)} allowed user(s). Ctrl-C to stop.")
    print("⚕ Scheduler thread running — scheduled tasks fire on time while the bot is up.")
    try:
        return bot.run()
    finally:
        stop_scheduler.set()


def _start_scheduler_thread(
    bot: TelegramBot,
    *,
    vault: Path,
    db_path: Path | None,
    provider: str | None,
    model: str | None,
    allowed: set[int],
    config: dict[str, Any],
) -> tuple[threading.Thread, threading.Event]:
    """Host the scheduler loop inside the bot process, delivering scheduled
    messages through the bot's own session. Targets outside the allowlist
    fall back to the first allowlisted id — scheduled delivery is owner-only
    by construction."""
    from .scheduler import run_scheduler_loop

    def _send(text: str, chat_id: int | None) -> None:
        target = int(chat_id) if chat_id is not None and int(chat_id) in allowed else sorted(allowed)[0]
        bot._send_message(target, text)

    poll_seconds = float((config.get("scheduler") or {}).get("poll_seconds") or 30.0)
    stop_event = threading.Event()
    thread = threading.Thread(
        target=run_scheduler_loop,
        kwargs={
            "vault": vault,
            "db_path": db_path,
            "provider": provider,
            "model": model,
            "poll_seconds": poll_seconds,
            "stop_event": stop_event,
            "send_fn": _send,
        },
        name="lisan-scheduler",
        daemon=True,
    )
    thread.start()
    return thread, stop_event


# ── Setup wizard ────────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")

ApiFn = Callable[..., dict[str, Any]]


def _valid_token_format(token: str) -> bool:
    return bool(_TOKEN_RE.match(token.strip()))


def get_me(token: str, *, api: ApiFn = _telegram_api) -> dict[str, Any] | None:
    """Return the bot's user object (incl. 'username') if the token works, else None."""
    try:
        resp = api(token, "getMe", {}, timeout=10)
    except Exception:
        return None
    result = resp.get("result")
    return result if resp.get("ok") and isinstance(result, dict) else None


def set_my_commands(token: str, *, api: ApiFn = _telegram_api) -> bool:
    """Register the native Telegram command picker entries.

    A temporary API outage must not prevent the bot from serving messages, so
    this update is best-effort and retried on the next bot start.
    """
    try:
        resp = api(token, "setMyCommands", {"commands": _TELEGRAM_COMMANDS}, timeout=10)
    except Exception:
        return False
    return bool(resp.get("ok"))


def detect_owner_id(
    token: str,
    *,
    api: ApiFn = _telegram_api,
    max_wait: float = 120.0,
    on_wait: Callable[[], None] | None = None,
) -> tuple[int, str] | None:
    """Poll getUpdates until someone messages the bot; return (user_id, display_name).

    Returns None if no message arrives within ``max_wait`` seconds.
    """
    offset: int | None = None
    deadline = time.monotonic() + max_wait
    while True:
        params: dict[str, Any] = {"timeout": 5}
        if offset is not None:
            params["offset"] = offset
        try:
            resp = api(token, "getUpdates", params, timeout=25)
        except Exception:
            resp = {}
        for update in resp.get("result", []) or []:
            offset = int(update["update_id"]) + 1
            message = update.get("message") or update.get("edited_message") or {}
            sender = message.get("from") or {}
            if sender.get("id"):
                name = str(sender.get("first_name") or sender.get("username") or "")
                return int(sender["id"]), name
        if time.monotonic() >= deadline:
            return None
        if on_wait:
            on_wait()


def save_telegram_settings(token: str, allowed_ids: list[int], *, path: Path | None = None) -> Path:
    """Persist the token to the credentials store and the allowlist to config.

    The token used to live in ``config.telegram.token``. That file is gitignored,
    but ``backup.create_backup`` copies it into every archive alongside the
    vault, unencrypted by default — so a routine backup published a credential
    that grants full control of the running agent to anyone holding it. One was
    found on disk at mode 644 on 2026-08-13.

    The token now goes to ``<credentials_root>/telegram.json`` at mode 0600,
    outside both the repo and the vault, and any token already in config.json is
    removed as a side effect: calling this is the migration. The allowlist stays
    in config — it is authorization, not a secret, and keeping it there means a
    failure to read the credentials file cannot silently widen who may talk to
    the bot.

    Returns the credentials path, which is what the operator needs to know.
    """
    from ..paths import config_path

    path = path or config_path()
    cfg: dict[str, Any] = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8") or "{}")
        except Exception:
            cfg = {}
    if not cfg:
        from copy import deepcopy

        from ..config import DEFAULT_CONFIG

        cfg = deepcopy(DEFAULT_CONFIG)

    cred_path = telegram_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    # Create with owner-only permissions rather than writing then chmod-ing:
    # between those two calls the token is world-readable on a shared machine.
    fd = os.open(cred_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"token": token}, handle, indent=2)
        handle.write("\n")
    os.chmod(cred_path, 0o600)

    # The allowlist stays; the token does not. Leaving it would defeat the move,
    # since _resolve_settings falls back to config for un-migrated installs.
    cfg["telegram"] = {"allowed_user_ids": list(allowed_ids)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return cred_path


def run_telegram_setup() -> int:
    """Interactive wizard: validate a bot token, auto-detect your user id, save config."""
    import getpass

    config = load_config()
    existing = config.get("telegram", {}) if isinstance(config.get("telegram"), dict) else {}

    print("⚕ Lisan — Telegram setup\n")
    if existing.get("token"):
        if input("Telegram is already configured. Reconfigure? [y/N] ").strip().lower() not in ("y", "yes"):
            return 0
        print()

    print("First, create a bot:")
    print("  1. Open Telegram and message @BotFather")
    print("  2. Send /newbot and follow the prompts")
    print("  3. Copy the token it gives you\n")

    me = None
    token = ""
    while True:
        entered = getpass.getpass("Paste your bot token (hidden): ").strip()
        if not entered:
            print("Aborted.")
            return 1
        if not _valid_token_format(entered):
            print("  That doesn't look like a token (expected <digits>:<hash>). Try again.\n")
            continue
        me = get_me(entered)
        if not me:
            print("  Telegram rejected that token. Double-check it and try again.\n")
            continue
        token = entered
        print(f"  ✓ Connected to @{me.get('username')} ({me.get('first_name', '')})\n")
        break

    allowed: list[int] = []
    print("Now let's authorize your account (so only you can use the bot):")
    print(f"  → Open Telegram, find @{me.get('username')}, and send it any message (e.g. 'hi').")
    print("  Waiting for your message… (Ctrl-C to enter your id manually)")
    try:
        detected = detect_owner_id(token)
    except KeyboardInterrupt:
        detected = None
        print()
    if detected:
        uid, name = detected
        print(f"  ✓ Got it — {name or 'you'} (id {uid})")
        allowed.append(uid)
    else:
        manual = input("  Enter your numeric Telegram user id: ").strip()
        if manual.lstrip("-").isdigit():
            allowed.append(int(manual))

    extra = input("  Additional allowed user ids (comma-separated, optional): ").strip()
    for part in extra.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) not in allowed:
            allowed.append(int(part))

    if not allowed:
        print("\n✗ No users authorized — aborting (the bot would refuse everyone).")
        return 1

    path = save_telegram_settings(token, allowed)
    if not set_my_commands(token):
        print("  ⚠ Telegram's command menu could not be updated; the bot will retry when it starts.")
    print(f"\n✓ Token saved to {path} (mode 0600, outside the repo and the vault).")
    print("  It is deliberately not in config.json: backups copy that file.")
    print(f"  Authorized ids: {', '.join(map(str, allowed))}")
    print("\nStart the bot with:  lisan telegram run")
    print("Keep it always-on with: lisan telegram install-service")
    return 0


# ── Always-on service install ─────────────────────────────────────────────────

_SERVICE_LABEL = "com.lisan.telegram"          # macOS launchd label
_SYSTEMD_UNIT = "lisan-telegram.service"        # Linux systemd --user unit


def _service_spec(*, python: str, vault: Path, repo_dir: Path, out_log: Path, err_log: Path, path_env: str | None = None):
    from .service_install import ServiceSpec, service_path_env

    return ServiceSpec(
        label=_SERVICE_LABEL,
        unit_name=_SYSTEMD_UNIT,
        description="Lisan Telegram bot",
        program_args=[python, "-m", "lisan", "telegram", "run", "--vault", str(vault)],
        environment={
            "LISAN_VAULT": str(vault),
            "PATH": service_path_env(path_env),
            # launchd/systemd give stdout a file, so Python block-buffers it and
            # service logs lag by hours. Diagnostics you cannot read on time are
            # not diagnostics (2026-07-27).
            "PYTHONUNBUFFERED": "1",
        },
        working_directory=repo_dir,
        out_log=out_log,
        err_log=err_log,
    )


def _render_launchd_plist(*, label: str, python: str, vault: Path, repo_dir: Path, out_log: Path, err_log: Path, path_env: str | None = None) -> str:
    from .service_install import render_launchd_plist

    spec = _service_spec(python=python, vault=vault, repo_dir=repo_dir, out_log=out_log, err_log=err_log, path_env=path_env)
    spec.label = label
    return render_launchd_plist(spec)


def _render_systemd_unit(*, python: str, vault: Path, path_env: str | None = None) -> str:
    from .service_install import render_systemd_unit

    spec = _service_spec(
        python=python, vault=vault, repo_dir=Path("."), out_log=Path("."), err_log=Path("."), path_env=path_env
    )
    return render_systemd_unit(spec)


def _install_launchd(vault: Path) -> int:
    from ..paths import repo_root
    from .service_install import install_launchd

    logs = vault / "logs"
    spec = _service_spec(
        python=sys.executable,
        vault=vault,
        repo_dir=repo_root(),
        out_log=logs / "telegram-service.out.log",
        err_log=logs / "telegram-service.err.log",
    )
    return install_launchd(spec)


def _install_systemd(vault: Path) -> int:
    from ..paths import repo_root
    from .service_install import install_systemd

    logs = vault / "logs"
    spec = _service_spec(
        python=sys.executable,
        vault=vault,
        repo_dir=repo_root(),
        out_log=logs / "telegram-service.out.log",
        err_log=logs / "telegram-service.err.log",
    )
    return install_systemd(spec)


def install_service(*, vault: Path | None = None) -> int:
    """Install + start the Telegram bot as an always-on OS service."""
    vault = vault or vault_root()
    config = load_config()
    # The service runs detached from this shell, so it only sees config.json —
    # env-only settings would pass a naive check here and then crash-loop under
    # launchd/systemd. Validate against what the service will actually see.
    token, allowed = _resolve_settings(config, include_env=False)
    if not token or not allowed:
        env_token, env_allowed = _resolve_settings(config)
        if env_token and env_allowed:
            print("✗ Your Telegram settings are only in shell environment variables, which")
            print("  the always-on service won't inherit. Run `lisan telegram setup` to")
            print("  save them to config.json, then re-run install-service.")
        else:
            print("✗ Configure the bot first: run `lisan telegram setup`.")
        return 1

    system = platform.system()
    if system == "Darwin":
        return _install_launchd(vault)
    if system == "Linux":
        return _install_systemd(vault)
    print(f"✗ Automatic service install isn't supported on {system}.")
    print("  Run `lisan telegram run` under your own process manager.")
    return 1


def uninstall_service() -> int:
    """Stop + remove the always-on Telegram service."""
    from .service_install import uninstall_service as uninstall

    return uninstall(label=_SERVICE_LABEL, unit_name=_SYSTEMD_UNIT)
