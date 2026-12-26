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


# -- index advice (spec 058) -------------------------------------------------------------------

INDEX_TYPES = ("store.unused_index", "store.duplicate_index", "store.sequential_scans")


def _advice(schema: str, kind: str, **options: object) -> list[tuple[str, str]]:
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, **options))  # type: ignore[arg-type]
    return [(h.summary, h.next_step or "") for h in report.health if h.type == kind]


def _wait_for_index_scan(schema: str, index: str) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with psycopg.connect(URL, autocommit=True) as con:
            row = con.execute(
                "SELECT pg_stat_clear_snapshot(), coalesce(idx_scan, 0) FROM pg_stat_user_indexes "
                "WHERE schemaname = %s AND indexrelname = %s",
                (schema, index),
            ).fetchone()
        if row and row[1]:
            return
        time.sleep(0.2)
    raise AssertionError(f"no scan recorded for {schema}.{index}")


def test_an_index_without_scans_is_reported_until_it_is_used(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, note text)")
        con.execute(f"INSERT INTO {schema}.orders SELECT g, 'n' || g FROM generate_series(1, 2000) g")
        con.execute(f"CREATE INDEX orders_note_idx ON {schema}.orders (note)")
        con.execute(f"ANALYZE {schema}.orders")
    # A window the server's statistics cannot cover, however long it has been up; the exact
    # boundary is the unit test's.
    assert _advice(schema, "store.unused_index", unused_days=1_000_000) == []
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, unused_days=0))
    items = [h for h in report.health if h.type == "store.unused_index"]
    assert [(h.asset, h.summary.split(" was not used")[0]) for h in items] == [
        (f"{schema}.orders", f"Index orders_note_idx on {schema}.orders")
    ]
    assert (items[0].evidence or "").startswith("No index scans (idx_scan 0) in the ")
    assert (items[0].evidence or "").endswith(" kB.")
    assert (items[0].next_step or "").endswith(f'then: DROP INDEX "{schema}"."orders_note_idx";')

    with psycopg.connect(URL, autocommit=True) as con:
        con.execute("SET enable_seqscan = off")
        con.execute(f"SELECT * FROM {schema}.orders WHERE note = 'n7'").fetchall()
    _wait_for_index_scan(schema, "orders_note_idx")
    assert _advice(schema, "store.unused_index", unused_days=0) == []


def test_indexes_a_constraint_or_a_foreign_key_needs_are_not_called_unused(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.customers (id int PRIMARY KEY, email text UNIQUE)")
        con.execute(
            f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, customer_id int "
            f"REFERENCES {schema}.customers(id), slot int, note text, "
            f"EXCLUDE USING btree (slot WITH =))"
        )
        con.execute(f"CREATE INDEX orders_customer_idx ON {schema}.orders (customer_id) INCLUDE (note)")
        con.execute(f"CREATE UNIQUE INDEX orders_note_key ON {schema}.orders (note)")
        # The one index nothing needs; a partial index under the foreign key covers no key.
        con.execute(f"CREATE INDEX orders_partial ON {schema}.orders (customer_id) WHERE slot > 0")
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, unused_days=0))
    items = [h for h in report.health if h.type == "store.unused_index"]
    assert [h.summary.split(" on ")[0] for h in items] == ["Index orders_partial"]
    assert not [h for h in report.health if h.type == "store.missing_index"]


def test_two_indexes_with_one_definition_are_one_item(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, note text)")
        con.execute(f"CREATE INDEX a_note ON {schema}.orders (note)")
        con.execute(f"CREATE INDEX b_note ON {schema}.orders (note)")
        con.execute(f"CREATE INDEX c_lower ON {schema}.orders (lower(note))")
        con.execute(f"CREATE INDEX d_lower ON {schema}.orders (lower(note))")
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, unused_days=0))
    items = [h for h in report.health if h.type == "store.duplicate_index"]
    assert [(h.summary, h.next_step) for h in items] == [
        (
            f"{schema}.orders has 2 indexes with the same definition: a_note, b_note.",
            f'Keep a_note and drop b_note: DROP INDEX "{schema}"."b_note";',
        ),
        (
            f"{schema}.orders has 2 indexes with the same definition: c_lower, d_lower.",
            f'Keep c_lower and drop d_lower: DROP INDEX "{schema}"."d_lower";',
        ),
    ]
    assert items[0].evidence == "Each is a btree index on (note); together they take 16 kB."
    assert (items[1].evidence or "").startswith("Each is a btree index on (<expression>); ")
    # The index a duplicate item drops is not listed again as unused; the kept one is.
    unused = [h.summary.split(" on ")[0] for h in report.health if h.type == "store.unused_index"]
    assert unused == ["Index a_note", "Index c_lower"]


