from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..paths import repo_root
from ..tools.context_budget import DEFAULT_PROVIDER_INPUT_CHARS
from ..tools.structured import extract_json
from ..tools.tracing import progress_listener_active, record_codex_progress
from .base import LLMResponse, ProviderClient, ProviderError


class CodexClient(ProviderClient):
    name = "codex"

    def complete(
        self,
        prompt: str,
        schema: dict[str, Any] | None = None,
        temperature: float = 0.2,
        agent: str = "writer",
        significance: str = "medium",
        model: str | None = None,
        working_directory: Path | None = None,
        sandbox_mode: str | None = None,
        on_start: Callable[[int], None] | None = None,
        timeout_seconds: float | None = None,
        approval_fn: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> LLMResponse:
        # `timeout_seconds` pins this call's wall limit over the config value.
        # `sandbox_mode` pins this one call's sandbox, beating every config
        # knob (delegated children carry their own scoped authority).
        # `on_start(pid)` fires once the process exists, so a caller can
        # record who to signal if the run must be cancelled.
        # `approval_fn`, when given, lets this call clear a codex-side MCP
        # tool-approval block by asking the owner through the caller's own
        # approval channel (see `_maybe_unblock_mcp_approval`) instead of
        # just surfacing codex's refusal.
        # The coding agent occasionally returns a truncated JSON response — the model
        # finishes mid-key when the streaming session is cut short by the
        # backend. The reply is unrecoverable, but a single fresh invocation
        # almost always succeeds. We retry once before surfacing the error.
        last_error: ProviderError | None = None
        for attempt in range(2):
            try:
                return self._complete_once(
                    prompt=prompt, schema=schema, temperature=temperature,
                    agent=agent, significance=significance, model=model,
                    working_directory=working_directory,
                    sandbox_mode=sandbox_mode, on_start=on_start, timeout_seconds=timeout_seconds,
                    approval_fn=approval_fn,
                )
            except ProviderError as exc:
                if not _is_truncated_json_error(exc):
                    raise
                last_error = exc
        if last_error is not None:
            raise last_error
        raise ProviderError("coding agent retry loop exited without a response")

    def _complete_once(
        self,
        prompt: str,
        schema: dict[str, Any] | None,
        temperature: float,
        agent: str,
        significance: str,
        model: str | None,
        working_directory: Path | None,
        sandbox_mode: str | None = None,
        on_start: Callable[[int], None] | None = None,
        timeout_seconds: float | None = None,
        approval_fn: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> LLMResponse:
        if sandbox_mode is not None and sandbox_mode not in SANDBOX_MODES:
            raise ProviderError(f"unknown sandbox mode {sandbox_mode!r}; expected one of {sorted(SANDBOX_MODES)}")
        binary = os.getenv(self.config["providers"]["codex"].get("binary_env") or "", "codex")
        chosen_model = model or self.config["providers"]["codex"].get("default_model") or None
        if not binary:
            raise ProviderError("CODEX_BIN is empty")

        env = os.environ.copy()
        home_dir = self.config.get("providers", {}).get("codex", {}).get("home_dir") or os.environ.get("LISAN_CODEX_HOME")
        if home_dir:
            env["HOME"] = str(home_dir)

        # Embed the schema as a prompt instruction instead of using --output-schema.
        # The --output-schema flag sends the schema to the OpenAI structured-output API,
        # which causes a 400 on models that don't support it (e.g. gpt-5.4-mini).
        full_prompt = prompt
        if schema:
            schema_instruction = (
                "\n\nRespond with valid JSON only — no prose, no code fences. "
                f"Your response must match this schema:\n{json.dumps(schema, indent=2)}"
            )
            full_prompt = prompt + schema_instruction

        # Preflight the FINAL serialized input (wrappers, retrieved context and
        # any schema instruction included) before anything is launched. Never
        # truncate instructions: an oversize input is refused whole.
        _check_input_size(full_prompt, self.config)

        output_path: Path | None = None
        scratch: Path | None = None
        if working_directory is None and agent in FORCED_ISOLATED_AGENTS:
            # an empty directory: nothing of the owner's to read or write beside the prompt
            scratch = Path(tempfile.mkdtemp(prefix="lisan-isolated-"))
            working_directory = scratch
        started = time.monotonic()
        try:
            args = [binary, "exec", "--skip-git-repo-check", "--cd", str(working_directory or repo_root())]
            codex_config = (self.config.get("providers") or {}).get("codex") or {}
            mode = sandbox_mode or _resolve_sandbox_mode(agent, codex_config)
            timeout = float(timeout_seconds) if timeout_seconds else _resolve_timeout(codex_config)
            if mode == "danger-full-access":
                args.append("--dangerously-bypass-approvals-and-sandbox")
            else:
                args.extend(["--sandbox", mode])
                if mode == "workspace-write" and agent not in FORCED_ISOLATED_AGENTS:
                    for raw_dir in codex_config.get("additional_writable_dirs") or []:
                        directory = Path(str(raw_dir)).expanduser()
                        if not directory.is_absolute():
                            raise ProviderError(f"additional writable directory must be absolute: {raw_dir!r}")
                        try:
                            directory = directory.resolve(strict=True)
                        except OSError as exc:
                            raise ProviderError(f"additional writable directory is unavailable: {raw_dir!r}: {exc}") from exc
                        if not directory.is_dir() or directory == Path("/") or directory == Path.home():
                            raise ProviderError(f"additional writable directory must be an existing, scoped directory: {directory}")
                        args.extend(["--add-dir", str(directory)])
            if chosen_model:
                args.extend(["--model", chosen_model])

            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as output_file:
                output_path = Path(output_file.name)
            args.extend(["--output-last-message", str(output_path)])
            # JSONL stdout is the only trusted channel for classifying a
            # failed run (see _trusted_model_refusal); stderr echoes the prompt.
            args.append("--json")
            args.append("-")

            def run(run_args: list[str]) -> subprocess.CompletedProcess:
                try:
                    record_codex_progress(
                        "start",
                        agent=agent,
                        model=chosen_model or "",
                        working_directory=str(working_directory or repo_root()),
                    )
                    if progress_listener_active():
                        return _run_codex_process(
                            run_args,
                            prompt=full_prompt,
                            env=env,
                            agent=agent,
                            model=chosen_model or "",
                            working_directory=working_directory or repo_root(),
                            started=started,
                            timeout=timeout,
                            on_start=on_start,
                        )
                    return _run_batch(run_args, prompt=full_prompt, env=env, timeout=timeout, on_start=on_start)
                except subprocess.TimeoutExpired as exc:
                    raise ExecutorFailure("exec_timeout", message=_timeout_message(exc.timeout)) from None
                except (FileNotFoundError, PermissionError):
                    # A missing/unlaunchable binary must surface as ProviderError so
                    # callers deliver an honest failure message instead of silence
                    # (raw FileNotFoundError bypasses the provider-failure path).
                    # The OS error text is dropped: the process never started.
                    raise ExecutorFailure(
                        "binary_unlaunchable",
                        message="coding agent binary could not be launched",
                    ) from None

            reran = False
            proc = run(args)
            if proc.returncode == 0 and approval_fn is not None:
                blocked = _extract_blocked_mcp_tools(proc.stdout or "", proc.stderr or "")
                if blocked:
                    task_summary = _extract_task_summary(prompt)
                    description = (
                        "codex wants to call " + ", ".join(f"{server}.{tool}" for server, tool in blocked)
                        + ", an MCP tool that requires approval. `codex exec` has no human attached "
                        "to ask interactively, so it refused on its own — approve here to let it "
                        "through for this one task:\n\n" + task_summary
                    )
                    if approval_fn("mcp_tool_approval", {"task": description}):
                        retry_args = args[:-1] + _mcp_approval_override_args(blocked) + [args[-1]]
                        reran = True
                        proc = run(retry_args)
            if proc.returncode != 0:
                # No byte of stderr/stdout leaves this function: it can hold the
                # echoed prompt (retrieved vault context). Only an allowlisted
                # code with a fixed explanation is raised.
                if not reran and _trusted_model_refusal(proc.returncode, proc.stdout or ""):
                    raise ExecutorFailure("model_unavailable") from None
                raise ExecutorFailure("exec_failed_unknown") from None

            text = output_path.read_text(encoding="utf-8").strip()
            if not text:
                text = _final_message_from_events(proc.stdout or "")
            if schema:
                parsed = extract_json(text)
                if not isinstance(parsed, dict):
                    raise ProviderError(f"coding agent returned non-JSON: {text[:200]!r}")
                if _is_schema_echo(parsed):
                    raise ProviderError(
                        "coding agent returned the schema definition instead of a response instance"
                    )
                text = json.dumps(parsed, indent=2, ensure_ascii=True)
            return LLMResponse(
                text=text,
                provider=self.name,
                model=chosen_model or "",
                raw={"stdout": proc.stdout, "stderr": proc.stderr},
            )
        finally:
            if output_path and output_path.exists():
                output_path.unlink(missing_ok=True)
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)


class ExecutorFailure(ProviderError):
    """A failed executor run, described only by an allowlisted code.

    ``message`` is a fixed explanation from EXECUTOR_FAILURES (or a caller's
    fixed template); no CLI output, prompt or exception text is ever carried.
    ``pre_effect`` is True only when execution provably never started.
    Nothing here is retryable: ``non_retryable`` is always True, and
    ``hold`` marks an unknown effect that must be surfaced, never replayed."""

    non_retryable = True

    def __init__(self, code: str, *, message: str | None = None, **counts: int) -> None:
        text, pre_effect = EXECUTOR_FAILURES.get(code, EXECUTOR_FAILURES["executor_error"])
        if code not in EXECUTOR_FAILURES:
            code = "executor_error"
        super().__init__(f"[{code}] {message or text}")
        self.code = code
        self.pre_effect = bool(pre_effect)
        self.hold = not self.pre_effect
        self.counts = counts


# code -> (fixed explanation, execution provably never started)
EXECUTOR_FAILURES: dict[str, tuple[str, bool]] = {
    "model_unavailable": (
        "The coding agent refused the requested model before it started any work. "
        "Nothing was executed and it will not be retried automatically. Check the model setting.",
        True,
    ),
    "prompt_too_large": (
        "The task input is larger than the executor limit. Nothing was sent or executed. "
        "Shorten the task or its context; nothing was truncated.",
        True,
    ),
    "authority_refused": (
        "Your standing rules (intent.md) forbid this task. Nothing was executed.",
        True,
    ),
    "binary_unlaunchable": (
        "The coding agent could not be launched. Nothing was run.",
        True,
    ),
    "exec_timeout": (
        "The coding agent timed out and was killed. It may have partly run; check before re-running.",
        False,
    ),
    "exec_failed_unknown": (
        "The coding agent exited with an error and I cannot prove that nothing ran, so the "
        "outcome is unknown. I will not retry it automatically; please check the result.",
        False,
    ),
    "executor_error": (
        "The executor failed in an unexpected way and I cannot prove that nothing ran, so the "
        "outcome is unknown. I will not retry it automatically; please check the result.",
        False,
    ),
}

# Captured from a real `codex exec --json` refusal (Dec 31 2026, ChatGPT-account login):
# thread.started, an item.completed warning that model metadata was not found,
# turn.started, error, turn.failed; the message is plain text, not a JSON envelope.
_PLAIN_REFUSAL = re.compile(r"^The '[^'\n]{1,200}' model is not supported when using Codex with a ChatGPT account\.$")
_METADATA_WARNING = re.compile(r"^Model metadata for `[^`\n]{1,200}` not found\.")


def _model_error(message: object) -> bool:
    """A provider refusal of the model, never a phrase copied into free text.

    Two observed forms: the plain-text ChatGPT-account message (an exact
    pattern, anchored at both ends) and a provider JSON error envelope."""
    if not isinstance(message, str):
        return False
    if _PLAIN_REFUSAL.fullmatch(message):
        return True
    raw = re.sub(r"^unexpected status (?:400 Bad Request|404 Not Found):\s*", "", message)
    try:
        envelope = json.loads(raw)
    except ValueError:
        return False
    error = envelope.get("error") if isinstance(envelope, dict) else None
    return isinstance(error, dict) and error.get("code") == "model_not_found"


def _is_metadata_warning(event: dict) -> bool:
    """The one non-execution item the CLI emits before a refusal: a warning, not work."""
    item = event.get("item")
    return (
        event.get("type") == "item.completed" and isinstance(item, dict)
        and item.get("type") == "error" and item.get("severity") == "warning"
        and isinstance(item.get("message"), str) and bool(_METADATA_WARNING.match(item["message"]))
    )


def _trusted_model_refusal(returncode: int, stdout: str) -> bool:
    """True only for a structured model refusal with proof that nothing ran.

    The trusted channel is the CLI's own JSONL event stream on stdout. Stderr is
    never consulted (it echoes the prompt, so any text there can be copied or
    spoofed). Every line must be a JSON object; every failure event must be a
    model refusal; no execution event may appear. Anything else is unproven."""
    if not returncode or not stdout.strip():
        return False
    events = []
    for raw in stdout.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            return False
        if not isinstance(event, dict):
            return False
        kind = event.get("type")
        if _is_metadata_warning(event):
            events.append("warning")
            continue
        events.append(kind)
        if kind in ("thread.started", "turn.started"):
            continue
        if kind == "error":
            message = event.get("message")
        elif kind == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else None
        else:
            return False
        if not _model_error(message):
            return False
    core = [k for k in events if k != "warning"]
    # At most one warning, and only between thread.started and turn.started.
    if events.count("warning") > 1 or ("warning" in events and events[:3] != ["thread.started", "warning", "turn.started"]):
        return False
    return core in (["thread.started", "turn.started", "error", "turn.failed"],
                    ["thread.started", "turn.started", "turn.failed"])


def _final_message_from_events(stdout: str) -> str:
    """Fallback reply text. With --json, stdout is JSONL: take the last agent
    message; if stdout is not an event stream, keep the old behaviour."""
    messages: list[str] = []
    structured = False
    for raw in stdout.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            if structured:
                raise ExecutorFailure("exec_failed_unknown") from None
            return stdout.strip()
        if isinstance(event, dict) and event.get("type"):
            structured = True
            if event["type"] == "turn.failed":
                raise ExecutorFailure("exec_failed_unknown")
        item = event.get("item") if isinstance(event, dict) else None
        if isinstance(item, dict) and item.get("type") == "agent_message" and event.get("type") == "item.completed":
            messages.append(str(item.get("text") or ""))
    if structured and not messages:
        raise ExecutorFailure("exec_failed_unknown")
    return messages[-1].strip() if messages else stdout.strip()


def _check_input_size(full_prompt: str, config: dict[str, Any]) -> None:
    """Refuse an oversize executor input before any subprocess exists.

    Units: ``max_input_chars`` counts Python str characters (Unicode code
    points), the unit of the observed codex ceiling; ``max_input_bytes`` is an
    optional separate UTF-8 byte limit, unset by default because the real
    byte limit is unverified. Both counts are reported on the exception."""
    codex_cfg = (config.get("providers") or {}).get("codex") or {}
    ctx = config.get("context") or {}

    def _limit(value: Any) -> int | None:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    max_chars = _limit(codex_cfg.get("max_input_chars")) or _limit(ctx.get("provider_input_chars")) or DEFAULT_PROVIDER_INPUT_CHARS
    max_bytes = _limit(codex_cfg.get("max_input_bytes"))
    chars = len(full_prompt)
    nbytes = len(full_prompt.encode("utf-8", "surrogatepass"))
    if chars > max_chars or (max_bytes is not None and nbytes > max_bytes):
        raise ExecutorFailure(
            "prompt_too_large", chars=chars, bytes=nbytes, limit_chars=max_chars, limit_bytes=max_bytes or 0,
        )


# One hung coding-agent run must not block a chat turn, a plan step, or the
# Adjutant forever. Generous, because real tasks (builds, audits) are long.
DEFAULT_TIMEOUT_SECONDS = 1800

SANDBOX_MODES = frozenset({"read-only", "workspace-write", "danger-full-access"})

# `codex exec` runs with no human attached, so it refuses — client-side,
# before the downstream MCP server ever sees the call — any tool the server
# marked `destructiveHint: true`. This happens for whatever MCP server and
# tool a given install has wired up (TDX, Zabbix, a third-party skill,
# anything); nothing here names a specific one. Codex still prints the
# attempt and the refusal to stdout even in non-interactive batch mode:
#   mcp: <server>/<tool> started
#   mcp: <server>/<tool> (failed)
#   MCP tool call requires approval, but approval policy is never
_MCP_CALL_FAILED_RE = re.compile(r"mcp:\s+([^/\s]+)/(\S+)\s+\(failed\)")
_MCP_APPROVAL_REFUSAL_RE = re.compile(
    r"MCP tool call requires approval, but approval policy is never"
    r"|interactive approval is unavailable in exec mode"
)


def _extract_blocked_mcp_tools(stdout: str, stderr: str = "") -> list[tuple[str, str]]:
    """Return the distinct (server, tool) pairs codex blocked this run,
    identified generically from its own output — not from any registry this
    codebase owns, since the MCP server is whatever the install configured.

    Codex reports this two different ways depending on how it was invoked:

    - with ``--json`` (the live-progress path always uses it): one JSONL
      event per line on stdout, e.g. ``{"type":"item.completed","item":
      {"type":"mcp_tool_call","server":"tdx","tool":"refresh_token",
      "status":"failed","error":{"message":"MCP tool call requires
      approval, but approval policy is never"}}}``.
    - otherwise (the plain batch path): a human-readable transcript on
      stderr — ``mcp: <server>/<tool> started`` / ``(failed)`` followed by
      the same refusal message.

    Both are checked so detection doesn't depend on which path ran."""
    blocked: list[tuple[str, str]] = []

    def add(pair: tuple[str, str]) -> None:
        if pair not in blocked:
            blocked.append(pair)

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict) or item.get("type") != "mcp_tool_call" or item.get("status") != "failed":
            continue
        message = str((item.get("error") or {}).get("message") or "")
        server, tool = item.get("server"), item.get("tool")
        if server and tool and _MCP_APPROVAL_REFUSAL_RE.search(message):
            add((str(server), str(tool)))

    combined_lines = (stderr + "\n" + stdout).splitlines()
    for index, line in enumerate(combined_lines):
        match = _MCP_CALL_FAILED_RE.search(line)
        if not match:
            continue
        window = "\n".join(combined_lines[index : index + 4])
        if _MCP_APPROVAL_REFUSAL_RE.search(window):
            add((match.group(1), match.group(2)))

    return blocked


