# Changelog

## Unreleased

- **Agent names are built to be spoken, and agents can sign what they write.**
  New agents get names from `lisan/tools/callsign.py`: easy consonant-vowel
  syllables, compared by how the sounds are made, chosen to stand apart from
  the owner's name, people and agents in the vault, wake words and everyday
  speech. Setup now asks the owner's name before naming the agent, shows how
  to say the name, warns about custom names likely to be misheard, and only
  makes a new identity when asked to (a typo no longer rerolls it). Each agent
  gets an ed25519 signing key made with `ssh-keygen`, kept in the credentials
  store. `lisan identity` shows the identity, adds a key to an existing
  install (`keygen`), signs and verifies messages, and lets the owner pin
  another agent's key after comparing verify phrases. The agent gets
  `sign_message` and `verify_message` tools. Existing agents keep their names.
  See docs/agent_identity.md.
- **The 2026-10-29 audit series** (Claude, co-author; one commit per fix,
  each with a regression test). Highlights:
  - *Safety.* `send_email` now needs the owner's yes for the exact message
    and can no longer spoof a sender; `LISAN_NO_OUTBOUND` covers email and
    every approval-gated skill; chat-side execution fails closed when
    `intent.md` is missing, invalid or still the template; the untrusted-
    content fence can't be closed from inside and now covers every record
    type and every tool result; `/forget` really skips capture; a tool's
    side effect runs once per turn; crash recovery never re-runs a job with
    unknown side effects; Adjutant cycles can't overlap.
  - *One authority engine* (`lisan/tools/authority.py`): ALLOW / ASK / DENY
    in a fixed order (intent never-rules, outbound kill switch, autonomy
    tier, approval), every ruling audited to `logs/authority.jsonl`.
  - *Memory integrity.* Behavioural contracts, knowledge records and
    open-loop-writer loops are no longer dropped; relationship edges live in
    entity frontmatter and survive rebuilds; surname conflicts exclude one
    candidate instead of ending the match; story logs store what was said,
    not pipeline JSON; same-title records on later days are no longer lost
    to duplicate ids; loops close only on whole-word signals behind the
    Skeptic; high-risk material needs an explicit approve (SPEC 10.1 #8);
    vectors are written before rows are marked embedded, under a lock.
  - *Self-correction.* Only the producer that can re-detect an ache may heal
    it (self-eval loops no longer close overnight); a healed ache that
    returns is reported again; self-eval findings honour the owner's config
    and can queue self-repair; beliefs are reconciled weekly, earn "high"
    only on three episodes, and see their prediction calibration; rubric
    dimension ids survive a reworded voice; the autobiography stops
    narrating unratified extractions as ratified and records one drift per
    edit; disputed records are demoted; learned edges learn only from
    conversation, minus serendipity.
  - *Self-repair.* Protected paths now cover policy, the epistemic
    boundary, integrity, verification (including existing tests) and undo;
    one open proposal at a time and one applied patch per week are
    enforced.
  - *Performance.* Retrieval 1.9 s → 0.35 s per turn on the live index;
    write-boundary validation 4.6 s → 1.1 s; transcripts parsed once per
    change; a conversation's "sitting" crosses midnight.
  - *Honesty.* The self-model no longer tells the agent that life
    ingestion and email are unbuilt; the tool loop's prompt is bounded and
    its limit is reported as such; docs match the code.
  - *Structure.* `dispatch_job` is a handler registry; dead modules and the
    triplicated retrieval vocabulary are gone.
  - *`lisan doctor`* checks the architecture's claims against the live
    install.
- **Self-verification runs on the right interpreter, and a missing test
  runner is no longer scored as a failure.** Self-repair proposals and bake
  checks ran the suite with a bare `python3` from PATH — on macOS the system
  3.9, without pytest — so a good patch "failed" its suite and the bake
  monitor reverted it. They now use the interpreter Lisan runs under. If
  pytest is missing, a proposal is refused before the author is called, and
  a bake check reports `suite_unavailable` and keeps monitoring instead of
  rolling back. Auto-update had the same defect — every update failed
  verification and reset — and now reconciles the venv first. `install.sh`
  and update's dependency install now include the `[test]` extra.
- **Auto-update.** A periodic `self_update.check` job compares local HEAD
  against the configured remote branch. `update.mode` starts unresolved
  (`null`) — `lisan init` now ends with a one-time choice, automatic or
  notify-only, same deny-by-default posture as `adjutant.enabled`; change it
  anytime with `lisan update config --mode automatic|notify|off`. `notify`
  pages the owner once per newly seen remote commit over the existing
  Telegram escalation path and applies nothing. `automatic` fast-forwards,
  reinstalls dependencies if `pyproject.toml`/`uv.lock` changed, verifies
  with the full test suite, and restarts the resident service (refuses the
  bounce over in-flight jobs, as `lisan restart` always has) — it refuses
  outright, with no rollback needed, on a dirty working tree, a diverged
  local branch, or a checkout off the target branch, and rolls back
  (`git reset --hard`) if dependency install or the suite fails after the
  pull. `lisan update status|check|apply|config`; surfaced in `lisan self
  state`.
- **Learning notices.** The agent now tells the owner on Telegram, in a line or two,
  when it learns on its own: a skill the loop wrote, changed, trusted or flagged;
  a belief the dreamer revised on evidence; a new ache, and an ache that stops being true. Off with
  `learning.notify: false`.
- **Execution-layer hardening.** Decisions whose steps keep failing now move to
  `blocked` after two consecutive failures instead of re-running every cycle.
  A task left `running` by a crashed daemon is reclaimed (back to `pending`,
  or `blocked` once its attempts are spent). Every `codex exec` now has a
  wall-clock limit (`providers.codex.timeout_seconds`, default 1800, 0 =
  off; `LISAN_CODEX_TIMEOUT` overrides) and a timeout kills the whole process
  group, not just the direct child. A decision run is capped at 6x
  `max_task_wall_seconds`; remaining steps defer to the next cycle.
- **Plans share the Adjutant's run ledger and rails.** Each plan step records
  a row in `task_runs` (new `origin` column; only the Adjutant daemon may
  reclaim `adjutant` rows). Plan codex steps now honour `intent.md`
  never-rules like `run_codex` always did. A finished plan reports through
  the capture front door, so the Skeptic reads plan outcomes. Steps may opt
  into `retries` (0-2, never after a timeout), and `lisan plan resume
  <plan_id>` restarts a failed plan from the step that failed.
- **Delegated workers (`lisan delegate`).** A child is one durable
  `agent.delegate` job: its own brief, sandbox profile (`read_only` /
  `workspace_write` / `full`, never above its parent's), timeout (max 2400s,
  under the queue's 45-minute stale reclaim) and no memory access. Up to
  `delegation.max_concurrent` (3) run in parallel; the cap is enforced inside
  the claim transaction. Cancel kills a running child. Children are never
  auto-retried and an overdue one is failed, not requeued, if its worker dies.
  Design and decisions: `docs/delegation_workorder.md`.
- **Learning loop, step 1: observe** (`docs/learning_loop_workorder.md`). Lisan
  now freezes what its work did: conversation turns that hand work to the
  executor, use a skill, or make 5+ tool calls; finished plans; delegation
  groups; Adjutant attempts. Events are append-only plain files under
  `<install>/learning/` (kept indefinitely) with a rebuildable index, each
  carrying provenance (`sources`, `tainted`) that is recorded and never a gate.
  A skill-usage ledger judges executable skills by their own calls.
  `lisan learning status|events|show|backfill|rebuild-index`. No model call, and
  nothing is written to any skill. Mode `learning.mode` (default `observe`).
  Replaying 583 real turns found that a tool-call count alone would record 5 of
  them, hence the executor-handoff rule.
- **Learning loop, step 2: the reviewer, in shadow mode.** A `skill_reviewer` agent
  reads batches of frozen events and proposes changes to skills; a deterministic
  gate (`skill_gate.py`) decides each one and shows exactly what it would write.
  Nothing is applied. `lisan learning review [--dry-run]|reviews|review-show`; a
  `skill.review` job runs it when enough events pile up and the system is quiet.
  The reviewer is always read-only in an empty directory regardless of
  `all_agents_sandbox_mode`. Real runs over 111 historical events found that a
  gate alone is not enough (it passed an owner-description rewrite, a stale lesson
  about approval gates, and a skill naming a retired tool); each is now refused.
  Configure with `learning.mode` (`shadow`), `review_every`, `min_idle_minutes`.
- **Learning loop, step 3: auto mode and probation.** With `learning.mode: auto`
  a review applies the changes the gate passes: snapshot first (your original text
  is kept as `v0`), refuse any plan made against text that has since changed,
  write atomically, verify, and undo on failure; at most
  `auto_apply_max_per_review` per review. New skills start provisional and the
  agent is told so; they are established after proven use (or `lisan skills
  approve`) and flagged, never deleted, after repeated failure.
  `lisan learning apply <review_id>` applies a shadow proposal by hand.
- **Learning loop, step 4: skill outcomes become self-knowledge.** Each recorded
  skill use becomes a first-person self-episode (worded no more strongly than the
  evidence: "ran without an error"). The belief extractor forms per-skill candidates
  ("My X skill has held up in use" / "…fails often enough that I should double-check
  what it returns") under the unchanged evidence gate and owner ratification. A new
  `skill_health` deviation makes a failing skill ache until it is fixed (and keeps it
  out of the code self-repair loop).
- **Fixed:** the self-episode catch-up pass no longer recreates episodes the owner
  quarantined (it had regenerated 149 from the 2026-07-27 plan-recursion incident);
  column migrations are race-safe across simultaneously starting services; `kill_tree`
  reads the process tree only after freezing it and keeps freezing descendants;
  `skills_root()` is contained in test processes.
- **Fixed (found going live):** a skill description may now only be *extended* by the
  loop, never restated (a real review rewrote an owner's tool description and lost
  detail); `v0` stopped resolving after the first rollback to it; and tests no longer
  read the developer's live `config.json` (`config_path()` is contained in a test
  process, like `data_root()`). `tests/mutation_check.py` is a re-runnable mutation
  check of the learning loop (38 mutants).
- **Skill history, rollback and portability.** `lisan skills history|diff|
  rollback|pin|unpin|archive|export|import|usage`: snapshots before any change
  (the owner's original is `v0`; `diff --since-owner` shows drift), rollback that
  is itself undoable, and a hardened export/import (no path traversal or links;
  bundled code only with `--allow-code`). `self_state` reports skill use and
  changes. Backups now include `learning/` and the skills directory.
- **Fixed:** `metadata:` blocks in SKILL.md frontmatter parsed as empty (every
  nested value was dropped).
- **Fan-out plans and the chat `delegate` tool.** A plan step of kind `fanout`
  runs several workers in parallel and joins them (`join: all` or
  `best_effort`); a durable `delegation_groups` row makes the join fire exactly
  once and survive a crash (continuation enqueued under a deterministic id,
  then the group marked settled; a sweep at every worker start is the
  guarantee). Waiting plans are visible, cancellable (workers are killed) and
  resumable. The conversation agent gets an asynchronous `delegate` tool: it
  returns a handle at once and, when the last worker finishes, one capture turn
  and one message to the owner cover the whole group. Refused from inside a
  plan, like `create_plan` and `schedule_task`. `lisan plan add --steps-file`
  accepts full JSON steps.
- **Timeouts, cancels and the crash reaper now kill the whole process tree.**
  `codex exec` runs each command in its own process group, so killing codex's
  group left the real work (builds, ssh) running and made a timed-out call hang
  until it ended. `lisan/tools/proctree.py` walks parent pids (never names).
- A completed plan's owner message now ends with its last step's result.
- **The scheduler now runs three lanes** (main, long, delegate), so a
  30-minute `plan.run` / `task.run_codex` no longer delays reminders and
  background jobs. `run_scheduler_loop(lanes=False)` restores the old behavior.
- **Fixed:** executed `task.run_codex` jobs never became self-episodes because
  the biography list named the pre-rename `task.codex`.

## 26.9.30 (2026-09-30)

- **Renamed the `run_codex` tool to `execute_task`.** Every conversational
  turn is answered by a real `codex exec` subprocess, which is itself an
  agentic coding model with its own native tools. Asked to fake a tool call
  to something literally named `run_codex`, it would occasionally answer
  from its own honest self-model instead of the injected protocol — "I
  don't have the run_codex tool available in this session" — because no
  tool by that name exists among its *native* tools, only in Lisan's
  prompt-layer convention. Renamed everywhere the model sees it
  (`execution_tools.py`, both conversation prompts) and added explicit
  anti-confusion language at the point the collision happens: ignore your
  own instincts about native tools, `execute_task` is always present in
  AVAILABLE_TOOLS, re-read it before claiming you lack one. The underlying
  Python function keeps its old name; only the model-facing tool identifier
  changed.
- **Per-agent sandbox control.** `codex.sandbox_mode_by_agent` lets the
  owner set the filesystem/shell sandbox mode for one named agent
  (`writer`, `skeptic`, `interlocutor`, ...) without touching every other
  agent. Precedence: the per-agent entry, then the legacy `sandbox_mode`
  (executor only) / `all_agents_sandbox_mode` (everyone else), then the
  structural default (unsandboxed executor, read-only everywhere else).
  Ships empty — no live install's permissions changed by this release.
- **FastEmbed no longer sits in memory between messages.** The Telegram
  bot's ~700 MB ONNX embedding model loaded at startup and stayed resident
  for the life of the process. It now loads lazily on first query and is
  evicted after 5 minutes of inactivity (`LISAN_FASTEMBED_TTL`, 0 to
  disable). Idle RSS dropped from ~750 MB (plus swap growth over a day's
  uptime) to ~25 MB.
- **Direct-SMTP mail tool**, migrated from the legacy mail service, with no
  hardcoded personal defaults — `mail.sender` / `mail.relay` /
  `mail.default_domain` must come from config; a missing sender raises
  instead of silently falling back to a maintainer's address.

## 26.8.16 (2026-08-16)

- **Guarded self-repair is live through Phase B.** Lisan can propose a
  narrowly scoped ordinary-code repair in an isolated worktree, verify it
  with the full suite and a targeted probe, and apply it only after exact
  owner approval. Application rechecks the proposal hash, clean base,
  protected paths, and active origin loop, then creates one local commit and
  queues a safe service restart.
- **Provider usage-limit failures retry normally.** Rate-limit, quota, and
  usage-limit responses now use the bounded transient-provider retry path.
- **Duplicate self-loop records resolve safely.** Active matching loops are
  preferred over older resolved records, preventing a stale record from
  blocking an approved repair.
- **Sensitive self-repair artifacts stay out of Git.** Proposal reports and
  confirmation records are explicitly covered by the repository's ignore
  rules.

## 26.8.14 (2026-08-14)

**The week the instruments were audited.** Almost everything here is a
component that reported success while doing nothing, or reported failure
while working. The pattern is old news in this project; what is new is that
each fix went to the seam that lied rather than the caller that noticed.

- **Self-evaluation had measured nothing since 2026-07-15.** `_judge_sample`
  wrapped the judge model in `str()`, and `str(None)` is the four-character
  string `"None"` — which reaches the codex CLI as `--model None` and exits 1
  in under three seconds. Harmless while the default was `"openai/gpt-4o"`;
  a total outage the moment f5de272 moved the judge to codex and set the
  default to None. Five weekly runs, ten failed calls each, every one
  reported green. A run that judges nothing now raises into the escalation
  ladder instead of writing a well-formed report that says nothing. First
  real score since the break: 4.03, against 4.05 before it.

- **The Adjutant could never have executed anything.** Its launchd service ran
  with launchd's default `PATH`, which does not contain `/usr/local/bin`,
  where `codex` lives. 638 healthy-looking cycles from 2026-07-24 while
  structurally incapable of running a task. It is the one service installed
  from a hand-written plist in `docs/adjutant_daemon.md` rather than through
  `service_install`, so every copy of that doc had the same hole. Fixed in the
  doc, in the live plist, and in the daemon, which now prints its executor
  state at startup.

- **"jobs down" was a false alarm the code comment had already forbidden.**
  `com.lisan.jobs` runs on a timer with no `KeepAlive`; its steady state is no
  process. Reported as a boolean it came out False and rendered as "down",
  and the agent told the owner his system was unhealthy while the queue was
  draining normally. The comment beside the line, and the test's own failure
  message, both already said "idle". The return type had no room for a third
  state; now it has one.

- **The honesty rule did not cover attempts.** It forbade claiming you
  *performed* an action, so "I tried to log that but the tool isn't available"
  — with no tool call, about a tool that was present and working — passed
  straight through. A false diagnosis is worse than a false success: it sends
  the owner to debug something that was fine. Extended in both prompts that
  carry the rule, with a test pinning which prompts those are.

- **Skills now use the Agent Skills format.** A skill is a directory with a
  `SKILL.md` whose frontmatter carries a name and description — the same
  contract Claude Code, Codex and the rest use. The old loader required
  `schema.json` *and* `tool.py` *and* `SKILL.md`, so a skill written to the
  standard was skipped in silence. Adds progressive disclosure: an
  instructional skill costs one line of context until it is invoked. Plus
  `lisan skills validate` and `lisan skills migrate`. Skill *contents* are
  gitignored; the folder ships with a README showing where they go.

- **The most stable block in the prompt sat behind the most volatile ones.**
  `conversation.py` orders its sections stable-first for prefix caching, and
  then `base.py` appended `AVAILABLE_TOOLS` last — ~7,400 tokens of
  byte-identical JSON positioned after the growing conversation and a
  minute-resolution clock. Ordering is a property of the assembled prompt, and
  no single file that does not append last can hold it.

- Birthdays: an annual reminder *and* a fact the entity keeps, in frontmatter
  and the durable `source_log` rather than in prose a compaction would drop.
  Leap-day birthdays no longer remind two days early, and the recurrence no
  longer depends on which year it was created in.

- Credentials moved out of the repo to `~/.lisan/credentials` — a sibling of
  the vault, not inside it. The vault is protected structurally but is the
  part designed to *travel*: backups tar it up unencrypted, purge deletes it,
  and `LISAN_VAULT` often points at a cloud-synced notes folder. Test
  processes can no longer reach the real credential store.

- Two more time-bomb fixtures found and fixed: a test is not allowed to encode
  "recently" as a literal date and then be measured against the wall clock.

## 26.8.7 (2026-08-07)

Two batches: the delegation-axis correction that made `intent.md` resolvable
at all, and a pass over the path nobody here walks.

**The fresh-install half could only break for somebody else.** The suite
runs almost exclusively on a machine where Lisan is already installed,
configured, and full of data, which makes the first-run path the
least-exercised code in the project and the only part every new user runs.
Checked by installing the committed tree into a clean virtualenv and
running it as a stranger would.

- **A clean checkout failed two tests that passed here.** One was a time
  bomb: the deviation fixture hardcoded "recently updated" as a date, the
  stale detector measures against the wall clock, and on 2026-08-04 the
  control entity aged past the threshold and began aching on its own. A
  fixture that means *now* has to say now. The other was
  `codex_workspace()` — see below.

- **The executor's working directory was decided by where the repo happens
  to sit.** `codex_workspace()` took the common ancestor of repo and vault
  and collapsed to the repo only when that ancestor was `$HOME`, above it,
  or the filesystem root — three ways for two trees to share a large
  unrelated parent, out of many. A clone under `/private/tmp` yielded a
  workspace of `/private/tmp`; a plausible `~/Documents/code/lisan` beside
  `~/Documents/vault` yields all of `~/Documents`. The rule is now
  structural and mentions no path at all: the vault inside the repo, the
  repo inside the vault, or both as direct children of one directory — the
  install-root shape `install.sh` builds — are deliberate envelopes;
  anything else is a coincidence of placement and collapses to the repo.
  The live install still resolves to `~/.lisan`. *The test hardcoded a
  "disjoint" vault path that was only disjoint from this developer's
  install; it was measuring where the code lives.*

- **`codex_workspace()`'s docstring described a cage that was removed a
  month ago.** It claimed everything outside the workspace was read-only
  to the executor "by sandbox policy". That stopped being true on
  2026-07-06, when the executor's default became `danger-full-access`, and
  twice over on 2026-07-25, when the briefing began granting full
  filesystem access explicitly. The directory still decides real things —
  where relative paths land, what the briefing shows — but it is a working
  directory, not a boundary, and it now says so.

- **`init` creates the file it tells you to edit.** Onboarding's provider
  advice ended "then update routing in config.json", which no command
  created; `config.example.json` shipped beside it and nothing copied it.
  Now seeded on `init`, never over an existing config, and never beside a
  legacy `config.yaml` — `config_path()` prefers `config.json` once one
  exists, so seeding there would replace the settings the install actually
  runs on rather than adding any. `_bootstrap_runtime` had the same bug
  and now asks `config_path()` instead of testing the filename.

- **The shipped example had stopped documenting the code.** Nothing held
  `config.example.json` and `DEFAULT_CONFIG` in step, and
  `jobs.drain_on_capture` existed only in `config.py`. A gate now requires
  every code default to appear in the example, asymmetrically — extra keys
  in the example are fine, since a documented setting the code ignores is
  harmless and an active default nobody can see is not. Two more gates:
  the example must ship the execution layer off, and `lisan.__version__`
  must equal the pyproject version, because `self_model` stamps that
  string into the capability manifest and a drifted instrument is a
  confabulation with a citation.

- **The installer said the semantic lane was optional.** `LISAN_EMBEDDINGS`
  documented itself as "install semantic extra (1 = yes, default: 0)" long
  after `fastembed` became a core dependency. Anyone deciding whether their
  retrieval was whole got the wrong answer from the most authoritative-
  looking place — in a system where that lane has already been silently
  dead once. The flag still works and is now described as the no-op it is.

**The Adjutant's authority axis is real.** `intent.md` had been resolved
against the life-dimension enum, so an owner's carefully written
delegations matched nothing and `execute` was unreachable by
construction. Delegation now has its own field.

- **`scope` is the delegation axis; `domain` stays the life dimension.**
  Two questions, two axes. *"Which dimension of my life does this memory
  touch?"* is `domain_primary`, a fixed enum, for retrieval. *"What am I
  responsible for, and how much rope does the agent get here?"* is
  `scope` — free text the owner defines, and the only axis intent.md is
  resolved against. `cross_arena` remains a domain value; renaming it is
  a schema migration, deliberately not attempted here. `arenas` in an
  adopted intent.md keeps resolving forever, and error messages echo
  whichever spelling the document uses.

- **`scope` never falls back, and that is the entire fix.** The old
  `files.arena` column was `COALESCE(arena, domain_primary,
  arena_primary)` — correct for the life-dimension axis it was named
  after, catastrophic once the gate read it as authority: an absent
  delegation silently became a plausible life dimension, so the gate
  always resolved *something* and never reported a gap. A month of
  verdicts looked healthy. `scope` is NULL when the owner has not
  declared one, and an unscoped record resolves `no_scope` — distinct
  from a declared-but-unlisted scope, because the remedies differ (tag
  the record vs. add a rule). *A default that substitutes for a missing
  declaration turns a loud failure into a silent one.*

- **Only the owner grants authority.** The capture pipeline never assigns
  a scope; a writer-proposed one is dropped and logged
  (`fanout.open_loop.scope_ignored`), and both v2 writer prompts now say
  so. This settles the "why does the writer never task anything" question
  in the writer's favour: its restraint was correct, and conversational
  capture was never the right source of *authority*. Captured work is
  reportable; unattended execution attaches to work the owner created
  deliberately — `lisan new loop --scope`, a schedule record, an approved
  confirmation. The definition-of-done test pins the whole arc, including
  the inert middle.

- **`lisan intent scopes`** — declared scopes beside the scopes real
  records carry, with the gap named in both directions ("declared but
  unused: these rules can never fire"). The instrument that would have
  caught this on day one instead of after a month. Run it after editing
  Standing Delegations.

- **Confirmations carry their own scope.** Previously smuggled through
  `domain_primary` and read back via the `arena` coalesce — which worked
  by accident. The gate re-checks an approval against current intent at
  execution time, so a confirmation that lost its scope would silently
  degrade to `no_scope`.

- **The shipped template stopped teaching the bug.** It had shipped
  `example-project` and `legal` — neither an owner's real area of
  responsibility, and `legal` looked authoritative enough to keep
  verbatim. Placeholders are now obviously placeholders, and the section
  explains the domain/scope distinction and that nothing infers a scope.
  Casing is normalized at every boundary (observed drift included
  `"Lisan System"` beside `system`); the validator flags non-canonical
  values.

Migration is additive (`scope` on `files` and `adjutant_log`), applied by
`ensure_index_schema` on the next index write — the zero-migration
guarantee holds, verified against a live install. Old `adjutant_log` rows
keep their `arena` values: accurate history of the axis those verdicts
were computed from. Readers `COALESCE(scope, arena)`.

**The first calibration soak measured a gate with one reachable verdict
and is not evidence of anything.** Restart the clock once `lisan intent
scopes` reports at least one reachable scope; that is also the moment
`execute` first becomes reachable, so it is when the `enabled: true`
audit genuinely begins.

Also: `lisan complete` and `lisan provider check` both raised
`UnboundLocalError` — three branches of `main()` re-imported
`load_config` locally, and Python binds a name for the whole function
body, so a convenience import near the bottom unbound every read above
it. An AST gate now fails the suite on the next one. And
`lisan self state` reported "last slept 1969-12-31" from Darwin's
epoch-zero `kern.sleeptime` sentinel, beside its own sentence telling the
reader to treat that interval as machine sleep — the instrument built to
prevent one confabulation had begun producing its own.

## 26.7.26 (2026-07-26)

**Containment release.** Two days of soak found four ways the system
could harm itself quietly. Each fix is placed at the seam that fails,
not at the caller that happened to trigger it.

- **Plans cannot make plans.** A plan's `prompt` step runs the full
  conversation agent — tools included — so briefed with "this is one
  step of a larger plan," the model created another plan, and each child
  did it again. One research request became 234 plans and ~200 queued
  jobs overnight before the provider usage limit stopped it. `create_plan`
  and `schedule_task` now refuse when the conversation id is `plan-*`.
  The recursion was survivable until the per-action approval gate was
  removed: every nested plan carried a codex step, and `_approve_action`
  returns False on a non-tty, so a headless worker had been silently
  denying them. Removing a gate removes whatever it was incidentally
  load-bearing for.

- **Only the resident vault may page the owner.** Terminal-failure
  escalation resolved its Telegram transport ambiently — the live
  config, the real token — so a test fixture's deliberate failure
  messaged the owner's phone. An env kill switch (`LISAN_NO_OUTBOUND`)
  did not hold, because `unittest discover` never imports
  `tests/__init__.py`. `_notify_owner` now refuses for any vault that is
  not the install's own. Runner-independent, because the guard asks
  whose vault is escalating rather than how the process started.

- **The semantic retrieval lane is alive again — and says so.** This
  install had run keyword-only for its entire life: the venv predated the
  (already declared) `fastembed` dependency, `embeddings.bin` was a
  62-byte stub, and `index.embed_pending` reported *succeeded* while
  embedding nothing, because `unreachable_policy: skip` degrades in
  silence. `startup_check` now reports the embedder beside vault, index
  and provider — live model and dimension, or which degraded lane is
  running and the command that fixes it. Services set
  `PYTHONUNBUFFERED=1` and the checklist flushes, since launchd
  block-buffers stdout and the notice was otherwise hours late.

- **The index cannot be lost by accident.** `rebuild_index` unlinked
  `embeddings.bin` before rebuilding, which bought nothing (writes are
  already atomic) and cost a window with no index at all. It also
  resolved the embedding store independently of `db_path`, so callers
  passing a temp database still wrote into the live install — that is how
  a routine test run replaced 971 production vectors with an empty stub.
  The store now follows its database, and `write_embeddings` raises
  rather than let an empty index replace a populated one.

Also: Telegram messages split at the 4096-char cap rejoin into one turn;
only an explicit no declines a pending approval (conversation buffers
instead of vetoing); `lisan jobs archive-failures` retires settled
failures so deviation scans stop counting them; check-ins resolve the
system's own dialect (`user`, `owner`) to the principal; retrieval
demotes superseded/rejected/stale records so the current answer wins.

## 26.7.24 (2026-07-24)

**WO-ADJUTANT: the execution layer + commander's intent, code
complete.** One two-day build, nine commits, all seven steps:

- **`primer/intent.md`** — the authority document: mission, priorities,
  standing delegations, escalation rules, absolute prohibitions.
  Versioned with snapshots (out-of-band edits detected by hash),
  validated by `lisan validate`, resolved by pure code:
  EXECUTE < CONFIRM < REPORT_ONLY < DENY, most restrictive wins;
  never-rules outrank confirm_required grants and stale approvals. The
  seed template teaches its own contract and ships with sentinel dates —
  uncustomized authority is no authority. `lisan intent
  show/init/edit/history/check`.
- **The Adjutant** (`lisan adjutant run/status/log/daemon/fswatch`) — a
  pure-SQL poller (tasked open loops, decisions with pending steps,
  schedules, approved confirmations), a pure-code gate mapping task
  kinds to capabilities against intent, an executor for run_script
  (allowlisted, sandboxed, timed), draft, collect, research, and notify
  (full outgoing text approved, always), and a reporter that can only
  speak through the capture front door — the executor never writes
  memory. Every verdict audited with its rule and intent version; two
  failures block a task; halts are loud and edge-pinged.
- **Confirmations** — records first, mirror derived (rebuilt on
  reindex); deduped, expiring into batch review, double-expiry
  escalated; approve/deny via CLI or Telegram, re-gated at execution
  time. The owner's yes/no is itself memory.
- **Schedules, hybrid** — the record is the definition, the jobs table
  the runtime alarm; cadence (every/daily/weekly/monthly) always
  computed from the record's cron. Daemon with vault lockfile; fswatch
  feeds capture only.
- **Writer v2 prompts** behind `adjutant.enabled` — task fields attach
  only to explicit imperative instructions with user-stated payloads;
  malformed taskings fail toward plain records (a false tasking costs a
  wrong verdict; a missed one costs one command). The spec's
  definition-of-done integration test passes end to end.

Ships **off**: dry cycles until the owner turns both keys
(`adjutant.enabled` + an adopted intent.md), after the calibration soak
the work order prescribes. Suite: 983.

## 26.7.15 (2026-07-15)

One day, one release. Everything below down to the 26.7.5 entries
shipped today: the reliability batch (task payload keys, the
terminal-failure escalation ladder, writer schema fixes, transcript
ownership, the reconnected maintenance drives, index/telemetry lock
fixes), WO-GROUND (ground truth for self-questions, self-report claim
gates), WO-PSYCHE Ships 2 and 4 (prediction ledger, decode-on-demand,
Tier-R ratification), IIP Phases 1–2 (interpretation protocol,
corpus-adversarial register), and the owner-configurable hypothesis
language gate. Suite: 869.

## 26.7.5 — IIP Phase 2 (2026-07-15)

- **The corpus-adversarial register.** A Skeptic built from the corpus it
  checks will audit everything except the corpus's own priors. A daily,
  deterministic, LLM-free miner (`corpus.audit_priors`) now counts
  recurring causal attributions across claims and episodes — "events
  around X attributed to Y", "Z modeled as non-originating" — and
  registers regularities with ≥3 distinct supporting records as
  `attribution_prior` pattern records (retrievable, auditable, confidence
  ceilinged at 0.5: a register entry is a fact about the corpus, never
  about the world). At interpretation time, a structurally valid answer
  whose every hypothesis instantiates a registered prior is regenerated
  with a demand for one reading from outside the register (shares the
  Phase-1 regeneration budget); an uncleared challenge marks the reply —
  "hold them extra loosely" — instead of passing silently. Challenges log
  to the same JSONL as detector fires; `lisan iip challenges [--weeks N]`
  summarizes weekly counts — the instrument for "is the system inheriting
  the owner's blind spots."

## 26.7.5 — IIP Phase 1 (2026-07-15)

- **Interpersonal Interpretation Protocol (Phase 1 of the owner's
  2026-07-15 brief).** Asked to interpret a person's behavior, the agent
  once produced hypotheses that all lived inside one person's psychology —
  no reading where the user was a causal factor, no boring base-rate
  reading, no discriminators, no convergent action. Now: a deterministic
  detector classifies interpret-a-person turns and injects a protocol
  block; the reply must carry a structured hypothesis space (locus-tagged,
  ≥1 `user_causal`, ≥1 `situational_baserate`, discriminators, convergent
  action, provenance refs that must resolve when present — empty provenance
  is valid by owner decree); a deterministic post-hoc validator regenerates
  non-compliant replies (cap: 1, owner-set) and on exhaustion renders the
  best attempt with an explicit incompleteness notice. Every detector fire
  logs to `vault/logs/iip-challenges.jsonl` (digest, never query text) so
  detector precision is measurable; `iip.validator_enabled` is the runtime
  kill switch. Repo hygiene shipped alongside: `core.hooksPath` was unset —
  the privacy hooks were not running — now wired, with the pre-commit guard
  extended to refuse vault/transcript/log/sqlite/credential paths.

## 26.7.5 (later the same day)

- **The episodic organ, revived.** 154 skeptic-approved episode drafts had
  been orphaned at `fanout_applied` since the observer restructure — the
  vault's episodic layer was empty while its content sat in a review-queue
  blind spot. Episodes now promote themselves: `promote_episode_from_writer`
  rebuilds SPEC-shaped records from the Writer's own sections, the pipeline
  promotes skeptic-approved episode drafts immediately (blocked drafts still
  queue for the owner), and `lisan draft promote-backlog` resolved the
  backlog live — 154 episodes, validation errors to zero.
- **WO-10 belief formation** (spec-complete): deterministic candidate
  extraction over first-person episode outcomes with a hard gate (3+
  episodes over 2+ days, counterexamples listed, ratio > 1/3 drops,
  eval-tagged history excluded), owner-only ratification with vault
  re-verification and birth-confidence capped at medium. `lisan self
  extract-beliefs`; `lisan self ratify` dispatches on artifact kind. The
  self-knowledge loop is closed: episodes → beliefs → reconcile → owner.

## 26.7.5

Retrieval science borrowed from the vellum-assistant architecture review
(docs/vellum-assistant-review.md), each adapted to Lisan's
deterministic-first grain:

- **Reply-query pass**: the assistant's previous reply runs as its own
  FTS + vector lanes at a smaller budget, so "okay, do the next step"
  retrieves against the thread the assistant was developing. Config:
  `retrieval.fusion.reply_query_*`.
- **Learned edges**: retrieval co-selection history (already logged in
  `retrieval_log`) is mined into an NPMI association graph by `lisan
  sync` — deterministic counting, no model — and feeds an additive
  expansion lane. Pairs in the authored `links` graph are excluded.
- **Anisotropy correction** (all-but-the-top): corpus mean + top
  principal component subtracted from stored and query vectors alike,
  calibrated per corpus at load. Live effect: random-pair cosines went
  from a 0.51–0.72 cone to a real spread centered on zero.
- **Serendipity slots**: one fused slot reserved for a query-seeded
  weighted pick from the mid-tier — reproducible per query, different
  across queries.
- **Retrospective capture sweep**: transcripts diffed against the
  observe-job ledger in `lisan sync`; exchanges that never got their
  observe job (crashes, killed runs) are re-enqueued. Stateless,
  idempotent.
- **Hindsight elevation**: new dreamer task — episodes whose later
  record reveals them as turning points get their significance elevated,
  gated on later-dated evidence, elevation-only, with a dated provenance
  note in the record.
- **Index hardening** after live clobbering: embeddings.bin writes are
  atomic, embed_pending refuses to merge from an index that contradicts
  the files table, and corrected vectors are never persisted (raw and
  scoring spaces kept separate).

## 26.7.4

Skills platform: installable conversation tools, ported from the Hermes
agent's skill catalog.

- **Bundled skills** under `skills/`, opt-in via `lisan skills
  list/install/uninstall`: Gmail (search/read/send with a stdlib OAuth
  onboarding broker — credentials are user-provisioned, never bundled),
  iMessage (recent/history/search/send via the `imsg` CLI), Obsidian
  (search/read, strictly read-only with traversal guards), OpenStreetMap
  maps, arXiv search, YouTube transcripts, and Polymarket. All standard
  library; external services degrade to readable errors.
- **Per-skill approval gating.** `"requires_approval": true` in a skill's
  schema.json routes every call through the same approval channel as codex
  (interactive prompt in CLI chat, approve/deny buttons on Telegram); with
  no channel available the action is refused. `gmail_send` and
  `imessage_send` ship gated.
- **`lisan skills setup <name> -- <args>`** forwards to a skill's credential
  setup script (`--check` / `--client-secret` / `--auth-url` / `--auth-code`
  / `--revoke` for Google), so the agent can drive onboarding over any
  conversation surface.
- **Fix:** `python -m lisan` now propagates the CLI's exit code
  (`__main__.py` dropped it), which the setup broker's `--check` contract
  relies on.

Phase 2: functional self-awareness architecture (docs/phase2_roadmap.md).

- **The identity kernel is enforced.** `primer/identity-core.md` is
  write-gated (ceremony-only), content-hashed with recorded drift events,
  and its ratified `## Voice` section supersedes the authored prompt voice —
  identity is carried by the vault, so an engine swap carries the voice.
- **The voice ceremony.** `lisan self extract-voice` distills voice
  invariants from the agent's own transcript history behind a hard evidence
  gate (3+ verbatim quotes across 2+ conversations, factory/earned
  provenance); `lisan self ratify` writes them into the kernel. Run live:
  349 turns across 56 conversations produced 6 evidence-gated invariants.
- **Layer B: first-person memory.** `self_episode` records assembled
  deterministically from job/plan/ceremony records (confabulating one's own
  history is structurally impossible); `self_belief` records with chained,
  evidence-required revisions, reconciled against the episodic record by
  the new `lisan dreamer reconcile` task.
- **Drive v1.** Deficit-scored open loops (salience + stake + age, decaying
  to zero) can open a fresh session with one question-phrased callback,
  cooldown-stamped; graduated autonomy via `drive.action_tier`, enforced in
  code, shipped at tier 0.
- **Eval instrumentation.** Kernel-derived consistency rubric, a
  different-family model judge, behavioral metrics, a fixed 13-probe
  baseline (captured), and the Wipe Test — which the layer separation
  passed: voice fingerprint unchanged on a memory-wiped clone while the
  autobiography vanished.
- **Hardening.** Executor workspace can no longer widen past home on a
  disjoint vault; five silent-degrade exception sites in the capture gate,
  primer index, owner profile, and validator now log or report.

## 26.7.3

- **Conversation became an agent; memory capture became an observer.** Every
  non-trivial turn now goes to one tool-bearing agent with the rolling
  conversation verbatim, retrieved memory, an owner profile, capabilities, and
  the current date/time; the listener/writer/skeptic pipeline runs afterward as
  a background `capture.observe` job. Turn latency dropped from 60–235s to
  ~7–25s.
- **Reasoning agents run on hosted Gemini via the rotato proxy**; codex remains
  the delegated executor, sandboxed to the install with a hard write boundary
  (it never touches files outside Lisan).
- **New capabilities**: generated self-model (`lisan self`, `self_state` tool,
  auto-regenerated `primer/capabilities.md`); durable multi-step plans on the
  job queue (`lisan plan`, `create_plan`, `plan ingest-folder`); real-time
  scheduler and tasks (`lisan task`, `lisan scheduler`); Telegram approval
  buttons and an interactive approval flow.
- **Temporal cognition**: writers absolutize relative dates, retrieval renders
  record dates, and the agent knows what day it is and answers in correct tense.
- **CLI restyle**: codex-style blue/grey palette with a LISAN wordmark; the
  redundant "You:" prompt is now a "›" caret.
- **Fixes surfaced by the automated evaluation loop**: kinship-shorthand
  grounding, capability honesty (no phantom email sending), action requests
  never skipped, recall questions answered instead of captured, silence never
  returned as a reply, config.json rename, and a repo-wide personal-data scrub.
- Bumped version to 26.7.3.

## 26.6.19.1

- Hardened the fresh-repo plumbing and evaluation readiness: `lisan health` and `lisan sync` now bootstrap the vault layout, seed files, and SQLite schema instead of failing on a blank checkout; skip/retrieval turns now always return a user-facing answer; successful fanout no longer leaves drafts stuck in the queued backlog; transient provider failures retry with backoff; and the job-drain, bootstrap, retry, skip-response, and embedding behaviors are covered by new regression tests. The shipped defaults and example config now point at the local Gemini/Rotato endpoint on `127.0.0.1:8990`, with local routing as the tracked default.
- Bumped version to 26.6.19.1.

## 26.6.16.2

- Entity kind model (P3): `kind` is now a first-class, open property of every entity (person, pet, agent, organization, place, system, artifact, project, event, topic, account, or `thing`), replacing the people-shaped default that forced non-people — a project ("Atlas"), a city ("Houston") — to become *people*. Kind is assigned deterministic-first: roster (a structured cast in `identity-core.md`: name + aliases + kind) → structural signals (IP/host/path/URL/org-suffix → system/artifact/organization) → the model's explicit choice → `thing` as the honest fallback. `person` is never a default at any layer. Dedup is kind-scoped (a person "Atlas" and a project "Atlas" never merge), and the kind set is open — novel kinds are stored, not rejected. Fixes the I2 entity false-positive finding. (Migration of existing pre-kind records and the typed-relationship graph are deferred to follow-up specs.)
- Bumped version to 26.6.16.2.

## 26.6.16.1

- Auto-index records on capture (C2/C3): fanned-out records (claims, decisions, open loops, state, entities, relationships) are now indexed into the SQLite `files` table and FTS the moment they are written, so within-session and cross-conversation retrieval sees what an earlier turn just wrote — no manual `sync` required. Extracted `index_single_record()` as the single source of truth for per-file indexing (used by both the full rebuild and the incremental path), with INSERT OR REPLACE / delete-then-insert for idempotent upserts. Embedding stays deferred (`embedding_status='pending'`) to the async sweep so capture never blocks on the embedder; one SQLite connection is reused per turn.
- Bumped version to 26.6.16.1.

## 26.6.15.1

- Hardened the deixis layer against weak writer models: the interlocutor payload now deterministically tokenizes the principal's name aliases to `{{principal}}` before rendering, so a writer that emits the principal's literal name instead of the token no longer leaks it into the spoken reply. Added `tokenize_principal()` plus unit and regression tests.
- Fixed claim evidence links: unresolvable natural-language evidence titles are now dropped instead of being stored as dangling link targets that fail vault validation.
- Bumped version to 26.6.15.1.

## 26.6.13.4

- Rendered deixis at the conversational and display boundaries so the interlocutor sees second person and human-facing reports show the principal name, while the substrate keeps role tokens internally. Tightened the pipeline regression test around the summary boundary.
- Bumped version to 26.6.13.4.

## 26.6.13.3

- Added `lisan telegram install-service` / `uninstall-service`: install the Telegram bot as an always-on OS service (launchd on macOS, systemd `--user` on Linux) so it auto-starts on login and restarts if it crashes — no terminal left open. The generated unit runs `lisan telegram run` against the configured vault; the token stays in the gitignored `config.yaml`, never in the service file. Unit/plist rendering is unit-tested.
- Bumped version to 26.6.13.3.

## 26.6.13.2

- Added a Telegram bridge (`lisan telegram run`): talk to Lisan from Telegram using the same capture pipeline as the CLI, so messages are remembered and recalled identically. Long-polling, stdlib-only (`urllib`, no new dependencies), per-chat conversation state, an allowlist (`LISAN_TELEGRAM_ALLOWED`) so only your own user id is answered, a "typing" indicator during generation, reply chunking to Telegram's 4096-char limit, and `/new` / `/domain` / `/logs` / `/help` commands. Token via `LISAN_TELEGRAM_TOKEN` (or a gitignored `telegram:` block in `config.yaml`).
- Added a setup wizard (`lisan telegram setup`): validates the bot token live via `getMe`, then auto-detects your numeric user id by watching for a message you send the bot (no @userinfobot lookup needed), and saves the token + allowlist into the gitignored `config.yaml`.
- Bumped version to 26.6.13.2.

## 26.6.13.1

- Stopped tracking the live `config.yaml` (now gitignored) and added a tracked `config.example.yaml` template. `config.yaml` holds machine-specific routing/endpoints (e.g. a local Ollama embedding server) that should not live in the public repo; the app already falls back to the built-in `DEFAULT_CONFIG` (identical to the shipped default) when it is absent, so this is behavior-neutral for clones. Copy `config.example.yaml` to `config.yaml` to customize locally.
- Hardened `.githooks/pre-commit` with a guard that refuses to commit personal/local files — anything under `lisan-vault/`, plus `config.yaml`, `lisan.sqlite`, and `embeddings.bin` — so vault data and live config can't be published by accident.
- Bumped version to 26.6.13.1.

## 26.6.12.2

- `install.sh` now builds the SQLite index (`rebuild-index`) right after seeding the vault, so index-backed commands (`health`, retrieval, chat context) work on a fresh install instead of failing with "no such table: files".
- Bumped version to 26.6.12.2.

## 26.6.12.1

- Added `install.sh`, a one-line installer (`curl -fsSL https://raw.githubusercontent.com/augustgermar/Lisan/main/install.sh | bash`). It finds a Python >= 3.11 interpreter and git, clones into `~/.lisan/repo`, builds an isolated virtualenv at `~/.lisan/venv`, does an editable install (so a later `git pull` updates the CLI in place), writes a `lisan` launcher to `~/.local/bin` that defaults `LISAN_VAULT` to `~/.lisan/vault` while honoring an externally-set value, seeds the vault, and wires up PATH. Fully non-interactive (pipe-safe) and re-runnable; tunable via `LISAN_HOME`, `LISAN_BIN_DIR`, `LISAN_VAULT`, `LISAN_REF`, `LISAN_EMBEDDINGS`, `LISAN_NO_INIT`, and `LISAN_NO_PATH`.
- Fixed `pip install` from a clean clone: `pyproject.toml` listed `lisan.evals` in `[tool.setuptools] packages`, but that directory carries no tracked source, so setuptools failed every build with "package directory 'lisan/evals' does not exist". Removed it from the package list (nothing imports it).
- Bumped version to 26.6.12.1.

## 26.6.7.2

- Added FastEmbed (Qdrant's ONNX, CPU-only, no PyTorch) as an in-process embedding backend behind the existing provider abstraction, selectable via `retrieval.embeddings.provider = "fastembed"` (now the default). The `TextEmbedding` model is lazily imported and instantiated exactly once per process (singleton keyed by model name + cache_dir), reused by every query and record.
- Shipped as an optional extra: `pip install lisan[embeddings]`. Installing the extra IS the activation — with the default `provider: fastembed` + `mode: auto`, semantic retrieval turns on the moment the package is importable, with no config flag. A base `pip install lisan` runs keyword-only: a missing `fastembed` package is treated as an unreachable embedder (honors `unreachable_policy`, default `skip`), warns once per process with an install hint, and caches the unavailable state so the import is not retried. `requirements.txt` stays stdlib-only.
- Applied the BGE query/passage distinction correctly (the silent-quality footgun): FastEmbed's native `query_embed`/`passage_embed` are a no-op for the default `BAAI/bge-small-en-v1.5` model, so Lisan defaults `query_prefix`/`passage_prefix` to the model's documented convention (queries get the instruction prefix, passages none). Records embed with the passage form, queries with the query form. Setting both prefixes to `null` defers to FastEmbed's native methods; custom strings support other models. Changing the model or the `passage_prefix` requires a full `rebuild-index`; changing only the `query_prefix` does not (query vectors are computed fresh per query against the existing bare passage vectors).
- Observed dimension stays authoritative (BGE default = 384 written to the `embeddings.bin` header, not the config hint); FastEmbed's generator of numpy arrays is materialized and converted to `list[float]` for the existing JSON-lines store, using native batching.
- New `cache_dir` config key for FastEmbed weights, honoring `$FASTEMBED_CACHE_PATH`, defaulting to `~/.cache/lisan/fastembed` (never the system temp dir). Documented the one-time ~90MB download.
- Default config provider changed from `local` to `fastembed`; default model `BAAI/bge-small-en-v1.5`; default dimension hint 384. The OpenAI-compatible HTTP endpoint remains available via `provider: local`.
- Bumped version to 26.6.7.2.

## 26.6.7.1

- Replaced the SHA256 hash "embedding" placeholder with real local-first semantic embeddings. New `EmbeddingProvider` (`lisan/providers/embeddings.py`) talks to an OpenAI-compatible `POST {base_url}/v1/embeddings` endpoint (llama.cpp / LM Studio / Ollama-compatible, or hosted OpenAI/Google via an OAI-compatible endpoint), with an optional, lazily-imported `sentence-transformers` backend. The deterministic `hash_embedding` is kept but demoted to an explicit fallback.
- New `retrieval.embeddings` config block with a tri-state `mode` (`auto` | `semantic` | `hash`) and an `unreachable_policy` (`skip` | `hash`). `auto` (default) uses semantic embeddings whenever a server answers and fails over per policy when it does not; the embed attempt itself is the reachability probe and connection-refused fast-fails without waiting out `timeout_seconds`. `hash` never touches the network (reproducible CI baseline).
- Fixed the retrieval performance trap: the query is now embedded exactly once per retrieval call and `embeddings.bin` is loaded once into an mtime-cached in-memory map, instead of re-embedding the query and rescanning the whole file for every candidate.
- Fixed the dimension-mismatch trap: `embeddings.bin` now carries a model+dimension header, the authoritative dimension is whatever the embedder actually returns (config `dimensions` is a hint only), and cosine scoring skips (never truncates) vectors whose dimension differs from the live query model — with a loud warning telling the operator to run `rebuild-index`. Switching the embedding model requires a full `rebuild-index`.
- `unreachable_policy: skip` (default) writes no vectors for records embedded while the server was down and flags them `embedding_status='pending'` (new `files` column). Pending records are re-embedded on the next full `rebuild-index`, or incrementally via the new `index.embed_pending` job — no hash vectors are ever written into a semantic index.
- `retrieval_log` now records the actual embedding mode used per call (`semantic` | `hash` | `skip`) via the new `embedding_mode` column, and `lisan health` shows the active mode, embedder reachability, the index model + dimension, and the count of pending records.
- Bumped version to 26.6.7.1.

## 0.1.11

- Removed local testing leftovers from the workspace, including the generated SQLite index and vault transcripts/logs, so a fresh checkout is back to a plain open-source-friendly codebase.
- Reworded README, docs, prompts, and diagnostics so user-facing references use generic "coding agent" terminology instead of explicit Codex branding where possible.
- Bumped the package version for the cleaned release.

## 0.1.10

- Added hybrid retrieval: SQL, FTS, and vector layers each return their own ranked candidate sets, which are then combined with Reciprocal Rank Fusion (RRF) instead of summed into a single additive score. Layer signals stay separable, so a vector hit and a domain hit no longer cancel out as interchangeable numbers in the same bucket.
- New `retrieval.fusion` config block (`enabled`, `method`, `rrf_k`, `per_layer_limit`, `fused_limit`) in both `config.yaml` and the default config.
- Extended the `retrieval_log` SQLite table with per-layer telemetry: `retrieval_mode`, `fusion_enabled`, `sql_candidate_count`, `fts_candidate_count`, `vector_candidate_count`, `fused_candidate_count`, `overlap_count`, `rrf_k`, `per_layer_limit`, `fused_limit`, `fts_mode`.
- Added regression tests covering the new fusion behaviour.

## 0.1.9

- Split the writer's episode pass into two sequential calls: `writer_episode_core_v1` produces the body, summary, frontmatter, and `claims_to_create`; `writer_episode_artifacts_v1` produces the derived `entities_to_create`, `open_loops_to_create`, `decisions_to_create`, `state_updates`, and `evidence_to_create`. The Skeptic and Interlocutor only see the core; the artifact call only runs when Skeptic approves the core, so a rejected draft never spends a second writer call.
- Non-episode writer tasks (decision, open_loop, state, knowledge, entity, questions) stay single-shot — they're already small.
- Added `_merge_writer_outputs` so the downstream fanout still sees a single merged dict and required no changes.
- Added a regression test that asserts the episode path makes exactly two writer calls, the first using the core prompt and the second using the artifact prompt with `PRIOR_WRITER_CORE` in its input.

## 0.1.8

- Switched the default provider from `codex` to `local` in `config.yaml`, `lisan/config.py`, `lisan/providers/config.py`, and the README so a fresh checkout assumes a local model server rather than the coding agent CLI.
- `startup_check` now runs a real reachability probe for the `local` provider via `diagnose_provider`, surfacing the connection error and any suggested fixes (instead of the generic "set CODEX_BIN" message) when the local server is unreachable.
- Added a regression test that the startup screen reports a clear local-provider error when the probe fails.

## 0.1.7

- Entity fanout deduplicates against existing canonical names and aliases — repeated short / full name variants now fold into a single record with the variant appended to `aliases` instead of creating a sibling file.
- The coding agent provider retries once on truncated-JSON responses before raising; `lisan capture` catches `ProviderError` and prints a one-line message instead of a stack trace.
- Writer prompts (episode, decision, open_loop, state) now ask for per-entry `confidence_basis` on `state_updates`, `open_loops_to_create`, `decisions_to_create`, `claims_to_create`, `entities_to_create`, and `evidence_to_create`; `new_claim` accepts a `confidence_basis` argument so the writer's reasoning survives fanout.
- Open-loop ownership is enforced in both prompts and fanout: only loops owned by the user are materialized, so other people's pending questions stop becoming the user's todos.
- Evidence runs before claims in the fanout, and a new `resolve_evidence_links` helper rewrites writer-supplied evidence titles into resolvable `evidence.<slug>` IDs on `supporting_evidence` / `contradicting_evidence`.
- Heuristic gate's affect lexicon and `_has_distress_signal` cover the distress / fear vocabulary that the prior list missed (`scared`, `fear`, `worried`, `panic`, `blindsided`, etc.).
- Conversation turn position is computed from the transcript instead of narrative state, so the Turn-1 elicitor preference fires only on actual opening turns of extraction-only conversations.
- The cross-conversation "Recent Activity" preamble moved from the elicitor session into the assembler and is gated on a deterministic "fresh conversation" check, so the extraction path now also opens with awareness of today's other conversations.

## 0.1.6

- Gated state, evidence, and claim fanout on Skeptic approval; rejected drafts are held with `status: needs_revision` for review (decisions, open loops, and entity stubs stay exempt).
- Decoupled the Interlocutor from Skeptic flags so review-layer uncertainty no longer bleeds into the user-facing response.
- Wired writer-generated claims through to the SQLite `claims` table during fanout, and made `rebuild-index` index standalone claim records.
- Threaded `linked_claims` / `linked_episodes` and per-record `confidence_basis` through every fanout writer.
- Tightened deterministic domain assignment so records that name primer relationships land in `relational` / `work` instead of `cross_arena`.
- Added single-entity sentence-leading pronoun resolution before persisting state summaries.
- Preferred Elicitor on opening emotional turns so distress is heard before it is processed.
- Added a "Recent Activity (today)" preamble to first-turn Elicitor sessions for cross-conversation awareness.
- Added transcript deduplication to prevent duplicate user turns from crashed / timed-out captures.
- Made `lisan capture` quiet by default (only Lisan's spoken response); added `--verbose` for the full pipeline JSON.
- Rewrote the Interlocutor prompt to acknowledge resolution moments and to drop references to the review layer.

## 0.1.2

- Hardened Analyst pattern generation against overfitting and duplicate hypotheses.
- Added formal pattern lifecycle governance and Dreamer eligibility checks.
- Added pattern audit tooling and anti-diagnosis validation.
- Removed publish-time personal identifiers from package metadata and example text.

## 0.1.1

- Renamed the public memory concept from arenas to life areas.
- Introduced compatibility shims for legacy arena field names.
- Sanitized the checked-in seed vault and removed personal data from tracked primer files.
- Renamed state-facing terminology from arena to category in the runtime and prompts.

## 0.1.0

- Initial tracked release version for the Lisan project.
