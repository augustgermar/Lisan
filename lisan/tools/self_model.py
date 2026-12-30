"""The agent's explicit self-model: what it can do, and how it is doing.

Self-knowledge here is generated, never written by hand. Hand-written
self-descriptions are how an agent ends up confabulating capabilities —
prose about the system drifts from the system. Instead this module
introspects the running code (the argparse tree, the tool registry, the job
types, the schemas) and emits:

- a capability manifest (`build_capability_manifest`) — the complete,
  honest inventory, including a declared list of what is designed but NOT
  built, rendered into `primer/capabilities.md` as the Layer-2 identity
  document beside `identity-core.md`;
- a compact capability index (`capability_index`) injected into the
  interlocutor's context every turn, so the agent always knows *what* it
  can do and looks up *how* only when acting;
- a live operational snapshot (`snapshot_self_state`) behind the
  `self_state` tool, so questions about the agent's own state are answered
  from data, never from memory or plausibility.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import UTC
from functools import lru_cache
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import load_config
from ..paths import config_path, repo_root, schemas_dir, skills_root, sqlite_path, vault_root
from ..utils import utc_now_iso
from .db import connect as _db_connect

# Capabilities that are designed but deliberately not built yet. Declared
# explicitly so the agent can say "not yet" with confidence instead of
# improvising — honesty about absence is part of the self-model.
#
# This is the one hand-maintained section of the self-model, so it is the
# one that can lie. Until 2026-10-29 it told the agent two false things:
# that "Obsidian life-ingestion" was unbuilt (ingest_life.py and the
# ingest_files tool's default "life" mode do exactly that), and that it
# could not message anyone but the owner (send_email and the approval-gated
# Gmail skill can). tests/test_self_model.py now checks that no entry here
# names a capability the generated manifest shows.
NOT_BUILT: list[dict[str, str]] = [
    {
        "name": "Chat/SMS history import",
        "detail": "Bulk import of historical conversations with per-sender deixis resolution.",
    },
    {
        "name": "Unsupervised outbound messaging",
        "detail": "Sending anything to anyone without the owner approving that exact message. "
                  "Email and approval-gated skills can reach other people, but every send needs "
                  "the owner's yes; scheduled tasks deliver to the owner's allowlisted chat only.",
    },
]


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root()), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


def _introspect_cli() -> list[dict[str, Any]]:
    """Walk the real argparse tree: every command, subcommand, and flag.
    Generated from the parser itself, so it can neither lie nor lag."""
    from ..cli import build_parser

    def options(parser: argparse.ArgumentParser) -> list[dict[str, str]]:
        out = []
        for action in parser._actions:
            if isinstance(action, (argparse._HelpAction, argparse._SubParsersAction)):
                continue
            flags = ", ".join(action.option_strings) if action.option_strings else f"<{action.dest}>"
            out.append({"arg": flags, "help": action.help or ""})
        return out

    def subcommands(parser: argparse.ArgumentParser) -> list[tuple[str, argparse.ArgumentParser, str]]:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                helps = {choice.dest: choice.help or "" for choice in action._choices_actions}
                return [(name, sub, helps.get(name, "")) for name, sub in action.choices.items()]
        return []

    commands: list[dict[str, Any]] = []
    for name, sub, help_text in subcommands(build_parser()):
        entry: dict[str, Any] = {"command": f"lisan {name}", "help": help_text, "options": options(sub)}
        nested = [
            {"command": f"lisan {name} {sub_name}", "help": sub_help, "options": options(sub_sub)}
            for sub_name, sub_sub, sub_help in subcommands(sub)
        ]
        if nested:
            entry["subcommands"] = nested
        commands.append(entry)
    return commands


def _tool_inventory(config: dict[str, Any] | None = None) -> list[dict[str, str]]:
    from .execution_tools import TOOLS
    from .skill_loader import load_skills

    tools = [{"name": t["name"], "description": str(t.get("description") or "")} for t in TOOLS]
    try:
        for skill in load_skills(skills_root()):
            tools.append({
                "name": str(skill.get("name") or ""),
                "description": f"[skill] {skill.get('description') or ''}",
            })
    except Exception:
        pass
    return tools


def build_capability_manifest(config: dict[str, Any] | None = None) -> dict[str, Any]:
    from .job_policy import DEFAULT_JOB_PRIORITIES
    from .jobs import JOB_TYPES

    config = config or load_config()
    schemas = sorted(p.stem for p in schemas_dir().glob("*.json"))
    return {
        "software": "Lisan",
        "version": __version__,
        "commit": _git_commit(),
        "generated_at": utc_now_iso(),
        "paths": {
            "repo": str(repo_root()),
            "vault": str(vault_root()),
            "database": str(sqlite_path()),
            "skills": str(skills_root()),
            "config": str(config_path()),
        },
        "cli": _introspect_cli(),
        "tools": _tool_inventory(config),
        "job_types": sorted(JOB_TYPES),
        "job_priorities": dict(sorted(DEFAULT_JOB_PRIORITIES.items())),
        "record_schemas": schemas,
        "routing": config.get("routing", {}),
        "not_built": NOT_BUILT,
    }


def render_capability_primer(manifest: dict[str, Any]) -> str:
    """The full self-model as markdown — Layer 2 of the identity model."""
    lines = [
        "---",
        json.dumps(
            {
                "type": "capabilities",
                "generated": True,
                "stamp": _stamp(manifest),
                "generated_at": manifest["generated_at"],
            },
            indent=2,
        ),
        "---",
        "",
        "# Capabilities (generated — do not edit)",
        "",
        f"Software: {manifest['software']} v{manifest['version']}"
        + (f" (commit {manifest['commit']})" if manifest["commit"] else ""),
        "",
        "This file is regenerated from the code whenever the installed version",
        "changes. It is the factual inventory of what this instance can do.",
        "",
        "## Paths",
        "",
    ]
    for key, value in manifest["paths"].items():
        lines.append(f"- {key}: `{value}`")
    lines += ["", "## Conversation tools", ""]
    for tool in manifest["tools"]:
        lines.append(f"- `{tool['name']}` — {tool['description']}")
    lines += ["", "## CLI commands (runnable via the execute_task tool)", ""]
    for cmd in manifest["cli"]:
        lines.append(f"### `{cmd['command']}` — {cmd['help']}")
        for opt in cmd["options"]:
            if opt["arg"] not in ("--vault", "--db-path"):
                lines.append(f"- `{opt['arg']}` {opt['help']}")
        for sub in cmd.get("subcommands", []):
            lines.append(f"- `{sub['command']}` — {sub['help']}")
            for opt in sub["options"]:
                if opt["arg"] not in ("--vault", "--db-path"):
                    lines.append(f"  - `{opt['arg']}` {opt['help']}")
        lines.append("")
    lines += ["## Background job types", ""]
    for job_type in manifest["job_types"]:
        lines.append(f"- `{job_type}`")
    lines += ["", "## Record types", "", ", ".join(manifest["record_schemas"]), ""]
    lines += ["## Not built yet — say so plainly when asked", ""]
    for item in manifest["not_built"]:
        lines.append(f"- **{item['name']}** — {item['detail']}")
    lines.append("")
    return "\n".join(lines)


def capability_index(manifest: dict[str, Any] | None = None) -> str:
    """The compact always-in-context version: one line per capability."""
    manifest = manifest or build_capability_manifest()
    lines = [
        f"You are {manifest['software']} v{manifest['version']}. Your capabilities (details in primer/capabilities.md; live status via the self_state tool):",
        "Tools: " + ", ".join(t["name"] for t in manifest["tools"]),
        "CLI (via execute_task): " + ", ".join(c["command"].removeprefix("lisan ") for c in manifest["cli"]),
        "Not built yet: " + "; ".join(i["name"] for i in manifest["not_built"]) + ".",
    ]
    return "\n".join(lines)


_CAPABILITY_CACHE_TTL_SECONDS = 60
_capability_cache: tuple[float, str, str] | None = None


def cached_capability_index() -> str:
    """Cache briefly, but never for the lifetime of a daemon process.

    Tool registration and the code commit can change while a service remains
    alive. A short TTL keeps prompt construction cheap without allowing an old
    capability inventory to survive indefinitely.
    """
    global _capability_cache
    now = time.monotonic()
    commit = _git_commit()
    if _capability_cache is not None:
        created, cached_commit, text = _capability_cache
        if cached_commit == commit and now - created < _CAPABILITY_CACHE_TTL_SECONDS:
            return text
    text = capability_index()
    _capability_cache = (now, commit, text)
    return text


@lru_cache(maxsize=1)
def cli_reference() -> str:
    """Compact command reference for briefing delegated codex sessions:
    every command and flag, one line each, generated from the parser."""
    manifest = build_capability_manifest()
    lines = []
    for cmd in manifest["cli"]:
        flags = " ".join(f"[{o['arg']}]" for o in cmd["options"] if o["arg"] not in ("--vault", "--db-path"))
        lines.append(f"{cmd['command']} {flags}".rstrip() + (f"  # {cmd['help']}" if cmd["help"] else ""))
        for sub in cmd.get("subcommands", []):
            sub_flags = " ".join(f"[{o['arg']}]" for o in sub["options"] if o["arg"] not in ("--vault", "--db-path"))
            lines.append(f"  {sub['command']} {sub_flags}".rstrip() + (f"  # {sub['help']}" if sub["help"] else ""))
    return "\n".join(lines)


def _stamp(manifest: dict[str, Any]) -> str:
    return f"{manifest['version']}+{manifest['commit'] or 'nocommit'}"


def ensure_capabilities_primer(vault: Path | None = None, *, force: bool = False) -> Path | None:
    """Regenerate primer/capabilities.md when the installed code changes.
    Returns the path when (re)written, None when already current."""
    vault = vault or vault_root()
    manifest = build_capability_manifest()
    path = vault / "primer" / "capabilities.md"
    stamp = _stamp(manifest)
    if not force and path.exists() and f'"stamp": "{stamp}"' in path.read_text(encoding="utf-8"):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_capability_primer(manifest), encoding="utf-8")
    return path


# ── Live operational state ───────────────────────────────────────────────────

def _skill_auth_status() -> dict:
    out: dict = {}
    try:
        import sys as _sys

        common = str(Path(__file__).resolve().parents[2] / "skills" / "_google_common")
        if common not in _sys.path:
            _sys.path.insert(0, common)
        import lisan_google as _g

        from ..config import load_config

        cfg = load_config()
        tok = _g.load_token(cfg)
        out["google"] = "authorized (token valid)" if not _g.token_expired(tok) else "token expired — refresh will run on next use"
        out["google_auth_command"] = "lisan skills auth gmail"
    except Exception:
        out["google"] = "not authorized — run: lisan skills auth gmail"
    return out


def _learning_state(vault: Path, db: Path) -> dict[str, Any]:
    """What the learning loop has observed and which skills are in use — live
    data, so "what procedures do you have, and do they work?" is answered from
    an instrument, not from memory. Empty (not an error) if anything is missing."""
    try:
        from ..config import load_config
        from .learning import learning_status, skill_usage_summary
        from .skill_history import HISTORY_DIR, is_pinned, read_log

        cfg = load_config()
        status = learning_status(vault, db, cfg)
        usage = skill_usage_summary(db, days=30)
        skills_dir = skills_root()
        changes = [e for e in read_log(skills_dir) if e.get("action") in {"snapshot", "rollback", "archive", "import", "apply", "promote", "flag", "approve"}][-5:]
        pinned = sorted(
            p.name for p in (skills_dir / HISTORY_DIR).iterdir() if p.is_dir() and is_pinned(skills_dir, p.name)
        ) if (skills_dir / HISTORY_DIR).is_dir() else []
        return {
            "mode": status["mode"], "events": status["events"], "by_kind": status["by_kind"],
            "tainted_events": status["tainted"], "last_event": status["last_event"],
            "skill_usage_30d": usage[:8], "recent_skill_changes": changes, "pinned_skills": pinned,
        }
    except Exception:
        return {}


def snapshot_self_state(vault: Path | None = None, db_path: Path | None = None) -> dict[str, Any]:
    """What is actually going on right now: queue, schedule, index, services,
    recent errors. Every field comes from live data."""
    import sqlite3

    vault = vault or vault_root()
    db = db_path or sqlite_path()
    state: dict[str, Any] = {
        "version": __version__,
        "commit": _git_commit(),
        "checked_at": utc_now_iso(),
    }
    # Live skill-auth status: the agent kept answering auth questions from
    # stale memory ('the Hermes token', invented setup commands). Interoception
    # beats confabulation — put the truth where self_state can see it.
    state["skill_auth"] = _skill_auth_status()

    try:
        cfg = load_config()
        providers_cfg = cfg.get("providers", {})
        enabled = [name for name, p in providers_cfg.items() if p.get("enabled")]
        routing = cfg.get("routing", {})
        default_route = routing.get("default", {})
        state["provider"] = {
            "enabled": enabled,
            "default_route": default_route,
        }
    except Exception:
        state["provider"] = {"error": "could not read config"}

    try:
        cfg = load_config()
        repair_cfg = cfg.get("self_repair") or {}
        targeted = repair_cfg.get("targeted_command")
        state["self_repair"] = {
            "proposal_generation": "ready" if isinstance(targeted, list) and targeted else "awaiting targeted_command",
            "action_tier": (cfg.get("drive") or {}).get("action_tier"),
            "targeted_command_configured": bool(isinstance(targeted, list) and targeted),
        }
    except Exception as exc:
        state["self_repair"] = {"error": str(exc)}

    jobs_by_status: dict[str, dict[str, int]] = {}
    next_task = None
    index_records = 0
    try:
        conn = _db_connect(db)
        conn.row_factory = sqlite3.Row
        try:
            for row in conn.execute("SELECT status, job_type, COUNT(*) AS n FROM jobs GROUP BY status, job_type"):
                jobs_by_status.setdefault(str(row["status"]), {})[str(row["job_type"])] = int(row["n"])
            row = conn.execute(
                """SELECT id, job_type, scheduled_for, recurrence, payload_json FROM jobs
                   WHERE status = 'queued' AND scheduled_for IS NOT NULL
                   ORDER BY scheduled_for ASC LIMIT 1"""
            ).fetchone()
            if row:
                next_task = {k: row[k] for k in ("id", "job_type", "scheduled_for", "recurrence")}
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                    body = str(payload.get("message") or payload.get("prompt") or payload.get("task") or "").strip()
                    if body:
                        next_task["about"] = body if len(body) <= 80 else body[:77] + "..."
                except Exception:
                    pass
                # A "correctly scheduled" next run says nothing about whether
                # the series works: on 2026-07-14 the agent reassured the
                # owner over a series with 8 straight terminal failures. The
                # snapshot must carry that record with the schedule.
                try:
                    from datetime import datetime, timedelta

                    cutoff = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    fail_row = conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE job_type = ? AND status = 'failed' AND finished_at >= ?",
                        (next_task["job_type"], cutoff),
                    ).fetchone()
                    next_task["recent_failures"] = int(fail_row[0]) if fail_row else 0
                except Exception:
                    pass
            due_row = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'queued' "
                "AND (scheduled_for IS NULL OR scheduled_for <= ?)",
                (utc_now_iso(),),
            ).fetchone()
            state["queued_due_now"] = int(due_row[0]) if due_row else 0
            index_records = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            from .rebuild_index import index_rebuild_status

            rebuild = index_rebuild_status(conn)
            if rebuild:
                state["index_rebuild"] = rebuild
            state["database"] = {
                "path": str(db),
                "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]),
                "busy_timeout_ms": int(conn.execute("PRAGMA busy_timeout").fetchone()[0]),
                "integrity": str(conn.execute("PRAGMA quick_check").fetchone()[0]),
            }
        finally:
            conn.close()
    except Exception as exc:
        state["database_error"] = str(exc)
    state["jobs"] = jobs_by_status
    state["next_scheduled_task"] = next_task
    state["index_records"] = index_records
    state["enrichment_audit"] = _enrichment_audit_summary(vault)

    for job_type in ("dreamer.maintenance", "analyst.scan"):
        state[f"last_{job_type.split('.')[0]}_success"] = _last_success_time(job_type, db)

    try:
        from .plans import active_plans

        state["active_plans"] = [
            {"goal": pl["goal"], "progress": f"{pl['steps_done']}/{pl['steps_total']}"}
            for pl in active_plans(db_path=db)
        ]
    except Exception:
        state["active_plans"] = []

    state["learning"] = _learning_state(vault, db)

    state["services"] = _service_status()
    state["machine"] = _machine_sleep_status()
    state["stale_code_services"] = _stale_code_services()

    try:
        from .self_update import read_update_state

        update_cfg = load_config().get("update") or {}
        state["update"] = {"mode": update_cfg.get("mode"), **read_update_state(db)}
    except Exception as exc:
        state["update"] = {"error": str(exc)}

    try:
        import re as _re

        from .log import tail_log

        # Only whole, timestamped log lines: the tail of a multi-line
        # traceback ("TimeoutError: ...") is a context-free shard the model
        # narrates into a story about whatever it currently believes. Read
        # from the dedicated error log so "recent errors" means errors, not
        # whatever INFO noise happened last.
        tail = tail_log(vault, lines=40, errors_only=True)
        stamped = [
            ln for ln in (tail.strip().splitlines() if tail else [])
            if _re.match(r"^\d{4}-\d{2}-\d{2} ", ln)
        ]
        state["recent_log_tail"] = stamped[-5:]
    except Exception:
        state["recent_log_tail"] = []
    return state


def _enrichment_audit_summary(vault: Path, *, days: int = 30) -> dict[str, Any]:
    """Summarize Ship 2 outcomes without loading acquired source text."""
    from collections import Counter
    from datetime import date, timedelta

    path = vault / "reports" / "enrichment-audit.jsonl"
    outcomes: Counter[str] = Counter()
    rings: Counter[str] = Counter()
    cutoff = date.today() - timedelta(days=days)
    if not path.exists():
        return {"window_days": days, "attempts": 0, "outcomes": {}, "stop_rings": {}}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                if date.fromisoformat(str(row.get("date") or "")[:10]) < cutoff:
                    continue
                outcome = str(row.get("terminal_outcome") or "unknown")
                ring = str(row.get("stop_ring") or "unknown")
                outcomes[outcome] += 1
                rings[ring] += 1
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
    except OSError:
        return {"window_days": days, "attempts": 0, "outcomes": {}, "stop_rings": {}}
    return {
        "window_days": days,
        "attempts": sum(outcomes.values()),
        "outcomes": dict(sorted(outcomes.items())),
        "stop_rings": dict(sorted(rings.items())),
    }


def _last_success_time(job_type: str, db_path: Path) -> str | None:

    try:
        conn = _db_connect(db_path)
        try:
            row = conn.execute(
                "SELECT finished_at FROM jobs WHERE job_type = ? AND status = 'succeeded' "
                "ORDER BY finished_at DESC LIMIT 1",
                (job_type,),
            ).fetchone()
            return str(row[0]) if row and row[0] else None
        finally:
            conn.close()
    except Exception:
        return None


def _machine_sleep_status() -> dict[str, str]:
    """When the computer last slept and woke. The agent cannot tell the
    difference between "my services are broken" and "the machine was asleep"
    without this — on 2026-07-06 that gap produced an invented 'stalled task
    processor' diagnosis (and got a healthy process killed) when the real
    story was a Mac in Deep Idle all morning."""
    import platform
    import re as _re
    from datetime import datetime

    if platform.system() != "Darwin":
        return {}
    out: dict[str, str] = {}
    for key, name in (("last_sleep", "kern.sleeptime"), ("last_wake", "kern.waketime")):
        try:
            result = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=5)
            match = _re.search(r"sec = (\d+)", result.stdout)
            if not match:
                continue
            seconds = int(match.group(1))
            # `sec = 0` is the kernel saying it has no record to give — a machine
            # that has not slept since boot, or a platform that stopped
            # populating these sysctls at all (observed on Darwin 24.6, where
            # both read `{ sec = 0, usec = 0 }` on a box that had certainly
            # slept). Zero is a sentinel, not a timestamp: formatting it printed
            # "last slept 1969-12-31 16:00 PST" directly beside a sentence
            # telling the reader to treat the interval between those times as
            # sleep rather than a service failure. That is the exact
            # confabulation this instrument exists to prevent — an instrument
            # that invents a measurement is worse than one that reports nothing.
            # Omit the key so the renderer says "unknown", or drops the claim.
            if seconds <= 0:
                continue
            stamp = datetime.fromtimestamp(seconds, tz=UTC).astimezone()
            out[key] = stamp.strftime("%Y-%m-%d %H:%M %Z")
        except Exception:
            continue
    return out


def _launchd_is_interval_triggered(label: str) -> bool:
    """Does this launchd job run on a timer rather than staying resident?

    Read from the plist with plistlib rather than inferred: a job with
    ``StartInterval`` or ``StartCalendarInterval`` and no ``KeepAlive`` is
    *supposed* to spend most of its life not running.
    """
    import plistlib
    from pathlib import Path as _Path

    for base in (_Path.home() / "Library" / "LaunchAgents",):
        path = base / f"{label}.plist"
        if not path.is_file():
            continue
        try:
            with path.open("rb") as handle:
                data = plistlib.load(handle)
        except Exception:
            return False
        if data.get("KeepAlive"):
            return False
        return bool(data.get("StartInterval") or data.get("StartCalendarInterval"))
    return False


def _service_status() -> dict[str, str]:
    """Is the always-on layer actually alive? Platform-aware, non-fatal.

    Values are "up", "idle", "down", or "unknown" — not booleans, because
    three of those four are not "the service is broken" and a boolean
    cannot say so. "unknown" means the health probe itself couldn't run
    (e.g. `systemctl --user` had no session bus to ask), as distinct from
    the probe running and reporting the unit inactive.

    ``com.lisan.jobs`` runs on a 3600s StartInterval with no KeepAlive: it
    wakes, drains the queue, and exits. Its steady state is no process at all.
    Reported as a boolean it came out False, rendered as "jobs down", and on
    2026-08-14 the agent told the owner his system was unhealthy while the
    queue was draining normally — six jobs had succeeded minutes earlier. The
    code comment beside the offending line already said a missing pid "is
    reported as installed-but-idle rather than down", and the test asserting
    it said "an interval-triggered service with no pid is idle" while asserting
    False. Three places described the intent and the implementation contradicted
    all of them, because the return type had no room for the third state.

    A false alarm is not a harmless conservatism: it teaches the owner to
    discount the instrument, which costs exactly when the alarm is real.
    """
    import os
    import platform

    services = {"telegram": "down", "scheduler": "down"}
    labels = {"telegram": "com.lisan.telegram", "scheduler": "com.lisan.scheduler"}
    units = {"telegram": "lisan-telegram.service", "scheduler": "lisan-scheduler.service"}
    try:
        if platform.system() == "Darwin":
            result = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=5)
            for key, label in labels.items():
                for line in result.stdout.splitlines():
                    if line.endswith(label) and not line.startswith("-"):
                        services[key] = "up"
        elif platform.system() == "Linux":
            # `systemctl --user` needs a session bus to talk to. A process
            # started directly by systemd --user (this one, often) doesn't
            # inherit XDG_RUNTIME_DIR/DBUS_SESSION_BUS_ADDRESS the way an
            # interactive login shell does, so the probe itself fails with
            # "Failed to connect to user scope bus" — empty stdout, exit 1.
            # That used to be read as "inactive" and reported as "down",
            # which is the false alarm this function's docstring already
            # warns about, just from a different cause: not "the service is
            # down" but "I couldn't ask." Supply the standard runtime
            # location so the probe can actually run; if it still can't
            # reach a bus (no systemd user session at all), say "unknown"
            # rather than guess "down".
            probe_env = dict(os.environ)
            probe_env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            probe_env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={probe_env['XDG_RUNTIME_DIR']}/bus")
            for key, unit in units.items():
                result = subprocess.run(
                    ["systemctl", "--user", "is-active", unit],
                    capture_output=True, text=True, timeout=5, env=probe_env,
                )
                status = result.stdout.strip()
                if status == "active":
                    services[key] = "up"
                elif result.returncode != 0 and "failed to connect to" in (result.stderr or "").lower():
                    services[key] = "unknown"
                else:
                    services[key] = "down"
    except Exception:
        pass
    # The Telegram service hosts the scheduler loop as a thread — when it is
    # up, scheduling is up. Reporting "scheduler down" because the *standalone*
    # service isn't installed would tell the user their reminders are broken
    # when they aren't.
    if services["telegram"] == "up" and services["scheduler"] != "up":
        services["scheduler"] = "up"
    # Discover the rest rather than assume them. The hardcoded pair above misses
    # com.lisan.adjutant and com.lisan.jobs, both of which are installed on a
    # real deployment — so the agent could not tell the owner whether its own
    # execution layer was alive. Enumerating means a service installed tomorrow
    # is visible without editing this function, which is the difference between
    # an instrument that reports and one that only confirms expectations.
    try:
        if platform.system() == "Darwin":
            result = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=5)
            for line in result.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                pid, _status, label = parts[0].strip(), parts[1], parts[2].strip()
                if not label.startswith("com.lisan."):
                    continue
                name = label.rsplit(".", 1)[-1]
                if name in services:
                    continue
                # A PID of "-" is not a failure for an interval-triggered
                # service (com.lisan.jobs runs on StartInterval with no
                # KeepAlive), so it is reported as installed-but-idle rather
                # than down — "down" would read as broken. This line used to
                # say `pid.isdigit()`, which reported precisely the "down" the
                # comment forbids.
                if pid.isdigit():
                    services[name] = "up"
                elif _launchd_is_interval_triggered(label):
                    services[name] = "idle"
                else:
                    services[name] = "down"
    except Exception:
        pass
    return services


def _stale_code_services() -> list[str]:
    """Running services whose code changed after they started.

    A long-running Python process holds the modules it imported. On 2026-07-30
    the analyst re-created five duplicate pattern records overnight using a
    record_factory that had been fixed the previous afternoon — the fix was
    committed, tested and live in the tree, and entirely absent from the process
    doing the work. Nothing said so.

    Comparing the newest source mtime against each process's start time needs no
    new state file and answers the only question that matters: is the agent
    running the code I think it is?
    """
    import platform

    if platform.system() != "Darwin":
        return []
    try:
        newest_source = max(
            (p.stat().st_mtime for p in repo_root().joinpath("lisan").rglob("*.py")),
            default=0.0,
        )
    except OSError:
        return []
    stale: list[str] = []
    try:
        listing = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=5)
        for line in listing.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3 or not parts[2].strip().startswith("com.lisan."):
                continue
            pid = parts[0].strip()
            if not pid.isdigit():
                continue
            started = subprocess.run(
                ["ps", "-o", "lstart=", "-p", pid], capture_output=True, text=True, timeout=5
            )
            stamp = started.stdout.strip()
            if not stamp:
                continue
            import time as _time
            from datetime import datetime

            try:
                start_epoch = _time.mktime(datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y").timetuple())
            except ValueError:
                continue
            if newest_source > start_epoch:
                stale.append(parts[2].strip().rsplit(".", 1)[-1])
    except Exception:
        return stale
    return stale


def render_self_state(state: dict[str, Any]) -> str:
    """Human/model-readable snapshot for the self_state tool and CLI."""
    lines = [
        f"Lisan v{state['version']}" + (f" (commit {state['commit']})" if state.get("commit") else ""),
        f"Checked at {state['checked_at']}",
        f"Index: {state.get('index_records', 0)} records",
    ]
    rebuild = state.get("index_rebuild")
    if rebuild:
        status = rebuild.get("status")
        last = rebuild.get("last_success_at") or "not recorded"
        lines.append(f"Index rebuild: {status}; last completed {last}")
        if status in {"building", "failed"}:
            lines.append("Retrieval may lag current memory; do not treat missing search results as proof of absence.")
    database = state.get("database") or {}
    if database:
        lines.append(
            f"Database: {database.get('path', 'unknown')} — {database.get('journal_mode', 'unknown')} "
            f"WAL, busy timeout {database.get('busy_timeout_ms', 'unknown')}ms, "
            f"integrity {database.get('integrity', 'unknown')}"
        )
    jobs = state.get("jobs") or {}
    if jobs:
        for status in sorted(jobs):
            per_type = ", ".join(f"{t}×{n}" for t, n in sorted(jobs[status].items()))
            line = f"Jobs {status}: {per_type}"
            # "queued" lumps due-now work with jobs waiting for a future
            # scheduled time; without the split, tomorrow's reminder reads
            # as a stuck queue (it did, twice, on 2026-07-06).
            if status == "queued" and state.get("queued_due_now") is not None:
                total = sum(jobs[status].values())
                future = total - int(state["queued_due_now"])
                if future > 0:
                    line += (
                        f" — {state['queued_due_now']} due now, {future} scheduled for a"
                        " future time (waiting for their moment, not stuck)"
                    )
            lines.append(line)
    else:
        lines.append("Jobs: queue is empty")
    nxt = state.get("next_scheduled_task")
    if nxt:
        recur = f" (recurring {nxt['recurrence']})" if nxt.get("recurrence") else ""
        about = f' — "{nxt["about"]}"' if nxt.get("about") else ""
        lines.append(f"Next scheduled: {nxt['job_type']} at {nxt['scheduled_for']}{recur}{about}")
        if nxt.get("recent_failures"):
            lines.append(
                f"CAUTION: {nxt['recent_failures']} {nxt['job_type']} run(s) ended in terminal "
                "failure in the last 7 days — being scheduled is not the same as working; do "
                "not call this schedule healthy until a run has succeeded."
            )
    for key in ("last_dreamer_success", "last_analyst_success"):
        label = key.replace("last_", "").replace("_success", "")
        lines.append(f"Last {label} success: {state.get(key) or 'never'}")
    repair = state.get("self_repair") or {}
    if repair:
        lines.append(
            f"Self-repair: proposals {repair.get('proposal_generation', 'unknown')} "
            f"(action tier {repair.get('action_tier', 'unknown')})"
        )
    enrichment = state.get("enrichment_audit") or {}
    if enrichment.get("attempts"):
        outcomes = ", ".join(
            f"{name}×{count}" for name, count in sorted((enrichment.get("outcomes") or {}).items())
        )
        lines.append(
            f"Enrichment ({enrichment.get('window_days', 30)}d): "
            f"{enrichment['attempts']} attempt(s) — {outcomes}"
        )
    plans = state.get("active_plans") or []
    for pl in plans:
        lines.append(f"Active plan ({pl['progress']} steps): {pl['goal']}")
    update = state.get("update") or {}
    if update and not update.get("error"):
        mode = update.get("mode") or "unresolved (run `lisan update config --mode automatic|notify`)"
        line = f"Update: mode {mode}"
        if update.get("checked_at"):
            line += f", last checked {update['checked_at']}"
        if update.get("update_available"):
            line += " — UPDATE AVAILABLE"
        lines.append(line)
    learning = state.get("learning") or {}
    if learning:
        line = f"Learning: mode {learning.get('mode')} — {learning.get('events', 0)} event(s) observed"
        if learning.get("last_event"):
            line += f", last {learning['last_event']}"
        lines.append(line)
        usage = learning.get("skill_usage_30d") or []
        if usage:
            lines.append("Skill use (30d): " + "; ".join(
                f"{u['skill']} ×{u['uses']} ("
                + ", ".join(f"{k} {v}" for k, v in sorted(u["outcomes"].items())) + ")"
                for u in usage
            ))
        for change in learning.get("recent_skill_changes") or []:
            lines.append(f"Skill change: {change.get('skill')} — {change.get('action')} by {change.get('actor')}: {change.get('reason')}")
        if learning.get("pinned_skills"):
            lines.append("Pinned skills (the loop will not change these): " + ", ".join(learning["pinned_skills"]))
    services = state.get("services") or {}
    lines.append(
        "Services: " + ", ".join(
            f"{name} idle (scheduled, not resident)" if state == "idle"
            else f"{name} unknown (could not reach the service manager to check)" if state == "unknown"
            else f"{name} {state}"
            for name, state in sorted(services.items())
        )
    )
    stale = state.get("stale_code_services") or []
    if stale:
        lines.append(
            "STALE CODE: " + ", ".join(sorted(stale)) + " started before the current source was written, "
            "so they are running an older version of me than what is on disk. "
            "Restart them (`lisan restart`, or launchctl kickstart) before trusting "
            "that a recent fix is in effect."
        )
    machine = state.get("machine") or {}
    if machine.get("last_wake") or machine.get("last_sleep"):
        lines.append(
            f"Machine: last slept {machine.get('last_sleep') or 'unknown'}, "
            f"last woke {machine.get('last_wake') or 'unknown'} — while the computer "
            "sleeps, all services pause and messages wait; a silent stretch between "
            "those times was the machine asleep, not a service failure."
        )
    tail = state.get("recent_log_tail") or []
    if tail:
        lines.append("Recent errors: " + " | ".join(tail[-2:]))
    if state.get("database_error"):
        lines.append(f"Database error: {state['database_error']}")
    return "\n".join(lines)
