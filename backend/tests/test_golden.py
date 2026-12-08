"""The golden set itself must be sound: every reference query passes the guard and returns rows."""
import pytest

from evals.compare import results_match
from evals.run_eval import load_golden, wilson

GOLDEN = load_golden()


def test_fifty_questions_unique_ids():
    assert len(GOLDEN) == 50
    assert len({q["id"] for q in GOLDEN}) == 50


@pytest.mark.parametrize("q", [q for q in GOLDEN if q.get("kind", "answer") == "answer"], ids=lambda q: q["id"])
def test_reference_sql_runs(executor, q):
    out = executor.execute("run_sql", {"sql": q["sql"], "purpose": "golden"})
    assert not out.is_error, out.text
    rows = executor.results[out.ui["result_id"]].rows
    assert rows or q.get("allow_empty"), "reference returned no rows"
    assert all(v is not None for v in rows[0]) if rows else True


def test_compare_ignores_names_order_and_extra_columns():
    ref = [["Europe", 100.0], ["Asia", 50.0]]
    pred = [[2, 50.004, "Asia"], [1, 100.0, "EUROPE"]]
    assert results_match(ref, pred)
    assert not results_match(ref, pred, ordered=True)


def test_compare_percent_scale_and_dates():
    assert results_match([[0.0612]], [[6.12]])
    assert results_match([["2025-01-01", 5]], [["2025-01-01T00:00:00", 5]])
    assert not results_match([[0.0612]], [[0.07]])
    assert not results_match([[1], [2]], [[1]])


def test_wilson_interval():
    lo, hi = wilson(255, 300)
    assert 0.80 < lo < 0.85 < hi < 0.89
