# Upgrade and rollback runbook for the jobs database

This is the step-by-step companion to "Claim ownership and upgrade" and
"Reconciling recurring work" in [jobs.md](jobs.md). It covers moving a
jobs database from a release without held/pending recurring slots to one
with them, and back. Replace `<DB>` with the database the workers use.

Every command below was rehearsed on synthetic databases with the real CLI.
The upgrade step was also rehearsed on a copy of a production-sized database
(about 12,000 jobs, 295 MB): the schema change took 0.03 s, job counts by
status were identical before and after, `pragma quick_check` returned `ok`, and
the previous release then opened the migrated file and listed its queued jobs
and audit without error.

## Rules for both directions

1. Stop every worker first. Never run old and new code together: they disagree
   about attempt IDs and recurrence.
2. Back up with SQLite's online backup, not a plain copy of a live file:
   `sqlite3 <DB> ".backup <DB>.pre-change-$(date +%Y%m%d-%H%M%S)"`.
3. A held slot means the previous effect is unknown. Only a person who checked
   the outside world (for example, whether a message arrived) may resolve it.
   Canceling is always safe.

## Upgrade

1. Stop workers (for launchd: `launchctl list | grep -i lisan`, then bootout;
   confirm `pgrep -fl "lisan.*jobs"` prints nothing).
2. Back up (rule 2).
3. Inspect legacy recurring work on a copy. Queued recurring slots created by
   the old worker after an unknown-effect failure look like any other slot, and
   the new worker will run them:
   ```bash
   sqlite3 <DB> ".backup /tmp/jobs-copy.sqlite"
   sqlite3 -header /tmp/jobs-copy.sqlite < docs/upgrade-inspect-legacy-slots.sql
   ```
   The query prints ids, types, times, attempt counts and the first 80
   characters of errors, never payloads. Rows flagged `REVIEW OWN FAILURE`
   come first. Judge each row in this order:
   1. **The slot's own history (`own_review`, `attempts`, `own_error`).** A slot
      in `retry_wait`, or with attempts or an error, is a failed occurrence that
      the worker will run again when due, and its effect may already have
      happened (worker died, delivery not confirmed, timeout). A clean previous
      occurrence does not make it safe. Check the outside world; if the effect
      happened or you are unsure, cancel it:
      `lisan jobs cancel <slot-id> --db-path <DB>`, and recreate the schedule
      once you have decided.
   2. **Only then the previous occurrence (`prior_occurrence`).** If the slot is
      clean (`own ok`) and the prior succeeded, leave it. If the prior failed in
      a way that leaves the effect unknown, apply the same check and cancel
      when unsure.
   A job still `running` is failed and its next slot held once it is 45 minutes
   old.
4. Deploy the new code and start workers. The first open adds the new `jobs`
   columns and the `job_recurrences` table.
5. Run `lisan jobs audit` and `lisan jobs list --status held`. New held rows
   are expected only for jobs that were running or failed uncertainly.

## Rollback

1. Stop workers and back up.
2. Inventory:
   ```bash
   sqlite3 -header <DB> "select status,count(*) n from jobs group by status; select count(*) from job_recurrences;"
   lisan jobs list --status held --db-path <DB>
   lisan jobs list --status pending_recurrence --db-path <DB>
   ```
3. Decide each held slot after checking the outside world:
   ```bash
   lisan jobs resolve <HELD-SUCCESSOR-ID> --manual no_effect --db-path <DB>   # or --manual confirmed
   lisan jobs cancel  <HELD-SUCCESSOR-ID> --db-path <DB>                       # ends that series
   ```
   Resolving releases only the next scheduled slot and never re-runs the failed
   occurrence.
4. Promote pending recurrence intents to ordinary queued slots (this executes
   nothing). Run it from the new checkout so it can read the table:
   ```bash
   python3 -c "from pathlib import Path; from lisan.tools import jobs; jobs._drain_recurrences(Path('<DB>'))"
   ```
5. Gate. This must print `0` and `0`:
   ```bash
   sqlite3 <DB> "select count(*) from jobs where status in ('held','pending_recurrence'); select count(*) from job_recurrences;"
   ```
6. Deploy the old code and start workers. The extra columns and the empty
   recurrence table are ignored by it.

Expect the old behavior back after a rollback: a failed recurring job is
retried up to `max_attempts` and its successor is created immediately, so the
double-effect risk the newer release removed returns.

If steps 2 to 5 are skipped, the old code lists held rows but never claims
them, and pending rows are invisible to it, so those recurring series stop
silently.

Invoke the CLI with the installed `lisan` command or `python -m lisan`.
`python -m lisan.cli` has no entry point and prints nothing.

## Not covered

Mixed-version workers, jobs killed mid-run (their effects are unknown by
definition), descendant-process cleanup after an executor timeout on a service
host, and Linux service managers.
