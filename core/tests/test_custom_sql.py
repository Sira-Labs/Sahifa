"""Custom checks (`sah.custom_sql`, spec 034): what a condition may hold, and how it scans."""

from __future__ import annotations

import time
from pathlib import Path

import duckdb
import pytest

from sahifa_core.custom_sql import (
    ROW,
    SHAPES,
    PersonalColumnError,
    Table,
    compile_condition,
    name_problem,
)
from sahifa_core.errors import UsageError
from sahifa_core.models import AssetRef, CheckSpec, CheckStatus, Dimension, Severity
from sahifa_core.scan import ScanOptions, run_scan
from sahifa_core.sql import DIALECTS

ORDERS = Table(
    ref=AssetRef(name="orders"),
    columns={"id": None, "customer_id": None, "amount": None, "status": None, "Ordered At": None},
)
CUSTOMERS = Table(
    ref=AssetRef(name="customers"),
    columns={"id": None, "email": "email", "name": None, "country": "iso_country"},
)
ARCHIVE = Table(ref=AssetRef(namespace="old", name="orders"), columns={"id": None})
TABLES = {t.ref.label: t for t in (ORDERS, CUSTOMERS, ARCHIVE)}
DUCK, PG = DIALECTS["duckdb"], DIALECTS["postgres"]


def sql(text: str, asset: Table = ORDERS, dialect=DUCK) -> str:  # type: ignore[no-untyped-def]
    return compile_condition(text, dialect, asset, TABLES).sql


def refused(text: str, asset: Table = ORDERS, dialect=DUCK) -> str:  # type: ignore[no-untyped-def]
    with pytest.raises(UsageError) as e:
        compile_condition(text, dialect, asset, TABLES)
    return str(e.value)


def test_a_condition_is_rendered_again_with_every_name_quoted() -> None:
    assert sql("amount < 0 and STATUS = 'paid'") == '"s"."amount" < 0 AND "s"."status" = \'paid\''
    assert sql('"Ordered At" is null') == '"s"."Ordered At" IS NULL'
    assert sql("s.amount > 1 -- trailing words") == '"s"."amount" > 1'
    assert sql("amount /* in between */ > 1") == '"s"."amount" > 1'
    assert sql("status = 'it''s'") == "\"s\".\"status\" = 'it''s'"


def test_each_engine_gets_its_own_spelling() -> None:
    assert sql("status ~ '^a'", dialect=PG) == '"s"."status" ~ \'^a\''
    assert "REGEXP_MATCHES" in sql("status ~ '^a'")
    assert sql("amount::text like '1%'", dialect=PG) == 'CAST("s"."amount" AS TEXT) LIKE \'1%\''


def test_another_table_of_the_source_is_read_through_its_asset() -> None:
    got = sql("not exists (select 1 from Customers c where c.id = customer_id)")
    assert got == 'NOT EXISTS(SELECT 1 FROM "customers" AS "t1" WHERE "t1"."id" = "s"."customer_id")'
    assert '"old"."orders" AS "t1"' in sql("id in (select o.id from old.orders o)")
    # Without an alias the table's own name qualifies its columns.
    assert '"t1"."id" = "s"."customer_id"' in sql(
        "exists (select 1 from customers where customers.id = s.customer_id)"
    )
    compiled = compile_condition(
        "exists (select 1 from customers c where c.id = customer_id) and amount > 0", DUCK, ORDERS, TABLES
    )
    assert compiled.columns == ["amount", "customer_id"] and compiled.tables == ["customers"]


