"""Round-3 synthetic eval regressions: natural-language as-of dates.

ISO as-of filtering worked, but "in February 2026" never produced a cutoff,
so a June record leaked into (and ranked first in) a February answer.
"""
from datetime import date

from lisan.frontmatter import load_markdown, write_markdown
from lisan.tools.rebuild_index import rebuild_index
from lisan.tools.record_factory import new_evidence
from lisan.tools.retrieval import assemble_context
from lisan.tools.retrieval_layers import _query_as_of


def test_query_as_of_natural_language():
    assert _query_as_of("Where as of 2026-02-01?") == date(2026, 2, 1)
    assert _query_as_of("Where in February 2026?") == date(2026, 2, 15)
    assert _query_as_of("Where as of February 2026?") == date(2026, 2, 15)
    assert _query_as_of("Where on 1 February 2026?") == date(2026, 2, 1)
    assert _query_as_of("Where on February 1, 2026?") == date(2026, 2, 1)
    assert _query_as_of("Where in February?") is None  # no year: ambiguous
    assert _query_as_of("Where does Priya work now?") is None


def test_month_precision_as_of_excludes_later_evidence(tmp_path):
    vault, db = tmp_path / "vault", tmp_path / "lisan.sqlite"
    jan = new_evidence(
        vault=vault, title="Priya dock assignment January",
        summary="Priya assigned to North Dock in January 2026",
        observed_facts=["Priya Nair worked North Dock"], source_type="manual_note",
    )
    doc = load_markdown(jan.path)
    write_markdown(jan.path, {**doc.frontmatter, "valid_from": "2026-01-01",
                              "valid_to": "2026-06-01", "observed_at": "2026-01-15",
                              "created": "2026-01-15"}, doc.body)
    jun = new_evidence(
        vault=vault, title="Priya dock assignment June",
        summary="Priya assigned to South Dock in June 2026",
        observed_facts=["Priya Nair worked South Dock"], source_type="manual_note",
    )
    doc = load_markdown(jun.path)
    write_markdown(jun.path, {**doc.frontmatter, "valid_from": "2026-06-01",
                              "observed_at": "2026-06-15", "created": "2026-06-15"}, doc.body)
    rebuild_index(vault, db)
    for query in ("Where did Priya work in February 2026?",
                  "Where did Priya work as of 2026-02-01?"):
        context = str(assemble_context(query, vault=vault, db_path=db))
        assert "North Dock" in context, query
        assert "South Dock" not in context, query