def test_indexes_that_differ_are_not_duplicates(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, a text, b text)")
        for name, definition in (
            ("plain", "(a)"),
            ("descending", "(a DESC)"),
            ("two", "(a, b)"),
            ("swapped", "(b, a)"),
            ("partial", "(a) WHERE b IS NOT NULL"),
            ("including", "(a) INCLUDE (b)"),
            ("pattern", "(a text_pattern_ops)"),
            ("collated", '(a COLLATE "C")'),
            ("hashed", "USING hash (a)"),
            ("lowered", "(lower(a))"),
            ("uppered", "(upper(a))"),
        ):
            con.execute(f"CREATE INDEX {name} ON {schema}.orders {definition}")
        # Two unique constraints on one column that treat NULLs differently are two rules.
        con.execute(f"ALTER TABLE {schema}.orders ADD CONSTRAINT b_once UNIQUE (b)")
        con.execute(f"ALTER TABLE {schema}.orders ADD CONSTRAINT b_once_nulls UNIQUE NULLS NOT DISTINCT (b)")
    assert _advice(schema, "store.duplicate_index") == []


def test_a_primary_key_and_a_unique_constraint_on_one_column(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        # Added afterwards: within one CREATE TABLE Postgres folds the two into one index.
        con.execute(f"CREATE TABLE {schema}.customers (id int PRIMARY KEY)")
        con.execute(f"ALTER TABLE {schema}.customers ADD CONSTRAINT again UNIQUE (id)")
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY)")
        con.execute(f"CREATE INDEX orders_id_idx ON {schema}.orders (id)")
        con.execute(f"CREATE TABLE {schema}.items (id int)")
        con.execute(f"CREATE UNIQUE INDEX items_one ON {schema}.items (id)")
        con.execute(f"ALTER TABLE {schema}.items ADD CONSTRAINT items_two UNIQUE (id)")
    assert _advice(schema, "store.duplicate_index") == [
        (
            f"{schema}.customers has 2 indexes with the same definition: again, customers_pkey.",
            "Two constraints enforce the same thing; drop one of the constraints (again, customers_pkey).",
        ),
        (
            f"{schema}.items has 2 indexes with the same definition: items_one, items_two.",
            "Each is unique or backs a constraint; drop the one no constraint and no ON CONFLICT "
            "clause names.",
        ),
        (
            f"{schema}.orders has 2 indexes with the same definition: orders_id_idx, orders_pkey.",
            f'Keep orders_pkey and drop orders_id_idx: DROP INDEX "{schema}"."orders_id_idx";',
        ),
    ]


def test_a_large_table_read_by_sequential_scans_is_reported(
    schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sahifa_core import health

    monkeypatch.setattr(health, "SEQ_SCAN_ROWS", 1000)
    monkeypatch.setattr(health, "SEQ_SCAN_MIN", 5)
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.events (id int, kind text)")
        con.execute(f"INSERT INTO {schema}.events SELECT g, 'k' || g % 7 FROM generate_series(1, 2000) g")
        con.execute(f"CREATE TABLE {schema}.small (id int)")
        con.execute(f"INSERT INTO {schema}.small SELECT g FROM generate_series(1, 10) g")
        # No ANALYZE here: it would set the live rows, and the insert's own count, which
        # Postgres reports a moment later, would be added on top.
        for _ in range(6):
            con.execute(f"SELECT count(*) FROM {schema}.events WHERE kind = 'k3'").fetchone()
            con.execute(f"SELECT count(*) FROM {schema}.small").fetchone()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with psycopg.connect(URL, autocommit=True) as con:
            row = con.execute(
                "SELECT pg_stat_clear_snapshot(), seq_scan, n_live_tup FROM pg_stat_user_tables "
                "WHERE schemaname = %s AND relname = 'events'",
                (schema,),
            ).fetchone()
        if row and row[1] >= 6 and row[2] >= 2000:
            break
        time.sleep(0.2)
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1))
    items = [h for h in report.health if h.type == "store.sequential_scans"]
    assert [h.asset for h in items] == [f"{schema}.events"]
    assert items[0].summary == (
        f"{schema}.events (2,000 rows) was read by 6 sequential scans and 0 index scans."
    )
    assert (items[0].evidence or "").startswith(
        "seq_scan 6, idx_scan 0, 2,000 rows read per sequential scan of about 2,000 live rows, in the "
    )
    assert (items[0].next_step or "").startswith("Find the queries that filter or join this table")


def test_a_failing_index_snapshot_keeps_the_unused_tables(
    schema: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from sahifa_core.connectors.postgres import PostgresConnector
    from sahifa_core.errors import SourceError

    with psycopg.connect(URL, autocommit=True) as con:
        # Without an index: Postgres counts an index build as one sequential scan.
        con.execute(f"CREATE TABLE {schema}.idle (id int, note text)")
    execute = PostgresConnector._execute

    def failing(self: PostgresConnector, sql: str):  # type: ignore[no-untyped-def]
        if "pg_stat_user_indexes" in sql:
            raise SourceError("permission denied for view pg_stat_user_indexes")
        return execute(self, sql)

    monkeypatch.setattr(PostgresConnector, "_execute", failing)
    with caplog.at_level("WARNING", logger="sahifa_core.health"):
        report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, unused_days=0))
    assert [h.asset for h in report.health if h.type == "store.unused_table"] == [f"{schema}.idle"]
    assert not [h for h in report.health if h.type in INDEX_TYPES]
    assert "health.index_facts_failed" in caplog.text