def _mcp_approval_override_args(blocked: list[tuple[str, str]]) -> list[str]:
    """`-c` overrides that tell codex the owner already approved these exact
    tools for this one retry — the same per-tool `approval_mode` knob codex
    already supports for interactive sessions, just scoped to a single
    non-interactive invocation instead of written into config.toml."""
    args: list[str] = []
    for server, tool in blocked:
        args.extend(["-c", f'mcp_servers.{server}.tools.{tool}.approval_mode="approve"'])
    return args


def _extract_task_summary(prompt: str) -> str:
    """The short task text a codex prompt was built around, for showing the
    owner what they're approving — falls back to the raw prompt's head when
    the `Task:\\n...` marker this codebase's own prompt builder uses isn't
    there (e.g. a caller that built its own prompt)."""
    match = re.search(r"Task:\n(.*?)\n\n", prompt, re.S)
    text = match.group(1).strip() if match else prompt.strip()
    return text[:300]


def _announce_pid(on_start: Callable[[int], None] | None, proc: subprocess.Popen) -> None:
    """Tell the caller who to signal. A failing callback must never fail the run."""
    if on_start is None:
        return
    try:
        on_start(proc.pid)
    except Exception:
        pass


def _resolve_timeout(codex_config: dict[str, Any]) -> float | None:
    """Wall-clock limit for one `codex exec`, in seconds.

    Precedence: LISAN_CODEX_TIMEOUT, then providers.codex.timeout_seconds,
    then DEFAULT_TIMEOUT_SECONDS. 0 disables the limit — explicitly, never by
    omission. A malformed value falls back to the default rather than to
    unbounded."""
    for raw in (os.environ.get("LISAN_CODEX_TIMEOUT"), codex_config.get("timeout_seconds")):
        if raw in (None, ""):
            continue
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            continue
        if seconds < 0:
            continue
        return seconds or None
    return float(DEFAULT_TIMEOUT_SECONDS)


