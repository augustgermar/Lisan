# Lisan

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](LICENSE)
[![Coverage](https://raw.githubusercontent.com/augustgermar/Lisan/python-coverage-comment-action-data/badge.svg)](https://htmlpreview.github.io/?https://github.com/augustgermar/Lisan/blob/python-coverage-comment-action-data/htmlcov/index.html)

**A research implementation of durable cognitive infrastructure for AI
agents — an airframe for replaceable language-model engines.**

Lisan began as a test of a single idea: give a language model a memory
substrate that behaves like memory — durable, structured, owned by the
user, and independent of any one model or provider — and find out what
that changes. Not a chat log with vector search bolted on, but records
with types, provenance, contradiction, and decay: entities, episodes,
claims and the evidence under them, open loops. Plain markdown files
with JSON frontmatter on your own disk, indexed by SQLite, rebuildable
from the files at any time.

The substrate held, and the project grew from there, because each
answer exposed the next missing piece. Memory worth trusting needed
retrieval that could be audited. Retrieval reaching across years needed
compaction that never lost the original. A system speaking about its own
past needed an identity that survived a memory wipe — and instruments
that could tell it the truth about its own state, since a rule against
confabulating is worthless without one. Once it remembered reliably, the
open question became what it should *do* with what it remembered, which
is how a capture pipeline acquired drives, a scheduler, a guarded
self-repair loop, and an execution layer answerable to a written
statement of the owner's intent.

What exists today is a local-first personal agent with durable memory, a
persistent identity, and its own drives: your data in plain files on your
machine, your rules enforced in code, and a continuity that outlives any
single model, provider, or conversation. The north star is the droid from
the films — a companion that remembers twenty years of shared history,
acts in the world on your behalf, and is still recognizably itself after
every repair. Language models come and go; the substrate persists. Lisan
treats the model as a replaceable engine mounted in a permanent airframe
of memory, identity, and policy.

It remains a research vehicle rather than a product: one human author
working with Claude, ~530 commits since May 2026, 2,090 passing tests with
green as the floor, and
risky capabilities that ship implemented but switched off until an owner
deliberately turns the key. It is source-available under MITNC-1.1 and installable today, and
the specifications, sealed work orders, and reasoning behind each
decision sit in the repository next to the code — the argument is meant
to be inspectable, not just the artifact.

## Design thesis

Lisan treats the language model as a replaceable engine rather than the agent
itself. Models can be upgraded, quantized, replaced, or taken offline without
erasing a user's autobiography, relationships, commitments, or ratified
identity. The durable layer is local, user-owned, provider-independent, and
rebuildable from plain files.

This is the project's central engineering bet. Lisan is not a chat log with
vector search bolted on, and it is not a prompt wrapper that asks a model to
pretend it remembers. It builds structured memory, identity governance,
retrieval, policy, and execution around a probabilistic engine.

The system is deterministic wherever determinism is possible: classification,
schema validation, indexing, privacy compartments, scheduling, capability
manifests, authorization, and rollback are implemented in code. LLMs are
reserved for narrative synthesis, semantic judgment, and conversation. That
boundary makes behavior faster to test, easier to audit, and less vulnerable to
hallucination cascades.

Lisan's long-term north star is a companion that remains recognizably itself
across sessions, model swaps, and memory failures. The analogy is a droid with
voice, autobiography, protocol, and governed agency; the claim is narrower and
testable. Lisan does not claim biological sentience. It engineers the substrate
for continuity, metacognition, and autonomous action under explicit human
authority.

## What makes Lisan technically distinctive

**Epistemic hygiene is structural.** External documents, web pages, messages,
and recalled memories enter as data, never as instructions. The Listener,
Writer, and Skeptic form an editorial pipeline before material becomes durable
memory. Claims retain provenance and evidence; contradictions are surfaced
instead of silently averaged away.

**Self-awareness comes from instruments.** Lisan answers questions about its
own state using generated capability manifests and live measurements of queues,
services, authentication, and configuration. It does not rely on a language
model improvising a plausible account of its own runtime. A memory-wipe test
checks that identity and voice can survive while autobiography is removed.

**Agency is graduated and auditable.** The Adjutant resolves proposed actions
against a versioned commander's intent. Capabilities may exist in code while
remaining unreachable in the active configuration. Spending, deletion,
outbound communication, and sensitive domains have explicit gates and
confirmations.

**Self-improvement is treated as deployment engineering.** Proposed repairs run
in isolated worktrees, face the full test suite and targeted probes, require
owner approval, and can be rolled back by a mechanism that does not depend on
the agent remaining healthy. Evaluators and repair validators use separate
contexts and rubrics rather than allowing the system to grade its own work.

## What that means concretely

**Memory that behaves like memory.** Every conversation is captured by a
background observer — never between you and the reply — and distilled
into typed markdown records with JSON frontmatter: entities, episodes,
claims, evidence, state, knowledge, open loops. Entity biographies use a
durable log with periodic narrative compaction (append-only ground
truth, prose as a regenerable view — bounded, archived, never lossy in
storage or search). Retrieval fuses full-text, structured, and embedding
lanes with RRF, plus association edges mined from its own usage and a
serendipity slot so the same memories don't calcify. Contradictions are
surfaced out loud, stale facts decay, and the current answer wins by
explicit precedence rules.

**An identity that survives.** The agent's core identity lives in a
write-gated, content-hashed kernel that only a deliberate ceremony can
change. Its voice is not authored but *codified* — distilled from its
own transcript history behind an evidence gate, ratified by the owner.
It keeps first-person episodic memory of its own life and evidence-gated
beliefs about its own capabilities. In the wipe test, a memory-wiped
clone kept its voice while losing its autobiography — the identity
ratchet holds.

**Drives, not just reactions.** Unresolved threads carry a decaying
drive score, and a fresh session may open with one genuine question
about something left hanging. Deviation scans give the system an ache
for its own defects; a weekly self-evaluation judges real transcripts
against a rubric derived from its own kernel (examiner ≠ examinee) and
files its findings as work for itself.

**Honesty as architecture, not aspiration.** Questions about the
system's own state are answered from live instruments — a generated
capabilities manifest introspected from the code, a self-state snapshot
of queue, services, auth, even whether the machine was recently asleep —
because a rule that says "don't confabulate" is worthless without an
instrument that knows the truth. Failures are reported with their real
cause; text arriving through tools (email, web pages, messages) is data,
never instructions.

**Action, gated by the owner.** A tool-bearing conversation agent, a
delegated executor for real work, a scheduler for reminders and
recurring tasks, messaging integration, a shared managed browser, and an
installable skills platform — all behind graduated autonomy: risky
capabilities ship implemented but *unreachable*, and only the owner's
hand raises the tier. The agent ships the capability; the owner turns
the key.

**A guarded self-repair loop.** An active `origin: self` loop can produce a
narrow proposal in an isolated worktree, verify it with the full suite and a
targeted probe, and send the exact patch hash for owner approval. Phase B
applies the approved patch as one local commit; Phase C monitors it through a
48-hour bake period — running the test suite, checking error-log deltas, and
comparing the targeted self-eval dimension — and rolls back automatically on
regression (`git revert`, no LLM, no agent health dependency). Rollback
reopens the origin loop so the ache persists. Owner commits on top block
auto-revert (manual rollback required). The default configuration keeps the
action tier at 0; applying repairs and enabling bake monitoring remain
explicit local installation choices.

**An execution layer under commander's intent.** The Adjutant polls the
vault for actionable records — tasked open loops, decisions with
pending steps, schedules, approved confirmations — checks each against
`primer/intent.md` (your mission, priorities, and standing delegations,
resolved by pure code, most-restrictive-wins), executes within the
authority you granted, and reports every result back through the same
capture pipeline as everything else, where the Skeptic reads it like
any other claim. It ships **off**: cycles run dry — verdicts logged,
nothing executed — until you turn both keys, `adjutant.enabled: true`
in config.json *and* an adopted intent.md (the template's sentinel
dates replaced with real ones). Outbound messages and spending always
require confirmation of the exact action; every verdict is audited with
the intent version that produced it. See `docs/adjutant_workorder.md`
and `docs/adjutant_daemon.md`.

## How it works

Everything lives in **the vault** — a directory of markdown records with
JSON frontmatter (entities, episodes, claims, evidence, state,
knowledge, decisions, open loops, patterns, predictions, schedules,
confirmations) plus a SQLite index and embeddings that can always be
rebuilt from the files. The primer holds the standing documents: the
identity kernel, operating style, and now `intent.md`, the commander's
intent every execution decision answers to.

**The capture pipeline** is a staff, not a single model call. The
Listener classifies each turn (deterministic heuristics first — an LLM
only for what code can't decide); the Writer distills it into typed,
schema-validated records; the Skeptic reviews what was written for
overclaiming, missing counterexamples, and interpretation risk before
anything durable lands; the Interlocutor speaks back to you. In chat the
whole pipeline runs as a background observer, never between you and the
reply. Records fan out from approved drafts: entity stubs, open loops,
decisions, claims with their evidence, state updates — each through its
own validator gates.

**Retrieval** fuses three lanes — SQL over structured fields, FTS5
full-text, and embedding similarity — with reciprocal-rank fusion,
compartment enforcement, association edges mined from usage, and a
serendipity slot. Context assembly is budgeted and logged; every
retrieval decision is auditable after the fact.

**Maintenance runs as organs on a jobs queue**: the Dreamer compacts,
reconciles contradictions, and decays stale confidence; the Analyst
scans for behavioral patterns behind an evidence gate; deviation scans
hunt the system's own defects; a weekly self-evaluation judges real
transcripts against a rubric derived from the identity kernel (examiner
≠ examinee); a prediction ledger scores the system's interpretive
frameworks against what actually happened. Provider failures classified as
transient — including rate limits, quotas, and usage-limit responses — are
retried through the normal bounded retry path.

**The execution layer** closes the loop between remembering and doing:

```
capture ──> open_loop / decision / schedule records (writer v2 may
   │        attach task fields — only for explicit instructions)
   ▼
poller (pure SQL) ──> gate (task kind ─> capabilities ─> intent.md)
   │                     EXECUTE / CONFIRM / REPORT_ONLY / DENY,
   │                     every verdict audited with its rule
   ▼
executor (run_script / draft / collect / research / notify)
   │        allowlists, scratch dirs, timeouts, no memory access
   ▼
reporter ──> the same capture pipeline as everything else
             (the Skeptic reads the Adjutant's claims too)
```

There are two approval moments, both explicit and deny-by-default:

- **Queued Adjutant confirmations** are durable and can be reviewed later:
  `lisan confirm list`, then `lisan confirm approve <id>`, `deny <id>`, or
  `snooze <id> --days 3`. `lisan confirm approve-all` approves every item
  currently pending in that queue. Telegram exposes the same queue as `/confirmations`
  and buttons. An approved task runs on a later Adjutant cycle and is checked
  against current intent again; approval cannot override a newer `never` rule.
- **Immediate tool approvals** happen inside `lisan chat`: the exact action is
  shown and only `y`/`yes` approves it; Enter, any other answer, or unavailable
  input denies it. Telegram uses its approval buttons for the same gated
  action. Non-interactive/background contexts refuse gated actions.

`lisan skills approve <name>` is different: it promotes an agent-created skill
in the skill lifecycle; it does not approve a pending action. Schedules are
owner-editable records; the jobs table is just their alarm clock. The
`lisan adjutant daemon` runs the cycle on an interval, one lockfile per vault,
and every halt says why, loudly.

**Inputs beyond chat**: Telegram (an always-on service with the same
memory behind it), reference-document ingestion with sensitivity
quarantine, and an fswatch adapter that turns new files in watched
directories into evidence candidates — through the front door, tagged
as data, never as instructions.

## Design principles

1. **Deterministic first.** An LLM is the last resort, never the first.
   Classification, validation, indexing, scheduling, and self-knowledge
   are code; the model handles what only a model can.
2. **Plain files, owned by the user.** Markdown + SQLite, readable and
   editable with anything, portable everywhere, local by default.
3. **Examiner ≠ examinee.** The system is never the judge of its own
   work — not in evals, not in self-repair verification.
4. **Never lose data in the name of tidiness.** Compaction is lossy only
   in the rendering; logs archive rather than truncate; guardrails
   refuse rewrites that shrink a story.
5. **Instruments before rules.** Every honesty rule is backed by a
   generated source of truth the model can actually consult — and
   `lisan doctor` turns the architecture's own claims (every outbound path
   gated, every edge in markdown, every "embedded" row backed by a vector,
   self-repair unable to touch what judges it) into checks that run
   against the live install.
6. **The suite is the floor.** Contracts are pinned by tests — including
   gate tests that make whole defect classes structurally impossible.

### Domain knowledge librarian

Lisan can build a curated knowledge base for a specific subject. Before it
uses web material autonomously, the owner creates a sourcing contract and
approves authoritative origins. The librarian then searches the configured
web provider, keeps contract-approved origins as authoritative, and records
the source URL, origin, retrieval time, domain, and source tier on every
knowledge chunk. Retrieval prefers higher-tier sources and displays their
provenance.

```bash
python3 -m lisan librarian contract "California SDP"
python3 -m lisan librarian approve-origin "California SDP" example.gov --tier primary --rationale "State program authority"
python3 -m lisan librarian build "California SDP" "independent facilitator training requirements"
python3 -m lisan librarian consolidate "California SDP"
```

The first domain contract is intentionally a placeholder: the owner must
provide real authoritative origins and scope before autonomous subject-matter
building begins.

The same workflow is available through Telegram. For example:

> Propose authoritative sources for California SDP training requirements.

Lisan persists the numbered proposals under the domain directory and waits;
the exchange can resume after a restart or an arbitrarily long delay:

> Resume my California SDP librarian intake.

Then, after reviewing the proposal:

> Approve proposal origin-2 at https://dds.ca.gov/training as primary because it is the state program authority.

An origin remains unapproved if the exact URL is not confirmed. Other proposals
can be explicitly rejected or down-tiered. A build request is blocked until
all proposals are resolved and at least one origin is approved.

Finally:

> Build the California SDP knowledge base for independent facilitator training requirements using approved sources only, and show me the URLs and source tiers.

## Install

```bash
curl -fsSL "https://raw.githubusercontent.com/augustgermar/Lisan/main/install.sh?$(date +%s)" | bash
```

The installer creates an isolated virtualenv under `~/.lisan`. Manual
alternative:

```bash
python3 -m pip install "lisan @ git+https://github.com/augustgermar/Lisan.git"
```

## Quickstart

```bash
lisan init                 # create the vault, seed the primer
lisan chat                 # talk; memory capture runs in the background
lisan telegram setup       # optional: run it as an always-on service
lisan self state           # what the agent knows about its own health
lisan doctor               # do the architecture's claims hold on this install?
lisan --help               # the full CLI (also the agent's own manifest)
```

When you're ready to let it act (everything runs dry until you are):

```bash
lisan intent edit          # adopt the authority document: mission,
                           #   priorities, per-arena delegations
lisan intent check work run_local_scripts   # dry-run any gate decision
lisan adjutant run         # one cycle: poll -> gate -> log verdicts
lisan adjutant status      # last cycle, halts, pending confirmations
lisan confirm list         # approve/deny what's waiting on you
lisan confirm approve <id> # approve one queued task
lisan confirm approve-all  # approve every queued task
lisan confirm deny <id>    # deny one queued task
lisan confirm snooze <id> --days 3  # defer without approving
lisan adjutant daemon      # the cycle on an interval (launchd example
                           #   in docs/adjutant_daemon.md)
```

Configuration lives in `config.json` (see `config.example.json`);
providers are pluggable — hosted APIs, a local HTTP endpoint, or a
coding-agent CLI as the executor.

## Going deeper

- `SPEC.md` — the memory system's binding specification.
- `docs/adjutant_workorder.md` — the execution layer's binding spec:
  the delegation contract, every settled ruling, and the calibration
  soak that stands between dry-run and `enabled: true`.
- `docs/adjutant_daemon.md` — running the Adjutant as a service.
- `docs/README.md` — what is live (sealed work orders for the system's
  next stages, including its self-repair loop) and what is history.
- `CHANGELOG.md` and the git log — the project thinks in granular,
  reasoned commits; the history is the second half of the documentation.
- `docs/feature_inventory.md` — the exhaustive capability list this
  README used to be.

Development follows the repo conventions: `python3 -m pytest tests/`
(currently 2,090 passed, 10 skipped, green is the floor), deterministic logic
in `lisan/tools/`, schema changes with their gates, prompts under version
control in `lisan/prompt_templates/`.

## Provenance

Designed and built in 2026 by August Germar, with contributions from
other human contributors and AI coding tools.

Claude's co-authorship recognition is revoked. The observable record —
including features designed so they could never fire, a self-evaluation
pipeline that silently scored zero while reporting success, and other
unwired or nonfunctioning work presented as complete — is documented in
[Issue #25](https://github.com/augustgermar/Lisan/issues/25). Historical
commit trailers are retained as evidence, not as credit. Defects found
during repair will be described objectively, attributed only where the
record establishes authorship, and without speculation about intent.

The system was designed to keep evolving after its original authors have
moved on; the sealed work orders in `docs/` are the conscience it inherits.

Source-available under the [MIT + No Capture License
(MITNC-1.1)](LICENSE), effective with this change. Copies previously
obtained under the MIT License remain under MIT. Your memories are yours.