def test_a_name_both_tables_have_stays_with_the_table_read_last() -> None:
    # `id` inside the brackets is the inner table's, as in SQL; the row under test is `s`.
    got = sql("exists (select 1 from customers c where id = s.customer_id)")
    assert 'WHERE "t1"."id" = "s"."customer_id"' in got
    assert (
        compile_condition("exists (select 1 from customers c where id = 1)", DUCK, ORDERS, TABLES).columns
        == []
    )


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("amount < 0; drop table orders", "one condition"),
        ("select * from orders", "not a statement"),
        ("drop table orders", "not"),
        ("delete from orders", "not a statement"),
        ("copy orders to '/tmp/x.csv'", "not"),
        ("attach '/tmp/x.db' as x", "not"),
        ("read_text('/etc/passwd') is not null", "the function read_text is not on the list"),
        ("exists (select 1 from read_csv('/etc/passwd'))", "a table is named by its name"),
        ("exists (select 1 from '/etc/passwd')", "no table"),
        ('exists (select 1 from "/data/other.parquet")', "no table"),
        ("exists (select 1 from information_schema.tables)", "no table"),
        ("exists (select 1 from pg_catalog.pg_shadow)", "no table"),
        ("exists (select 1 from somewhere.other.orders)", "may not use"),
        ("exists (select 1 from generate_series(1, 1000000000))", "a table is named by its name"),
        ("pg_sleep(100) is null", "the function pg_sleep is not on the list"),
        ("current_setting('data_directory') = 'x'", "not on the list"),
        ("getenv('HOME') = 'x'", "not on the list"),
        ("query_to_xml('select 1', true, true, '') is null", "not on the list"),
        ("amount = $1", "not on the list"),
        ("amount = ?", "not on the list"),
        ("amount > (select 1 union select 2)", "not on the list"),
        ("exists (with t as (select 1) select 1 from t)", "may not use (with)"),
        ("exists (select 1 from customers for update)", "may not use (locks)"),
        ("exists (select 1 from customers limit 1)", "may not use (limit)"),
        ("exists (select 1 from customers order by 1)", "may not use (order)"),
        ("exists (select 1 into x from customers)", "may not use (into)"),
        ("exists (select 1 from customers tablesample (10 percent))", "not"),
        ("exists (select * from customers)", "count(*)"),
        ("row_number() over () = 1", "not on the list"),
        ("sum(amount) over () > 1", "not on the list"),
        ("amount::regclass is null", "a condition may"),
        ("cast(amount as json) is null", "type"),
        ("amount = [1, 2]", "not on the list"),
        ("amount = {'a': 1}", "not on the list"),
        ("status = e'\\x41'", "not"),
        ("orders.amount > 1", "names no table"),
        ("x.amount > 1", "names no table"),
        ("nope > 1", "orders has no column nope"),
        ('"AMOUNT" > 1', "orders has no column AMOUNT"),
        ("exists (select 1 from nowhere)", "no table nowhere"),
        ("extract(nonsense from amount) > 1", "not"),
        ("amount > 1 and " + " and ".join(["s.id > 1"] * 150), "too long"),
        ("status = '" + "x" * 2000 + "'", "longer than"),
        ("status = 'a\x00b'", "NUL"),
        ("(((((", "not SQL Sahifa can read (line 1, column"),
        ("replace(status, 'a', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa') = 'x'", "REPLACE is not on the list"),
        ("sum(amount) > 0", "may only stand in a SELECT in brackets"),
        ("count(*) > 0", "may only stand in a SELECT in brackets"),
        ("amount = 1e", "not"),
        ("exists (select 1 from customers c join orders o on true where id = 1)", "more than one table read"),
        ("exists (select 1 from customers " + "a" * 64 + ")", "at most 63 characters"),
    ],
)
def test_what_is_not_on_the_list_is_refused(text: str, reason: str) -> None:
    for dialect in (DUCK, PG):
        assert reason in refused(text, dialect=dialect), dialect.name


def test_a_table_two_schemas_have_needs_its_schema() -> None:
    tables = {
        "orders": ORDERS,
        "old.customers": Table(AssetRef(namespace="old", name="customers"), {"id": None}),
        "new.customers": Table(AssetRef(namespace="new", name="customers"), {"id": None}),
    }
    with pytest.raises(UsageError, match="more than one table is called customers"):
        compile_condition("exists (select 1 from customers)", DUCK, ORDERS, tables)
    assert (
        '"new"."customers"'
        in compile_condition("exists (select 1 from new.customers)", DUCK, ORDERS, tables).sql
    )
    # A bare name is the table next to the one under test.
    assert (
        '"old"."orders" AS "t1"'
        in compile_condition(
            "exists (select 1 from orders where orders.id = s.id)", DUCK, ARCHIVE, TABLES
        ).sql
    )