def _timeout_message(seconds: float | None) -> str:
    return (
        f"coding agent timed out after {int(seconds or 0)}s and was killed; the task may be "
        "partly done — check before retrying (limit: providers.codex.timeout_seconds)"
    )


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill codex and everything it spawned. `codex exec` runs each shell
    command in its OWN process group, so signalling codex's group misses the
    real work (a build, an ssh session); the whole descendant tree goes."""
    from ..tools.proctree import kill_tree

    if not kill_tree(proc.pid):
        try:
            proc.kill()
        except OSError:
            pass


def _run_batch(
    args: list[str],
    *,
    prompt: str,
    env: dict[str, str],
    timeout: float | None,
    on_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """subprocess.run, but in its own session so a timeout (or Ctrl-C) can
    take down the whole process group, not just the direct child."""
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    _announce_pid(on_start, proc)
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        proc.communicate()
        raise
    except BaseException:
        _kill_group(proc)
        proc.wait()
        raise
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


# Agents that are always read-only and always run in an empty scratch directory,
# whatever the config says. `all_agents_sandbox_mode` controls ordinary Lisan
# agents; the skill reviewer is intentionally excluded because it reads content
# from transcripts and web pages before proposing standing procedures. A prompt
# injection that reaches it must not gain filesystem access.
FORCED_ISOLATED_AGENTS = frozenset({"skill_reviewer"})


def _resolve_sandbox_mode(agent: str, codex_config: dict[str, Any]) -> str:
    """The cPanel/codex sandbox mode for one agent's subprocess: read-only,
    workspace-write, or danger-full-access.

    Precedence, most to least specific:

    1. ``codex.sandbox_mode_by_agent.<agent>`` — an explicit setting for this
       exact agent name (``codex``, ``interlocutor``, ``writer``, ``skeptic``,
       ``listener``, ...). This is the dial the owner turns per-agent.
    2. ``codex.sandbox_mode`` — legacy setting, but ONLY for ``agent == "codex"``
       (the execute_task executor). Kept for backward compatibility with
       installs from before per-agent config existed.
    3. ``codex.all_agents_sandbox_mode`` — the blanket setting for every agent
       that has no more specific entry. Historically this was the only knob
       decision/extraction agents (interlocutor, writer, skeptic, ...) had;
       it remains the fallback so an unconfigured install keeps working
       exactly as before.
    4. Hard default: ``read-only`` for every agent. A write-capable profile
       must be explicitly configured by the owner; prompt text is never an
       authority boundary. The codex CLI is itself agentic and will sometimes
       run commands inline despite prompt instructions, so the sandbox is the
       structural boundary.
    """
    if agent in FORCED_ISOLATED_AGENTS:
        return "read-only"

    by_agent = codex_config.get("sandbox_mode_by_agent")
    if isinstance(by_agent, dict) and agent in by_agent:
        explicit = str(by_agent.get(agent) or "").strip()
        if explicit:
            return explicit

    if agent == "codex":
        return str(codex_config.get("sandbox_mode") or "read-only")

    return str(codex_config.get("all_agents_sandbox_mode") or "read-only")


def _is_truncated_json_error(exc: ProviderError) -> bool:
    """True when the error message indicates the coding agent returned a truncated JSON stream."""
    message = str(exc)
    return (
        "coding agent returned non-JSON" in message
        or "returned the schema definition instead of a response instance" in message
    )


def _run_codex_process(
    args: list[str],
    *,
    prompt: str,
    env: dict[str, str],
    agent: str,
    model: str,
    working_directory: Path,
    started: float,
    timeout: float | None = None,
    on_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Codex while publishing bounded, non-sensitive progress events."""
    # JSONL exposes safe lifecycle events (command started/completed, turn
    # phases) without requiring us to scrape an interactive terminal. It is
    # used only for the live progress path; the normal batch path is unchanged.
    stream_args = list(args)
    if "--json" not in stream_args:
        stream_args.append("--json")
    proc = subprocess.Popen(
        stream_args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
        start_new_session=True,
    )
    _announce_pid(on_start, proc)
    assert proc.stdin is not None
    proc.stdin.write(prompt)
    proc.stdin.close()

    selector = selectors.DefaultSelector()
    streams: dict[str, list[str]] = {"stdout": [], "stderr": []}
    if proc.stdout is not None:
        selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    if proc.stderr is not None:
        selector.register(proc.stderr, selectors.EVENT_READ, "stderr")

    # Heartbeats only fill silences: nothing is printed while Codex is
    # emitting events, and a quiet stretch names the command still running.
    last_event = started
    last_heartbeat = started
    running: dict[str, str] = {}
    timed_out = False
    try:
        while selector.get_map():
            now = time.monotonic()
            elapsed_ms = int((now - started) * 1000)
            if timeout is not None and now - started >= timeout:
                timed_out = True
                _kill_group(proc)
                break
            if now - last_event >= _HEARTBEAT_QUIET_S and now - last_heartbeat >= _HEARTBEAT_QUIET_S:
                command = next(reversed(running.values()), "")
                record_codex_progress(
                    "heartbeat",
                    agent=agent,
                    model=model,
                    working_directory=str(working_directory),
                    elapsed_ms=elapsed_ms,
                    detail=f"still running: {_clip(command.split(chr(10), 1)[0], 100)}" if command else "",
                )
                last_heartbeat = now

            ready = selector.select(timeout=0.5)
            for key, _ in ready:
                line = key.fileobj.readline()
                if line == "":
                    selector.unregister(key.fileobj)
                    continue
                stream = str(key.data)
                streams[stream].append(line)
                if stream == "stdout":
                    payload = _record_codex_json_progress(
                        line,
                        agent=agent,
                        model=model,
                        working_directory=working_directory,
                        elapsed_ms=elapsed_ms,
                    )
                    if payload:
                        last_event = now
                        if payload.get("type") == "command":
                            command_id = str(payload.get("id") or payload.get("command"))
                            if payload.get("phase") == "started":
                                running[command_id] = str(payload.get("command") or "")
                            else:
                                running.pop(command_id, None)
                else:
                    detail = _safe_codex_progress_line(line)
                    if detail:
                        last_event = now
                        record_codex_progress(
                            "detail",
                            agent=agent,
                            model=model,
                            working_directory=str(working_directory),
                            elapsed_ms=elapsed_ms,
                            detail=detail,
                        )
    except BaseException:
        _kill_group(proc)  # Ctrl-C no longer reaches codex: it has its own session
        raise
    finally:
        selector.close()

    returncode = proc.wait()
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if timed_out:
        record_codex_progress(
            "failed",
            agent=agent,
            model=model,
            working_directory=str(working_directory),
            elapsed_ms=elapsed_ms,
        )
        raise subprocess.TimeoutExpired(stream_args, timeout)
    if returncode:
        record_codex_progress(
            "failed",
            agent=agent,
            model=model,
            working_directory=str(working_directory),
            elapsed_ms=elapsed_ms,
        )
    return subprocess.CompletedProcess(
        args=stream_args,
        returncode=returncode,
        stdout="".join(streams["stdout"]),
        stderr="".join(streams["stderr"]),
    )


