import pytest

from lisan.tools.identity_claims import (
    fidelity_eval,
    parse_voice_claims,
    propose_claim,
    ratify_claim,
    serialize_voice_claims,
)
from lisan.tools.kernel import ceremony

KERNEL = "# Identity\n\n## Voice\n\n- speaks plainly\n- states limits\n\n## Other\n\n- x\n"

def test_parse_and_roundtrip():
    claims = parse_voice_claims(KERNEL)
    assert [c.text for c in claims] == ["speaks plainly", "states limits"]
    assert "speaks plainly" in serialize_voice_claims(claims)

def test_proposal_not_active_until_ratified():
    claims = parse_voice_claims(KERNEL)
    c = propose_claim(claims, "new trait")
    assert c.status == "proposed"
    assert "new trait" not in serialize_voice_claims(claims)

def test_ratify_requires_ceremony():
    claims = parse_voice_claims(KERNEL)
    c = propose_claim(claims, "new trait")
    with pytest.raises(PermissionError):
        ratify_claim(claims, c.id, "owner", "2026-12-29")

def test_ratify_supersedes_old():
    claims = parse_voice_claims(KERNEL)
    old = claims[0]
    c = propose_claim(claims, "speaks very plainly", supersedes=old.id)
    with ceremony():
        ratify_claim(claims, c.id, "owner", "2026-12-29")
    assert old.status == "superseded" and c.status == "ratified"
    out = serialize_voice_claims(claims)
    assert "very plainly" in out and "- speaks plainly\n" not in out

def test_fidelity_stub():
    claims = parse_voice_claims(KERNEL)
    r = fidelity_eval(claims, ["hello"])
    assert r["claims"] == 2 and r["status"] == "stub"
