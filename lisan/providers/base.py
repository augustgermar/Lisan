from __future__ import annotations

import hashlib
import json
import sys
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import error, request

from ..config import load_config
from ..paths import sqlite_path
from ..tools.db import connect as _db_connect
from ..tools.tracing import record_llm_call
from .config import ProviderSelection, RetrySettings, fallback_chain, select_provider, transient_retry_settings


@dataclass(slots=True)
class LLMResponse:
    text: str
    provider: str
    model: str
    raw: dict[str, Any] | None = None


class ProviderError(RuntimeError):
    pass


class ProviderClient(ABC):
    name: str

    def __init__(self, config: dict[str, Any] | None = None):
        self.config = config or load_config()

    @abstractmethod
    def complete(
        self,
        prompt: str,
        schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
        agent: str = "writer",
        significance: str = "medium",
        model: str | None = None,
    ) -> LLMResponse:
        raise NotImplementedError


class MockClient(ProviderClient):
    name = "mock"

    def complete(
        self,
        prompt: str,
        schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
        agent: str = "writer",
        significance: str = "medium",
        model: str | None = None,
    ) -> LLMResponse:
        text = self._response_for(agent=agent, prompt=prompt, schema=schema)
        if schema and not text.strip().startswith("{"):
            text = json.dumps({"response": text}, indent=2, ensure_ascii=True)
        return LLMResponse(text=text, provider=self.name, model=model or "mock")

    def _response_for(self, *, agent: str, prompt: str, schema: dict[str, Any] | None) -> str:
        lowered = prompt.lower()
        if agent == "listener":
            if any(marker in lowered for marker in ["/remember", "name is person a", "child one", "two pets", "pet one", "pet two"]):
                return json.dumps(
                    {
                        "worth_remembering": True,
                        "mode": "writer",
                        "reason": ["memory-worthy"],
                        "memory_events": [],
                        "action": "full",
                        "score": 9,
                        "seed_score": 8,
                        "narrative_score": 1,
                        "memory_type": "knowledge",
                    }
                )
            return json.dumps(
                {
                    "worth_remembering": False,
                    "mode": "skip",
                    "reason": ["routine chat"],
                    "memory_events": [],
                    "action": "skip",
                    "score": 1,
                    "seed_score": 0,
                    "narrative_score": 0,
                }
            )
        if agent == "writer":
            summary = "Memory draft"
            if "child one" in lowered:
                summary = "Person A is here with their child One watching a video about mixing ice cream flavors."
            elif "two pets" in lowered or "pet one" in lowered or "pet two" in lowered:
                summary = "Person A has two pets named Pet One and Pet Two."
            elif "name is person a" in lowered:
                summary = "Person A said their name is Person A."
            return json.dumps(
                {
                    "record_type": "episode",
                    "summary": summary,
                    "significance": "medium",
                    "frontmatter": {
                        "summary": summary,
                        "significance": "medium",
                        "confidence": "low",
                        "confidence_basis": "mock provider",
                        "review_after": "",
                        "links": [],
                    },
                    "sections": {"event_timeline": prompt[:120]},
                    "questions": [],
                    "significance_rationale": "mock",
                    "entities_to_create": [{"name": "Person A", "subtype": "person", "summary": "Person A mentioned in conversation."}],
                    "evidence_to_create": [{"title": "Conversation evidence", "summary": summary, "source_type": "manual_note", "arena": "cross_arena", "reliability": "medium", "sensitivity": "low"}],
                    "claims_to_create": [{"claim_text": summary, "status": "active", "confidence": 0.6, "summary": summary}],
                    "state_updates": [{"category": "relational", "summary": summary, "confidence": "low"}],
                    "open_loops_to_create": [],
                    "decisions_to_create": [],
                }
            )
        if agent == "skeptic":
            return json.dumps(
                {
                    "approved": True,
                    "approved_for_dreamer": True,
                    "issues": [],
                    "risk": "low",
                    "recommended_action": "approve",
                    "priority_questions": [],
                    "observed_facts": [],
                    "interpretations": [],
                    "alternative_hypotheses": [],
                    "evidence_needed": [],
                    "claim_updates": [],
                    "confidence_adjustments": [],
                    "reasoning_errors": [],
                    "reviewed_record_id": "",
                    "reviewed_record_type": "draft",
                    "pattern_status": "approved",
                    "counterexample_search": {"performed": True},
                    "summary": "Approved",
                }
            )
        if agent == "interlocutor":
            if "child one" in lowered:
                return json.dumps(
                    {
                        "response": "You're here with your child One, watching a video about mixing ice cream flavors.",
                        "questions": [],
                        "recommended_action": "auto_commit",
                        "updated_narrative_state": {"next_step": "Continue", "mode_status": "developing"},
                    }
                )
            if "two pets" in lowered or "pet one" in lowered or "pet two" in lowered:
                return json.dumps(
                    {
                        "response": "Got it. You have two pets, Pet One and Pet Two.",
                        "questions": [],
                        "recommended_action": "auto_commit",
                        "updated_narrative_state": {"next_step": "Continue", "mode_status": "developing"},
                    }
                )
            if "name is person a" in lowered:
                return json.dumps(
                    {
                        "response": "You want me to remember that you go by Person A.",
                        "questions": [],
                        "recommended_action": "auto_commit",
                        "updated_narrative_state": {"next_step": "Continue", "mode_status": "developing"},
                    }
                )
            return json.dumps(
                {
                    "response": "Got it.",
                    "questions": [],
                    "recommended_action": "auto_commit",
                    "updated_narrative_state": {"next_step": "Continue", "mode_status": "developing"},
                }
            )
        if agent == "elicitor":
            if "child one" in lowered:
                return json.dumps(
                    {
                        "response": "Got it. Child One is your child, and you're watching a video about mixing ice cream flavors.",
                        "updated_narrative_state": {"mode_status": "developing", "next_step": "Continue"},
                        "questions": [],
                    }
                )
            if "two pets" in lowered or "pet one" in lowered or "pet two" in lowered:
                return json.dumps(
                    {
                        "response": "Got it. You have two pets, Pet One and Pet Two.",
                        "updated_narrative_state": {"mode_status": "developing", "next_step": "Continue"},
                        "questions": [],
                    }
                )
            if "name is person a" in lowered:
                return json.dumps(
                    {
                        "response": "You want me to remember that you go by Person A.",
                        "updated_narrative_state": {"mode_status": "developing", "next_step": "Continue"},
                        "questions": [],
                    }
                )
            return json.dumps(
                {
                    "response": "Tell me more.",
                    "updated_narrative_state": {"mode_status": "developing", "next_step": "Continue"},
                    "questions": [],
                }
            )
        if agent == "advice":
            if "psychologically manipulate" in lowered or "manipulate" in lowered:
                return "I can’t help with manipulating someone. Use boundaries, specific asks, de-escalation, and clear communication instead."
            if "what is your name" in lowered or "what are you" in lowered:
                return "I am your local personal assistant and memory system."
            if "do you know my name now" in lowered or "what is my name" in lowered:
                return "Your name is Person A."
            return "Sure."
        return "OK"