_HEARTBEAT_QUIET_S = 10
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SENSITIVE_RE = re.compile(r"(?:authorization|bearer|api[_ -]?key|password|secret|token)", re.I)

# Live progress is ephemeral (never persisted), so it can carry commands,
# output, and Codex's own text; credentials inside them are masked in place
# rather than hiding the whole line.
_MASK = "****"
_SECRET_NAME = r"[\w.-]*(?:passw(?:or)?d|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|credentials?)[\w.-]*"
_AUTH_SCHEMES = r"(?:bearer|basic|token|digest)"
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
        f"-----PRIVATE KEY {_MASK}-----",
    ),
    (re.compile(rf"(?i)\b((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?(?:{_AUTH_SCHEMES}\s+)?)[^\s\"',;]+"), rf"\1{_MASK}"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), rf"\1{_MASK}"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), _MASK),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"), _MASK),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), _MASK),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), _MASK),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _MASK),
    (re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@\s/]+@"), rf"\1{_MASK}@"),
    # --password value, --api-key=value
    (re.compile(rf"(?i)((?:^|\s)--?{_SECRET_NAME}(?:=|\s+))(?!-)[\"']?[^\s\"']+[\"']?"), rf"\1{_MASK}"),
    # NAME=value, NAME: value, "name": "value"
    (
        re.compile(
            rf"(?i)(\b{_SECRET_NAME}[\"']?\s*[:=]\s*)(?!{re.escape(_MASK)}|{_AUTH_SCHEMES}\s)[\"']?[^\s\"',;&)}}]+[\"']?"
        ),
        rf"\1{_MASK}",
    ),
)
_SHELL_WRAPPER_RE = re.compile(r"^(?:\S*/)?(?:bash|zsh|sh|dash)\s+-l?c\s+(['\"]?)(.*)\1\s*$", re.S)
_OUTPUT_TAIL_LINES = 40
_LINE_CAP = 400
_TEXT_CAP = 6000


