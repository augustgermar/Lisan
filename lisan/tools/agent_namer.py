"""Deterministic agent identity generation.

The generated identity has two layers:
- ``seed``: the reproducible random seed we keep on disk
- ``sha256``: the identity digest derived from the seed

The name is a human-facing projection of the digest, chosen to be said out
loud: :mod:`lisan.tools.callsign` picks, from candidates the digest pays for,
the one easiest to recognize by voice and farthest from the names in
``avoid`` (the principal, people in the vault, other agents). The same seed
and the same avoid list always give the same name.

Signing keys are separate (:mod:`lisan.tools.agent_keys`): the digest names the
instance; the key lets it prove what it wrote.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Iterable
from dataclasses import dataclass

from .callsign import DEFAULT_SYLLABLES, choose_callsign

_CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


@dataclass(frozen=True, slots=True)
class AgentIdentity:
    seed: str
    sha256: str
    konstel_hash: str
    name: str
    say_it: str = ""     # respelling with stress, e.g. "koh-DAH-mee"
    ipa: str = ""


def generate_agent_identity(
    random_bytes: int = 16,
    *,
    avoid: Iterable[str] = (),
    syllables: int = DEFAULT_SYLLABLES,
) -> AgentIdentity:
    """Generate a fresh unique agent identity."""
    seed = secrets.token_hex(random_bytes)
    return generate_agent_identity_from_seed(seed, avoid=avoid, syllables=syllables)


def generate_agent_identity_from_seed(
    seed: str,
    *,
    avoid: Iterable[str] = (),
    syllables: int = DEFAULT_SYLLABLES,
) -> AgentIdentity:
    """Recreate the agent identity from a stored seed (and the same avoid list)."""
    seed = str(seed or "").strip()
    sha256 = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    callsign = choose_callsign(sha256, avoid=avoid, syllables=syllables)
    return AgentIdentity(
        seed=seed,
        sha256=sha256,
        konstel_hash=crockford_base32(sha256),
        name=callsign.name,
        say_it=callsign.say_it,
        ipa=callsign.ipa,
    )


def crockford_base32(hex_digest: str) -> str:
    """Encode a hex digest in Crockford base32."""
    value = int(hex_digest, 16)
    if value == 0:
        return "0"
    chars: list[str] = []
    while value:
        value, remainder = divmod(value, 32)
        chars.append(_CROCKFORD_ALPHABET[remainder])
    return "".join(reversed(chars))
