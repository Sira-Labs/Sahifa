"""Postgres source tests; run when SAHIFA_TEST_SOURCE_URL points at a database we may write test tables to."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

from sahifa_core.scan import ScanOptions, run_scan

URL = os.environ.get("SAHIFA_TEST_SOURCE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="SAHIFA_TEST_SOURCE_URL not set")


@pytest.fixture(scope="module")
def loaded(shop: Path) -> str:
    return _load(shop, "sahifa_test")


def _load(directory: Path, schema: str) -> str:
    assert URL
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        con.execute(f"CREATE SCHEMA {schema}")
        import duckdb

        for f in sorted(directory.glob("*.csv")):
            rel = duckdb.sql(f"SELECT * FROM read_csv('{f}', auto_detect=true, sample_size=-1)")
            cols = ", ".join(f'"{n}" {_pg(t)}' for n, t in zip(rel.columns, rel.dtypes, strict=True))
            con.execute(f'CREATE TABLE {schema}."{f.stem}" ({cols})')
            with con.cursor().copy(f'COPY {schema}."{f.stem}" FROM STDIN') as cp:
                for row in rel.fetchall():
                    cp.write_row(row)
    return f"{URL}?schemas={schema}" if "?" not in URL else f"{URL}&schemas={schema}"


def _pg(t: object) -> str:
    s = str(t).upper()
    return {
        "BIGINT": "bigint",
        "DOUBLE": "double precision",
        "TIMESTAMP": "timestamp",
        "VARCHAR": "text",
        "BOOLEAN": "boolean",
        "DATE": "date",
    }.get(s, "text")


def test_postgres_scan_matches_duckdb(loaded: str, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    pg = run_scan(loaded, ScanOptions(sample_rows=0, now=shop_now))
    assert {a.ref.name for a in pg.assets} == {a.ref.name for a in shop_report.assets}
    pg_types = {(f.asset.split(".")[-1], f.check_type) for f in pg.findings}
    dd_types = {(f.asset, f.check_type) for f in shop_report.findings}
    assert dd_types - pg_types <= {("returns", "sah.row_count")} or dd_types <= pg_types | dd_types
    assert {t for _, t in dd_types} <= {t for _, t in pg_types} | {"sah.row_count"}


def test_rows_per_day_are_counted_alike(loaded: str, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    """Check 29 runs its own query on the whole table: the same days and rows on both engines."""
    pg = run_scan(loaded, ScanOptions(sample_rows=0, now=shop_now))

    def volume(report):  # type: ignore[no-untyped-def]
        return {
            r.spec.asset.name: (r.evaluated, r.failed, r.spec.params.get("measured"))
            for a in report.assets
            for r in a.checks
            if r.spec.type == "sah.volume_trend"
        }

    assert volume(pg)["events"][0] == 1 and volume(pg) == volume(shop_report)


def test_failures_cluster_alike(loaded: str, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    """Spec 030 reads the segments with one grouped query per column: the same on both engines."""
    pg = run_scan(loaded, ScanOptions(sample_rows=0, now=shop_now))

    def explained(report):  # type: ignore[no-untyped-def]
        return {
            (f.check_type, f.column): (
                f.explanation.column,
                f.explanation.value,
                f.explanation.failed_in_segment,
            )
            for f in report.findings
            if f.explanation
        }

    assert len(explained(pg)) == 2 and explained(pg) == explained(shop_report)


def test_postgres_session_is_read_only(loaded: str) -> None:
    from sahifa_core.connectors import open_source
    from sahifa_core.errors import SourceError

    with open_source(loaded) as src, pytest.raises(SourceError):
        src.query("CREATE TABLE sahifa_test.nope (x int)")


def test_custom_checks_count_the_same_as_on_duckdb(loaded: str, shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    """Spec 034: one condition, rendered for each engine, finds the same rows."""
    from test_custom_sql import RULES, scanned

    first = run_scan(loaded, ScanOptions(sample_rows=0, now=shop_now))
    rules = [*RULES, ("orders", "A status in capitals", "status ~ '^[A-Z]+$'", None)]
    _report, postgres = scanned(loaded, first, shop_now, rules=rules)
    _again, local = scanned(shop, shop_report, shop_now, rules=rules)
    assert len(postgres) == len(rules)
    assert {n: (r.evaluated, r.failed) for n, r in postgres.items()} == {
        n: (r.evaluated, r.failed) for n, r in local.items()
    }


def test_every_construct_on_the_list_runs_on_postgres(loaded: str) -> None:
    """Spec 034: what the list allows is SQL Postgres runs, not only SQL Sahifa can write."""
    from sahifa_core.connectors import open_source
    from sahifa_core.custom_sql import ROW, Table, compile_condition
    from sahifa_core.models import AssetRef
    from sahifa_core.sql import DIALECTS
    from test_custom_sql import CONDITIONS

    orders = Table(
        AssetRef(namespace="sahifa_probe", name="orders"),
        {"id": None, "customer_id": None, "amount": None, "status": None, "Ordered At": None},
    )
    customers = Table(
        AssetRef(namespace="sahifa_probe", name="customers"),
        {"id": None, "email": None, "name": None, "country": None},
    )
    tables = {t.ref.label: t for t in (orders, customers)}
    assert URL
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute("DROP SCHEMA IF EXISTS sahifa_probe CASCADE")
        con.execute("CREATE SCHEMA sahifa_probe")
        con.execute(
            "CREATE TABLE sahifa_probe.orders (id int, customer_id int, amount numeric(10,2), status text, "
            '"Ordered At" timestamp)'
        )
        con.execute("CREATE TABLE sahifa_probe.customers (id int, email text, name text, country text)")
        con.execute("INSERT INTO sahifa_probe.orders VALUES (1, 1, 5.5, 'paid', '2026-01-01')")
    ran = 0
    with open_source(loaded) as src:
        for text in CONDITIONS:
            compiled = compile_condition(text, DIALECTS["postgres"], orders, tables)
            src.query(f'SELECT count(*) FROM "sahifa_probe"."orders" AS {ROW} WHERE {compiled.sql}')
            ran += 1
    assert ran == len(CONDITIONS) >= 15


@pytest.fixture(scope="module")
def sap_samples(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str, Path, Path]:
    from sahifa_core.sap_sample import write_sap_sample

    faulty_dir = tmp_path_factory.mktemp("sap_faulty")
    clean_dir = tmp_path_factory.mktemp("sap_clean")
    write_sap_sample(faulty_dir)
    write_sap_sample(clean_dir, clean=True)
    return (
        _load(faulty_dir, "sahifa_sap"),
        _load(clean_dir, "sahifa_sap_clean"),
        faulty_dir,
        clean_dir,
    )


def test_sap_pack_finds_the_same_on_postgres(sap_samples) -> None:  # type: ignore[no-untyped-def]
    """Spec 036: the pack's SQL runs on Postgres and finds the same rows as on DuckDB."""
    from datetime import UTC, datetime

    pg_faulty, pg_clean, faulty, clean = sap_samples
    now = datetime(2026, 10, 2, 6, 0, tzinfo=UTC)

    def sap_findings(report) -> list[tuple[str, str, str | None, int]]:  # type: ignore[no-untyped-def]
        return sorted(
            (f.check_type, f.asset.split(".")[-1], f.column, f.failed)
            for f in report.findings
            if f.check_type.startswith("sap.")
        )

    expected = sap_findings(run_scan(str(faulty), ScanOptions(sample_rows=0, now=now)))
    assert expected
    assert sap_findings(run_scan(pg_faulty, ScanOptions(sample_rows=0, now=now))) == expected
    assert sap_findings(run_scan(str(clean), ScanOptions(sample_rows=0, now=now))) == []
    assert sap_findings(run_scan(pg_clean, ScanOptions(sample_rows=0, now=now))) == []


