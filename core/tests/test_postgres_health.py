"""Store health against a live Postgres source (spec 045): unused tables and missing indexes."""

from __future__ import annotations

import os
import re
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

INDEX_TYPES = ("store.unused_index", "store.duplicate_index")


def _items(schema: str, kind: str, **options: object) -> list[tuple[str, str, str]]:
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, **options))  # type: ignore[arg-type]
    return [(h.summary, h.evidence or "", h.next_step or "") for h in report.health if h.type == kind]


def _names(schema: str, kind: str, **options: object) -> list[str]:
    """The index names an item's summary leads with (unused) or lists (duplicates)."""
    out = []
    for summary, _, _ in _items(schema, kind, **options):
        if kind == "store.unused_index":
            out.append(summary.removeprefix("Index ").split(" on ")[0])
        else:
            out.append(summary.split("definition: ")[1].rstrip("."))
    return out


def _wait_for_index_scans(schema: str, index: str, at_least: int = 1) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with psycopg.connect(URL, autocommit=True) as con:
            row = con.execute(
                "SELECT pg_stat_clear_snapshot(), coalesce(idx_scan, 0) FROM pg_stat_user_indexes "
                "WHERE schemaname = %s AND indexrelname = %s",
                (schema, index),
            ).fetchone()
        if row and row[1] >= at_least:
            return
        time.sleep(0.2)
    raise AssertionError(f"fewer than {at_least} scans recorded for {schema}.{index}")


def _use(schema: str, index: str, sql: str, times: int = 1) -> None:
    """Run a query that can only be answered through an index, and wait until its scans show."""
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute("SET enable_seqscan = off")
        con.execute("SET enable_bitmapscan = off")
        for _ in range(times):
            con.execute(sql).fetchall()
    _wait_for_index_scans(schema, index, times)


def test_an_index_without_scans_is_reported_until_it_is_used(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, note text)")
        con.execute(f"INSERT INTO {schema}.orders SELECT g, 'n' || g FROM generate_series(1, 2000) g")
        con.execute(f"CREATE INDEX orders_note_idx ON {schema}.orders (note)")
        con.execute(f"ANALYZE {schema}.orders")
    # A window the server's statistics cannot cover, however long it has been up; the exact
    # boundary is the unit test's.
    assert _items(schema, "store.unused_index", unused_days=1_000_000) == []
    ((summary, evidence, next_step),) = _items(schema, "store.unused_index", unused_days=0)
    assert summary.startswith(f"Index orders_note_idx on {schema}.orders was not used in the ")
    assert evidence.startswith("No index scans (idx_scan 0) in the ")
    assert evidence.endswith(" kB.") and "; the index takes " in evidence
    assert next_step.endswith(f'then: DROP INDEX "{schema}"."orders_note_idx";')

    _use(schema, "orders_note_idx", f"SELECT * FROM {schema}.orders WHERE note = 'n7'")
    assert _items(schema, "store.unused_index", unused_days=0) == []


def test_indexes_something_else_needs_are_not_called_unused(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.customers (id int PRIMARY KEY, email text UNIQUE)")
        con.execute(
            f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, customer_id int "
            f"REFERENCES {schema}.customers(id), slot int, note text, day date, "
            f"EXCLUDE USING btree (slot WITH =))"
        )
        con.execute(f"CREATE INDEX orders_customer_idx ON {schema}.orders (customer_id) INCLUDE (note)")
        con.execute(f"CREATE UNIQUE INDEX orders_note_key ON {schema}.orders (note)")
        con.execute(f"CREATE INDEX orders_day_idx ON {schema}.orders (day)")
        con.execute(f"ALTER TABLE {schema}.orders CLUSTER ON orders_day_idx")
        # The one index nothing needs; a partial index under the foreign key covers no key.
        con.execute(f"CREATE INDEX orders_partial ON {schema}.orders (customer_id) WHERE slot > 0")
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, unused_days=0))
    items = [h for h in report.health if h.type == "store.unused_index"]
    assert [h.summary.split(" on ")[0] for h in items] == ["Index orders_partial"]
    assert not [h for h in report.health if h.type == "store.missing_index"]