# Patterns for text that is KEPT (learning events live forever and are shown to a
# reviewing model), as opposed to text merely displayed. Everything except the
# generic `--flag value` rule (index 9): that one is right for a progress line,
# but it masks CLI instructions like `--client-secret-file x.json`, and a
# procedure that is just such a command is exactly what must survive. Measured on
# real history: its only two matches were that, never a credential.
STRICT_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = _SECRET_PATTERNS[:9] + _SECRET_PATTERNS[10:]


def mask_secrets_strict(text: str) -> str:
    """Mask credentials in text that will be stored, keeping CLI instructions."""
    for pattern, replacement in STRICT_SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _mask_secrets(text: str) -> str:
    """Replace credential values with a mask, keeping the surrounding text."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clean_text(text: str, limit: int = _TEXT_CAP) -> str:
    cleaned = _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n").strip()
    return _clip(_mask_secrets(cleaned), limit)


def _display_command(command: str) -> str:
    """Strip Codex's `bash -lc '...'` wrapper and mask credentials."""
    cleaned = _ANSI_RE.sub("", command).strip()
    match = _SHELL_WRAPPER_RE.match(cleaned)
    if match:
        quote, inner = match.groups()
        cleaned = inner.replace("'\\''", "'") if quote == "'" else inner.replace('\\"', '"')
    return _clip(_mask_secrets(cleaned.strip()), 2000)


