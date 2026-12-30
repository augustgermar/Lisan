# Chat Performance And Identity

This page covers the fast path for trivial turns, the turn trace commands, and the guardrails that keep production chat from drifting into retrieved identities.

## Fast Path

Trivial chat turns are classified before retrieval and before the memory pipeline.

Fast-path examples:

- `hi`
- `hello`
- `thanks`
- `ok`
- `what is your name?`
- `who are you?`
- `what are you?`
- `help`
- `what are you up to?`
- short acknowledgments and casual small talk

Fast-path turns:

- do not run Writer
- do not run Skeptic
- do not run Analyst
- do not run Dreamer
- do not run graph retrieval
- do not queue background analysis jobs

Most fast-path turns are answered deterministically. Identity questions always resolve to:

> My name is Lisan. I am your local personal assistant and memory system.

## Expected LLM Calls

- Deterministic fast-path turn: `0` calls
- Every other turn: one conversation agent call, plus one per tool round
  (capped by `conversation.max_tool_iterations`, default 10). The tool
  transcript carried between rounds is bounded by
  `conversation.max_tool_prompt_chars`; the oldest results are elided first.
- Memory capture never runs in the reply path: the finished exchange is
  queued as a `capture.observe` job and the Listener/Writer/Skeptic pipeline
  runs in the background.
- `/forget <text>` answers without queueing capture; `/remember <text>`
  passes the flag through to capture.
- If the provider fails before it can answer, chat returns an explicit provider error instead of falling back to generic identity-contaminated text.
- If the tool loop exhausts its rounds, the reply says so (and which tools
  ran) rather than reporting a provider failure.

Retrieval on the live index takes roughly 0.3–0.4 s per turn once its
per-file caches are warm (transcripts, report coupling scan, metadata
haystacks); the first turn of a process pays the cold read.

If a trivial turn takes several seconds or shows multiple calls, inspect the trace output first.

## Trace Mode

Run chat with tracing enabled:

```bash
python3 -m lisan chat --trace
```

After each response, Lisan prints a compact summary such as:

```text
trace: fast_path=true, llm_calls=0, retrieval=0, jobs=0, elapsed=3ms
```

The trace is also stored in SQLite and in `logs/traces/<turn_id>.json` under the vault.

## Inspecting Traces

Recent traces:

```bash
python3 -m lisan traces recent
```

Show one trace:

```bash
python3 -m lisan traces show <turn_id>
```

Use the trace output to check:

- which route the turn took
- whether retrieval ran
- which inline steps happened
- how many model calls occurred
- whether any call failed
- whether a provider call failed before the turn could complete

## Diagnosing Slow Turns

If a simple turn feels slow:

1. Run `python3 -m lisan chat --trace`.
2. Check whether the turn was classified as fast-path.
3. If it was not, inspect `python3 -m lisan traces show <turn_id>`.
4. Look for multiple inline model calls, retrieval, or queued jobs.
5. If the turn was supposed to be trivial but was classified as memory, adjust the classifier before changing the memory pipeline.

## Provider Preflight

If you are seeing provider failures on startup or during a long chat session, run:

```bash
python3 -m lisan provider check
```

For the local coding agent provider, the most common issue is permissions on `~/.codex/sessions`. A typical fix is:

```bash
mkdir -p "$HOME/.codex/sessions"
chmod 700 "$HOME/.codex" "$HOME/.codex/sessions"
chown -R "$(id -un)":"$(id -gn)" "$HOME/.codex"
```

If the provider check fails, fix the provider or session setup before chatting.

## Identity Contamination

Production chat is guarded against retrieved-person contamination.

If a retrieved record mentions a person name, that record is still just data about the user's world. It must never override assistant identity.

If identity looks wrong:

1. Check the trace to confirm whether the turn used fast path.
2. Confirm that the response came from the identity rule, not from retrieval.
3. Verify the vault is not an eval vault.
4. Confirm the prompt includes the identity anchor in `lisan/prompt_templates/advice_v1.md` and `lisan/prompt_templates/interlocutor_v1.md`.

### Prompt budgets and diagnostic text

The conversation packer honors both `context.final_context_chars` and the
effective provider window. Retrieved records are admitted whole, including their
trust wrappers, dates and provenance. If mandatory retrieval framing and
contradictions cannot fit, generation is rejected rather than dropping those
constraints. The agent reports a stable budget-failure code without assuming
that previously dispatched tools had no effects.

A turn's diagnostic JSON records per-round component sizes with a correlation ID.
The default `tracing.retain_text: false` also leaves owner text and provider
exception messages out of new diagnostic JSON and SQLite trace records. Set that
flag to `true` only if the additional text is needed for troubleshooting. It does
not change the canonical transcript, existing traces, or other logs.

The `read_file` tool returns at most 8 KiB of UTF-8 text per page plus a small
continuation notice, which includes the next byte offset and the file revision
needed for another page. A changed file must be read again from the start.