def test_duplicate_indexes_are_one_item_and_the_used_one_is_kept(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, note text)")
        con.execute(f"INSERT INTO {schema}.orders SELECT g, 'n' || g FROM generate_series(1, 2000) g")
        con.execute(f"CREATE INDEX a_note ON {schema}.orders (note)")
        con.execute(f"CREATE INDEX b_note ON {schema}.orders (note)")
        con.execute(f"CREATE INDEX c_lower ON {schema}.orders (lower(note))")
        con.execute(f"CREATE INDEX d_lower ON {schema}.orders (lower(note))")
        con.execute(f"ANALYZE {schema}.orders")
    items = _items(schema, "store.duplicate_index", unused_days=0)
    assert [(summary, step) for summary, _, step in items] == [
        (
            f"{schema}.orders has 2 indexes with the same definition: a_note, b_note.",
            f'Keep a_note and drop b_note: DROP INDEX "{schema}"."b_note";',
        ),
        (
            f"{schema}.orders has 2 indexes with the same definition: c_lower, d_lower.",
            f'Keep c_lower and drop d_lower: DROP INDEX "{schema}"."d_lower";',
        ),
    ]
    assert re.fullmatch(
        r"Each is a btree index on \(note\); together they take \d+ kB\. "
        r"Index scans so far: a_note 0, b_note 0\.",
        items[0][1],
    )
    assert items[1][1].startswith("Each is a btree index on (<expression>); together they take ")
    # The members of a duplicate group are that item's business: none is listed as unused,
    # or the two items together would say to drop both.
    assert _names(schema, "store.unused_index", unused_days=0) == []

    # Postgres uses one of two equal indexes, here the newer one. That one is kept.
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute("SET enable_seqscan = off")
        con.execute("SET enable_bitmapscan = off")
        for g in range(5):
            con.execute(f"SELECT * FROM {schema}.orders WHERE note = 'n{g}'").fetchall()
    deadline = time.monotonic() + 10
    used: dict[str, int] = {}
    while time.monotonic() < deadline and sum(used.values()) < 5:
        with psycopg.connect(URL, autocommit=True) as con:
            con.execute("SELECT pg_stat_clear_snapshot()")
            used = dict(
                con.execute(
                    "SELECT indexrelname, idx_scan FROM pg_stat_user_indexes WHERE schemaname = %s "
                    "AND indexrelname IN ('a_note', 'b_note')",
                    (schema,),
                ).fetchall()
            )
        time.sleep(0.2)
    assert sum(used.values()) == 5 and 0 in used.values(), used
    busy = max(used, key=lambda name: used[name])
    idle = min(used, key=lambda name: used[name])
    first = _items(schema, "store.duplicate_index", unused_days=0)[0]
    assert first[1].endswith(f"Index scans so far: a_note {used['a_note']}, b_note {used['b_note']}.")
    assert first[2] == f'Keep {busy} and drop {idle}: DROP INDEX "{schema}"."{idle}";'


def test_indexes_that_differ_are_not_duplicates(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(
            f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, a text, b text, r int4range, words tsvector)"
        )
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
            # Storage and operator-class parameters change what an index costs and holds.
            ("packed", "(a) WITH (fillfactor = 50)"),
            ("coarse", "USING brin (id) WITH (pages_per_range = 128)"),
            ("fine", "USING brin (id) WITH (pages_per_range = 1)"),
            ("short_signature", "USING gist (words tsvector_ops (siglen = 8))"),
            ("long_signature", "USING gist (words tsvector_ops (siglen = 200))"),
        ):
            con.execute(f"CREATE INDEX {name} ON {schema}.orders {definition}")
        # Two unique constraints on one column that treat NULLs differently are two rules,
        con.execute(f"ALTER TABLE {schema}.orders ADD CONSTRAINT b_once UNIQUE (b)")
        con.execute(f"ALTER TABLE {schema}.orders ADD CONSTRAINT b_once_nulls UNIQUE NULLS NOT DISTINCT (b)")
        # as are a deferred and an immediate one,
        con.execute(f"ALTER TABLE {schema}.orders ADD CONSTRAINT id_late UNIQUE (id) DEFERRABLE")
        # and two exclusion constraints with different operators.
        con.execute(f"ALTER TABLE {schema}.orders ADD CONSTRAINT no_overlap EXCLUDE USING gist (r WITH &&)")
        con.execute(f"ALTER TABLE {schema}.orders ADD CONSTRAINT no_equal EXCLUDE USING gist (r WITH =)")
    assert _names(schema, "store.duplicate_index") == []


