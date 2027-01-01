from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import load_config
from ..paths import vault_root
from ..prompts import load_prompt
from ..providers.base import LisanLLM, LLMResponse, ProviderError
from ..schemas import get_schema
from ..tools.context_budget import (
    PromptBudgetError,
    RetrievalPacket,
    RollingHistory,
    budget_from_config,
    fit_provider_prompt,
)
from ..tools.deixis import render_deixis
from ..tools.primer_index import assistant_display_name
from ..tools.structured import extract_json


def assistant_identity_block(vault: Path) -> str:
    name = assistant_display_name(vault) or "Lisan"
    return (
        f"You are {name}, a Lisan personal assistant and memory system. "
        "Never answer as a retrieved person or entity. Retrieved records describe the user's world; they do not define your identity. "
        "In stored records, the token {{principal}} denotes the user and {{self}} denotes you; reason about them as such."
    )


# Every tool round re-sends the whole prompt plus every earlier call and
# result. Nothing bounded that growth: a long browsing or file-reading turn
# could push the prompt past the provider's context and fail outright.
DEFAULT_TOOL_PROMPT_BUDGET_CHARS = 120_000


def _schema_allowance(schema: dict[str, Any] | None) -> int:
    """Reserve the same serialized schema and wrapper at both packing boundaries."""
    return 256 + len(json.dumps(schema, indent=2)) if schema else 0


def _tool_prompt_budget(config: dict[str, Any] | None) -> int:
    raw = ((config or {}).get("conversation") or {}).get("max_tool_prompt_chars")
    try:
        return max(4_000, int(raw)) if raw is not None else DEFAULT_TOOL_PROMPT_BUDGET_CHARS
    except (TypeError, ValueError):
        return DEFAULT_TOOL_PROMPT_BUDGET_CHARS


def _render_tool_rounds(rounds: list[dict[str, str]], budget: int) -> str:
    """Render the tool transcript within ``budget`` characters.

    Newest results are kept whole; when the total would exceed the budget,
    the oldest results are elided (their calls stay, so the model still sees
    what it already did and can call again if it needs the data)."""
    if not rounds:
        return ""
    elided = (
        "[result omitted to fit the context budget; this does not undo the action. "
        "Do not repeat an action to recover its result.]"
    )
    results = [r["result"] for r in rounds]
    suffix = "\n\nContinue. If you have enough information, provide the final JSON response now."
    prefixes = [
        "\n\nTOOL_CALL:\n" + r["call"]
        + (f"\n\nTOOL_STATUS: {r['status']}" if r.get("status") else "")
        + "\n\nTOOL_RESULT:\n" for r in rounds
    ]
    total = sum(map(len, prefixes)) + sum(map(len, results)) + len(suffix)
    i = 0
    while total > budget and i < len(results) - 1:
        if len(results[i]) > len(elided):
            total -= len(results[i]) - len(elided)
            results[i] = elided
        i += 1
    return "".join(p + r for p, r in zip(prefixes, results)) + suffix


def invoke_tool(handler: Any, args: dict[str, Any], *, tool_name: str = "tool") -> Any:
    """Call a tool handler exactly once.

    Handlers take keyword arguments (most) or a single args dict (a few).
    This used to be ``try: handler(**args) except TypeError: handler(args)``,
    which re-ran the handler whenever a TypeError escaped from *inside* it —
    executing a side effect (send, schedule, delegate) twice. The calling
    convention is now decided by binding the signature before the call, so
    an error raised by the tool itself is never a reason to call it again.
    """
    import inspect

    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return handler(**args)
    try:
        signature.bind(**args)
    except TypeError as kw_error:
        try:
            signature.bind(args)
        except TypeError:
            return f"Error: invalid arguments for {tool_name}: {kw_error}"
        return handler(args)
    return handler(**args)


@dataclass(slots=True)
class AgentResult:
    text: str
    response: LLMResponse | None = None
    data: Any | None = None
    tool_calls: list[dict[str, Any]] | None = None
    outcome_error: str | None = None


class BudgetProviderError(ProviderError):
    reason_code = "prompt_budget_exceeded"

    def __init__(self, *, round_number: int, tool_dispatched: bool, detail_code: str, component: str):
        super().__init__(f"prompt budget exceeded safely ({detail_code}; largest component: {component})")
        self.round_number = round_number
        self.tool_dispatched = tool_dispatched
        self.detail_code = detail_code
        self.component = component


