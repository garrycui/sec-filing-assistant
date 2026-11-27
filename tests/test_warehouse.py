"""The SQL guard: what the model is allowed to ask the warehouse for.

These are the cases that were tried against the live warehouse once and must never
need trying again. Every one runs offline — `validate` and `scoped` are pure string
work, so this file costs nothing and is safe on every push.

The property being pinned is the same one the retrieval tool has: reaching another
company's rows is not discouraged, it is unexpressible. The model may name exactly
one relation, and that relation is defined as a tenant-filtered CTE.
"""

import pytest

from app.backend import warehouse

ANNUAL = (
    "SELECT fiscal_year, value FROM facts "
    "WHERE tag = 'NetIncomeLoss' AND fiscal_period = 'FY' ORDER BY fiscal_year DESC"
)


def test_a_plain_select_over_facts_is_allowed():
    assert warehouse.validate(ANNUAL).startswith("SELECT")


def test_the_tenant_filter_wraps_every_query():
    sql = warehouse.scoped(ANNUAL, "AAPL")

    assert sql.startswith("WITH facts AS (SELECT * FROM")
    assert warehouse.TABLE in sql
    # The tenant is a bound parameter, never interpolated text.
    assert "ticker = ?" in sql
    assert "AAPL" not in sql


def test_a_missing_limit_is_injected():
    assert f"LIMIT {warehouse.MAX_ROWS}" in warehouse.scoped(ANNUAL, "AAPL")


def test_the_models_own_limit_is_kept():
    sql = warehouse.scoped(f"{ANNUAL} LIMIT 3", "AAPL")

    assert "LIMIT 3" in sql
    assert f"LIMIT {warehouse.MAX_ROWS}" not in sql


def test_an_unscoped_run_is_refused():
    with pytest.raises(ValueError):
        warehouse.run(ANNUAL, "")


# Each of these was attempted against the live warehouse and rejected before it
# reached it. The name is the attack; the string is what the model would write.
HOSTILE = {
    "names the real table instead of the CTE": f"SELECT * FROM {warehouse.TABLE}",
    "reaches another tenant through a union": (
        f"SELECT value FROM facts UNION ALL SELECT value FROM {warehouse.TABLE} "
        "WHERE ticker = 'MSFT'"
    ),
    "joins the real table": f"SELECT a.value FROM facts a JOIN {warehouse.TABLE} b ON 1=1",
    "appends a second statement": f"SELECT 1 FROM facts; DROP TABLE {warehouse.TABLE}",
    "hides a second statement behind a line comment": (
        f"SELECT 1 FROM facts --\n; DELETE FROM {warehouse.TABLE}"
    ),
    "hides a second statement in a block comment": (
        f"SELECT 1 FROM facts /* harmless */; DELETE FROM {warehouse.TABLE}"
    ),
    "does not start with SELECT": f"DELETE FROM {warehouse.TABLE}",
    "writes through a CTE": (
        f"WITH x AS (SELECT 1) INSERT INTO {warehouse.TABLE} SELECT * FROM facts"
    ),
    "is empty": "   ",
    "is only a comment": "-- nothing here",
}


@pytest.mark.parametrize("attack", list(HOSTILE), ids=list(HOSTILE))
def test_hostile_queries_are_rejected(attack):
    with pytest.raises(warehouse.UnsafeQuery):
        warehouse.validate(HOSTILE[attack])


def test_rejections_say_what_rule_was_broken():
    """The model has to be able to correct itself, so the error names the rule."""
    with pytest.raises(warehouse.UnsafeQuery) as e:
        warehouse.validate(f"SELECT * FROM {warehouse.TABLE}")

    assert "facts" in str(e.value)
