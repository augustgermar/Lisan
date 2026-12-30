import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lisan.tools.identity_claims import (
    fidelity_eval,
    initialize_claim_history,
    load_claim_events,
    load_identity_claims,
    parse_voice_claims,
    propose_claim,
    propose_identity_claim,
    ratify_claim,
    ratify_identity_claim,
    render_claim_voice,
    serialize_voice_claims,
)
from lisan.tools.kernel import (
    KernelWriteError,
    ceremony,
    guard_kernel_write,
    kernel_claim_history_path,
    kernel_path,
)

STAMP = "2026-12-30T12:00:00+00:00"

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



def _seed(vault):
    (vault / "primer").mkdir()
    kernel_path(vault).write_text(KERNEL, encoding="utf-8")


def test_legacy_import_is_explicit_and_one_time(tmp_path):
    _seed(tmp_path)
    assert load_claim_events(tmp_path) == ()
    with pytest.raises(PermissionError):
        initialize_claim_history(tmp_path)
    with ceremony():
        first = initialize_claim_history(tmp_path)
    before = kernel_claim_history_path(tmp_path).read_bytes()
    assert len(first) == 2
    assert all(e.kind == "legacy_import" and e.actor is None and e.dated is None for e in first)
    assert {c.status for c in load_identity_claims(tmp_path)} == {"legacy"}
    kernel_path(tmp_path).write_text(KERNEL.replace("states limits", "unapproved change"), encoding="utf-8")
    with ceremony():
        assert initialize_claim_history(tmp_path) == first
    assert kernel_claim_history_path(tmp_path).read_bytes() == before
    assert "unapproved change" not in render_claim_voice(tmp_path)


def test_history_survives_restart_and_repeat_wording(tmp_path):
    _seed(tmp_path)
    with ceremony():
        initialize_claim_history(tmp_path)
    a = propose_identity_claim(tmp_path, "Be candid.", actor="agent", source="proposal-a", dated=STAMP)
    with ceremony():
        ratify_identity_claim(tmp_path, a.id, actor="owner", source="ceremony-a", dated=STAMP)
    b = propose_identity_claim(tmp_path, "Be candid when asked.", actor="agent", source="proposal-b",
                               predecessor=a.id, dated=STAMP)
    with ceremony():
        ratify_identity_claim(tmp_path, b.id, actor="owner", source="ceremony-b", dated=STAMP)
    again = propose_identity_claim(tmp_path, a.text, actor="agent", source="proposal-again",
                                   predecessor=b.id, dated=STAMP)

    path = Path(__file__).resolve().parents[1]
    output = subprocess.check_output(
        [sys.executable, "-I", "-c",
         "import json, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
         "from lisan.tools.identity_claims import load_identity_claims, render_claim_voice; "
         "vault=Path(sys.argv[2]); "
         "print(json.dumps([[(c.id,c.status,c.ratified_by,c.dated) for c in load_identity_claims(vault)],"
         "render_claim_voice(vault)]))", str(path), str(tmp_path)],
        text=True,
    )
    persisted, voice = json.loads(output)
    assert persisted[-3:] == [
        [a.id, "superseded", "owner", STAMP],
        [b.id, "ratified", "owner", STAMP],
        [again.id, "proposed", "", ""],
    ]
    assert a.id != again.id
    assert "- Be candid when asked.\n" in voice and "- Be candid.\n" not in voice
    events = load_claim_events(tmp_path)
    assert len(events) == len({e.id for e in events}) == 7
    assert [(e.kind, e.source, e.predecessor) for e in events[-3:]] == [
        ("proposal", "proposal-b", a.id),
        ("ratification", "ceremony-b", a.id),
        ("proposal", "proposal-again", b.id),
    ]


def test_unknown_or_inactive_predecessor_leaves_history_unchanged(tmp_path):
    _seed(tmp_path)
    with ceremony():
        initialize_claim_history(tmp_path)
    pending = propose_identity_claim(tmp_path, "proposal", actor="agent", source="test")
    for invalid in ("unknown", pending.id):
        candidate = propose_identity_claim(tmp_path, "replacement", actor="agent", source="test", predecessor=invalid)
        file = kernel_claim_history_path(tmp_path)
        before = file.read_bytes()
        with pytest.raises(PermissionError):
            ratify_identity_claim(tmp_path, candidate.id, actor="owner", source="test")
        with ceremony(), pytest.raises(ValueError, match="not active"):
            ratify_identity_claim(tmp_path, candidate.id, actor="owner", source="test")
        assert file.read_bytes() == before
    assert "replacement" not in render_claim_voice(tmp_path)


def test_damaged_history_is_not_replaced(tmp_path):
    _seed(tmp_path)
    with ceremony():
        initialize_claim_history(tmp_path)
    path = kernel_claim_history_path(tmp_path)
    path.write_text("{damaged", encoding="utf-8")
    with pytest.raises(ValueError):
        propose_identity_claim(tmp_path, "proposal", actor="agent", source="test")
    assert path.read_text(encoding="utf-8") == "{damaged"


def test_generic_kernel_write_gate_covers_history(tmp_path):
    path = kernel_claim_history_path(tmp_path)
    with pytest.raises(KernelWriteError):
        guard_kernel_write(path)
    with ceremony():
        guard_kernel_write(path)


def test_competing_replacements_cannot_both_ratify(tmp_path):
    _seed(tmp_path)
    with ceremony():
        initialize_claim_history(tmp_path)
    previous = load_identity_claims(tmp_path)[0].id
    candidates = [
        propose_identity_claim(tmp_path, text, actor="agent", source="test", predecessor=previous)
        for text in ("one", "two")
    ]
    ready = threading.Barrier(2)

    def try_ratify(claim):
        ready.wait(timeout=5)
        try:
            with ceremony():
                ratify_identity_claim(tmp_path, claim.id, actor="owner", source="test")
        except ValueError as exc:
            assert "not active" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(try_ratify, candidates)) == [False, True]
    assert len([e for e in load_claim_events(tmp_path) if e.kind == "ratification"]) == 1
