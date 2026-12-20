"""Store health against a live Postgres source (spec 045): unused tables and missing indexes."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator

import psycopg
import pytest

from sahifa_core.scan import ScanOptions, run_scan

URL = os.environ.get("SAHIFA_TEST_SOURCE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="SAHIFA_TEST_SOURCE_URL not set")
SCHEMA = "sahifa_health_045"


def _url(schema: str) -> str:
    sep = "&" if "?" in str(URL) else "?"
    return f"{URL}{sep}schemas={schema}"


@pytest.fixture()
def schema() -> Iterator[str]:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        con.execute(f"CREATE SCHEMA {SCHEMA}")
    yield SCHEMA
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")


def _wait_for_reads(schema: str, table: str) -> None:
    """Postgres flushes statistics asynchronously; wait until the reads of a table show."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with psycopg.connect(URL, autocommit=True) as con:
            row = con.execute(
                "SELECT pg_stat_clear_snapshot(), coalesce(seq_scan, 0) + coalesce(idx_scan, 0) "
                "FROM pg_stat_user_tables WHERE schemaname = %s AND relname = %s",
                (schema, table),
            ).fetchone()
        if row and row[1]:
            return
        time.sleep(0.2)
    raise AssertionError(f"no reads recorded for {schema}.{table}")


def test_a_young_statistics_window_calls_no_table_unused(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.idle (id int PRIMARY KEY)")
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1))
    assert not [h for h in report.health if h.type == "store.unused_table"]


def test_a_table_without_reads_is_called_unused_until_the_scan_reads_it(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        # Without a primary key: Postgres counts an index build as one sequential scan.
        con.execute(f"CREATE TABLE {schema}.idle (id int)")
        con.execute(f"CREATE TABLE {schema}.busy (id int PRIMARY KEY)")
        con.execute(f"INSERT INTO {schema}.busy VALUES (1)")
        con.execute(f"SELECT count(*) FROM {schema}.busy").fetchone()
    _wait_for_reads(schema, "busy")
    options = ScanOptions(sample_rows=0, workers=1, unused_days=0)
    first = run_scan(_url(schema), options)
    items = [h for h in first.health if h.type == "store.unused_table"]
    assert [h.asset for h in items] == [f"{schema}.idle"]
    assert (items[0].evidence or "").startswith("No reads (seq_scan 0, idx_scan 0) in the ")
    assert " days of statistics since " in (items[0].evidence or "")
    assert (items[0].next_step or "").startswith("Confirm no scheduled query reads it")

    # The scan read the table itself; the snapshot of the next scan has seen that read.
    _wait_for_reads(schema, "idle")
    second = run_scan(_url(schema), options)
    assert not [h for h in second.health if h.type == "store.unused_table"]


def test_a_read_partitioned_table_is_not_called_unused(schema: str) -> None:
    """Postgres counts the reads of a partitioned table on its partitions (spec 045)."""
    with psycopg.connect(URL, autocommit=True) as con:
        for name in ("events", "cold"):
            con.execute(
                f"CREATE TABLE {schema}.{name} (id int NOT NULL, day date NOT NULL) PARTITION BY RANGE (day)"
            )
            con.execute(
                f"CREATE TABLE {schema}.{name}_2026 PARTITION OF {schema}.{name} "
                f"FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')"
            )
        con.execute(f"INSERT INTO {schema}.events VALUES (1, '2026-06-01')")
        con.execute(f"SELECT count(*) FROM {schema}.events").fetchone()
    _wait_for_reads(schema, "events_2026")
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, unused_days=0))
    items = [h for h in report.health if h.type == "store.unused_table"]
    assert [h.asset for h in items] == [f"{schema}.cold"]


def test_a_foreign_key_without_an_index_is_reported_until_it_has_one(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.customers (id int PRIMARY KEY)")
        con.execute(
            f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, customer_id int "
            f"REFERENCES {schema}.customers(id))"
        )
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1))
    items = [h for h in report.health if h.type == "store.missing_index"]
    assert [(h.asset, h.next_step) for h in items] == [
        (f"{schema}.orders", f'CREATE INDEX ON "{schema}"."orders" ("customer_id");')
    ]
    assert items[0].evidence == (
        f"Foreign key orders_customer_id_fkey on (customer_id) references {schema}.customers: "
        f"no index on {schema}.orders starts with these columns."
    )

    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f'CREATE INDEX orders_customer_idx ON {schema}.orders ("customer_id")')
    again = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1))
    assert not [h for h in again.health if h.type == "store.missing_index"]


def test_duplicate_tables_with_rows_in_another_order_are_found(schema: str) -> None:
    """The sample is a content hash of the row, not the first rows in physical order (spec 047)."""
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(
            f"CREATE TABLE {schema}.orders AS "
            "SELECT i AS id, 'p' || i AS place FROM generate_series(0, 399) i"
        )
        con.execute(f"CREATE TABLE {schema}.orders_copy AS SELECT * FROM {schema}.orders ORDER BY id DESC")
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1))
    items = [h for h in report.health if h.type == "store.duplicate_tables"]
    assert [h.asset for h in items] == [f"{schema}.orders"]
    assert items[0].summary == (
        f"{schema}.orders and {schema}.orders_copy overlap: an estimated 100.0 % of their rows are shared."
    )


def test_duplicate_tables_with_close_row_counts_are_still_found(schema: str) -> None:
    """A copy with one extra row still overlaps: the sample is not a per-table bucket (spec 047)."""
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(
            f"CREATE TABLE {schema}.orders AS "
            "SELECT i AS id, 'p' || i AS place FROM generate_series(0, 479) i"
        )
        con.execute(
            f"CREATE TABLE {schema}.orders_copy AS SELECT * FROM {schema}.orders UNION ALL SELECT 480, 'p480'"
        )
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1))
    items = [h for h in report.health if h.type == "store.duplicate_tables"]
    assert [h.asset for h in items] == [f"{schema}.orders"], report.health
    share = float(items[0].summary.split("an estimated ")[1].split(" %")[0])
    assert share >= 95.0, items[0].summary