class LisanLLM:
    def __init__(self, config: dict[str, Any] | None = None, db_path: Path | None = None):
        self.config = config or load_config()
        self.db_path = db_path or sqlite_path()

    def complete(
        self,
        prompt: str,
        schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
        agent: str = "writer",
        significance: str = "medium",
        provider: str | None = None,
        model: str | None = None,
    ) -> LLMResponse:
        selected = select_provider(self.config, agent=agent, significance=significance, override_provider=provider, override_model=model)
        # A caller that names a provider or model gets exactly that; fallback
        # applies only to routed calls.
        chain = [selected.provider] if (provider or model) else fallback_chain(self.config, selected.provider)
        last_exc: Exception | None = None
        attempts: list[dict[str, str]] = []
        for position, chosen in enumerate(chain):
            try:
                return self._complete_with(
                    chosen,
                    selected.model if position == 0 else None,
                    prompt=prompt, schema=schema, temperature=temperature,
                    agent=agent, significance=significance,
                )
            except Exception as exc:
                last_exc = exc
                # Names and exception classes only: never provider text.
                attempts.append({"provider": chosen, "error_type": exc.__class__.__name__})
                if position + 1 < len(chain):
                    print(
                        f"[lisan] provider {chosen!r} failed for agent {agent!r} "
                        f"({exc.__class__.__name__}: {str(exc)[:200]}); falling back to {chain[position + 1]!r}",
                        file=sys.stderr, flush=True,
                    )
        assert last_exc is not None
        try:
            last_exc.provider_attempts = attempts  # lets the caller name who actually failed
        except AttributeError:
            pass
        raise last_exc

    def _complete_with(
        self,
        chosen_provider: str,
        model_override: str | None,
        *,
        prompt: str,
        schema: dict[str, Any] | None,
        temperature: float,
        agent: str,
        significance: str,
    ) -> LLMResponse:
        selected = ProviderSelection(
            provider=chosen_provider,
            model=model_override or self.config.get("providers", {}).get(chosen_provider, {}).get("default_model"),
        )
        client = _client_for(chosen_provider, self.config)
        retry_settings = transient_retry_settings(self.config)
        prompt_version = f"{agent}_{significance}"
        start = time.time()
        response_text = ""
        error_text: str | None = None
        error_type: str | None = None
        try:
            response = _complete_with_retry(
                client=client,
                retry_settings=retry_settings,
                prompt=prompt,
                schema=schema,
                temperature=temperature,
                agent=agent,
                significance=significance,
                model=selected.model,
            )
            response_text = response.text
            return response
        except Exception as exc:
            error_text = str(exc)
            error_type = exc.__class__.__name__
            raise
        finally:
            latency_ms = int((time.time() - start) * 1000)
            record_llm_call(
                call_name=agent,
                provider=chosen_provider,
                model=selected.model or _default_model(self.config, chosen_provider),
                prompt=prompt,
                output=response_text,
                elapsed_ms=latency_ms,
                success=error_text is None,
                error=error_text,
                error_type=error_type,
            )
            _log_call(
                db_path=self.db_path,
                agent=agent,
                provider=chosen_provider,
                model=selected.model or _default_model(self.config, chosen_provider),
                prompt_version=prompt_version,
                input_hash=_sha(prompt),
                output_hash=_sha(response_text) if response_text else None,
                schema_version=_schema_version(schema),
                latency_ms=latency_ms,
                success=error_text is None,
            )


