from lisan.frontmatter import load_markdown, write_markdown
from lisan.tools.rebuild_index import rebuild_index
from lisan.tools.record_factory import new_evidence, new_evidence_correction
from lisan.tools.retrieval import assemble_context


def test_retrieved_evidence_correction_exposes_values_without_rewriting_original(tmp_path):
    vault = tmp_path / "vault"
    db = tmp_path / "lisan.sqlite"
    evidence = new_evidence(
        vault=vault, title="Tideglass beacon inventory", summary="Beacon marker was CERAMIC-42",
        observed_facts=["Inventory marker CERAMIC-42"], source_type="manual_note",
    )
    original = evidence.path.read_bytes()
    correction = new_evidence_correction(
        vault, evidence.path, "observed_facts", "CERAMIC-42", "CERAMIC-43",
        "The fictional ledger was corrected",
    )
    rebuild_index(vault, db)
    query = "Tideglass beacon inventory correction"
    for kwargs in ({}, {"lean": True, "budget_chars": 8000}):
        context = str(assemble_context(query, vault=vault, db_path=db, **kwargs))
        assert '- original_value: "CERAMIC-42"' in context
        assert '- corrected_value: "CERAMIC-43"' in context
        assert str(correction.path.relative_to(vault)) in context
    assert evidence.path.read_bytes() == original

    doc = load_markdown(correction.path)
    write_markdown(correction.path, {**doc.frontmatter, "content_trust": "untrusted"}, doc.body)
    rebuild_index(vault, db)
    context = assemble_context(query, vault=vault, db_path=db)
    assert "CERAMIC-43" not in context
    assert str(correction.path.relative_to(vault)) in context