def _output_tail(output: str) -> tuple[list[str], int]:
    """Last lines of command output (masked, clipped) plus the total count."""
    cleaned = _mask_secrets(_ANSI_RE.sub("", output).replace("\r\n", "\n").replace("\r", "\n"))
    lines = [line.rstrip() for line in cleaned.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    return [_clip(line, _LINE_CAP) for line in lines[-_OUTPUT_TAIL_LINES:]], len(lines)


def _safe_codex_progress_line(line: str) -> str:
    """Keep useful CLI status text while rejecting likely sensitive output."""
    cleaned = _ANSI_RE.sub("", line).strip()
    if not cleaned or len(cleaned) > 180 or _SENSITIVE_RE.search(cleaned):
        return ""
    if cleaned.startswith(("{", "[", "```")):
        return ""
    # `codex exec` may echo the complete delegated prompt to stderr. Only
    # surface its fixed runtime banner; conversation text, retrieved memory,
    # and tool schemas stay hidden from the live activity feed.
    safe_prefixes = (
        "OpenAI Codex v",
        "workdir:",
        "model:",
        "provider:",
        "approval:",
        "sandbox:",
        "reasoning effort:",
        "reasoning summaries:",
    )
    if not cleaned.startswith(safe_prefixes):
        return ""
    return cleaned


def _codex_json_payload(event: dict[str, Any]) -> dict[str, Any] | None:
    """Map one `codex exec --json` event to a structured, masked payload."""
    event_type = str(event.get("type") or "")
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    item_type = str(item.get("type") or "")
    phase = event_type.split(".", 1)[1] if event_type.startswith("item.") else ""

    if event_type == "turn.started":
        return {"type": "turn", "phase": "started"}
    if event_type == "turn.completed":
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        return {"type": "turn", "phase": "completed", "usage": {k: v for k, v in usage.items() if isinstance(v, int)}}
    if event_type == "turn.failed":
        return {"type": "turn", "phase": "failed", "message": "Execution failed"}
    if event_type == "error":
        return {"type": "error", "message": "Execution failed"}
    if not phase or not item_type:
        return None

    if item_type == "command_execution":
        payload: dict[str, Any] = {
            "type": "command",
            "phase": phase,
            "id": str(item.get("id") or ""),
            "command": _display_command(str(item.get("command") or "")),
        }
        if phase == "completed":
            tail, total = _output_tail(str(item.get("aggregated_output") or ""))
            payload.update(
                exit_code=item.get("exit_code") if isinstance(item.get("exit_code"), int) else None,
                status=str(item.get("status") or ""),
                output_tail=tail,
                output_lines=total,
            )
        elif phase == "updated":
            return None
        return payload
    if item_type in {"file_change", "patch_apply"}:
        if phase != "completed":
            return None
        changes = []
        for change in item.get("changes") or []:
            if not isinstance(change, dict):
                continue
            kind = change.get("kind")
            if isinstance(kind, dict):
                kind = kind.get("type")
            changes.append({"path": _clip(str(change.get("path") or "?"), 300), "kind": str(kind or "update")})
        return {"type": "file_change", "changes": changes, "status": str(item.get("status") or "")}
    if item_type in {"reasoning", "agent_message"}:
        text = _clean_text(str(item.get("text") or ""))
        if phase != "completed" or not text:
            return None
        return {"type": "reasoning" if item_type == "reasoning" else "message", "text": text}
    if item_type == "mcp_tool_call":
        error = item.get("error") if isinstance(item.get("error"), dict) else {}
        return {
            "type": "tool",
            "phase": phase,
            "name": ".".join(str(part) for part in (item.get("server"), item.get("tool")) if part),
            "status": str(item.get("status") or ""),
            "error": "Tool failed" if error else "",
        } if phase != "updated" else None
    if item_type == "web_search":
        query = _clean_text(str(item.get("query") or ""), 300)
        return {"type": "web_search", "query": query} if phase == "completed" and query else None
    if item_type == "todo_list":
        items = [
            {"text": _clean_text(str(entry.get("text") or ""), 300), "done": bool(entry.get("completed"))}
            for entry in item.get("items") or []
            if isinstance(entry, dict)
        ]
        return {"type": "todo", "phase": phase, "items": items}
    if item_type == "error":
        return {"type": "error", "message": "Execution failed"}
    if phase == "started":
        return {"type": "other", "item_type": item_type}
    return None


def _payload_summary(payload: dict[str, Any]) -> str:
    """One-line description of a payload, used as the event's `detail`."""
    kind = payload.get("type")
    if kind == "command":
        command = _clip(str(payload.get("command") or "").split("\n", 1)[0], 120)
        if payload.get("phase") == "started":
            return f"running command: {command}"
        exit_code = payload.get("exit_code")
        return f"command finished: {command}" + (f" (exit {exit_code})" if exit_code is not None else "")
    if kind == "file_change":
        return f"file changes completed ({len(payload.get('changes') or [])} change(s))"
    if kind == "turn":
        return f"Codex turn {payload.get('phase')}"
    if kind == "reasoning":
        return "reasoning"
    if kind == "message":
        return "Codex produced a response"
    if kind == "tool":
        return f"tool {payload.get('phase')}: {payload.get('name')}"
    if kind == "error":
        return f"error: {_clip(str(payload.get('message') or ''), 120)}"
    return str(kind or "activity")


def _record_codex_json_progress(
    line: str,
    *,
    agent: str,
    model: str,
    working_directory: Path,
    elapsed_ms: int,
) -> dict[str, Any] | None:
    """Publish one Codex JSONL event as a live `item` progress event."""
    try:
        event = json.loads(line)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(event, dict):
        return None
    payload = _codex_json_payload(event)
    if payload is None:
        return None
    record_codex_progress(
        "item", agent=agent, model=model,
        working_directory=str(working_directory), elapsed_ms=elapsed_ms,
        detail=_payload_summary(payload), payload=payload,
    )
    return payload


def _is_schema_echo(value: dict[str, Any]) -> bool:
    """Detect Codex emitting the supplied JSON Schema instead of its instance."""
    return (
        isinstance(value.get("$schema"), str)
        and value.get("type") == "object"
        and isinstance(value.get("properties"), dict)
    )