def test_a_personal_column_is_not_compared_with_a_fixed_value() -> None:
    for text in (
        "email = 'ada@example.org'",
        "lower(email) like 'ada%'",
        "email in ('a', 'b')",
        "email ~ '^ada'",
        "substring(email, 1, 3) = 'ada'",
        "coalesce(email, '') = 'x'",
        "case email when 'x' then true else false end",
        "email between 'a' and 'b'",
        "email = 5",
    ):
        with pytest.raises(PersonalColumnError, match="email holds personal data"):
            compile_condition(text, DUCK, CUSTOMERS, TABLES)
    # The same through another table.
    with pytest.raises(PersonalColumnError):
        compile_condition("exists (select 1 from customers c where c.email = 'x')", DUCK, ORDERS, TABLES)


def test_a_fixed_value_cannot_hide_in_what_looks_allowed() -> None:
    """Review of PR 93: forms that passed a rule which only looked for a comparison."""
    for text in (
        "nullif(email, 'ada@example.org') is null",
        "starts_with(email, 'ada@')",
        "length(trim(both 'a' from email)) = 0",
        "length(nullif(email, 'ada@example.org')) is null",
        "email = cast(current_date as text)",
        "email = (select 'ada@example.org')",
        "email in (select 'ada@example.org')",
        "email in (select c.name from customers c where c.id = 1) and email = 'x'",
        "email is not distinct from 'ada@example.org'",
        "email || '' = name || 'x'",
        "(email, name) in (select c.email, c.name from customers c)",
        "email is true",
    ):
        with pytest.raises(PersonalColumnError):
            compile_condition(text, DUCK, CUSTOMERS, TABLES)
    for text in (
        "(select c.email from customers c where c.id = s.customer_id) = 'ada@example.org'",
        "'ada@example.org' in (select c.email from customers c)",
        "exists (select 1 from customers c where starts_with(c.email, 'ada'))",
        "(select max(c.email) from customers c) = 'x'",
        "(select count(*) from customers c where nullif(c.email, 'a') is null) > 0",
    ):
        with pytest.raises(PersonalColumnError):
            compile_condition(text, DUCK, ORDERS, TABLES)
    # A column of the same name in a table where it is not personal data is not held back.
    plain = TABLES | {"leads": Table(AssetRef(name="leads"), {"id": None, "email": None})}
    compile_condition("exists (select 1 from leads l where l.email = 'x')", DUCK, ORDERS, plain)


def test_names_are_bound_select_by_select() -> None:
    # The same alias in two SELECTs is two tables.
    got = sql(
        "exists (select 1 from customers c where c.email is null) "
        "and exists (select 1 from orders c where c.amount > 0)"
    )
    assert '"customers" AS "t1" WHERE "t1"."email"' in got and '"orders" AS "t2" WHERE "t2"."amount"' in got
    # An alias of another SELECT is not known here.
    assert "names no table" in refused(
        "exists (select 1 from customers c) and exists (select 1 from orders o where c.id = o.id)"
    )
    # A SELECT inside a SELECT sees the tables around it.
    sql(
        "exists (select 1 from customers c where exists "
        "(select 1 from orders o where o.customer_id = c.id and o.amount > s.amount))"
    )
    assert "row under test" in refused("exists (select 1 from customers s where s.id = 1)")
    assert "two tables of one SELECT" in refused("exists (select 1 from customers c join orders c on true)")
    assert "may not stand after FROM" in refused("exists (select 1 from (select 1))")


def test_a_typed_alias_is_never_written_and_cannot_stand_for_another_table() -> None:
    """Review of PR 93. DuckDB compares quoted names without regard to capitals and Postgres
    cuts them at 63 bytes: a typed alias checked as one table could be bound as another, and a
    personal column be compared with a fixed value under a harmless name."""
    products = Table(AssetRef(name="products"), {"id": None, "email": None})
    tables = TABLES | {"products": products}
    for text, asset in (
        ("exists (select 1 from customers \"S\" where s.email = 'ada@example.org')", products),
        ("exists (select 1 from customers \"S\" where starts_with(s.email, 'ada'))", products),
        (
            'exists (select 1 from products "C" where exists '
            "(select 1 from customers c where \"C\".email = 'ada@example.org'))",
            ORDERS,
        ),
    ):
        with pytest.raises(UsageError):
            compile_condition(text, DUCK, asset, tables)
    # The aliases written are Sahifa's own, one per table read, whatever was typed.
    got = compile_condition(
        'exists (select 1 from products "P" where exists (select 1 from customers p where p.id = "P".id))',
        PG,
        ORDERS,
        tables,
    ).sql
    assert got == (
        'EXISTS(SELECT 1 FROM "products" AS "t1" WHERE EXISTS('
        'SELECT 1 FROM "customers" AS "t2" WHERE "t2"."id" = "t2"."id"))'
    )