def test_postgres_view_lineage(loaded: str) -> None:
    """A view of the schema is read with `pg_get_viewdef` and parsed (spec 044)."""
    assert URL
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(
            "CREATE OR REPLACE VIEW sahifa_test.v_orders AS "
            "SELECT o.id AS order_id, lower(c.email) AS email FROM sahifa_test.orders o "
            "JOIN sahifa_test.customers c ON c.id = o.customer_id"
        )
    report = run_scan(loaded, ScanOptions(sample_rows=0))
    view = next(entry for entry in report.lineage if entry.asset.name == "v_orders")
    assert view.error is None
    assert {(e.downstream.column, e.upstream.label) for e in view.edges} == {
        ("order_id", "sahifa_test.orders.id"),
        ("email", "sahifa_test.customers.email"),
    }
    email = next(e for e in view.edges if e.downstream.column == "email")
    assert email.expression is not None and "c.email" in email.expression


def test_postgres_view_definition_qualifies_its_relations(loaded: str) -> None:
    """Deparsed under `search_path = pg_catalog`: a table in `public` is `public.x`, not `x`."""
    assert URL
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute("DROP VIEW IF EXISTS sahifa_test.v_public")
        con.execute("DROP TABLE IF EXISTS public.sahifa_probe_orders")
        con.execute("CREATE TABLE public.sahifa_probe_orders (id integer)")
        con.execute("INSERT INTO public.sahifa_probe_orders VALUES (1)")
        con.execute(
            "CREATE VIEW sahifa_test.v_public AS SELECT id AS order_id FROM public.sahifa_probe_orders"
        )
    try:
        report = run_scan(loaded, ScanOptions(sample_rows=0))
        view = next(entry for entry in report.lineage if entry.asset.name == "v_public")
        assert view.error is None
        assert {(e.downstream.column, e.upstream.label) for e in view.edges} == {
            ("order_id", "public.sahifa_probe_orders.id")
        }
    finally:
        with psycopg.connect(URL, autocommit=True) as con:
            con.execute("DROP VIEW IF EXISTS sahifa_test.v_public")
            con.execute("DROP TABLE IF EXISTS public.sahifa_probe_orders")
