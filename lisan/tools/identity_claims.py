"""Identity claims: Orion-format distilled claims for the identity kernel.

Framework only — no instance data. Each Voice invariant is a claim
{id, text, dated, provenance, ratified_by, supersedes, status}.
Agent may propose; only owner ratification inside a ceremony activates.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

STATUSES = {"proposed", "ratified", "superseded", "rejected"}
_VOICE_RE = re.compile(r"^##\s+Voice\s*$(.*?)(?=^##\s|\Z)", re.M | re.S)


@dataclass
class IdentityClaim:
    text: str
    dated: str = ""
    provenance: str = ""
    ratified_by: str = ""
    supersedes: str = ""
    status: str = "proposed"
    id: str = field(default="")

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"bad status {self.status!r}")
        if not self.id:
            self.id = "claim-" + hashlib.sha256(self.text.encode()).hexdigest()[:12]


def parse_voice_claims(kernel_text: str) -> list[IdentityClaim]:
    m = _VOICE_RE.search(kernel_text)
    if not m:
        return []
    claims = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if line.startswith("- "):
            claims.append(IdentityClaim(text=line[2:].strip(), status="ratified"))
    return claims


def serialize_voice_claims(claims: list[IdentityClaim]) -> str:
    lines = ["## Voice", ""]
    lines += [f"- {c.text}" for c in claims if c.status == "ratified"]
    return "\n".join(lines) + "\n"


def propose_claim(claims: list[IdentityClaim], text: str, provenance: str = "",
                  supersedes: str = "") -> IdentityClaim:
    """Agent proposal path. Never activates; owner ratification required."""
    c = IdentityClaim(text=text, provenance=provenance, supersedes=supersedes,
                      status="proposed")
    claims.append(c)
    return c


def ratify_claim(claims: list[IdentityClaim], claim_id: str, ratified_by: str,
                 dated: str) -> IdentityClaim:
    """Owner ratification. Caller must run inside kernel.ceremony()."""
    from .kernel import ceremony_active
    if not ceremony_active():
        raise PermissionError("ratification requires a ceremony")
    for c in claims:
        if c.id == claim_id:
            if c.status != "proposed":
                raise ValueError(f"claim {claim_id} is {c.status}, not proposed")
            c.status, c.ratified_by, c.dated = "ratified", ratified_by, dated
            if c.supersedes:
                for old in claims:
                    if old.id == c.supersedes and old.status == "ratified":
                        old.status = "superseded"
            return c
    raise KeyError(claim_id)


def fidelity_eval(claims: list[IdentityClaim], transcripts: list[str]) -> dict:
    """Stub interface: score claim adherence over transcripts.

    Returns per-claim mention counts; real scoring plugs in here.
    """
    ratified = [c for c in claims if c.status == "ratified"]
    return {"claims": len(ratified), "transcripts": len(transcripts),
            "scores": {c.id: None for c in ratified}, "status": "stub"}