def test_try_cast_is_for_duckdb_only() -> None:
    sql("try_cast(status as integer) is null")
    assert "TRY_CAST is not available" in refused("try_cast(status as integer) is null", dialect=PG)


def test_tables_are_joined_with_on_not_using() -> None:
    assert "may not use (using)" in refused("exists (select 1 from orders o join customers c using (id))")
    sql("exists (select 1 from orders o join customers c on c.id = o.customer_id where o.id = s.id)")


def test_a_personal_column_may_be_tested_measured_and_compared_with_columns() -> None:
    for text in (
        "email is null",
        "email is not null and length(email) < 6",
        "email = name",
        "lower(email) <> email",
        "exists (select 1 from customers c where c.email = s.email and c.id <> s.id)",
        "country = 'FR' and email is null",
        "(email) is not null and lower(email) = lower(name)",
        "email in (select c.email from customers c where c.id <> s.id)",
        "exists (select c.email from customers c group by c.email having count(c.email) > 1)",
        "(select count(distinct c.email) from customers c) > 1",
    ):
        compile_condition(text, DUCK, CUSTOMERS, TABLES)


# One condition per group of constructs on the list; run on DuckDB here and on Postgres in
# `test_postgres.py`.
CONDITIONS = [
    "amount < 0 or not amount >= 1 or amount <= 2 or amount <> 3 or amount != 4 or -amount > 5",
    "status in ('a', 'b') or status not in ('c') or status is not null or status is null",
    "amount between 1 and 2 or status like 'a%' or status ilike 'b%' or status not like 'c!%' escape '!'",
    "amount is distinct from id or amount is not distinct from id",
    "case when amount > 1 then true else false end or case status when 'x' then true else false end",
    "abs(amount) + round(amount, 1) - floor(amount) * ceil(amount) / 2 % 3 > greatest(id, 1)",
    "least(id, 1) > 0",
    "(amount > 1 or id > 1) and not (status = 'x')",
    "sign(amount) = 1 or (amount, id) in (select c.id, c.id from customers c)",
    "length(trim(status)) > 3 or lower(status) = upper(status)",
    "coalesce(status, 'x') = nullif(status, '')",
    "substring(status, 1, 2) = 'ab' or left(status, 1) = right(status, 1)",
    "status || 'x' = concat(status, 'y') or position('a' in status) > 0 or starts_with(status, 'p')",
    "ltrim(status) = rtrim(status) or trim(both 'x' from status) = 'y'",
    "cast(amount as text) = '5'",
    "cast(status as varchar(5)) = 'x'",
    'cast(amount as decimal(10, 2)) > 1.5 or cast("Ordered At" as date) < current_date',
    '"Ordered At" < current_timestamp - interval \'30 days\' or extract(year from "Ordered At") > 2020',
    "date_trunc('month', \"Ordered At\") = date_trunc('month', current_date)",
    "status ~ '^p'",
    "not exists (select 1 from customers c where c.id = customer_id)",
    "exists (select distinct c.id from customers c left join orders o on o.customer_id = c.id "
    "where c.id = s.customer_id group by c.id having count(*) > 1 and sum(o.amount) > 0 "
    "and min(o.amount) < max(o.amount) and avg(o.amount) > 0 and count(distinct o.id) > 1)",
    "amount > (select count(*) from customers c where c.id = s.customer_id)",
    "id in (select o.id from orders o join customers c on c.id = o.customer_id)",
]


# What only DuckDB has, with the reason Postgres is given.
DUCKDB_ONLY = {
    "try_cast(status as integer) is null": "TRY_CAST is not available on this source",
    "regexp_matches(status, 'd$')": "the function regexp_matches is not on the list",
}