def test_duplicates_among_constraints_unique_and_clustered_indexes(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        # Added afterwards: within one CREATE TABLE Postgres folds the two into one index.
        con.execute(f"CREATE TABLE {schema}.customers (id int PRIMARY KEY)")
        con.execute(f"ALTER TABLE {schema}.customers ADD CONSTRAINT again UNIQUE (id)")
        con.execute(f"ALTER TABLE {schema}.customers ADD CONSTRAINT third UNIQUE (id)")
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY)")
        con.execute(f"CREATE INDEX orders_id_idx ON {schema}.orders (id)")
        con.execute(f"CREATE TABLE {schema}.items (id int)")
        con.execute(f"CREATE UNIQUE INDEX items_one ON {schema}.items (id)")
        con.execute(f"ALTER TABLE {schema}.items ADD CONSTRAINT items_two UNIQUE (id)")
        con.execute(f"CREATE TABLE {schema}.days (day date)")
        con.execute(f"CREATE INDEX days_a ON {schema}.days (day)")
        con.execute(f"CREATE INDEX days_b ON {schema}.days (day)")
        con.execute(f"ALTER TABLE {schema}.days CLUSTER ON days_b")
    found = {summary.split(" has ")[0]: step for summary, _, step in _items(schema, "store.duplicate_index")}
    assert found == {
        f"{schema}.customers": "These constraints enforce the same thing (again, customers_pkey, third); "
        "drop all but one, keeping one a foreign key references.",
        f"{schema}.days": f'Keep days_b and drop days_a: DROP INDEX "{schema}"."days_a";',
        f"{schema}.items": "Each is unique, clustered or under a constraint; drop the one no "
        "constraint, no ON CONFLICT clause and no CLUSTER names.",
        f"{schema}.orders": "Keep orders_pkey and drop orders_id_idx: "
        f'DROP INDEX "{schema}"."orders_id_idx";',
    }
    # Every statement a next step gives runs.
    with psycopg.connect(URL) as con:
        for step in found.values():
            if "DROP INDEX" in step:
                con.execute(step.split(": ", 1)[1])
        con.rollback()


def test_odd_index_names_stay_one_name_and_drop_the_right_index(schema: str) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, note text)")
        con.execute(f'CREATE INDEX "a, b" ON {schema}.orders (note)')
        con.execute(f'CREATE INDEX "c""d\ne" ON {schema}.orders (note)')
        con.execute(f'CREATE INDEX "Plain; DROP TABLE x" ON {schema}.orders (id, note)')
    # One scan for both kinds: a scan's own reads can use an index, and the next scan sees that.
    report = run_scan(_url(schema), ScanOptions(sample_rows=0, workers=1, unused_days=0))
    (duplicate,) = [h for h in report.health if h.type == "store.duplicate_index"]
    summary, evidence, step = duplicate.summary, duplicate.evidence or "", duplicate.next_step or ""
    assert summary == f'{schema}.orders has 2 indexes with the same definition: "a, b", "c""d e".'
    assert "\n" not in summary + evidence
    assert step.startswith('Keep "a, b" and drop "c""d e": DROP INDEX ')
    (item,) = [h for h in report.health if h.type == "store.unused_index"]
    assert item.summary.startswith(f'Index "Plain; DROP TABLE x" on {schema}.orders was not used')
    unused = item.next_step or ""
    with psycopg.connect(URL) as con:
        for statement in (step.split(": ", 1)[1], unused.split("then: ", 1)[1]):
            con.execute(statement)
        left = con.execute(
            "SELECT indexrelname FROM pg_stat_user_indexes WHERE schemaname = %s ORDER BY 1", (schema,)
        ).fetchall()
        con.rollback()
    assert [name for (name,) in left] == ["a, b", "orders_pkey"]


def test_a_lock_elsewhere_in_the_database_costs_no_item(schema: str) -> None:
    other = f"{schema}_other"
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"DROP SCHEMA IF EXISTS {other} CASCADE")
        con.execute(f"CREATE SCHEMA {other}")
        con.execute(f"CREATE TABLE {other}.busy (id int PRIMARY KEY)")
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, note text)")
        con.execute(f"CREATE INDEX a_note ON {schema}.orders (note)")
        con.execute(f"CREATE INDEX b_note ON {schema}.orders (note)")
    try:
        with psycopg.connect(URL) as holder:
            holder.execute(f"TRUNCATE {other}.busy")  # holds its lock until the block ends
            assert _names(schema, "store.duplicate_index") == ["a_note, b_note"]
            holder.rollback()
    finally:
        with psycopg.connect(URL, autocommit=True) as con:
            con.execute(f"DROP SCHEMA IF EXISTS {other} CASCADE")


def test_an_index_whose_size_cannot_be_read_is_still_reported(
    schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sahifa_core.connectors.postgres import PostgresConnector
    from sahifa_core.errors import SourceError

    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, note text)")
        con.execute(f"CREATE INDEX a_note ON {schema}.orders (note)")
        con.execute(f"CREATE INDEX b_note ON {schema}.orders (note)")
    execute = PostgresConnector._execute

    def failing(self: PostgresConnector, sql: str):  # type: ignore[no-untyped-def]
        if "pg_relation_size" in sql:
            raise SourceError("canceling statement due to lock timeout")
        return execute(self, sql)

    monkeypatch.setattr(PostgresConnector, "_execute", failing)
    ((_, evidence, _),) = _items(schema, "store.duplicate_index")
    assert evidence == "Each is a btree index on (note). Index scans so far: a_note 0, b_note 0."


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
