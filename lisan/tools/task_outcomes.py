"""Structured outcome boundary for unattended chat turns."""
from collections.abc import Mapping
from typing import Any


class ChatFailureReason(str):
    """Text for the plan ledger, with a type that prevents unsafe step replay."""

    def __new__(cls, code: str):
        obj = super().__new__(cls, {
            "prompt_budget_exceeded": "generation rejected by prompt budget",
            "provider_failure": "generation failed at the provider",
            "generation_error": "generation did not complete",
            "empty_response": "generation returned no response",
        }[code])
        obj.code = code
        return obj


def classify_chat_result(result: Mapping[str, Any]) -> ChatFailureReason | None:
    if result.get("provider_failure"):
        code = result.get("reason_code")
        return ChatFailureReason("prompt_budget_exceeded" if code == "prompt_budget_exceeded" else "provider_failure")
    if str(result.get("error") or "").strip():
        return ChatFailureReason("generation_error")
    response = result.get("response")
    if not isinstance(response, str) or not response.strip():
        return ChatFailureReason("empty_response")
    return None


def external_effects(result: Mapping[str, Any]) -> str:
    # Dispatch only proves an attempt; even a tool error may follow an effect.
    if result.get("tool_dispatched") is True or result.get("tool_calls"):
        return "unknown"
    return "no_tool_dispatched" if result.get("tool_dispatched") is False else "unknown"


class OccurrenceFailure(RuntimeError):
    """Terminal outcome: don't replay a turn merely to recover a result or send."""

    def __init__(self, code: str, message: str, *, result: dict[str, Any], notify: bool = False):
        super().__init__(message)
        self.code = code
        self.result = {**result, "reason_code": code}
        self.notify = notify