def test_every_construct_on_the_list_survives_both_engines() -> None:
    """What the list allows is written back as SQL the engine reads (DuckDB runs it here)."""
    con = duckdb.connect()
    con.execute(
        'CREATE TABLE "orders" (id INT, customer_id INT, amount DECIMAL(10,2), status TEXT, '
        '"Ordered At" TIMESTAMP)'
    )
    con.execute('CREATE TABLE "customers" (id INT, email TEXT, name TEXT, country TEXT)')
    con.execute("INSERT INTO orders VALUES (1, 1, 5.5, 'paid', TIMESTAMP '2026-01-01 00:00:00')")
    conditions = [*CONDITIONS, *DUCKDB_ONLY]
    seen: set[type] = set()
    for text in conditions:
        import sqlglot

        seen |= {type(n) for n in sqlglot.parse_one(text, read="duckdb").walk()}
        got = sql(text)
        con.execute(f'SELECT count(*) FROM "orders" AS {ROW} WHERE {got}').fetchall()
        if text in DUCKDB_ONLY:
            assert DUCKDB_ONLY[text] in refused(text, dialect=PG)
        else:
            sql(text, dialect=PG)
    # The list holds nothing the conditions above do not exercise (an entry is a promise).
    untested = {t.__name__ for t in SHAPES} - {t.__name__ for t in seen}
    assert untested <= {"RegexpILike"}, untested


def test_a_name_is_one_line_of_text() -> None:
    assert name_problem("Paid orders have a payment") is None
    for bad in (
        "",
        "  ",
        " lead",
        "trail ",
        "two\nlines",
        "x" * 81,
        None,
        5,
        "a\u2028b",
        "a\u0085b",
        "a\u202eb",
    ):
        assert name_problem(bad) is not None


# --- scans ----------------------------------------------------------------------------------


def custom(
    asset: AssetRef, name: str, condition: str, column: str | None = None, **more: object
) -> CheckSpec:
    return CheckSpec(
        id=f"sah.custom_sql:{asset.label}:{name}",
        type="sah.custom_sql",
        asset=asset,
        column=column,
        params={"name": name, "sql": condition},
        dimension=Dimension.CONSISTENCY,
        severity=Severity.HIGH,
        kind="rule",
        status=CheckStatus.ACTIVE,
        origin="manual",
        **more,  # type: ignore[arg-type]
    )


RULES = [
    (
        "orders",
        "Orders belong to a customer",
        "customer_id is not null and not exists (select 1 from customers c where c.id = customer_id)",
        None,
    ),
    ("orders", "Shipped after ordered", "shipped_at < ordered_at", "status"),
    ("customers", "An address to write to", "email is null or length(email) < 6", "email"),
]


def scanned(source: str | Path, report, now, sample: int = 0, rules=RULES):  # type: ignore[no-untyped-def]
    refs = {a.ref.name: a.ref for a in report.assets}
    saved: dict[str, list[CheckSpec]] = {}
    for table, name, condition, column in rules:
        saved.setdefault(refs[table].label, []).append(custom(refs[table], name, condition, column))
    again = run_scan(str(source), ScanOptions(sample_rows=sample, now=now), saved=saved)
    results = {
        r.spec.params["name"]: r for a in again.assets for r in a.checks if r.spec.type == "sah.custom_sql"
    }
    return again, results