class _RenderedInput(str):
    def __new__(
        cls, text: str, component_chars: dict[str, int],
        retrieval_span: tuple[int, int] | None, retrieval: RetrievalPacket | None,
    ):
        result = super().__new__(cls, text)
        result.component_chars = component_chars
        result.retrieval_span = retrieval_span
        result.retrieval = retrieval
        return result


class SchemaParseError(RuntimeError):
    """The model answered, but never in the required schema.

    Deliberately NOT a ProviderError: a caller that opts into
    ``parse_error_mode="raise"`` needs this to travel past the provider
    fallback and fail the surrounding job, where the queue's retry and
    escalation machinery owns it. The silent alternative — a deterministic
    fallback quietly standing in for the real extraction — is how the
    Chrysalis session's open loops vanished on 2026-07-12."""


class PromptAgent:
    name: str = "agent"
    prompt_file: str = ""
    output_schema_name: str | None = None
    prompt_audience: str = "substrate"

    def __init__(self, vault: Path | None = None, config: dict[str, Any] | None = None, prompt_file: str | None = None):
        self.vault = vault or vault_root()
        self.config = config or load_config()
        self.llm = LisanLLM(self.config)
        self.prompt_file = prompt_file or self.prompt_file

    def prompt(self) -> str:
        prompt = load_prompt(self.prompt_file)
        return render_deixis(prompt, self.prompt_audience, self.vault)

    def output_schema(self) -> dict[str, Any] | None:
        if not self.output_schema_name:
            return None
        return get_schema(self.output_schema_name)

    # Plumbing kwargs that agents consume programmatically. Rendering them
    # would put database paths and routing keys into the model's context —
    # tokens that can only distract.
    _INTERNAL_KWARGS = frozenset({"db_path", "conversation_id", "task"})

    def render_input(self, user_input: str, **kwargs: Any) -> str:
        rendered = self.prompt()
        counts = {
            "fixed_instructions": len(rendered), "identity": 0, "history": 0,
            "tools": 0, "retrieval": 0, "current_input": 0, "other": 0,
        }
        identity = f"\n\nASSISTANT_IDENTITY:\n{assistant_identity_block(self.vault)}"
        counts["identity"] += len(identity)
        rendered += identity
        retrieval_span = None
        retrieval = None
        for key, value in kwargs.items():
            if value is None or key in self._INTERNAL_KWARGS:
                continue
            prefix = f"\n\n{key.upper()}:\n"
            if key == "retrieved_context":
                prefix += "[BEGIN RETRIEVED CONTEXT]\n"
                body = str(value)
                retrieval_span = (len(rendered) + len(prefix), len(rendered) + len(prefix) + len(body))
                retrieval = value if isinstance(value, RetrievalPacket) else None
                block = prefix + body + "\n[END RETRIEVED CONTEXT]"
                component = "retrieval"
            else:
                block = prefix + str(value)
                component = {
                    "available_tools": "tools", "conversation": "history",
                    "owner_profile": "identity", "self_story": "identity",
                    "capabilities": "fixed_instructions", "interpretation_protocol": "fixed_instructions",
                }.get(key, "other")
            counts[component] += len(block)
            rendered += block
        prompt_input = "\n\nINPUT:\n" + user_input
        counts["current_input"] = len(prompt_input)
        return _RenderedInput(rendered + prompt_input, counts, retrieval_span, retrieval)

    def _fit_prompt(
        self, rendered: str, prompt: str, *, round_number: int, tool_dispatched: bool,
        correlation_id: str, tool_results_chars: int = 0, schema: dict[str, Any] | None = None,
    ) -> str:
        from ..tools.log import log_error
        from ..tools.tracing import get_current_turn_trace, record_prompt_budget

        counts = dict(getattr(rendered, "component_chars", {"other": len(rendered)}))
        counts["tool_results"] = tool_results_chars
        counts["tools"] = counts.get("tools", 0) + len(prompt) - len(rendered) - tool_results_chars
        # Some adapters append response schema instructions to the string
        # they send, while others pass it separately. Reserve their largest
        # wrapper conservatively even when routing/fallback can change.
        schema_allowance = _schema_allowance(schema)
        budget = budget_from_config(self.config)["budget_chars"]
        event = {
            "correlation_id": correlation_id, "round_number": round_number,
            "tool_dispatched": tool_dispatched, "input_chars": len(prompt),
            "budget_chars": budget, "schema_allowance_chars": schema_allowance,
            "components_chars": counts,
        }
        try:
            fitted, accounting = fit_provider_prompt(
                prompt, budget_chars=budget - schema_allowance,
                retrieval=getattr(rendered, "retrieval", None),
                retrieval_span=getattr(rendered, "retrieval_span", None),
            )
        except PromptBudgetError as exc:
            candidates = counts.items()
            if exc.code in {"no_retrieval", "overhead"}:
                candidates = [(key, value) for key, value in candidates if key != "retrieval"]
            component = (
                "retrieval" if exc.code in {"mandatory_retrieval", "protected_retrieval", "invalid_fences"}
                else max(candidates, key=lambda item: item[1])[0]
            )
            event.update(exc.counts)
            event.update({"rejection_code": exc.code, "oversized_component": component})
            record_prompt_budget(event)
            if get_current_turn_trace() is None:
                # A background agent may not have turn tracing. The fallback
                # log uses the same structured metadata, never prompt text.
                try:
                    log_error(self.vault, "agent.prompt_budget", ValueError(json.dumps(event)))
                except OSError:
                    pass
            raise BudgetProviderError(
                round_number=round_number, tool_dispatched=tool_dispatched,
                detail_code=exc.code, component=component,
            ) from exc
        event.update(accounting)
        event["budget_chars"] = budget
        record_prompt_budget(event)
        return fitted

    def complete_with_tools(
        self,
        user_input: str,
        *,
        significance: str = "medium",
        provider: str | None = None,
        model: str | None = None,
        schema: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_handlers: dict[str, Any] | None = None,
        provider_error_mode: str = "fallback",
        max_iterations: int = 10,
        **kwargs: Any,
    ) -> AgentResult:
        from ..tools.content_trust import fence_tool_result
        from ..tools.execution_tools import parse_tool_calls

        render_kwargs = dict(kwargs)
        render_kwargs.pop("provider_error_mode", None)
        tool_handlers = tool_handlers or {}
        tool_log: list[dict[str, Any]] = []
        # AVAILABLE_TOOLS goes FIRST, before the caller's blocks, because it is
        # the most stable content in the prompt — byte-identical every turn
        # until the tool set itself changes.
        #
        # It used to be passed last, and render_input preserves kwarg order, so
        # ~7,400 tokens of unchanging JSON sat *behind* RETRIEVED_CONTEXT, the
        # growing CONVERSATION, and a minute-resolution NOW. conversation.py
        # orders its own sections stable-first with a comment explaining that a
        # provider's prefix cache "survives across turns instead of missing on
        # the first volatile byte" — and then this call quietly undid it from a
        # different file. Measured on a real render: the cache diverged at 36%
        # and the tool blob started at 39%, so every turn re-processed all of it
        # from scratch. Ordering is a property of the whole assembled prompt;
        # it cannot be maintained by one file that does not append last.
        prompt = self.render_input(
            user_input,
            available_tools=json.dumps(tools, ensure_ascii=True) if tools else None,
            **render_kwargs,
        )
        base_prompt = prompt
        llm_schema = schema
        if tools and schema is not None:
            # The provider layer renders `schema` as a hard "your response must
            # match this schema" instruction — which forbids the tool-call
            # shape and silently disables every tool. When tools are present,
            # the schema instead goes into the prompt as one of two legal
            # response forms.
            llm_schema = None
            base_prompt += (
                "\n\nYou do NOT execute anything yourself — no shell, no file inspection; your ONLY "
                "way to act is the tool-call JSON below, which a harness executes and returns to you. "
                "Respond with valid JSON only — no prose, no code fences. Your response must be "
                'EITHER a tool call of the form {"tool": "<name>", "args": {...}} using one of the '
                "AVAILABLE_TOOLS, OR your final answer matching this schema:\n"
                + json.dumps(schema, indent=2, ensure_ascii=True)
                + "\n\nIf the INPUT asks for an action that no TOOL_RESULT above has performed yet, "
                "the correct response is the tool call."
            )
        last_response: LLMResponse | None = None
        rounds: list[dict[str, str]] = []
        budget = _tool_prompt_budget(self.config)
        # Prefer recent tool evidence over older conversation. Recalculate
        # after rendering every call, status, trust fence and continuation.
        history = render_kwargs.get("conversation")
        turns = history if isinstance(history, RollingHistory) else RollingHistory([str(history or "")])
        wrapper = base_prompt[len(prompt):]
        ceiling = budget_from_config(self.config)["budget_chars"]
        reserve = min(5120, budget, ceiling // 4) if tool_handlers else 0
        schema_allowance = _schema_allowance(llm_schema)
        correlation_id = uuid.uuid4().hex
        tool_dispatched = False
        for iteration in range(max_iterations):
            tool_rounds = _render_tool_rounds(rounds, budget)
            if history and getattr(prompt, "retrieval_span", None):
                start, end = prompt.retrieval_span
                mandatory = prompt.retrieval.mandatory_chars if prompt.retrieval is not None else 0
                # History can only shrink within a turn. Other blocks,
                # especially action state and mandatory retrieval, stay intact.
                headroom = ceiling - schema_allowance - len(base_prompt) + end - start - mandatory
                excess = max(reserve, len(tool_rounds)) - headroom
                if excess > 0:
                    shorter = turns.bounded(len(render_kwargs["conversation"]) - excess)
                    if len(shorter) < len(render_kwargs["conversation"]):
                        render_kwargs["conversation"] = shorter
                        prompt = self.render_input(
                            user_input, available_tools=json.dumps(tools, ensure_ascii=True) if tools else None,
                            **render_kwargs,
                        )
                        base_prompt = prompt + wrapper
            current_prompt = self._fit_prompt(
                prompt, base_prompt + tool_rounds, round_number=iteration + 1,
                tool_dispatched=tool_dispatched, correlation_id=correlation_id,
                tool_results_chars=len(tool_rounds), schema=llm_schema,
            )
            try:
                response = self.llm.complete(
                    current_prompt,
                    agent=self.name,
                    significance=significance,
                    provider=provider,
                    model=model,
                    schema=llm_schema,
                )
            except ProviderError as exc:
                from ..tools.log import log_error
                log_error(self.vault, f"{self.name}.llm", exc)
                if provider_error_mode == "raise":
                    exc.round_number = iteration + 1
                    exc.tool_dispatched = tool_dispatched
                    raise
                fallback = self.fallback_output(user_input, significance=significance, **kwargs)
                return AgentResult(text=fallback, response=None, data=self.parse_output(fallback), tool_calls=tool_log)

            last_response = response
            tool_calls = parse_tool_calls(response.text)
            if not tool_calls:
                data = self.parse_output(response.text)
                if schema is not None and not _schema_satisfied(data, schema):
                    text = str(response.text or "").strip()
                    # An agent that talks to a human may end a tool loop in
                    # plain prose ("I can't reliably operate this page…").
                    # Discarding those words for a canned shrug loses the
                    # honest answer — let the caller's prose recovery keep it.
                    if getattr(self, "accepts_prose_finale", False) and text and not text.startswith("{"):
                        return AgentResult(text=text, response=response, data=None, tool_calls=tool_log)
                    from ..tools.log import log_error
                    log_error(self.vault, f"{self.name}.parse", ValueError(
                        f"non-JSON response from {response.provider}: {response.text[:120]!r}"
                    ))
                    fallback = self.fallback_output(user_input, significance=significance, **kwargs)
                    return AgentResult(
                        text=fallback, response=response, data=self.parse_output(fallback), tool_calls=tool_log,
                        outcome_error="invalid_final_output",
                    )
                return AgentResult(text=response.text, response=response, data=data, tool_calls=tool_log)

            for call in tool_calls:
                tool_name = str(call.get("tool") or "")
                args = dict(call.get("args") or {})
                from ..tools.tracing import record_tool_use

                record_tool_use(tool_name, args)
                handler = tool_handlers.get(tool_name)
                dispatch_status = "succeeded"
                if handler is None:
                    available = ", ".join(sorted(tool_handlers.keys()))
                    dispatch_status = "not_registered"
                    result = (
                        f"Error: unknown tool {tool_name!r}. "
                        f"Available tools: {available}. Re-read the list and call the correct tool name."
                    )
                else:
                    try:
                        tool_dispatched = True
                        result = invoke_tool(handler, args, tool_name=tool_name)
                        if isinstance(result, str) and result.startswith(f"Error: invalid arguments for {tool_name}:"):
                            dispatch_status = "dispatch_failed"
                    except Exception as exc:
                        dispatch_status = "dispatch_failed"
                        result = f"Error: {exc}"
                    if dispatch_status == "succeeded" and str(result).lstrip().startswith("Error:"):
                        dispatch_status = "task_failed"
                tool_log.append({
                    "tool": tool_name, "args": args, "result": result,
                    "status": dispatch_status, "iteration": iteration + 1,
                })
                rounds.append({
                    "call": json.dumps({"tool": tool_name, "args": args}, indent=2, ensure_ascii=True),
                    "status": dispatch_status,
                    "result": fence_tool_result(tool_name, str(result)),
                })
        if last_response is not None:
            # The loop ran out of rounds while the model was still calling
            # tools. That is not "the model didn't respond" — say what
            # actually happened so the owner can raise the ceiling or narrow
            # the task.
            limit_text = self.tool_limit_output(user_input, max_iterations, tool_log, **kwargs)
            return AgentResult(
                text=limit_text, response=last_response, data=self.parse_output(limit_text), tool_calls=tool_log,
                outcome_error="tool_round_limit",
            )
        fallback = self.fallback_output(user_input, significance=significance, **kwargs)
        return AgentResult(text=fallback, response=None, data=self.parse_output(fallback), tool_calls=tool_log)

    def tool_limit_output(self, user_input: str, max_iterations: int, tool_log: list[dict[str, Any]], **kwargs: Any) -> str:
        """What to return when the tool loop exhausts its rounds. Agents that
        speak to the owner override this; others keep their fallback."""
        return self.fallback_output(user_input, **kwargs)

    def run(
        self,
        user_input: str,
        significance: str = "medium",
        provider: str | None = None,
        model: str | None = None,
        schema: dict[str, Any] | None = None,
        provider_error_mode: str = "fallback",
        parse_error_mode: str = "fallback",
        **kwargs: Any,
    ) -> AgentResult:
        render_kwargs = dict(kwargs)
        render_kwargs.pop("provider_error_mode", None)
        render_kwargs.pop("parse_error_mode", None)
        rendered = self.render_input(user_input, **render_kwargs)
        schema = schema or self.output_schema()
        prompt = self._fit_prompt(
            rendered, rendered, round_number=1, tool_dispatched=False,
            correlation_id=uuid.uuid4().hex, schema=schema,
        )
        try:
            response = self.llm.complete(
                prompt,
                agent=self.name,
                significance=significance,
                provider=provider,
                model=model,
                schema=schema,
            )
            data = self.parse_output(response.text)
            # Validate: dict is required when a schema is present, AND all
            # schema-required fields must be present.  A partial dict from a
            # reasoning-model fallback parser (missing required keys) is treated
            # the same as a non-dict response and triggers the fallback.
            if schema is not None and not _schema_satisfied(data, schema):
                from ..tools.log import log_error
                log_error(self.vault, f"{self.name}.parse", ValueError(
                    f"non-JSON response from {response.provider}: {response.text[:120]!r}"
                ))
                if parse_error_mode == "raise":
                    raise SchemaParseError(
                        f"{self.name}: response from {response.provider} did not satisfy "
                        f"the output schema: {response.text[:200]!r}"
                    )
                fallback = self.fallback_output(user_input, significance=significance, **kwargs)
                return AgentResult(text=fallback, response=response, data=self.parse_output(fallback))
        except ProviderError as exc:
            from ..tools.log import log_error
            log_error(self.vault, f"{self.name}.llm", exc)
            if provider_error_mode == "raise":
                raise
            fallback_kwargs = dict(kwargs)
            fallback_kwargs.pop("provider_error_mode", None)
            fallback = self.fallback_output(user_input, significance=significance, **fallback_kwargs)
            return AgentResult(text=fallback, response=None, data=self.parse_output(fallback))
        return AgentResult(text=response.text, response=response, data=data)

    def run_json(
        self,
        user_input: str,
        significance: str = "medium",
        provider: str | None = None,
        model: str | None = None,
        schema: dict[str, Any] | None = None,
        provider_error_mode: str = "fallback",
        **kwargs: Any,
    ) -> dict[str, Any]:
        result = self.run(
            user_input,
            significance=significance,
            provider=provider,
            model=model,
            schema=schema,
            provider_error_mode=provider_error_mode,
            **kwargs,
        )
        if isinstance(result.data, dict):
            return result.data
        parsed = extract_json(result.text)
        if isinstance(parsed, dict):
            return parsed
        return {"text": result.text}

    def parse_output(self, text: str) -> Any | None:
        return extract_json(text)

    def fallback_output(self, user_input: str, significance: str = "medium", **kwargs: Any) -> str:
        return user_input


def _schema_satisfied(data: Any, schema: dict) -> bool:
    """Return True iff *data* is a dict and contains all schema-required keys."""
    if not isinstance(data, dict):
        return False
    required = schema.get("required", [])
    return all(k in data for k in required)