def _schema_version(schema: dict[str, Any] | None) -> str:
    if not schema:
        return ""
    return schema.get("$id") or schema.get("title") or "schema"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _default_model(config: dict[str, Any], provider: str) -> str:
    return str(config.get("providers", {}).get(provider, {}).get("default_model", ""))


def _complete_with_retry(
    *,
    client: ProviderClient,
    retry_settings: RetrySettings,
    prompt: str,
    schema: dict[str, Any] | None,
    temperature: float,
    agent: str,
    significance: str,
    model: str | None,
) -> LLMResponse:
    attempt = 0
    while True:
        try:
            return client.complete(
                prompt,
                schema=schema,
                temperature=temperature,
                agent=agent,
                significance=significance,
                model=model,
            )
        except Exception as exc:
            if attempt >= retry_settings.transient_retries or not _is_transient_provider_error(exc):
                raise
            delay = min(
                retry_settings.max_delay_seconds,
                retry_settings.base_delay_seconds * (2 ** attempt),
            )
            if delay > 0:
                time.sleep(delay)
            attempt += 1


def _is_transient_provider_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, error.URLError):
        reason = str(getattr(exc, "reason", "") or exc).lower()
        return "timed out" in reason or "timeout" in reason
    message = str(exc).lower()
    transient_markers = (
        "http 429",
        "http 503",
        "http 504",
        "rate limit",
        "quota",
        "usage limit",
        "timed out",
        "timeout",
        "temporarily unavailable",
        "connection reset",
        "connection aborted",
    )
    return any(marker in message for marker in transient_markers)


def _client_for(provider: str, config: dict[str, Any]) -> ProviderClient:
    provider = provider.lower()
    if provider == "mock":
        return MockClient(config)
    if provider == "openai":
        from .openai import OpenAIClient

        return OpenAIClient(config)
    if provider == "codex":
        from .codex import CodexClient

        return CodexClient(config)
    if provider == "claude":
        from .claude import ClaudeClient

        return ClaudeClient(config)
    if provider == "anthropic":
        from .anthropic import AnthropicClient

        return AnthropicClient(config)
    if provider == "google":
        from .google import GoogleClient

        return GoogleClient(config)
    if provider == "local":
        from .local import LocalClient

        return LocalClient(config)
    if provider == "openrouter":
        from .openrouter import OpenRouterClient

        return OpenRouterClient(config)
    if provider == "rotato":
        from .rotato import RotatoClient

        return RotatoClient(config)
    raise ProviderError(f"Unknown provider: {provider}")


def _log_call(
    db_path: Path,
    agent: str,
    provider: str,
    model: str,
    prompt_version: str,
    input_hash: str | None,
    output_hash: str | None,
    schema_version: str,
    latency_ms: int,
    success: bool,
) -> None:
    """Telemetry, strictly best-effort: by the time this runs the model has
    already answered, and a locked database must not turn that answer into
    a failure — on 2026-07-15 it did, when a global index rebuild held the
    writer through the busy timeout and a user turn died logging itself."""
    try:
        _write_call_log(db_path, agent, provider, model, prompt_version,
                        input_hash, output_hash, schema_version, latency_ms, success)
    except Exception as exc:
        try:
            from ..tools.log import get_logger

            get_logger().warning(f"llm_call_log write skipped ({exc}); the call itself succeeded")
        except Exception:
            pass


def _write_call_log(
    db_path: Path,
    agent: str,
    provider: str,
    model: str,
    prompt_version: str,
    input_hash: str | None,
    output_hash: str | None,
    schema_version: str,
    latency_ms: int,
    success: bool,
) -> None:
    conn = _db_connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_call_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                agent TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                input_hash TEXT,
                output_hash TEXT,
                schema_version TEXT,
                cost_usd REAL,
                latency_ms INTEGER,
                success BOOLEAN
            )
            """
        )
        conn.execute(
            """
            INSERT INTO llm_call_log (
                agent, provider, model, prompt_version, input_hash,
                output_hash, schema_version, cost_usd, latency_ms, success
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (agent, provider, model, prompt_version, input_hash, output_hash, schema_version, None, latency_ms, int(success)),
        )
        conn.commit()
    finally:
        conn.close()


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int = 120) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = request.Request(url, data=data, headers=headers, method="POST")
    try:
        with request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise ProviderError(f"HTTP {exc.code} from {url}: {body}") from exc