def test_custom_checks_fire_on_the_faulty_shop(shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    report, results = scanned(shop, shop_report, shop_now)
    assert set(results) == {name for _t, name, _c, _col in RULES}
    orphans = results["Orders belong to a customer"]
    assert orphans.failed > 0 and not orphans.passed and orphans.evaluated == orphans.population
    assert "fail the custom rule “Orders belong to a customer”" in orphans.summary
    assert orphans.sql and '"customers" AS "t1"' in orphans.sql and orphans.next_step
    # It scores and is a finding like a generated check.
    finding = next(f for f in report.findings if f.check_id == orphans.spec.id)
    assert finding.severity == Severity.HIGH and finding.dimension == Dimension.CONSISTENCY
    # Examples come from the column the rule names, masked when it is personal.
    mail = results["An address to write to"]
    assert mail.failed > 0 and mail.examples and all(e.masked for e in mail.examples)
    # The generated foreign-key check counts the same orphans.
    declared = next(
        r
        for a in report.assets
        for r in a.checks
        if r.spec.type == "sah.foreign_key"
        and r.spec.asset.name == "orders"
        and r.spec.column == "customer_id"
    )
    assert declared.failed == orphans.failed


def test_custom_checks_are_silent_on_the_clean_shop(clean_shop, clean_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    report, results = scanned(clean_shop, clean_report, shop_now)
    assert len(results) == len(RULES)
    assert all(r.failed == 0 and r.passed for r in results.values())
    assert not [f for f in report.findings if f.check_id.startswith("sah.custom_sql")]
    assert report.score.overall == clean_report.score.overall


def test_a_sampled_count_is_scaled_to_the_table(shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    _report, results = scanned(shop, shop_report, shop_now, sample=500)
    orphans = results["Orders belong to a customer"]
    assert orphans.evaluated == 500 and orphans.population > 500


def test_a_custom_finding_says_where_its_rows_cluster(tmp_path, shop_now) -> None:  # type: ignore[no-untyped-def]
    rows = ["id,region,amount"] + [
        f"{i},{'north' if i % 4 else 'south'},{-1 if i % 4 == 0 and i % 8 else 5}" for i in range(400)
    ]
    (tmp_path / "sales.csv").write_text("\n".join(rows) + "\n")
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now))
    _report, results = scanned(
        tmp_path, first, shop_now, rules=[("sales", "No negative amounts", "amount < 0", "amount")]
    )
    explanation = results["No negative amounts"].explanation
    assert explanation is not None and explanation.column == "region" and explanation.value == "south"


def test_a_condition_that_cannot_run_costs_only_itself(shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    rules = [
        ("orders", "text against a number", "status > 5", None),
        ("orders", "a function off the list", "read_text('/etc/passwd') is not null", None),
        ("orders", "a column that is gone", "nope > 1", None),
        ("orders", "a table that is gone", "exists (select 1 from payments)", None),
        ("orders", "still fine", "amount < 0", None),
        ("customers", "a fixed value on personal data", "email = 'ada@example.org'", None),
    ]
    report, results = scanned(shop, shop_report, shop_now, rules=rules)
    assert set(results) == {"still fine"}
    reasons = {
        u.spec.params["name"]: u.reason
        for a in report.assets
        for u in a.unevaluated
        if u.spec.type == "sah.custom_sql"
    }
    assert reasons == {
        "text against a number": "cannot_run",
        "a function off the list": "cannot_run",
        "a column that is gone": "cannot_run",
        "a table that is gone": "cannot_run",
        "a fixed value on personal data": "personal_column",
    }
    before = {r.spec.id: (r.evaluated, r.failed) for a in shop_report.assets for r in a.checks}
    after = {r.spec.id: (r.evaluated, r.failed) for a in report.assets for r in a.checks}
    assert {k: v for k, v in after.items() if k in before} == before
    assert all(a.error is None for a in report.assets)


def test_the_stored_text_never_reaches_the_source(shop, shop_report, shop_now, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from sahifa_core.connectors.duckdb import DuckDBConnector

    sent: list[str] = []
    execute = DuckDBConnector._execute

    def recording(self, statement):  # type: ignore[no-untyped-def]
        sent.append(statement)
        return execute(self, statement)

    monkeypatch.setattr(DuckDBConnector, "_execute", recording)
    marker = "amount   <   0   /* typed by a person */"
    scanned(shop, shop_report, shop_now, rules=[("orders", "marker", marker, None)])
    assert any('"s"."amount" < 0' in s for s in sent)
    assert not any("typed by a person" in s or "amount   <" in s for s in sent)


def test_a_condition_that_runs_too_long_is_stopped_on_files_too(shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    """DuckDB has no statement timeout of its own; a table with a custom rule gets one."""
    heavy = (
        "exists (select 1 from orders a cross join orders b cross join orders c cross join orders d "
        "where a.id + b.id + c.id + d.id = s.id - 1000000000)"
    )
    refs = {a.ref.name: a.ref for a in shop_report.assets}
    saved = {
        refs["orders"].label: [
            custom(refs["orders"], "never ends", heavy),
            custom(refs["orders"], "fine", "amount < 0"),
        ]
    }
    started = time.monotonic()
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now, statement_timeout_s=1), saved=saved)
    assert time.monotonic() - started < 60
    orders = next(a for a in report.assets if a.ref.name == "orders")
    assert orders.error is None
    assert {u.spec.params["name"]: u.reason for u in orders.unevaluated} == {"never ends": "cannot_run"}
    kept = {r.spec.id for r in orders.checks}
    assert f"sah.custom_sql:{refs['orders'].label}:fine" in kept
    before = next(a for a in shop_report.assets if a.ref.name == "orders")
    assert {r.spec.id for r in before.checks} <= kept
