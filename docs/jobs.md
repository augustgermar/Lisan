# Jobs

Lisan now uses a small SQLite-backed job queue for work that is safe to defer out of the immediate chat path.

## Why it exists

- Keep chat responses fast.
- Keep memory writes durable without depending on a separate queue service.
- Make background work inspectable from the CLI.
- Preserve auditability when slower work fails.

## Synchronous vs Background

Synchronous work still happens immediately when the user needs a visible result:

- transcript append
- Listener / Writer / Skeptic / Interlocutor work required for the current turn
- explicit memory corrections and direct record creation

Background work is queued when it can safely lag behind the user response:

- SQLite index rebuilds
- Analyst pattern scans
- Dreamer maintenance passes
- optional Skeptic pattern reviews

## Queue Semantics

Jobs are stored in the same SQLite database as the rest of the local index.

Supported statuses:

- `queued`
- `running`
- `succeeded`
- `failed`
- `canceled`
- `retry_wait`

Priority is numeric. Lower numbers run first.

Retry behavior is durable and visible:

- a failure moves the job to `retry_wait` until it is retried or manually requeued
- repeated failures stop at `max_attempts`
- failures are not hidden

## Priorities

Lower numbers run first.

- `writer.extract_turn`: `20`
- `skeptic.review_pattern`: `30`
- `index.rebuild_record`: `40`
- `ingest.artifact.extract`: `50`
- `pattern.audit`: `60`
- `analyst.scan`: `70`
- `dreamer.maintenance`: `80`
- `manifest.regenerate`: `90`

## Coalescing

Some jobs are intentionally merged so repeated chat turns do not create an unbounded backlog.

Aggressively coalesced:

- `analyst.scan`
- `dreamer.maintenance`
- `pattern.audit`
- `manifest.regenerate`
- `index.rebuild_all`

Coalesced by record id:

- `index.rebuild_record`
- `skeptic.review_pattern`

Not coalesced by default:

- `writer.extract_turn`
- `ingest.file.parse`
- `ingest.artifact.extract`

If an equivalent queued job already exists, Lisan updates that job instead of creating a duplicate. If a matching job is already running, Lisan allows one queued follow-up, but not an unlimited chain of duplicates.

## Running a Worker

Run queued jobs with:

```bash
python3 -m lisan jobs run
```

Useful variants:

```bash
python3 -m lisan jobs list
python3 -m lisan jobs show <job_id>
python3 -m lisan jobs retry <job_id>
python3 -m lisan jobs cancel <job_id>
python3 -m lisan jobs audit
```

The worker accepts `--vault`, `--db-path`, `--provider`, `--model`, `--worker-id`, and `--max-jobs` when you need to point it at a non-default workspace or run a bounded batch.

## What the Worker Does

Current job handlers are thin wrappers around existing code paths:

- `index.rebuild_record` calls the rebuild-index path
- `analyst.scan` runs the longitudinal Analyst pass
- `dreamer.maintenance` runs a Dreamer maintenance task
- `skeptic.review_pattern` reviews a pattern record
- `writer.extract_turn` replays a turn through the existing capture path

## Producer coverage

`tests/test_job_producer_coverage.py` checks that each registered job type has
a first-enqueue site in production Python or a documented exception. Retry or
recurrence is not a first enqueue. Tests-only calls and handler/priority
definitions do not count. If you add a new dynamic enqueue path, teach the
test how to trace it to its source; remove any exception when wiring a producer.

## Stuck Jobs

A running job is considered stuck if it has exceeded the queue timeout.

- `python3 -m lisan jobs audit` lists stuck jobs separately from ordinary long-running jobs
- `python3 -m lisan jobs reap-stuck` moves stale running jobs back to `retry_wait` by default
- add `--fail` to mark them failed instead of retrying them

## Inspecting Failures

Use `python3 -m lisan jobs audit` to see:

- queued jobs by type
- failed jobs
- retry-wait jobs
- long-running jobs
- last successful Analyst and Dreamer runs
- records waiting for index rebuild

If a job fails, the error text stays in the queue row and shows up in the audit report.

## Why Analyst and Dreamer Are Background Jobs

Analyst and Dreamer are the slowest and most speculative parts of the memory system.

They are background jobs because:

- they scan across many records
- they can be retried without changing the immediate response
- they should never block the user's chat turn
- they are easier to inspect and govern when separated from turn handling

The default policy is to treat their output as deferred maintenance, not as part of the immediate conversational reply.

## Turn Scheduling

Lisan does not queue Analyst or Dreamer on every trivial turn.

The default turn policy is conservative:

- short or skipped turns do not queue background work
- Analyst usually waits for enough changed records, an explicit self-analysis request, or a high-salience change
- Dreamer usually waits for reviewed patterns, stale claims, or a sufficiently old last Dreamer run

This keeps the queue small and predictable during normal chat use.

## Claim ownership and upgrade

Every claim has an attempt ID. Completion, failure, deferral and child-PID updates must use that ID from the original claim. A stale attempt cannot write the winning job row. A recurring terminal outcome records its next-run intent in the same SQLite transaction; restarting drains pending intents under stable job IDs. This does not undo tool effects or turn an uncertain transport acknowledgment into a delivery receipt.

Upgrade with all workers stopped; do not mix versions that do and do not enforce attempt IDs. Back up the database before upgrading. The schema additions are nullable `jobs.attempt_id` and the derived pending `job_recurrences` table. For rollback, stop workers and reconcile pending recurrence intents before returning to older code, which cannot drain them. Do not restore a stale backup over newer runtime jobs without reconciliation. Running-job age remains a recovery heuristic, not a renewable lease.

Step-by-step upgrade and rollback commands: [upgrade-and-rollback-runbook.md](upgrade-and-rollback-runbook.md).

## Reconciling recurring work

An uncertain failure, missing delivery acknowledgment or stale unsafe claim
holds the next occurrence in the same transaction as the terminal outcome.
Use `lisan jobs list --status held` or `lisan jobs audit`. Inspect the
predecessor ID, attempt and destination locally. A held slot is never claimed.
Cancellation by **any** linked occurrence ID stops the active tip, even while
a resolution is in progress. Completed and failed history is preserved. An
already dispatched external effect cannot be undone. Generic retry cannot
revive a terminal recurring job.

Check authoritative delivery or operation evidence first. An integration may
supply a trusted verifier to `job_recurrence.reconcile`. It must bind its
answer to that exact attempt, job, type and payload including destination.
Missing evidence, ambiguous timeouts and model assertions prove nothing.
There is no automatic external verifier installed. Leave unresolved work held.
After a human establishes the outcome, an authorized operator can use
`lisan jobs resolve SUCCESSOR_ID --manual confirmed` or `--manual no_effect`.
Both release only the next scheduled slot. Neither retries the original.
Overdue slots are skipped by default. Explicit `--catch-up` authorizes one
overdue successor now. The next regular slot is computed from completion.
The first resolution is durable. Duplicate resolutions do not reschedule.

The jobs table gains nullable series_id, predecessor_id, resolution and
resolved_at. Safe successors wait in pending_recurrence until the next drain.
Check legacy queued work and already materialized successors before upgrading.
The old outbox cannot always identify a predecessor after stale reclaim.
Unattributed unsafe slots stay held and must be canceled and recreated after
manual verification. Do not downgrade with pending or held rows, or use mixed
workers. Reconcile outstanding attempts first.
