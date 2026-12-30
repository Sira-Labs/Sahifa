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


# -- index advice from the query statistics (spec 059) -----------------------------------------


def _login_url(role: str, password: str) -> str:
    """The test source's URL with another login."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(str(URL))
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{role}:{password}@{host}"))


@pytest.fixture()
def logins(schema: str) -> Iterator[dict[str, str]]:
    """Two more logins on a server with `pg_stat_statements`: an application that may read and
    write the schema's tables, and a reader with no right to see other logins' statements.
    Skipped where the extension is not preloaded, unless the environment says it must be."""
    import secrets

    roles = {"app": "sahifa_test_app_059", "reader": "sahifa_test_reader_059"}
    with psycopg.connect(URL, autocommit=True) as con:
        preloaded = con.execute("SHOW shared_preload_libraries").fetchone()
        if "pg_stat_statements" not in str(preloaded and preloaded[0]):
            # Nothing is created on a server that cannot run the extension.
            if os.environ.get("SAHIFA_TEST_PG_STAT_STATEMENTS") == "1":
                raise AssertionError("pg_stat_statements is not preloaded on the test server")
            pytest.skip("pg_stat_statements is not preloaded on the test server")
        con.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        con.execute("SELECT pg_stat_statements_reset()")
    try:
        urls = {}
        with psycopg.connect(URL, autocommit=True) as con:
            for key, role in roles.items():
                password = secrets.token_hex(16)  # made up for this run
                _drop_role(con, role)
                con.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
                con.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
                con.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {role}")
                urls[key] = _login_url(role, password)
            con.execute(f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, customer_id int, status int)")
            con.execute(
                f"INSERT INTO {schema}.orders SELECT g, g % 4000, g % 3 FROM generate_series(1, 12000) g"
            )
            con.execute(f"ANALYZE {schema}.orders")
        yield urls
    finally:
        # Also when the set-up failed half way: no role is left behind on the server.
        with psycopg.connect(URL, autocommit=True) as con:
            con.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            con.execute(f"DROP SCHEMA IF EXISTS {OTHER_SCHEMA} CASCADE")
            for role in roles.values():
                _drop_role(con, role)


OTHER_SCHEMA = "sahifa_health_059_other"


def _drop_role(con: psycopg.Connection[tuple[object, ...]], role: str) -> None:
    if con.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
        con.execute(f"DROP OWNED BY {role}")
        con.execute(f"DROP ROLE {role}")


def _lookups(url: str, schema: str, times: int) -> None:
    with psycopg.connect(url, autocommit=True) as con:
        for g in range(times):
            con.execute(f"SELECT * FROM {schema}.orders WHERE customer_id = %s", (g,)).fetchall()
            con.execute(f"SELECT count(*) FROM {schema}.orders WHERE status = %s", (g % 3,)).fetchall()


def _filter_items(url: str, schema: str) -> list[tuple[str | None, str, str]]:
    sep = "&" if "?" in url else "?"
    report = run_scan(f"{url}{sep}schemas={schema}", ScanOptions(workers=1))
    return [
        (h.column, h.evidence or "", h.next_step or "")
        for h in report.health
        if h.type == "store.unindexed_filter"
    ]


def test_another_logins_frequent_filter_without_an_index_is_reported(
    schema: str, logins: dict[str, str]
) -> None:
    _lookups(logins["app"], schema, 99)
    assert _filter_items(str(URL), schema) == [], "99 calls are below the threshold"
    _lookups(logins["app"], schema, 1)
    # `status` is filtered as often and has three values; only `customer_id` is worth an index.
    ((column, evidence, next_step),) = _filter_items(str(URL), schema)
    assert column == "customer_id"
    assert re.fullmatch(
        rf"1 statement of other logins filters {schema}\.orders on customer_id: 100 calls taking "
        r"[\d.]+ (ms|s) in all since \d{4}-\d\d-\d\d\. The table has 12,000 rows\.",
        evidence,
    ), evidence
    statement = next_step.split("if it reads the whole table: ", 1)[1]
    assert statement == f'CREATE INDEX ON "{schema}"."orders" ("customer_id");'
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(statement)
    assert _filter_items(str(URL), schema) == []


def test_an_index_counts_whatever_its_kind_and_a_partial_one_does_not(
    schema: str, logins: dict[str, str]
) -> None:
    with psycopg.connect(URL, autocommit=True) as con:
        # A partitioned table with an index on the parent, and plain tables with a partial
        # index, an index with the column in second place, and a hash index.
        con.execute(f"CREATE TABLE {schema}.events (id int, customer_id int) PARTITION BY RANGE (id)")
        con.execute(
            f"CREATE TABLE {schema}.events_1 PARTITION OF {schema}.events FOR VALUES FROM (0) TO (6001)"
        )
        con.execute(
            f"CREATE TABLE {schema}.events_2 PARTITION OF {schema}.events FOR VALUES FROM (6001) TO (20000)"
        )
        con.execute(f"CREATE INDEX events_customer ON {schema}.events (customer_id)")
        for name in ("partial", "second", "hashed"):
            con.execute(f"CREATE TABLE {schema}.{name} (id int, customer_id int)")
        con.execute(f"CREATE INDEX ON {schema}.partial (customer_id) WHERE id > 0")
        con.execute(f"CREATE INDEX ON {schema}.second (id, customer_id)")
        con.execute(f"CREATE INDEX ON {schema}.hashed USING hash (customer_id)")
        for name in ("events", "partial", "second", "hashed"):
            con.execute(f"INSERT INTO {schema}.{name} SELECT g, g % 4000 FROM generate_series(1, 12000) g")
            con.execute(f"ANALYZE {schema}.{name}")
    with psycopg.connect(logins["app"], autocommit=True) as con:
        for g in range(100):
            for name in ("events", "partial", "second", "hashed"):
                con.execute(f"SELECT * FROM {schema}.{name} WHERE customer_id = %s", (g,)).fetchall()
    sep = "&" if "?" in str(URL) else "?"
    report = run_scan(f"{URL}{sep}schemas={schema}", ScanOptions(workers=1))
    found = sorted(h.asset for h in report.health if h.type == "store.unindexed_filter")
    assert found == [f"{schema}.partial", f"{schema}.second"]


def test_sahifas_own_statements_are_left_out(schema: str, logins: dict[str, str]) -> None:
    # The login the scan uses runs the same lookups, twice as often; and three scans of its own.
    _lookups(str(URL), schema, 200)
    for _ in range(3):
        assert _filter_items(str(URL), schema) == []
    with psycopg.connect(URL, autocommit=True) as con:
        own = con.execute(
            "SELECT sum(calls) FROM pg_stat_statements WHERE query LIKE %s "
            "AND userid = (SELECT oid FROM pg_roles WHERE rolname = current_user)",
            (f"%{schema}.orders WHERE customer_id%",),
        ).fetchone()
    assert own and own[0] >= 200, "the statements are in the statistics, under Sahifa's login"


def test_a_login_that_may_not_read_statements_gets_no_item(
    schema: str, logins: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    _lookups(logins["app"], schema, 100)
    with caplog.at_level("WARNING", logger="sahifa_core.health"):
        assert _filter_items(logins["reader"], schema) == []
    assert "health.statements_hidden" in caplog.text and "pg_read_all_stats" in caplog.text
    # The same reader, allowed to read the statistics, gets the item.
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute("GRANT pg_read_all_stats TO sahifa_test_reader_059")
    assert [column for column, _, _ in _filter_items(logins["reader"], schema)] == ["customer_id"]


def test_a_bare_name_another_schema_has_too_is_not_pinned_on_the_scanned_table(
    schema: str, logins: dict[str, str]
) -> None:
    # The application works in another schema, through its search path, on a table of the
    # same name. Nothing it does there says anything about the scanned table. (A name of this
    # test's own: other tests leave tables called `orders` in the database.)
    name = "tenant_orders_059"
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"CREATE TABLE {schema}.{name} (id int, customer_id int)")
        con.execute(f"INSERT INTO {schema}.{name} SELECT g, g % 4000 FROM generate_series(1, 12000) g")
        con.execute(f"ANALYZE {schema}.{name}")
        con.execute(f"CREATE SCHEMA {OTHER_SCHEMA}")
        con.execute(f"CREATE TABLE {OTHER_SCHEMA}.{name} (id int, customer_id int)")
        con.execute(f"GRANT USAGE ON SCHEMA {OTHER_SCHEMA} TO sahifa_test_app_059")
        con.execute(f"GRANT SELECT ON {OTHER_SCHEMA}.{name} TO sahifa_test_app_059")
    with psycopg.connect(logins["app"], autocommit=True) as con:
        con.execute(f"SET search_path = {OTHER_SCHEMA}")
        for g in range(150):
            con.execute(f"SELECT * FROM {name} WHERE customer_id = %s", (g,)).fetchall()
    assert _filter_items(str(URL), schema) == []
    # Without the namesake the same statements count, and the evidence says how they were read.
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute(f"DROP SCHEMA {OTHER_SCHEMA} CASCADE")
    ((column, evidence, _),) = _filter_items(str(URL), schema)
    assert column == "customer_id" and f"{schema}.{name} on customer_id: 150 calls" in evidence
    assert evidence.endswith(
        "The statements name the table without its schema; no other table or view in this "
        "database has that name today."
    )


def test_statements_a_function_runs_for_sahifas_own_reads_are_left_out(
    schema: str, logins: dict[str, str]
) -> None:
    # With `pg_stat_statements.track = all` the statement inside a SECURITY DEFINER function is
    # recorded under the function's owner. A view that calls it is read by the scan itself.
    with psycopg.connect(URL, autocommit=True) as con:
        version = con.execute("SHOW server_version_num").fetchone()
        if version is None or int(str(version[0])) < 140000:
            pytest.skip("pg_stat_statements has no toplevel column before Postgres 14")
        con.execute(f"GRANT CREATE ON SCHEMA {schema} TO sahifa_test_app_059")
        con.execute(
            f"CREATE FUNCTION {schema}.busy(k int) RETURNS bigint LANGUAGE sql SECURITY DEFINER "
            f"AS 'SELECT count(*) FROM {schema}.orders WHERE customer_id = 7'"
        )
        con.execute(f"ALTER FUNCTION {schema}.busy(int) OWNER TO sahifa_test_app_059")
        con.execute(
            f"CREATE VIEW {schema}.report AS SELECT g, {schema}.busy(g) AS n FROM generate_series(1, 150) g"
        )
        con.execute("ALTER ROLE CURRENT_USER SET pg_stat_statements.track = 'all'")
    try:
        assert _filter_items(str(URL), schema) == []
        with psycopg.connect(URL, autocommit=True) as con:
            nested = con.execute(
                "SELECT sum(calls) FROM pg_stat_statements WHERE NOT toplevel AND query LIKE %s "
                "AND userid = (SELECT oid FROM pg_roles WHERE rolname = 'sahifa_test_app_059')",
                (f"%{schema}.orders WHERE customer_id%",),
            ).fetchone()
        assert nested and nested[0] and nested[0] >= 100, "the nested statements are in the statistics"
        assert _filter_items(str(URL), schema) == []
    finally:
        with psycopg.connect(URL, autocommit=True) as con:
            con.execute("ALTER ROLE CURRENT_USER RESET pg_stat_statements.track")


def test_the_calls_of_two_logins_for_one_text_are_added(schema: str, logins: dict[str, str]) -> None:
    _lookups(logins["app"], schema, 60)
    _lookups(logins["reader"], schema, 40)
    ((column, evidence, _),) = _filter_items(str(URL), schema)
    assert column == "customer_id"
    assert evidence.startswith(
        f"1 statement of other logins filters {schema}.orders on customer_id: 100 calls"
    )
