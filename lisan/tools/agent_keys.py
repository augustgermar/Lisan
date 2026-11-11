"""Agent signing keys: prove which agent wrote a message.

Each Lisan instance can hold an ed25519 key, made and used through OpenSSH's
``ssh-keygen`` (``-Y sign`` / ``-Y verify``), so there is no new crypto
dependency. The private key lives under ``credentials_root()/agent-keys``,
never in the vault: the vault is backed up unencrypted and often syncs to a
cloud (see :func:`lisan.paths.credentials_root`). The public key and its
fingerprint are recorded in the identity kernel.

A signed message is plain text that survives Telegram, email or a file::

    -----BEGIN LISAN SIGNED MESSAGE-----
    From: Kodami
    Agent: <instance sha256>
    Key: ssh-ed25519 AAAA...
    To: *
    Date: 2026-11-11T20:00:00Z
    Nonce: 3f9a0c1d22e4b7a1

    The message body.
    -----BEGIN SSH SIGNATURE-----
    ...
    -----END SSH SIGNATURE-----
    -----END LISAN SIGNED MESSAGE-----

The signature covers every header and the body, so the sender, recipient and
date cannot be changed without breaking it. The sender's public key travels in
the message: a valid signature proves the sender holds that key, and the
receiver decides whether to believe the key belongs to who it claims.

Trust is pinned on first contact. The first message from an unknown agent
verifies as ``new-agent`` and shows a three-word verify phrase derived from its
key. The two humans read their phrases to each other; if they match, the owner
runs ``lisan identity trust`` and the key is pinned. After that, messages from
that agent verify as ``trusted``, and a message claiming to be that agent with a
different key is flagged ``key-changed``. Agents cannot pin keys themselves.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..paths import credentials_root
from .callsign import verify_phrase

NAMESPACE = "lisan-message"
BEGIN = "-----BEGIN LISAN SIGNED MESSAGE-----"
END = "-----END LISAN SIGNED MESSAGE-----"
SIG_BEGIN = "-----BEGIN SSH SIGNATURE-----"
SIG_END = "-----END SSH SIGNATURE-----"
MAX_AGE = timedelta(days=7)
MAX_FUTURE_SKEW = timedelta(minutes=5)
_HEADER_ORDER = ("From", "Agent", "Key", "To", "Date", "Nonce")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_KEY_RE = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]+=*$")


class SigningUnavailable(RuntimeError):
    """Signing cannot run here: no ssh-keygen, no identity, or no key yet."""


@dataclass(frozen=True)
class AgentKey:
    private_path: Path
    public_key: str        # "ssh-ed25519 AAAA...", no comment
    fingerprint: str       # "SHA256:...", as ssh-keygen -l prints it

    @property
    def verify_phrase(self) -> str:
        return verify_phrase(self.fingerprint)


@dataclass
class Verification:
    status: str            # see STATUS_TEXT
    detail: str = ""
    sender: str = ""
    agent: str = ""
    fingerprint: str = ""
    verify_phrase: str = ""
    to: str = ""
    date: str = ""
    body: str = ""
    seen_before: str = ""  # when this exact message was first verified, if it was
    public_key: str = field(default="", repr=False)

    @property
    def authentic(self) -> bool:
        """The signature is valid and the key is one this install trusts."""
        return self.status in ("trusted", "self")

    def as_dict(self) -> dict:
        return asdict(self)


STATUS_TEXT = {
    "trusted": "Signed by a known agent with its pinned key.",
    "self": "Signed by this agent.",
    "new-agent": "Validly signed, but by an agent this install has never pinned. Confirm the verify phrase with its owner, then run `lisan identity trust`.",
    "key-changed": "WARNING: signed with a different key than the one pinned for this agent. Treat as an impersonation attempt until its owner explains.",
    "bad-signature": "The signature does not match the content. It was altered or forged.",
    "stale": "Validly signed, but outside the accepted time window.",
    "not-for-me": "Validly signed, but addressed to someone else.",
    "malformed": "Looks like a signed message but cannot be read.",
    "unsigned": "No Lisan signature found.",
    "unavailable": "Cannot check signatures here: ssh-keygen is not installed.",
}


# ── Keys ─────────────────────────────────────────────────────────────────────
def ssh_keygen() -> str | None:
    return shutil.which("ssh-keygen")


def keys_dir() -> Path:
    return credentials_root() / "agent-keys"


def key_path(agent_hash: str) -> Path:
    return keys_dir() / f"agent-{agent_hash[:16]}"


def fingerprint_of(public_key: str) -> str:
    blob = base64.b64decode(public_key.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def _read_public(path: Path) -> AgentKey | None:
    public = Path(f"{path}.pub")
    if not path.exists() or not public.exists():
        return None
    parts = public.read_text(encoding="utf-8").split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        return None
    line = f"{parts[0]} {parts[1]}"
    return AgentKey(path, line, fingerprint_of(line))


def load_agent_key(agent_hash: str) -> AgentKey | None:
    return _read_public(key_path(agent_hash))


def ensure_agent_key(agent_hash: str, *, comment: str = "lisan-agent") -> AgentKey:
    """Return this agent's key, creating it on first use."""
    existing = load_agent_key(agent_hash)
    if existing is not None:
        return existing
    tool = ssh_keygen()
    if tool is None:
        raise SigningUnavailable("ssh-keygen is not installed; install OpenSSH to give this agent a signing key")
    directory = keys_dir()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = key_path(agent_hash)
    comment = re.sub(r"[^A-Za-z0-9_.:@-]", "-", comment)[:64] or "lisan-agent"
    result = subprocess.run(
        [tool, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise SigningUnavailable(f"ssh-keygen could not create a key: {result.stderr.strip()}")
    key = _read_public(path)
    if key is None:
        raise SigningUnavailable("ssh-keygen ran but produced no usable ed25519 key")
    return key


# ── This agent's identity ────────────────────────────────────────────────────
def _own(vault: Path) -> tuple[str, str, set[str]]:
    from .primer_index import assistant_aliases, assistant_display_name, assistant_hash

    digest = (assistant_hash(vault) or "").strip().lower()
    if not _HASH_RE.match(digest):
        raise SigningUnavailable("this install has no agent identity yet; finish onboarding first")
    names = {a.lower() for a in assistant_aliases(vault)}
    return digest, assistant_display_name(vault), names


def record_public_key(vault: Path, key: AgentKey) -> None:
    """Write the public key, fingerprint and verify phrase into the identity
    kernel, through a ceremony so the kernel hash stays armed."""
    from .kernel import ceremony, kernel_path, stamp_kernel_hash

    path = kernel_path(vault)
    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise SigningUnavailable("identity kernel has no frontmatter; cannot record the key")
    try:
        close = lines.index("---", 1)
    except ValueError:
        raise SigningUnavailable("identity kernel frontmatter is not closed")
    try:
        start = lines.index("assistant:", 1, close)
    except ValueError:
        raise SigningUnavailable("identity kernel has no assistant block")
    end = start + 1
    while end < close and (lines[end].startswith("  ") or not lines[end].strip()):
        end += 1
    managed = ("public_key:", "key_fingerprint:", "verify_phrase:")
    block = [ln for ln in lines[start + 1:end] if not ln.strip().startswith(managed)]
    block += [
        f'  public_key: "{key.public_key}"',
        f'  key_fingerprint: "{key.fingerprint}"',
        f'  verify_phrase: "{key.verify_phrase}"',
    ]
    new_text = "\n".join(lines[: start + 1] + block + lines[end:])
    with ceremony():
        path.write_text(new_text, encoding="utf-8")
        stamp_kernel_hash(vault)


def setup_signing(vault: Path) -> AgentKey:
    """Give this agent a key (or reuse it) and record it in the kernel."""
    digest, display, _ = _own(vault)
    key = ensure_agent_key(digest, comment=f"lisan:{display}")
    from .primer_index import assistant_key_fingerprint

    if assistant_key_fingerprint(vault) != key.fingerprint:
        record_public_key(vault, key)
    return key


# ── Signing ──────────────────────────────────────────────────────────────────
def _clean_header(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()


def _normalize_body(body: str) -> str:
    return str(body or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def _run_sign(key: AgentKey, payload: str) -> str:
    tool = ssh_keygen()
    if tool is None:
        raise SigningUnavailable("ssh-keygen is not installed")
    with tempfile.TemporaryDirectory(prefix="lisan-sign-") as tmp:
        message = Path(tmp) / "message"
        message.write_text(payload, encoding="utf-8")
        result = subprocess.run(
            [tool, "-Y", "sign", "-f", str(key.private_path), "-n", NAMESPACE, str(message)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise SigningUnavailable(f"ssh-keygen could not sign: {result.stderr.strip()}")
        return Path(f"{message}.sig").read_text(encoding="utf-8")


def sign_message(vault: Path, body: str, *, to: str = "*", now: datetime | None = None) -> str:
    """Wrap ``body`` in a signed envelope from this agent to ``to``."""
    digest, display, _ = _own(vault)
    key = load_agent_key(digest)
    if key is None:
        raise SigningUnavailable("this agent has no signing key yet; the owner can create one with `lisan identity keygen`")
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    headers = {
        "From": _clean_header(display),
        "Agent": digest,
        "Key": key.public_key,
        "To": _clean_header(to) or "*",
        "Date": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Nonce": secrets.token_hex(8),
    }
    payload = "\n".join(f"{k}: {headers[k]}" for k in _HEADER_ORDER) + "\n\n" + _normalize_body(body) + "\n"
    signature = _run_sign(key, payload)
    return f"{BEGIN}\n{payload}{signature.rstrip(chr(10))}\n{END}\n"


# ── Verifying ────────────────────────────────────────────────────────────────
def _parse(text: str) -> tuple[str, dict[str, str], str, str] | None:
    """(signed payload, headers, body, signature) or None if not an envelope."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    stripped = [ln.strip() for ln in lines]
    if BEGIN not in stripped:
        return None
    start = stripped.index(BEGIN)
    try:
        sig_start = stripped.index(SIG_BEGIN, start)
        sig_end = stripped.index(SIG_END, sig_start)
        stripped.index(END, sig_end)
    except ValueError:
        raise ValueError("envelope is incomplete")
    payload_lines = lines[start + 1: sig_start]
    payload = "\n".join(payload_lines) + "\n"
    try:
        blank = payload_lines.index("")
    except ValueError:
        raise ValueError("no blank line after the headers")
    headers: dict[str, str] = {}
    for line in payload_lines[:blank]:
        name, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"bad header line: {line[:40]!r}")
        headers[name.strip()] = value.strip()
    body = "\n".join(payload_lines[blank + 1:])
    signature = "\n".join(ln.strip() for ln in lines[sig_start: sig_end + 1]) + "\n"
    return payload, headers, body, signature


def _signature_valid(principal: str, public_key: str, payload: str, signature: str) -> bool:
    tool = ssh_keygen()
    if tool is None:
        raise SigningUnavailable("ssh-keygen is not installed")
    with tempfile.TemporaryDirectory(prefix="lisan-verify-") as tmp:
        allowed = Path(tmp) / "allowed_signers"
        allowed.write_text(f'{principal} namespaces="{NAMESPACE}" {public_key}\n', encoding="utf-8")
        sig = Path(tmp) / "message.sig"
        sig.write_text(signature, encoding="utf-8")
        result = subprocess.run(
            [tool, "-Y", "verify", "-f", str(allowed), "-I", principal, "-n", NAMESPACE, "-s", str(sig)],
            input=payload.encode("utf-8"), capture_output=True,
        )
        return result.returncode == 0


def known_agents_path() -> Path:
    return keys_dir() / "known_agents.json"


def load_known_agents() -> dict[str, dict]:
    path = known_agents_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_private_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _note_seen(agent: str, nonce: str, payload: str, now: datetime) -> str:
    """Remember a verified message. Returns when it was first seen if it is a repeat."""
    path = keys_dir() / "seen_messages.json"
    try:
        seen = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        seen = {}
    cutoff = (now - MAX_AGE - MAX_FUTURE_SKEW).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen = {k: v for k, v in seen.items() if isinstance(v, str) and v >= cutoff}
    key = hashlib.sha256(f"{agent}:{nonce}:{payload}".encode()).hexdigest()
    first = seen.get(key, "")
    if not first:
        seen[key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_private_json(path, seen)
    return first


def verify_message(vault: Path | None, text: str, *, now: datetime | None = None) -> Verification:
    """Check a signed message: signature, time window, recipient, pinned key."""
    try:
        parsed = _parse(text)
    except ValueError as exc:
        return Verification("malformed", str(exc))
    if parsed is None:
        return Verification("unsigned")
    payload, headers, body, signature = parsed
    missing = [h for h in _HEADER_ORDER if not headers.get(h)]
    if missing:
        return Verification("malformed", f"missing headers: {', '.join(missing)}")
    agent = headers["Agent"].lower()
    public_key = headers["Key"]
    if not _HASH_RE.match(agent) or not _KEY_RE.match(public_key):
        return Verification("malformed", "Agent or Key header is not in the expected form")
    fingerprint = fingerprint_of(public_key)
    result = Verification(
        "bad-signature", sender=headers["From"], agent=agent, fingerprint=fingerprint,
        verify_phrase=verify_phrase(fingerprint), to=headers["To"], date=headers["Date"],
        body=body, public_key=public_key,
    )
    try:
        if not _signature_valid(agent, public_key, payload, signature):
            return result
    except SigningUnavailable:
        result.status = "unavailable"
        return result

    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        sent = datetime.strptime(headers["Date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        result.status, result.detail = "malformed", "Date header is not an ISO UTC timestamp"
        return result
    if sent > when + MAX_FUTURE_SKEW or when - sent > MAX_AGE:
        result.status, result.detail = "stale", f"sent {headers['Date']}"
        return result

    own_hash, own_names = "", set()
    if vault is not None:
        try:
            own_hash, _, own_names = _own(vault)
        except SigningUnavailable:
            pass
    recipient = headers["To"].strip().lower()
    if own_hash and recipient not in ("*", own_hash, *own_names):
        result.status, result.detail = "not-for-me", f"addressed to {headers['To']}"
        return result

    result.seen_before = _note_seen(agent, headers["Nonce"], payload, when)

    if own_hash and agent == own_hash:
        own_key = load_agent_key(own_hash)
        if own_key is not None and own_key.public_key == public_key:
            result.status = "self"
        else:
            result.status, result.detail = "key-changed", "claims to be this agent but uses another key"
        return result
    pinned = load_known_agents().get(agent)
    if pinned is None:
        result.status = "new-agent"
    elif pinned.get("public_key") == public_key:
        result.status = "trusted"
        result.sender = pinned.get("name") or result.sender
    else:
        result.status = "key-changed"
        result.detail = f"pinned key is {pinned.get('fingerprint', '?')}"
    return result


def trust_sender(vault: Path | None, text: str, *, replace: bool = False, now: datetime | None = None) -> Verification:
    """Pin the key of a validly signed message's sender. Owner action only."""
    result = verify_message(vault, text, now=now)
    if result.status == "key-changed" and not replace:
        raise ValueError("this agent is already pinned to a different key; pass replace=True only after confirming with its owner")
    if result.status not in ("new-agent", "key-changed", "trusted"):
        raise ValueError(f"cannot trust this message: {result.status}. {STATUS_TEXT.get(result.status, '')} {result.detail}".strip())
    known = load_known_agents()
    known[result.agent] = {
        "name": result.sender,
        "public_key": result.public_key,
        "fingerprint": result.fingerprint,
        "verify_phrase": result.verify_phrase,
        "trusted_at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _write_private_json(known_agents_path(), known)
    result.status = "trusted"
    return result


def describe(result: Verification) -> str:
    """Plain text for the owner or the agent."""
    lines = [f"status: {result.status} — {STATUS_TEXT.get(result.status, '')}"]
    if result.detail:
        lines.append(f"detail: {result.detail}")
    if result.agent:
        lines += [
            f"from: {result.sender} (agent {result.agent[:16]}…)",
            f"key: {result.fingerprint}",
            f"verify phrase: {result.verify_phrase}",
            f"to: {result.to}   date: {result.date}",
        ]
    if result.seen_before:
        lines.append(f"repeat: this exact message was already received at {result.seen_before}; do not act on it twice")
    if result.status not in ("unsigned", "malformed", "bad-signature", "unavailable") and result.body:
        lines += ["", result.body]
    return "\n".join(lines)
